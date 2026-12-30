"""Synthetic TDLib events and replies. No client, credentials or network."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from news_hub import gallery, pilot, store
from news_hub.api import create_app
from news_hub.channel_access import can_analyze, can_process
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

    async def test_protection_before_and_after_new_chat(self):
        for cid in (17, 18):
            await self.r.scan(cid)
        before = self.snapshot()
        for cid in (17, 18):
            protected = dict(chat(cid), has_protected_content=True)
            group = status(cid, "Member")
            group["supergroup"]["usernames"] = {"active_usernames": []}
            if cid == 17:
                self.r.update(group)
            self.r.update({"@type": "updateNewChat", "chat": protected})
            if cid == 18:
                self.assertNotIn(cid, self.r.checked)
                self.r.update(group)
            self.assertIn(cid, self.r.active)
            self.assertTrue(self.r.chats[cid]["protected"])
            self.assertEqual(self.snapshot(), before)

    async def test_first_like_without_save_permission(self):
        self.r.update(status(17, "Member"))
        self.r.active.discard(17)
        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET active=0 WHERE id='17'")

        def protected(method, **args):
            reply = self.rpc(method, **args)
            if method == "getChat":
                return dict(reply, has_protected_content=True)
            if method == "getMessage":
                return dict(reply, can_be_saved=False)
            return reply

        self.tg.call.side_effect = protected
        await self.r.decide(17, 20, "like")
        self.assertIn(17, self.r.active)
        message = await self.r.message(17, 20)
        card = self.r.bundle([message])
        self.assertTrue(card["rateable"])
        self.assertFalse(card["exportable"])
        self.assertFalse(card["saveable"])
        self.r.update(status(17, "Left"))
        with self.assertRaises(TelegramError):
            await self.r.decide(17, 20, "like")
        self.r.update(status(17, "Member"))
        await self.r.scan(17)
        self.assertIn(17, self.r.checked)

    async def test_startup_waits_for_matching_identity(self):
        await self.r.scan(17)
        before = self.snapshot()
        self.tg.state = "connecting"
        self.tg.background = lambda job: job.close()
        r = Reader(self.tg)
        r.update({"@type": "updateChatHasProtectedContent", "chat_id": 17,
                  "has_protected_content": True})
        r.update({"@type": "updateNewChat", "chat": chat(17)})
        self.tg.state = "ready"
        r.start()
        self.assertFalse(can_analyze(r, 17))
        self.assertEqual(self.snapshot(), before)
        r.update(status(18, "Member"))
        self.assertFalse(can_analyze(r, 17))
        r.update(status(17, "Member"))
        self.assertTrue(can_analyze(r, 17))
        self.assertNotIn(17, r.checked)
        r.update({"@type": "updateChatHasProtectedContent", "chat_id": 17,
                  "has_protected_content": True})
        self.assertIn(17, r.active)
        self.assertEqual(self.snapshot(), before)
        r.update({"@type": "updateDeleteMessages", "chat_id": 17, "is_permanent": True,
                  "message_ids": [30]})
        self.assertNotIn(("17", 30), self.snapshot()[1])

    async def test_only_confirmed_private_channel_posts_qualify(self):
        cid = 17
        msg = dict(post(cid, 30), can_be_saved=False)
        self.r.remember(chat(cid))
        self.assertFalse(can_process(self.r, msg))
        for role in ("Left", "Creator", "Restricted", "Banned"):
            self.r.update(status(cid, role))
            self.assertFalse(can_process(self.r, msg))
        self.r.update(status(cid, "Member"))
        await self.r.scan(cid)
        self.assertTrue(can_process(self.r, msg))
        for edits in (
            {"is_channel_post": False}, {"chat_id": 18}, {"is_outgoing": True},
            {"self_destruct_type": {"@type": "messageSelfDestructTypeTimer"}},
            {"restriction_info": {"has_sensitive_content": True}},
            {"is_paid_star_suggested_post": True}, {"is_paid_gram_suggested_post": True},
            {"content": {"@type": "messagePaidMedia"}},
            {"content": {"@type": "messagePhoto", "is_secret": True}},
        ):
            self.assertFalse(can_process(self.r, dict(msg, **edits)))
        self.r.update({"@type": "updateChatHasProtectedContent", "chat_id": cid,
                       "has_protected_content": True})
        self.assertIn(cid, self.r.active)
        public = status(cid, "Member")
        public["supergroup"]["usernames"] = {"active_usernames": ["public"]}
        self.r.update(public)
        self.assertFalse(can_process(self.r, msg))
        self.assertNotIn(cid, self.r.active)
        self.assertNotIn(("17", 30), self.snapshot()[1])

    async def test_protected_saveable_feedback_survives_public_revoke(self):
        self.r.update(status(17, "Member"))
        protected = dict(chat(17), has_protected_content=True)
        self.r.remember(protected)
        self.tg.call.side_effect = lambda method, **args: (
            protected if method == "getChat" else self.rpc(method, **args)
        )
        await self.r.scan(17)
        await self.r.decide(17, 20, "like")
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO bookmarks VALUES('17',30,30,'tech')")
        public = status(17, "Member")
        public["supergroup"]["usernames"] = {"active_usernames": ["public"]}
        self.r.update(public)
        with store.transaction(self.path) as db:
            self.assertTrue(db.execute("SELECT 1 FROM ratings WHERE mid=20").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM bookmarks WHERE mid=30").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM posts WHERE source='17' AND body!=''").fetchone())
            self.assertFalse(pilot.examples(db, True, 0))
            self.assertFalse(pilot.page(db, "saved", "all", (-1, "", 0))[0])

    async def test_resume_private_feedback_after_public_revoke(self):
        app = create_app(self.path, "synthetic", self.tg)
        self.tg.background = lambda job: job.close()
        self.r = self.tg.reader_state
        self.r.start()
        resume = next(route.endpoint for route in app.routes if route.path == "/api/resume")
        protected = dict(chat(17), has_protected_content=True)

        def rpc(method, **args):
            if method == "getChat":
                return protected
            reply = self.rpc(method, **args)
            if method == "getMessage" and reply["id"] == 20:
                reply["can_be_saved"] = False
            return reply

        self.tg.call.side_effect = rpc
        self.r.update(status(17, "Member"))
        self.r.remember(protected)
        await self.r.scan(17)
        for mid in (20, 30):
            await self.r.decide(17, mid, "like")
        with store.transaction(self.path) as db:
            db.executemany("INSERT INTO bookmarks VALUES('17',?,?,'tech')", [(20, 20), (30, 30)])
        public = status(17, "Member")
        public["supergroup"]["usernames"] = {"active_usernames": ["public"]}
        self.r.update(public)
        with self.assertRaises(HTTPException):
            await resume("17")
        self.r.update(status(17, "Member"))
        await resume("17")
        await self.r.scan(17)
        self.assertIn(17, self.r.checked)
        self.assertNotIn(17, self.r.excluded)
        with store.transaction(self.path) as db:
            self.assertEqual(
                [tuple(row) for row in db.execute("SELECT mid,suspended FROM private_posts ORDER BY mid")],
                [(20, 0), (30, 0)],
            )
            self.assertEqual(len(pilot.page(db, "saved", "all", (-1, "", 0))[0]), 2)
        self.assertEqual(len((await self.r.examples(set()))["texts"]), 2)

        self.r.update(public)
        self.r.update({"@type": "updateDeleteMessages", "chat_id": 17,
                       "is_permanent": True, "message_ids": [20]})
        with store.transaction(self.path) as db:
            for table in ("private_posts", "ratings", "bookmarks"):
                self.assertEqual([r[0] for r in db.execute(f"SELECT mid FROM {table}")], [30])
        self.assertIn(17, self.r.excluded)

    async def test_late_loss_of_access_discards_all_examples(self):
        self.r.update(status(17, "Member"))
        self.r.remember(dict(chat(17), has_protected_content=True))
        self.r.checked.add(17)
        with store.transaction(self.path) as db:
            for mid in (20, 30):
                store.ingest(db, "17", mid, mid, "private", mid, kind="channel")
                store.rate(db, "17", mid, "like")
        def get(cid, mid):
            if mid == 30:
                self.r.update(status(17, "Left"))
            return dict(post(cid, mid), can_be_saved=False)

        self.r.message = AsyncMock(side_effect=get)
        for semantic in (True, False):
            self.r.update(status(17, "Member"))
            self.r.blocked.discard(17)
            self.r.checked.add(17)
            result = await self.r.examples(set(), semantic=semantic)
            self.assertFalse(result["texts"])
            self.assertFalse(result["labels"])
            self.assertFalse(result.get("meta"))

    async def test_private_rows_are_suspended_and_restored_after_restart(self):
        def rpc(method, **args):
            reply = self.rpc(method, **args)
            if method == "getChatHistory" and args["chat_id"] == 17:
                for msg in reply["messages"]:
                    if msg["id"] == 30:
                        msg["can_be_saved"] = False
            return reply

        self.tg.call.side_effect = rpc
        self.r.update(status(17, "Member"))
        await self.r.scan(17)
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO bookmarks VALUES('17',30,30,'tech')")
            db.execute("INSERT INTO corrections VALUES('17',30,30,'tech')")
            db.execute("INSERT INTO cloud_cache VALUES('x','s',1,x'00','17',30,NULL)")
            self.assertEqual(db.execute("SELECT count(*) FROM private_posts").fetchone()[0], 1)
        store.migrate(self.path)
        self.r = Reader(self.tg)
        self.tg.background = lambda job: job.close()
        self.r.start()
        self.r.remember(chat(17))
        public = status(17, "Member")
        public["supergroup"]["usernames"] = {"active_usernames": ["public"]}
        self.r.update(public)
        await self.r.scan(17)
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM cloud_cache").fetchone())
            self.assertEqual(db.execute("SELECT body FROM posts WHERE mid=30").fetchone()[0], "")
            self.assertTrue(db.execute("SELECT 1 FROM bookmarks WHERE mid=30").fetchone())
            self.assertFalse(pilot.page(db, "saved", "all", (-1, "", 0))[0])
            self.assertFalse(pilot.examples(db, True, 0))
            self.assertNotIn(pilot.token("17", 30, 30), pilot.manifest(db))
            claim = store.claim(db, semantic=True)
            self.assertEqual([r["body"] for r in claim["items"]], ["17/20"])
        self.r.update(status(17, "Member"))
        await self.r.scan(17)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT body FROM posts WHERE mid=30").fetchone()[0], "17/30")
            self.assertEqual(pilot.page(db, "saved", "all", (-1, "", 0))[0][0]["mid"], "30")
            self.assertEqual(pilot.examples(db, True, 0)[0]["body"], "17/30")
        self.r.purge_deleted(17, [30])
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM private_posts").fetchone())

    async def test_proof_arriving_during_fetch_cannot_restore_access(self):
        self.r.update(status(17, "Member"))
        self.r.remember(dict(chat(17), has_protected_content=True))

        def lose_access(method, **args):
            if method == "getMessage":
                self.r.update(status(17, "Left"))
            reply = self.rpc(method, **args)
            if method == "getChat":
                return dict(reply, has_protected_content=True)
            return reply

        self.tg.call.side_effect = lose_access
        with self.assertRaises(TelegramError):
            await self.r.decide(17, 20, "like")
        self.assertFalse(can_analyze(self.r, 17))
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM ratings").fetchone())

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
            with self.assertRaises(TelegramError):
                await self.r.scan(cid)
            public = status(cid, "Left")
            public["supergroup"]["usernames"] = {"active_usernames": ["public"]}
            self.r.update(public)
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
