"""Synthetic TDLib events and replies. No client, credentials or network."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from news_hub import gallery, store
from news_hub.reader import Reader
from news_hub.telegram import Telegram, TelegramError


def post(cid, mid):
    return {
        "chat_id": cid,
        "id": mid,
        "date": mid,
        "is_channel_post": True,
        "can_be_saved": True,
        "content": {"@type": "messageText", "text": {"text": f"{cid}/{mid}"}},
    }


def chat(cid):
    return {
        "id": cid,
        "type": {"@type": "chatTypeSupergroup", "supergroup_id": cid, "is_channel": True},
        "title": "Synthetic",
        "last_read_inbox_message_id": 10,
        "unread_count": 2,
        "last_message": post(cid, 30),
    }


def status(cid, kind):
    return {
        "@type": "updateSupergroup",
        "supergroup": {
            "id": cid,
            "is_channel": True,
            "status": {"@type": "chatMemberStatus" + kind},
        },
    }


class SourceAccess(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        store.migrate(self.path)
        self.tg = SimpleNamespace(
            me=1, state="ready", stopping=False, path=self.path, call=AsyncMock(side_effect=self.rpc)
        )
        self.r = Reader(self.tg)
        self.r.active.update((17, 18))
        self.r.due.update({17: 0, 18: 0})
        with store.transaction(self.path) as db:
            for cid in self.r.active:
                store.read_to(db, str(cid), 10)
            db.execute("UPDATE sources SET active=1")
        self.failure = None
        self.pages = {17: [30, 20, 10], 18: [30, 20, 10]}

    def rpc(self, method, **args):
        cid = args["chat_id"]
        if self.failure and self.failure[:2] == (method, cid):
            raise self.failure[2]
        if method == "getChat":
            return chat(cid)
        if method == "getMessage":
            return post(cid, args["message_id"])
        if method == "getChatHistory":
            return {"messages": [post(cid, mid) for mid in self.pages[cid]]}
        raise AssertionError(method)

    def snapshot(self):
        with store.transaction(self.path) as db:
            scans = [tuple(r) for r in db.execute("SELECT * FROM scans ORDER BY source")]
            jobs = [tuple(r) for r in db.execute("SELECT source,mid FROM jobs ORDER BY source,mid")]
        return scans, jobs

    async def test_exact_tdlib_errors_without_raw_text(self):
        tg = Telegram(self.path, {})
        for code, message, expected in (
            (400, "Chat not found", True),
            (400, "Can't access the chat", True),
            (400, "CHANNEL_PUBLIC_GROUP_NA", True),
            (400, "CHANNEL_PRIVATE", True),
            (403, "CHANNEL_PRIVATE", True),
            (400, "MESSAGE_ID_INVALID", False),
            (400, "CHANNEL_PRIVATE confidential", False),
            (401, "CHANNEL_PRIVATE", False),
            (429, "CHANNEL_PRIVATE", False),
        ):
            def reply(*args, code=code, message=message, **kwargs):
                event = {"@type": "error", "code": code, "message": message}
                asyncio.get_running_loop().call_soon(lambda: tg.pending[1].set_result(event))
                return 1

            tg.send = reply
            with self.assertRaises(TelegramError) as caught:
                await tg.call("getChat", chat_id=17)
            error = caught.exception
            self.assertEqual(error.code, code)
            self.assertEqual(error.channel_private, expected)
            self.assertNotIn(message, repr(error))

    async def test_one_failed_scan_keeps_cursor_and_other_channel_progresses(self):
        self.pages[17] = [30]
        await self.r.scan(17)
        self.failure = ("getChatHistory", 17, TelegramError(403))
        self.r.due.update({17: 0, 18: 0})

        async def stop_after_other_channel(delay):
            self.tg.stopping = 18 in self.r.completed_scans or delay == 1

        with patch("news_hub.reader.asyncio.sleep", stop_after_other_channel):
            await self.r.sync()
        self.assertEqual(self.r.checked, {18})
        self.assertEqual(self.r.completed_scans, {18})
        self.assertEqual(self.r.active, {17, 18})
        self.assertGreater(self.r.due[17], time.monotonic() + 290)
        self.assertEqual(
            self.snapshot(),
            ([("17", 30, 30, 0), ("18", 0, 0, 30)], [("17", 30), ("18", 20), ("18", 30)]),
        )
        self.failure = None
        def stale_page(method, **args):
            if method == "getChatHistory":
                self.r.update(status(17, "Banned"))
                return {"messages": []}
            return self.rpc(method, **args)

        self.tg.call.side_effect = stale_page
        with self.assertRaises(TelegramError):
            await self.r.scan(17)
        self.assertNotIn(17, self.r.checked)
        self.assertNotIn(17, self.r.completed_scans)
        self.assertEqual(self.snapshot()[0][0], ("17", 30, 30, 0))
        self.tg.call.side_effect = self.rpc
        self.r.update(status(17, "Member"))
        self.pages[17] = [20, 10]
        await self.r.scan(17)
        await self.r.scan(17)
        self.assertEqual(self.r.checked, {17, 18})
        self.assertEqual(self.r.completed_scans, {17, 18})
        self.assertEqual(
            self.snapshot(),
            ([("17", 0, 0, 30), ("18", 0, 0, 30)], [("17", 20), ("17", 30), ("18", 20), ("18", 30)]),
        )

    async def test_banned_before_and_after_chat_requires_status_change(self):
        for cid in (17, 18):
            if cid == 18:
                await self.r.scan(cid)
            banned = status(cid, "Banned")
            if cid == 18:
                banned["supergroup"]["usernames"] = {"active_usernames": ["old_name"]}
            self.r.update(banned)
            self.r.update({"@type": "updateNewChat", "chat": chat(cid)})
            with self.assertRaises(TelegramError):
                await self.r.scan(cid)
            self.assertNotIn(cid, self.r.checked)
            self.assertNotIn(cid, self.r.completed_scans)
            self.r.update(status(cid, "Left"))
            self.assertNotIn(cid, self.r.checked)
            await self.r.scan(cid)
            self.assertIn(cid, self.r.checked)

    async def test_group_departure_does_not_block_same_id_public_channel(self):
        r = self.r
        channel = chat(17)
        r.remember(channel)
        public = status(17, "Left")
        public["supergroup"]["usernames"] = {"active_usernames": ["public_channel"]}
        r.update(public)
        gallery.scoped(r, 17, 0)
        basic = dict(chat(40), type={"@type": "chatTypeBasicGroup", "basic_group_id": 17})
        r.remember(basic)
        r.opened = 40
        r.interactions.prepare = AsyncMock()
        self.pages[40] = [30, 20]
        for role in ("Left", "Banned"):
            group = {
                "@type": "basicGroup", "id": 17, "is_active": True, "member_count": 5,
                "upgraded_to_supergroup_id": 0, "status": {"@type": "chatMemberStatus" + role},
            }
            r.update({"@type": "updateBasicGroup", "basic_group": group})
            with self.assertRaises(HTTPException):
                gallery.scoped(r, 40, 0)
            with self.assertRaises(TelegramError):
                await r.history(40, 0, "first")
            gallery.scoped(r, 17, 0)
            r.update({"@type": "updateBasicGroup", "basic_group": dict(
                group, status={"@type": "chatMemberStatusMember"}
            )})
            await r.history(40, 0, "first")
            gallery.scoped(r, 40, 0)

    async def test_supergroup_left_before_chat_blocks_cached_history(self):
        r = self.r
        group = {"id": 17, "is_channel": False, "is_forum": True,
                 "status": {"@type": "chatMemberStatusLeft"}}
        r.update({"@type": "updateSupergroup", "supergroup": group})
        r.remember(dict(chat(40), type={
            "@type": "chatTypeSupergroup", "supergroup_id": 17, "is_channel": False
        }))
        r.opened = 40
        with self.assertRaises(HTTPException):
            gallery.scoped(r, 40, 0)
        with self.assertRaises(TelegramError):
            await r.history(40, 0, "first")
        self.tg.call.assert_not_awaited()

    async def test_history_recovers_media_only_after_fresh_authorized_read(self):
        r = self.r
        cid = 17
        r.active.remove(cid)
        r.excluded.add(cid)
        r.remember(chat(cid))
        r.opened = cid
        r.interactions.prepare = AsyncMock()
        self.failure = ("getChatHistory", cid, TelegramError(403))
        with self.assertRaises(TelegramError):
            await r.history(cid, 0, "first")
        self.assertIn(cid, r.blocked)
        self.failure = None
        self.pages[cid] = []
        await r.history(cid, 0, "first")
        self.assertIn(cid, r.blocked)
        self.pages[cid] = [30, 20, 10]
        await r.history(cid, 0, "inspect")
        self.assertIn(cid, r.blocked)
        with self.assertRaises(TelegramError):
            await r.preview_channel(cid)
        self.assertIn(cid, r.blocked)
        r.chats[cid]["visibility"] = "denied"
        with self.assertRaises(TelegramError):
            await r.history(cid, 0, "first")
        self.assertIn(cid, r.blocked)
        r.chats[cid]["visibility"] = "private"
        r.dialogs.banned[1] = cid
        with self.assertRaises(TelegramError):
            await r.history(cid, 0, "first")
        self.assertIn(cid, r.blocked)
        r.dialogs.banned.clear()
        await r.history(cid, 0, "first")
        gallery.scoped(r, cid, 0)
        self.assertNotIn(cid, r.checked)
        self.assertNotIn(cid, r.active)
        self.assertIn(cid, r.excluded)
        r.chats[cid]["visibility"] = "denied"
        with self.assertRaises(HTTPException):
            gallery.scoped(r, cid, 0)

    async def test_late_history_cannot_restore_revoked_media(self):
        r = self.r
        cid = 17
        r.active.remove(cid)
        r.remember(chat(cid))
        r.opened = cid
        r.unavailable(cid)
        r.interactions.prepare = AsyncMock()

        def late(method, **args):
            r.unavailable(cid)
            return self.rpc(method, **args)

        self.tg.call.side_effect = late
        with self.assertRaises(TelegramError):
            await r.history(cid, 0, "first")
        self.assertIn(cid, r.blocked)

    async def test_direct_read_refusal_invalidates_only_one_source(self):
        for cid in (17, 18):
            await self.r.scan(cid)
            self.r.previews[cid] = object()
        self.r.prompt_origins.update({("17", 30, "a", None), ("18", 30, "b", None)})
        before = self.snapshot()
        self.failure = ("getMessage", 17, TelegramError(403))
        with self.assertRaises(TelegramError):
            await self.r.message(17, 30)
        self.assertEqual(self.r.checked, {18})
        self.assertEqual(self.r.completed_scans, {18})
        self.assertEqual(set(self.r.previews), {18})
        self.assertEqual(self.r.prompt_origins, {("18", 30, "b", None)})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(await self.r.message(18, 30), post(18, 30))

    async def test_loading_both_lists_survives_banned_channel(self):
        async def load(method, *, chat_list, limit):
            self.assertEqual(method, "loadChats")
            cid = {"chatListMain": 17, "chatListArchive": 18}[chat_list["@type"]]
            self.r.update({"@type": "updateNewChat", "chat": chat(cid)})
            if cid == 17:
                self.r.update(status(17, "Banned"))
            raise TelegramError(404)

        self.tg.call.side_effect = load
        await asyncio.gather(self.r.load("main"), self.r.load("archive"))
        self.assertEqual(self.r.full, {"main", "archive"})
        self.assertEqual(self.r.blocked, {17})
        self.assertEqual(set(self.r.chats), {17, 18})
        self.assertFalse(self.r.loads)

    async def test_auth_limit_and_cancellation_are_not_channel_denials(self):
        for error in (TelegramError(401), TelegramError(429), asyncio.CancelledError()):
            self.tg.call.side_effect = error
            with self.assertRaises(type(error)):
                await self.r.load("main")
            with self.assertRaises(type(error)):
                await self.r.message(17, 30)
            self.assertFalse(self.r.full or self.r.loads or self.r.blocked)

    async def test_sync_pauses_on_account_errors_and_resumes(self):
        for code in (401, 429):
            self.tg.stopping = False
            self.r.due.update({17: 0, 18: 0})
            self.failure = ("getChat", 17, TelegramError(code))
            delays = []

            async def sleep(delay, delays=delays):
                delays.append(delay)
                self.tg.stopping = 18 in self.r.completed_scans or delay == 1

            self.r.completed_scans.clear()
            with (
                self.assertLogs("news_hub.reader", "WARNING") as logs,
                patch("news_hub.reader.asyncio.sleep", sleep),
            ):
                await self.r.sync()
            self.assertIn(str(code), logs.output[0])
            self.assertEqual(delays[0], 60)
            self.assertEqual(self.r.completed_scans, {18})
            self.assertFalse(self.r.blocked)
