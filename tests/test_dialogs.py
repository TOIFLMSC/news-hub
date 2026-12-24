import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException

from news_hub import albums, store
from news_hub.forward import Draft, fingerprint
from news_hub.http_reader import Access, register
from news_hub.reader import Reader, original
from news_hub.telegram import TelegramError


def msg(mid, album="0", chat=101):
    return {
        "id": mid,
        "chat_id": chat,
        "date": mid,
        "media_album_id": album,
        "sender_id": {"@type": "messageSenderUser", "user_id": 4},
        "content": {"@type": "messageText", "text": {"text": "demo " + str(mid)}},
    }


def chat(cid):
    return {
        "id": cid,
        "title": "Demo",
        "type": {"@type": "chatTypePrivate", "user_id": cid},
        "view_as_topics": True,
        "unread_count": 0,
    }


class ReaderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        store.migrate(self.path)
        self.r = Reader(SimpleNamespace(me=5, path=self.path, state="ready", call=AsyncMock()))
        self.r.remember(chat(101))
        self.r.opened = 101

    async def test_album_edge_and_sender(self):
        r = self.r
        r.update({"@type": "updateUser", "user": {"id": 4, "first_name": "Marina"}})
        r.remember(chat(5))
        self.assertFalse(r.chats[5]["forum"])
        self.assertTrue(r.directory("targets")["chats"][0]["saved"])
        aid = "9007199254740993"
        messages = [msg(i, aid) for i in range(2, 5)]
        messages[0]["forward_info"] = {
            "origin": {"@type": "messageOriginChannel", "chat_id": 101, "message_id": 20}
        }
        messages[-1]["reply_to"] = {"quote": {"text": {"text": "quoted"}}}

        async def page(cid, start, offset):
            if not start:
                return messages[-1:]
            if offset:
                return [p for p in messages if p["id"] > start]
            return [p for p in [msg(1), *messages] if p["id"] < start]

        r.page = page
        first, bundle = (await r.history(101, 0, "first"))["messages"]
        self.assertEqual(first["mid"], "1")
        self.assertEqual(bundle["album"], aid)
        self.assertEqual([p["mid"] for p in bundle["parts"]], ["2", "3", "4"])
        self.assertEqual(bundle["author"]["name"], "Marina")
        self.assertEqual(bundle["reply"], "quoted")
        self.assertEqual(bundle["forwarded"]["mid"], "20")
        self.assertEqual(len(albums.groups([*messages, msg(2, aid, 102)])), 2)
        hidden = dict(
            msg(5),
            is_outgoing=True,
            forward_info={"origin": {"@type": "messageOriginHiddenUser", "sender_name": "Author"}},
        )
        self.assertEqual(r.bundle([hidden])["forwarded"], {"person": True, "name": "Author"})
        self.assertTrue(r.bundle([hidden])["out"])

    async def test_slow_optional_history_does_not_block_available_text(self):
        async def page(cid, start, offset):
            if not start:
                return [msg(8)]
            await asyncio.sleep(10)
            self.fail("optional fill must be bounded")

        self.r.page = page
        with patch("news_hub.reader.FIRST_FILL_SECONDS", 0.01):
            data = await asyncio.wait_for(self.r.history(101, 0, "first"), 1)
        self.assertEqual([x["mid"] for x in data["messages"]], ["8"])

    async def test_slow_initial_open_has_a_deadline(self):
        app = FastAPI()
        register(app, SimpleNamespace(state="ready", reader_state=self.r), Access())
        endpoint = next(route.endpoint for route in app.routes if route.name == "switch")

        async def blocked(*args):
            await asyncio.sleep(10)

        self.r.history = blocked
        with (
            patch("news_hub.http_reader.FIRST_PAGE_SECONDS", 0.01),
            self.assertRaises(TelegramError) as ctx,
        ):
            await asyncio.wait_for(endpoint(101, 0, True), 1)
        self.assertEqual(ctx.exception.code, 504)

    async def test_link_loads_missing_original_first(self):
        app = FastAPI()
        register(app, SimpleNamespace(state="ready", reader_state=self.r), Access())
        endpoint = next(route.endpoint for route in app.routes if route.name == "original_link")
        self.r.call.side_effect = [msg(4), {"link": "https://t.me/example/4"}]
        self.assertEqual((await endpoint(101, 4))["url"], "https://t.me/example/4")
        self.assertEqual(
            [c.args[0] for c in self.r.call.await_args_list], ["getMessage", "getMessageLink"]
        )

    async def test_avatar_replacement(self):
        d = self.r.dialogs
        self.r.chunk = AsyncMock(return_value=b"image")
        ref = d.photo(101, {"small": {"id": 11, "size": 5}})
        result = await asyncio.gather(d.avatar("101", ref), d.avatar("101", ref))
        self.assertEqual(result, [b"image", b"image"])
        self.r.chunk.assert_awaited_once()
        self.r.update({"@type": "updateChatPhoto", "chat_id": 101, "photo": None})
        with self.assertRaises(TelegramError):
            await d.avatar("101", ref)

    async def test_topic_only(self):
        topic = {
            "info": {
                "chat_id": 101,
                "forum_topic_id": 4,
                "is_closed": False,
                "is_hidden": False,
                "name": "Topic",
                "is_general": False,
            },
            "is_pinned": False,
            "unread_count": 0,
            "last_read_inbox_message_id": 9,
        }
        self.r.topic = 4

        async def call(op, **args):
            if op == "getForumTopic":
                return topic
            self.assertEqual(op, "getForumTopicHistory")
            self.assertEqual(args["forum_topic_id"], 4)
            return {"messages": [dict(msg(i), topic_id={"forum_topic_id": i}) for i in [4, 6]]}

        self.r.call = call
        with self.assertRaises(TelegramError):
            await self.r.history(101, 0, "first", 5)
        out = await self.r.history(101, 0, "first", 4)
        self.assertEqual(out["boundary"], "9")
        self.assertEqual([m["mid"] for m in out["messages"]], ["4"])

    def test_edit_invalidates_album_lease(self):
        self.r.active.add(101)
        with store.transaction(self.path) as db:
            store.read_to(db, "101", 1)
            db.execute("UPDATE sources SET active=1")
            db.execute("INSERT INTO scans(source,synced) VALUES('101',25)")
            original(db, [msg(10, "55")])
            original(db, [msg(10, "55"), msg(11, "55")])
            (job,) = store.claim(db)["items"]
            self.assertIn("demo 10", job["body"])
        self.r.update(
            {"@type": "updateMessageContent", "chat_id": 101, "message_id": 10, "new_content": {}}
        )
        with store.transaction(self.path) as db:
            self.assertFalse(store.finish(db, job["lease"], 1, "test"))
            self.assertLess(db.execute("SELECT synced FROM scans").fetchone()[0], 10)
            self.assertFalse(db.execute("SELECT 1 FROM album_parts").fetchone())

    def test_download_progress(self):
        def stamp(n):
            return fingerprint(
                [
                    (
                        "x",
                        {
                            "@type": "file",
                            "local": {"downloaded_size": n},
                            "remote": {"unique_id": "same"},
                        },
                    )
                ]
            )

        self.assertEqual(stamp(0), stamp(8))

    async def test_forward_guard(self):
        r = self.r
        fw = r.forwards
        sent = []
        restricted = False
        editing = False

        async def call(op, **args):
            if op == "getChat":
                return chat(args["chat_id"])
            if op == "getMessage":
                return msg(args["message_id"])
            if op == "getMessageProperties":
                return {"can_be_forwarded": not restricted}
            if op == "getUser":
                if editing:
                    fw.update({"@type": "updateMessageEdited", "chat_id": 101, "message_id": 3})
                return {"first_name": "Sender"}
            if op == "forwardMessages":
                sent.append(args)
                fw.update(
                    {
                        "@type": "updateMessageSendSucceeded",
                        "message": {"chat_id": 5},
                        "old_message_id": 7,
                    }
                )
                return {
                    "messages": [
                        {"id": 7, "sending_state": {"@type": "messageSendingStatePending"}}
                    ]
                }
            self.fail(op)

        r.call = call
        draft = Draft(source=101, target=5, mids=[3, 3])
        ticket = (await fw.preview(draft, b"a"))["ticket"]
        with self.assertRaises(HTTPException):
            await fw.confirm(ticket, b"b")
        restricted = True
        with self.assertRaises(HTTPException):
            await fw.confirm(ticket, b"a")
        restricted = False
        ticket = (await fw.preview(draft, b"a"))["ticket"]
        editing = True
        with self.assertRaises(HTTPException):
            await fw.confirm(ticket, b"a")
        editing = False
        ticket = (await fw.preview(draft, b"a"))["ticket"]
        self.assertFalse(sent)
        for _ in range(2):
            self.assertEqual(await fw.confirm(ticket, b"a"), {"states": ["sent"]})
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["message_ids"], [3])
        self.assertFalse(sent[0]["send_copy"])
