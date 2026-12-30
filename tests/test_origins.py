"""Synthetic TDLib and billing fixtures for original-channel subscriptions."""

import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from PIL import Image

from news_hub import cloud, pilot, store, vision_source
from news_hub.api import create_app
from news_hub.reader import window_id
from news_hub.telegram import TelegramError


def post(cid, mid, text):
    return {
        "chat_id": cid, "id": mid, "date": 200 + mid, "is_channel_post": True,
        "can_be_saved": True, "content": {"@type": "messageText", "text": {"text": text}},
    }


class Origins(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "news.sqlite3"
        store.migrate(self.path)
        self.tg = SimpleNamespace(path=self.path, state="ready", call=self.call, me=1)
        self.app = create_app(self.path, "synthetic", self.tg)
        self.r = self.tg.reader_state
        self.r.opened = -20
        self.o = self.r.origins
        self.role = "Left"
        self.hidden = False
        self.public = True
        self.visible = True
        self.join = "chatJoinResultSuccess"
        self.ops = []
        self.paid = []
        self.posts = {
            (-20, 1): post(-20, 1, "Копия"),
            (-10, 1): post(-10, 1, "Точный оригинал"),
            (-10, 2): post(-10, 2, "Соседний пост"),
            (-10, 3): post(-10, 3, "Новое"),
        }
        self.posts[-20, 1]["forward_info"] = {
            "origin": {"@type": "messageOriginChannel", "chat_id": -10, "message_id": 1}
        }
        self.r.remember(self.chat(-20))
        self.ref = self.r.bundle([self.posts[-20, 1]])["forwarded"]["ref"]
        with store.transaction(self.path) as db:
            store.bind_owner(db, "1")
            db.execute("INSERT INTO cloud_control VALUES(1,'batch',1,1,0)")
            db.execute("""INSERT INTO calls(id,kind,month,model,started,frames,reserved,state,cost,sent)
                        VALUES('earlier','feed',strftime('%Y-%m','now'),'old',1,0,200,'ok',100,1)""")
        self.config = {
            "key": "test", "batch": "batch", "storage": Fernet.generate_key().decode(),
            "instructions": "topic",
        }
        self.runner = self.app.state.cloud = cloud.Cloud(self.path, self.tg, self.config)
        self.runner.transport = self.send

    def chat(self, cid):
        main = {"@type": "chatListMain"}
        listed = cid == -20 or (self.role != "Left" and not self.hidden and self.visible)
        return {
            "id": cid, "type": {"@type": "chatTypeSupergroup", "is_channel": True,
                                 "supergroup_id": -cid},
            "title": "А" if cid == -10 else "Б", "last_read_inbox_message_id": 2,
            "unread_count": 1, "chat_lists": [main] if listed else [],
            "positions": [{"list": main, "order": "100"}] if listed else [],
        }

    async def call(self, op, **args):
        cid = args.get("chat_id")
        if op == "getChat":
            return self.chat(cid)
        if op == "getSupergroup":
            return {
                "id": args["supergroup_id"], "is_channel": True,
                "status": {"@type": "chatMemberStatus" + self.role},
                "usernames": {"active_usernames": ["example"]} if self.public else None,
                "is_hidden_from_chat_lists": self.hidden,
            }
        if op == "getMessage":
            return self.posts[cid, args["message_id"]]
        if op == "getChatHistory":
            return {"messages": [m for (c, _), m in self.posts.items() if c == cid]}
        self.ops.append(op)
        if op == "joinChat":
            if self.join == "chatJoinResultSuccess":
                self.role = "Member"
            return {"@type": self.join, "chat_id": cid}
        if op == "toggleChatIsHiddenFromChatLists":
            self.hidden = args["is_hidden_from_chat_lists"]
            return {"@type": "chatJoinResultSuccess", "chat_id": cid}
        if op == "leaveChat":
            self.role = "Left"
            return {"@type": "ok"}
        raise AssertionError(op)

    def send(self, credential, body):
        self.paid.append(body["model"])
        photos = len(body["input"][0]["content"]) - 1
        output = {
            "category": "science", "uncertain": False,
            "media_summary": "Схема орбиты" if photos else "",
            "evidence": ["photo" if photos else "text"],
            "images": [
                {"index": i + 1, "facts": "Орбита", "illegible": False} for i in range(photos)
            ],
        }
        return 200, {
            "model": body["model"], "status": "completed",
            "usage": {"input_tokens": 100, "output_tokens": 100, "total_tokens": 200},
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(output)}
            ]}],
        }

    async def preview(self):
        await self.r.decide(-20, 1, "like")
        return await self.o.preview("owner", ref=self.ref)

    async def test_original_is_scoped_and_read_only(self):
        self.assertNotIn(-10, self.r.chats)
        forwarded = self.r.bundle([self.posts[-20, 1]])["forwarded"]
        self.assertEqual(forwarded["name"], "Канал")
        self.assertTrue(forwarded["ref"])
        view = await self.o.open(self.ref)
        self.assertEqual(view["message"]["body"], "Точный оригинал")
        self.assertEqual(view["name"], "А")
        self.assertFalse(view["subscribed"])
        self.assertEqual(self.r.opened, -20)
        self.assertFalse(self.ops)
        with self.assertRaises(HTTPException):
            self.o.check_media(view["media"], -10, 2)
        token = window_id.set("another")
        try:
            with self.assertRaises(HTTPException):
                await self.o.open(self.ref)
        finally:
            window_id.reset(token)
        self.posts[-20, 1]["forward_info"]["origin"]["message_id"] = 2
        with self.assertRaises(HTTPException):
            await self.o.open(self.ref)
        with self.assertRaises(HTTPException):
            await self.o.open("x" * 32)

    def leave_during_read(self, method, cid, *, departed=-10, occurrence=1):
        async def call(op, **args):
            nonlocal occurrence
            result = await self.call(op, **args)
            if op == method and args.get("chat_id") == cid:
                occurrence -= 1
                if not occurrence:
                    self.r.update({"@type": "updateSupergroup", "supergroup": {
                        "id": -departed, "is_channel": True, "usernames": None,
                        "status": {"@type": "chatMemberStatusLeft"},
                    }})
            return result
        self.r.call = call

    async def test_private_origin_left_during_message_or_album_read(self):
        self.role, self.public = "Member", False
        self.r.remember(self.chat(-10))
        await self.r.confirm_visibility(-10)
        for method in ("getMessage", "getChatHistory"):
            with self.subTest(method=method):
                self.r.update({"@type": "updateSupergroup", "supergroup": {
                    "id": 10, "is_channel": True, "usernames": None,
                    "status": {"@type": "chatMemberStatusMember"},
                }})
                self.r.blocked.discard(-10)
                if method == "getChatHistory":
                    self.posts[-10, 1]["media_album_id"] = "11"
                self.leave_during_read(method, -10)
                with self.assertRaises(HTTPException):
                    await self.o.open(self.ref)
                self.assertIn(-10, self.r.blocked)
                self.assertFalse(self.o.media)

    async def test_private_repost_left_during_origin_read(self):
        self.role, self.public = "Member", False
        await self.r.confirm_visibility(-20)
        self.leave_during_read("getMessage", -10, departed=-20)
        with self.assertRaises(HTTPException):
            await self.o.open(self.ref)
        self.assertIn(-20, self.r.blocked)
        self.assertFalse(self.o.media)

    async def test_origin_media_grant_loses_access_with_the_repost(self):
        self.role, self.public = "Member", False
        view = await self.o.open(self.ref)
        self.assertTrue(self.o.check_media(view["media"], -10, 1))
        self.r.update({"@type": "updateSupergroup", "supergroup": {
            "id": 20, "is_channel": True, "usernames": None,
            "status": {"@type": "chatMemberStatusLeft"},
        }})
        with self.assertRaises(HTTPException):
            self.o.check_media(view["media"], -10, 1)

    async def test_origin_update_while_opening_rejects_stale_content(self):
        async def changed(op, **args):
            reply = await self.call(op, **args)
            if op == "getMessage" and args["chat_id"] == -10:
                self.r.update({"@type": "updateNewMessage", "message": self.posts[-10, 3]})
            return reply
        self.r.call = changed
        with self.assertRaises(HTTPException):
            await self.o.open(self.ref)
        self.assertNotIn(-10, self.r.blocked)
        self.assertFalse(self.o.media)

    async def test_repost_access_lost_during_preview_rejects_ticket(self):
        self.role, self.public = "Member", False
        await self.r.decide(-20, 1, "like")
        self.leave_during_read("getMessage", -10, departed=-20)
        with self.assertRaises(HTTPException):
            await self.o.preview("owner", ref=self.ref)
        self.assertFalse(self.o.tickets)
        self.assertFalse(self.ops)

    async def test_private_repost_left_during_repost_read(self):
        self.role, self.public = "Member", False
        await self.r.confirm_visibility(-20)
        self.leave_during_read("getMessage", -20, departed=-20)
        with self.assertRaises(HTTPException):
            await self.o.open(self.ref)
        self.assertIn(-20, self.r.blocked)
        self.assertFalse(self.o.media)

    async def test_private_repost_left_before_confirmed_origin_read_finishes(self):
        self.role, self.public = "Member", False
        result = await self.preview()
        self.leave_during_read("getMessage", -10, departed=-20)
        with self.assertRaises(HTTPException):
            await self.o.confirm("owner", result["ticket"])
        self.assertNotIn(-10, self.r.active)
        self.assertFalse(self.ops)
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM origin_links").fetchone())

    async def test_confirmation_and_unread_queue(self):
        result = await self.preview()
        self.assertEqual(result["action"], "link")
        self.assertEqual(self.ops, [])
        outcomes = await asyncio.gather(
            self.o.confirm("owner", result["ticket"]),
            self.o.confirm("owner", result["ticket"]), return_exceptions=True,
        )
        self.assertEqual(outcomes[0]["state"], "linked")
        self.assertIsInstance(outcomes[1], HTTPException)
        self.assertEqual(self.ops, ["joinChat"])
        await self.r.scan(-10)
        with store.transaction(self.path) as db:
            self.assertEqual(
                {tuple(row) for row in db.execute("SELECT source,mid FROM ratings")},
                {("-20", 1), ("-10", 1)},
            )
            self.assertEqual(
                {tuple(row) for row in db.execute("SELECT source,mid FROM jobs")},
                {("-10", 1), ("-10", 3)},
            )
            self.assertEqual(db.execute("SELECT read_until FROM sources WHERE id='-10'").fetchone()[0], 2)
            self.assertEqual(len(pilot.examples(db, True, 0)), 1)
            store.read_to(db, "-10", 3)
            store.mark(db, "-10", 1)
            self.assertEqual(len(vision_source.candidates(db, "feed", self.r)), 1)
        await self.runner.wave()
        self.assertEqual(self.paid, [cloud.TEXT])
        self.assertEqual((await self.preview())["state"], "linked")
        self.assertEqual(self.ops, ["joinChat"])

    async def test_archived_channel_is_already_visible(self):
        self.role = "Member"
        self.visible = False
        chat = self.chat

        def archived(cid):
            result = chat(cid)
            if cid == -10:
                archive = {"@type": "chatListArchive"}
                result["chat_lists"] = [archive]
                result["positions"] = [{"list": archive, "order": "123"}]
            return result

        self.chat = archived
        result = await self.preview()
        self.assertTrue(result["visible"])
        self.assertEqual((await self.o.confirm("owner", result["ticket"]))["state"], "linked")
        self.assertEqual(self.ops, [])

    async def test_pending_then_restart_and_hidden_channel(self):
        self.join = "chatJoinResultRequestSent"
        result = await self.preview()
        self.assertEqual((await self.o.confirm("owner", result["ticket"]))["state"], "pending")
        self.assertEqual((await self.preview())["state"], "pending")
        self.assertNotIn(-10, self.r.active)
        self.r.clear()
        self.r.active.add(-20)
        self.role, self.hidden = "Member", True
        await self.r.origins.check_pending()
        self.r.origins.next_check = 0
        await self.r.origins.check_pending()
        self.assertEqual(self.ops, ["joinChat", "toggleChatIsHiddenFromChatLists"])
        self.assertIn(-10, self.r.active)
        self.assertIsNone(self.r.origins.request(-10))

    async def test_timeout_requires_fresh_confirmation(self):
        result = await self.preview()
        async def timeout(op, **args):
            if op == "joinChat":
                raise TelegramError(504)
            return await self.call(op, **args)
        self.r.call = timeout
        with self.assertRaises(TelegramError):
            await self.o.confirm("owner", result["ticket"])
        self.r.call = self.call
        await self.o.check_pending()
        self.assertEqual(self.ops, [])
        retry = await self.preview()
        self.assertEqual(self.ops, [])
        await self.o.confirm("owner", retry["ticket"])
        self.assertEqual(self.ops, ["joinChat"])

    async def test_approved_join_shows_once_even_if_show_times_out(self):
        self.join = "chatJoinResultRequestSent"
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        self.role, self.hidden = "Member", True
        async def timeout(op, **args):
            if op == "toggleChatIsHiddenFromChatLists":
                self.ops.append(op)
                raise TelegramError(504)
            return await self.call(op, **args)
        self.r.call = timeout
        await self.o.check_pending()
        self.assertEqual(self.o.request(-10)["state"], "show_checking")
        self.r.clear()
        self.r.active.add(-20)
        await self.r.origins.check_pending()
        self.assertEqual(self.ops, ["joinChat", "toggleChatIsHiddenFromChatLists"])
        self.assertNotIn(-10, self.r.active)
        self.hidden = False
        self.r.origins.next_check = 0
        await self.r.origins.check_pending()
        self.assertIn(-10, self.r.active)
        self.assertEqual(self.ops, ["joinChat", "toggleChatIsHiddenFromChatLists"])

    async def test_guard_approval_for_join_does_not_approve_wrong_chat(self):
        result = await self.preview()
        async def guard(op, **args):
            if op == "joinChat":
                self.ops.append(op)
                return {"@type": "chatJoinResultGuardBotApprovalRequired", "query_id": "121"}
            return await self.call(op, **args)
        self.r.call = guard
        await self.o.confirm("owner", result["ticket"])
        self.role, self.hidden = "Member", True
        event = {"@type": "updateChatJoinResult", "chat_id": -99, "query_id": "121",
                 "result": {"@type": "chatJoinRequestResultApproved"}}
        self.r.update(event)
        await self.o.check_pending()
        self.assertEqual(self.ops, ["joinChat"])
        self.r.update(dict(event, chat_id=-10))
        await self.o.check_pending()
        self.assertEqual(self.ops, ["joinChat", "toggleChatIsHiddenFromChatLists"])
        self.assertIn(-10, self.r.active)

    async def test_guard_result_is_bound_to_query(self):
        self.role, self.hidden = "Member", True
        result = await self.preview()
        async def guard(op, **args):
            if op == "toggleChatIsHiddenFromChatLists":
                return {"@type": "chatJoinResultGuardBotApprovalRequired", "query_id": "121"}
            return await self.call(op, **args)
        self.r.call = guard
        await self.o.confirm("owner", result["ticket"])
        self.r.call = self.call
        await self.o.check_pending()
        self.assertFalse(self.ops)
        event = {"@type": "updateChatJoinResult", "chat_id": 0, "query_id": "122",
                 "result": {"@type": "chatJoinRequestResultDeclined"}}
        self.r.update(event)
        self.assertEqual(self.o.request(-10)["state"], "show_guard")
        self.r.update(dict(event, query_id="121", result={"@type": "chatJoinRequestResultQueued"}))
        self.assertEqual(self.o.request(-10)["state"], "show_pending")
        self.o.next_check = 0
        await self.o.check_pending()
        self.assertFalse(self.ops)
        self.r.update(dict(event, query_id="121"))
        self.assertEqual((await self.preview())["state"], "declined")

    async def test_pending_origin_recovers_after_temporary_read_denial(self):
        self.join = "chatJoinResultRequestSent"
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        self.role, self.hidden = "Member", True
        reads = []

        async def temporary_denial(op, **args):
            if op == "getMessage" and args["chat_id"] == -10:
                reads.append(args["message_id"])
                if len(reads) == 1:
                    raise TelegramError(403)
            return await self.call(op, **args)

        self.r.call = temporary_denial
        await self.o.check_pending()
        self.assertIn(-10, self.r.blocked)
        self.assertNotIn(-10, self.r.active)
        self.assertNotIn(-10, self.r.left)
        self.assertIsNotNone(self.o.request(-10))
        self.assertEqual(self.ops, ["joinChat"])
        self.o.next_check = 0
        await self.o.check_pending()
        self.assertEqual(reads, [1, 1, 1])
        self.assertNotIn(-10, self.r.blocked)
        self.assertIn(-10, self.r.active)
        self.assertIsNone(self.o.request(-10))
        self.assertEqual(self.ops, ["joinChat", "toggleChatIsHiddenFromChatLists"])
        with store.transaction(self.path) as db:
            self.assertTrue(db.execute("SELECT 1 FROM origin_work WHERE source='-10'").fetchone())

    async def test_pending_origin_cannot_restore_access_during_a_new_revocation(self):
        self.join = "chatJoinResultRequestSent"
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        self.role, self.public = "Member", False
        self.r.unavailable(-10)
        self.leave_during_read("getMessage", -10)
        await self.o.check_pending()
        self.assertIn(-10, self.r.blocked)
        self.assertEqual(self.r.chats[-10]["visibility"], "denied")
        self.assertNotIn(-10, self.r.active)
        self.assertIsNotNone(self.o.request(-10))
        self.assertEqual(self.ops, ["joinChat"])
        self.assertFalse(self.o.media)

    async def test_approved_request_survives_new_message_and_full_disk(self):
        self.join = "chatJoinResultRequestSent"
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        self.role = "Member"
        changed = False

        async def update_during_membership(op, **args):
            nonlocal changed
            reply = await self.call(op, **args)
            if not changed and op == "getSupergroup" and args["supergroup_id"] == 10:
                changed = True
                self.r.update({"@type": "updateNewMessage", "message": self.posts[-10, 3]})
            return reply

        self.r.call = update_during_membership
        await self.o.check_pending()
        self.assertTrue(changed)
        self.assertIsNotNone(self.o.request(-10))
        self.assertNotIn(-10, self.r.active)
        self.o.next_check = 0
        with patch("news_hub.store.room", return_value=False):
            await self.o.check_pending()
        self.assertIsNotNone(self.o.request(-10))
        self.assertNotIn(-10, self.r.active)
        self.o.next_check = 0
        await self.o.check_pending()
        self.assertIn(-10, self.r.active)
        self.assertIsNone(self.o.request(-10))
        self.assertEqual(self.ops, ["joinChat"])

    async def test_changed_while_waiting_does_not_rate_other_contents(self):
        self.join = "chatJoinResultRequestSent"
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        self.role = "Member"
        self.posts[-10, 1]["content"]["text"]["text"] = "Другая публикация"
        await self.o.check_pending()
        self.assertNotIn(-10, self.r.active)
        self.assertIsNone(self.o.request(-10))
        self.assertEqual(self.ops, ["joinChat"])

    async def test_already_paid_original_reuses_cache(self):
        self.role = "Member"
        self.r.remember(self.chat(-10))
        self.r.active.add(-10)
        self.r.checked.add(-10)
        with store.transaction(self.path) as db:
            store.read_to(db, "-10", 0)
            db.execute("UPDATE sources SET active=1")
            store.ingest(db, "-10", 1, 201, "Точный оригинал", 201, kind="channel")
        await self.runner.wave()
        self.assertEqual(self.paid, [cloud.TEXT])
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        await self.runner.wave()
        self.assertEqual(self.paid, [cloud.TEXT])
        self.assertEqual(self.ops, [])
        with store.transaction(self.path) as db:
            self.assertEqual(len(cloud.pending_receipts(db)), 1)
            self.assertFalse(db.execute("SELECT 1 FROM origin_work").fetchone())

    async def test_budget_blocks_new_charge_and_keeps_original_job(self):
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        self.r.checked.add(-10)
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_budget SET cents=0")
        await self.runner.wave()
        self.assertEqual(self.paid, [])
        with store.transaction(self.path) as db:
            self.assertTrue(db.execute("SELECT 1 FROM origin_work").fetchone())
        self.r.changed_content(-10, 1)
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM origin_work").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM origin_links").fetchone())

    async def test_conflict_and_absent_in_chat_list(self):
        self.role = "Member"
        await self.r.decide(-10, 1, "dislike")
        self.assertEqual((await self.preview())["state"], "conflict")
        self.assertEqual(self.ops, [])
        with store.transaction(self.path) as db:
            store.rate(db, "-10", 1, None)
        self.visible = False
        result = await self.preview()
        with self.assertRaises(HTTPException):
            await self.o.confirm("owner", result["ticket"])
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM origin_links").fetchone())
        self.assertEqual(self.ops, [])

    async def test_leave_private_only_after_confirmation(self):
        self.r.opened = -10
        self.role = "Administrator"
        self.assertEqual((await self.o.preview("owner", source=-10))["state"], "managed")
        self.role, self.public = "Member", False
        await self.r.decide(-10, 1, "like")
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO bookmarks VALUES('-10',1,201,'science')")
        result = await self.o.preview("owner", source=-10)
        self.assertTrue(result["private"])
        self.assertEqual(result["action"], "leave")
        with self.assertRaises(HTTPException):
            await self.o.confirm("other", result["ticket"])
        self.assertEqual(self.ops, [])
        result = await self.o.preview("owner", source=-10)
        self.assertEqual((await self.o.confirm("owner", result["ticket"]))["state"], "left")
        self.assertEqual(self.ops, ["leaveChat"])
        self.assertNotIn(-10, self.r.active)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT label FROM ratings").fetchone()[0], "like")
            self.assertTrue(db.execute("SELECT 1 FROM bookmarks").fetchone())
            self.assertEqual(db.execute("SELECT body FROM posts WHERE source='-10'").fetchone()[0], "")
            self.assertFalse(db.execute("SELECT 1 FROM sources WHERE excluded").fetchone())
        self.r.opened = -20
        self.public = True
        result = await self.preview()
        self.assertEqual((await self.o.confirm("owner", result["ticket"]))["state"], "linked")
        with store.transaction(self.path) as db:
            self.assertEqual(tuple(db.execute(
                "SELECT active,excluded FROM sources WHERE id='-10'"
            ).fetchone()), (1, 0))
        self.r.clear()
        self.tg.background = lambda work: work.close()
        self.r.start()
        self.assertIn(-10, self.r.active)
        await self.r.scan(-10)
        self.assertIn(-10, self.r.checked)
        with store.transaction(self.path) as db:
            self.assertEqual(
                {row["mid"] for row in vision_source.candidates(db, "feed", self.r).values()
                 if row["source"] == "-10"}, {1, 3}
            )

    async def test_rejoin_timeout_does_not_block_other_channels_or_requests(self):
        self.join = "chatJoinResultRequestSent"
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        self.role = "Member"
        self.r.left.update((-30, -25))
        self.o.recheck(-30)
        self.o.recheck(-25)
        attempts = []
        failures = iter((504, 502, 503))

        async def unavailable(op, **args):
            if op == "getChat" and args["chat_id"] == -30:
                attempts.append(-30)
                raise TelegramError(next(failures))
            return await self.call(op, **args)

        self.r.call = unavailable
        await self.o.check_pending()
        self.assertEqual(self.r.left, {-30})
        self.assertEqual(self.ops, ["joinChat"])
        self.assertIn(-10, self.r.active)
        self.assertIsNone(self.o.request(-10))
        self.assertIn(-30, self.o.rejoins)
        self.o.recheck(-30)
        await self.o.check_pending()
        self.assertEqual(attempts, [-30])
        for count in (2, 3):
            self.o.rejoins[-30] = 0
            self.o.next_check = 0
            await self.o.check_pending()
            self.assertEqual(len(attempts), count)
            self.assertIn(-30, self.o.rejoins)
        self.r.call = self.call
        self.o.rejoins[-30] = 0
        self.o.next_check = 0
        await self.o.check_pending()
        self.assertFalse(self.r.left)
        self.assertFalse(self.o.rejoins)

    async def test_rejoin_account_errors_pause_the_queue(self):
        self.r.left.update((-30, -25))
        for code in (401, 429):
            self.o.recheck(-30)
            self.o.recheck(-25)
            self.r.call = AsyncMock(side_effect=TelegramError(code))
            with self.assertRaises(TelegramError) as error:
                await self.o.check_pending()
            self.assertEqual(error.exception.code, code)
            self.r.call.assert_awaited_once()
            self.assertEqual(set(self.o.rejoins), {-30, -25})

    async def test_native_rejoin_checks_membership_before_restoring_chat(self):
        self.role, self.public = "Member", False
        self.r.remember(self.chat(-10))
        self.r.left_channel(-10)
        self.role = "Left"
        self.r.update({"@type": "updateNewChat", "chat": self.chat(-10)})
        await self.r.origins.check_pending()
        self.assertIn(-10, self.r.left)
        self.assertFalse(self.r.origins.rejoins)
        self.assertNotIn(-10, self.r.chats)
        self.role = "Member"
        self.r.dialogs.group_chats.clear()
        self.r.update({"@type": "updateSupergroup", "supergroup": {
            "id": 10, "is_channel": True, "status": {"@type": "chatMemberStatusMember"},
        }})
        await self.r.origins.check_pending()
        self.assertNotIn(-10, self.r.left)
        self.assertIn("main", self.r.chat_lists(-10))
        self.assertNotIn(-10, self.r.active)
        self.assertFalse(self.ops)
        self.r.left_channel(-10)
        self.r.update({"@type": "updateChatAddedToList", "chat_id": -10,
                       "chat_list": {"@type": "chatListMain"}})
        await self.r.origins.check_pending()
        self.assertIn("main", self.r.chat_lists(-10))
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM left_channels").fetchone())

    async def test_no_cleanup_before_leave_confirmed(self):
        self.r.opened = -10
        self.role = "Member"
        await self.r.decide(-10, 1, "like")
        result = await self.o.preview("owner", source=-10)
        async def delayed(op, **args):
            if op == "leaveChat":
                return {"@type": "ok"}
            return await self.call(op, **args)
        self.r.call = delayed
        with self.assertRaises(HTTPException):
            await self.o.confirm("owner", result["ticket"])
        self.assertIn(-10, self.r.active)
        with store.transaction(self.path) as db:
            self.assertTrue(db.execute("SELECT 1 FROM ratings").fetchone())

    async def test_paid_read_without_cache_does_not_stall(self):
        self.role = "Member"
        self.r.remember(self.chat(-10))
        self.r.active.add(-10)
        self.r.checked.add(-10)
        with store.transaction(self.path) as db:
            store.read_to(db, "-10", 0)
            db.execute("UPDATE sources SET active=1")
            store.ingest(db, "-10", 1, 201, "Точный оригинал", 201, kind="channel")
        await self.runner.wave()
        with store.transaction(self.path) as db:
            store.read_to(db, "-10", 2)
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        await self.runner.wave()
        self.assertEqual(self.paid, [cloud.TEXT])
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM origin_work").fetchone())

    async def test_paid_photo_after_parent_read_until_expiry(self):
        self.role = "Member"
        self.r.remember(self.chat(-10))
        self.r.active.add(-10)
        self.r.checked.add(-10)
        photo = io.BytesIO()
        Image.new("RGB", (20, 20)).save(photo, "JPEG")
        self.r.chunk = AsyncMock(return_value=photo.getvalue())
        self.posts[-20, 1]["forward_info"]["origin"]["message_id"] = 2
        self.ref = self.r.bundle([self.posts[-20, 1]])["forwarded"]["ref"]
        self.posts[-10, 2].update(
            reply_to={"@type": "messageReplyToMessage", "chat_id": -10, "message_id": 1},
            content={"@type": "messagePhoto", "photo": {"sizes": [
                {"type": "x", "width": 20, "height": 20,
                 "photo": {"id": 2, "size": len(photo.getvalue())}}
            ]}},
        )
        with store.transaction(self.path) as db:
            store.read_to(db, "-10", 0)
            db.execute("UPDATE sources SET active=1")
            for mid in (1, 2):
                store.ingest(db, "-10", mid, 200+mid, "", 200+mid, kind="channel")
            db.execute("UPDATE jobs SET pending=0 WHERE mid=1")
        await self.runner.wave()
        self.assertEqual(self.paid, [cloud.PHOTO])
        with store.transaction(self.path) as db:
            created = db.execute("SELECT created FROM paid_photos").fetchone()[0]
            store.read_to(db, "-10", 1)
            self.assertFalse(db.execute("SELECT 1 FROM cloud_cache").fetchone())
            store.read_to(db, "-10", 2)
        result = await self.preview()
        self.assertEqual((await self.o.confirm("owner", result["ticket"]))["state"], "linked")
        await self.runner.wave()
        self.assertEqual(self.paid, [cloud.PHOTO])
        self.assertEqual(self.r.chunk.await_count, 1)
        examples = await self.r.examples(set(), semantic=True)
        self.assertEqual(list(examples["texts"].values()), ["Схема орбиты"])
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT created FROM origin_context").fetchone()[0], created)
            db.execute("UPDATE paid_photos SET created=1")
            db.execute("UPDATE origin_context SET created=1")
        await self.runner.wave()
        self.assertEqual((await self.preview())["state"], "linkedMissing")
        self.assertTrue((await self.o.open(self.ref))["photoMissing"])
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM origin_context").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM paid_photos").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM origin_work").fetchone())
        self.assertEqual(self.paid, [cloud.PHOTO])

    async def test_private_exit_confirmed_by_access_loss(self):
        self.r.opened = -10
        self.role, self.public = "Member", False
        await self.r.decide(-10, 1, "like")
        result = await self.o.preview("owner", source=-10)
        async def private(op, **args):
            if op == "getChat" and self.role == "Left":
                raise TelegramError(400, channel_private=True)
            return await self.call(op, **args)
        self.r.call = private
        self.assertEqual((await self.o.confirm("owner", result["ticket"]))["state"], "left")
        self.assertNotIn(-10, self.r.active)
        with self.assertRaises(TelegramError):
            await self.r.message(-10, 1)
        with store.transaction(self.path) as db:
            self.assertTrue(db.execute("SELECT 1 FROM ratings WHERE source='-10'").fetchone())

    async def test_private_original_album_is_one_profile_example(self):
        self.role, self.public = "Member", False
        original_chat = self.chat
        self.chat = lambda cid: dict(original_chat(cid), has_protected_content=True)
        for msg in self.posts.values():
            msg["can_be_saved"] = False
        for cid in (-10, -20):
            self.r.remember(self.chat(cid))
            await self.r.confirm_visibility(cid)
        item = self.r.bundle([self.posts[-20, 1]])
        self.ref = item["forwarded"]["ref"]
        await self.check_album()

    async def test_photo_album_cached_or_unread_once(self):
        await self.check_album()

    async def check_album(self):
        photo = io.BytesIO()
        Image.new("RGB", (20, 20)).save(photo, "JPEG")
        for mid in (1, 2):
            self.posts[-10, mid].update(
                media_album_id="11",
                content={"@type": "messagePhoto", "photo": {"sizes": [
                    {"type": "x", "width": 20, "height": 20,
                     "photo": {"id": mid, "size": len(photo.getvalue())}}
                ]}},
            )
        self.r.chunk = AsyncMock(return_value=photo.getvalue())
        result = await self.preview()
        await self.o.confirm("owner", result["ticket"])
        self.r.checked.add(-10)
        self.r.vision_proofs.clear()
        self.runner = cloud.Cloud(self.path, self.tg, self.config)
        self.runner.transport = self.send
        await self.runner.wave()
        await self.runner.wave()
        self.assertEqual(self.paid, [cloud.PHOTO])
        self.assertEqual(self.r.chunk.await_count, 2)
        examples = await self.r.examples(set(), semantic=True)
        self.assertEqual(list(examples["texts"].values()), ["Схема орбиты"])
        self.assertEqual(list(examples["labels"].values()), ["like"])
        with store.transaction(self.path) as db:
            row = db.execute("SELECT data FROM origin_context").fetchone()
            self.assertNotIn("Схема".encode(), row[0])
            self.assertFalse(db.execute("SELECT 1 FROM jobs").fetchone())
            self.assertEqual(len(cloud.pending_receipts(db)), 1)
            if self.r.chats[-10]["protected"]:
                self.assertTrue(db.execute(
                    "SELECT 1 FROM private_posts WHERE source='-10' AND mid=2"
                ).fetchone())
        self.r.purge_deleted(-10, [1])
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM origin_context").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM paid_photos").fetchone())

    async def test_protected_channel_original_survives_public_interval_and_restart(self):
        await self.check_visibility_recovery(True)

    async def test_pending_private_original_survives_public_interval_and_restart(self):
        await self.check_visibility_recovery(False)

    async def check_visibility_recovery(self, protected):
        self.role, self.public = "Member", False
        original_chat = self.chat
        self.chat = lambda cid: dict(original_chat(cid), has_protected_content=protected and cid == -10)
        self.posts[-10, 1]["can_be_saved"] = protected
        result = await self.preview()
        self.assertEqual((await self.o.confirm("owner", result["ticket"]))["state"], "linked")
        self.public = True
        self.r.update({"@type": "updateSupergroup", "supergroup":
                       await self.call("getSupergroup", supergroup_id=10)})
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM cloud_work WHERE mid=1").fetchone())
            rows = pilot.examples(db, True, 0)
            self.assertEqual([row["source"] for row in rows], ["-20"])
        await self.runner.wave()
        self.assertEqual(self.paid, [])
        self.r.clear()
        self.tg.background = lambda work: work.close()
        self.r.start()
        self.public = False
        self.r.update({"@type": "updateSupergroup", "supergroup":
                       await self.call("getSupergroup", supergroup_id=10)})
        self.r.remember(self.chat(-10))
        self.r.remember(self.chat(-20))
        if protected:
            resume = next(route.endpoint for route in self.app.routes if route.path == "/api/resume")
            await resume("-10")
        self.r.checked.update((-10, -20))
        self.runner = cloud.Cloud(self.path, self.tg, self.config)
        self.runner.transport = self.send
        await self.runner.wave()
        await self.runner.wave()
        self.assertEqual(self.paid, [cloud.TEXT])
        examples = await self.r.examples(set(), semantic=True)
        self.assertEqual(list(examples["texts"].values()), ["Точный оригинал"])
        self.assertEqual(list(examples["labels"].values()), ["like"])

    async def test_pending_subscription_survives_temporary_source_pause(self):
        self.join = "chatJoinResultRequestSent"
        original_chat = self.chat
        self.chat = lambda cid: dict(original_chat(cid), has_protected_content=cid == -20)
        self.r.remember(self.chat(-20))

        def visibility(public):
            self.r.update({"@type": "updateSupergroup", "supergroup": {
                "id": 20, "is_channel": True, "status": {"@type": "chatMemberStatusMember"},
                "usernames": {"active_usernames": ["public"]} if public else None,
            }})

        visibility(False)
        result = await self.preview()
        self.assertEqual((await self.o.confirm("owner", result["ticket"]))["state"], "pending")
        visibility(True)
        self.role = "Member"
        await self.o.check_pending()
        self.assertIsNotNone(self.o.request(-10))
        self.assertNotIn(-10, self.r.active)
        visibility(False)
        resume = next(route.endpoint for route in self.app.routes if route.path == "/api/resume")
        await resume("-20")
        self.o.next_check = 0
        await self.o.check_pending()
        self.assertIsNone(self.o.request(-10))
        self.assertIn(-10, self.r.active)
        self.assertEqual(self.ops, ["joinChat"])
