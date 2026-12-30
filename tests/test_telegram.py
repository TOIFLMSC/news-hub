import asyncio
import base64
import json
import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from news_hub import store
from news_hub.http_reader import BLOCK, bounds
from news_hub.reader import Reader
from news_hub.telegram import Telegram, TelegramError
from news_hub.worker import feedback


class Fake:
    def __init__(self):
        self.q = queue.Queue()
        self.calls = []

    def td_create_client_id(self):
        return 1

    def state(self, name, **kw):
        self.q.put(
            {
                "@type": "updateAuthorizationState",
                "authorization_state": {"@type": "authorizationState" + name, **kw},
            }
        )

    def td_send(self, client, data):
        req = json.loads(data)
        op = req["@type"]
        self.calls.append(op)
        reply = {"@type": "ok", "@extra": req["@extra"]}
        if op == "getOption" and len(self.calls) == 1:
            self.state("WaitTdlibParameters")
        if op == "setTdlibParameters":
            self.state("WaitPhoneNumber")
        if op == "requestQrCodeAuthentication":
            self.state("WaitOtherDeviceConfirmation", link="test-code")
        if op == "checkAuthenticationPassword":
            if req["password"] == "invalid":
                reply.update({"@type": "error", "code": 400})
            else:
                self.state("Ready")
        if op == "getMe":
            reply.update(id=123)
        self.q.put(reply)
        if op == "close":
            self.state("Closed")

    def td_receive(self, t):
        try:
            return json.dumps(self.q.get(timeout=t)).encode()
        except queue.Empty:
            return None


class Platform(unittest.IsolatedAsyncioTestCase):
    async def test_native_initialization_and_close(self):
        # No account credentials or real authentication, only native bindings and lifecycle.
        client = Telegram(self.path, {})
        await client.start()
        try:
            version = await client.call("getOption", name="version")
            self.assertEqual(version["value"], "1.8.72")
        finally:
            await client.close()
        self.assertTrue(client.closed.is_set())

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        store.migrate(self.path)
        self.lib = Fake()
        self.tg = Telegram(self.path, {}, self.lib)

    async def until(self, name):
        for _ in range(100):
            if self.tg.state == name:
                return
            await asyncio.sleep(0.01)
        self.fail(self.tg.state)

    async def test_qr_rotation_password_and_shutdown(self):
        await self.tg.start()
        self.addAsyncCleanup(self.tg.close)
        await self.until("available")
        await self.tg.login()
        await self.until("qr")
        first = self.tg.qr
        self.assertTrue(first.startswith(b"\x89PNG"))
        self.lib.state("WaitOtherDeviceConfirmation", link="second-code")
        for _ in range(100):
            if first != self.tg.qr:
                break
            await asyncio.sleep(0.01)
        self.assertNotEqual(first, self.tg.qr)
        self.assertNotIn("second-code", str(self.tg.status()))
        self.lib.state("WaitPassword")
        await self.until("password")
        self.assertIsNone(self.tg.qr)
        with self.assertRaises(TelegramError):
            await self.tg.login("invalid")
        await self.tg.login("sample")
        await self.until("ready")
        with store.transaction(self.path) as db:
            self.assertFalse(store.bind_owner(db, "456"))
        await self.tg.close()
        self.assertNotIn("logOut", self.lib.calls)

    async def test_sync_and_privacy(self):
        def msg(i):
            return {
                "id": i,
                "chat_id": 17,
                "date": i,
                "is_channel_post": True,
                "can_be_saved": True,
                "content": {"@type": "messageText", "text": {"text": "text" + str(i)}},
            }

        chat = {
            "id": 17,
            "type": {"@type": "chatTypeSupergroup", "is_channel": True, "supergroup_id": 17},
            "last_read_inbox_message_id": 5,
            "title": "sample",
            "unread_count": 4,
        }

        async def send(op, **kw):
            if op == "getChat":
                return chat
            if op == "getMessage":
                return msg(kw["message_id"])
            if op == "getChatHistory":
                ids = [9, 8] if not kw["from_message_id"] else [8, 7, 6, 5]
                return {"messages": [msg(i) for i in ids]}
            self.fail(op)

        tg = SimpleNamespace(path=self.path, state="ready", call=send, me=9)
        r = Reader(tg)
        with store.transaction(self.path) as db:
            store.bind_owner(db, "9")
        with patch("news_hub.store.room", return_value=True):
            await r.decide(17, 5, "dislike")
            await r.scan(17)
            await r.scan(17)
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["queued"], 4)
            store.mark(db, "17", 7)
            store.read_to(db, "17", 6)
            batch = store.claim(db)
            self.assertEqual(len(batch["items"]), 2)
            store.finish(db, batch["items"][0]["lease"], 0.2, "test")
            self.assertEqual(
                [row[0] for row in db.execute("SELECT body FROM posts WHERE body!=''")], ["text9"]
            )
            self.assertFalse(batch["examples"])
        self.assertEqual(list((await r.examples(set()))["texts"].values()), ["text5"])
        r.update({"@type": "updateSupergroup", "supergroup": {
            "id": 17, "is_channel": True, "status": {"@type": "chatMemberStatusMember"},
            "usernames": {"active_usernames": ["public"]},
        }})
        chat["has_protected_content"] = True
        await r.scan(17)
        self.assertNotIn(17, r.active)
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM posts").fetchone())
        chat["has_protected_content"] = False
        chat["type"] = {"@type": "chatTypePrivate"}
        with self.assertRaises(TelegramError):
            await r.decide(17, 9, "like")

    async def test_file_cleanup(self):
        rpc = AsyncMock(side_effect=[{}, {"data": base64.b64encode(b"demo").decode()}, {}])
        r = Reader(
            SimpleNamespace(path=self.path, call=rpc, config={"files_directory": self.path.parent})
        )
        self.assertEqual(await r.chunk(8, 4096, 4), b"demo")
        self.assertEqual(
            [c.args[0] for c in rpc.await_args_list], ["downloadFile", "readFilePart", "deleteFile"]
        )
        self.assertEqual(bounds("bytes=12-", 8 * BLOCK), (12, BLOCK + 11))
        self.assertEqual(bounds("bytes=-100", 300), (200, 299))

    def test_feedback_stays_on_worker(self):
        with patch(
            "news_hub.worker.post",
            side_effect=[
                {"labels": {"key": "like"}, "texts": {"key": "demo"}},
                {"labels": {"key": "topic"}, "texts": {}},
                {"labels": {}, "texts": {}},
            ],
        ):
            for expected in ("like", "topic", None):
                examples = feedback(0, "", self.path.parent)
                self.assertEqual(
                    examples, [{"body": "demo", "label": expected}] if expected else []
                )
