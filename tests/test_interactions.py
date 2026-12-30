import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from news_hub.interactions import Click, Reaction, keyboard
from news_hub.reader import Reader, media, present
from news_hub.telegram import TelegramError


def message(kind="messageVideoNote", **content):
    return {"chat_id": 42, "id": 8, "date": 1, "content": {"@type": kind, **content}}


class Attachments(unittest.TestCase):
    def test_video_poster_is_only_an_accessible_bounded_still(self):
        thumb = {"format": {"@type": "thumbnailFormatJpeg"}, "file": {"id": 2, "size": 55}}
        m = message("messageVideo", video={"video": {"id": 9, "size": 120}, "thumbnail": thumb})
        self.assertTrue(present(m)["media"]["poster"])
        self.assertNotIn("media", present(dict(m, restriction_info={"text": "restricted"})))
        for fmt, size, fid in (
            ("thumbnailFormatMpeg4", 55, 2),
            ("thumbnailFormatJpeg", 0, 2),
            ("thumbnailFormatJpeg", 2**20 + 1, 2),
            ("thumbnailFormatJpeg", 55, 9),
        ):
            thumb.update(format={"@type": fmt}, file={"id": fid, "size": size})
            self.assertNotIn("poster", present(m)["media"])

    def test_video_note_and_voice(self):
        f = {"id": 9, "size": 120}
        note = message(video_note={"video": f, "length": 384, "duration": 6})
        self.assertEqual(media(note), (f, "video/mp4", 384, 384))
        self.assertEqual(present(note)["media"]["duration"], 6)
        self.assertIsNone(
            media(dict(note, self_destruct_type={"@type": "selfDestructTypeImmediately"}))
        )
        self.assertIsNone(media(message(is_secret=True, video_note={"video": f})))
        self.assertEqual(
            media(message("messageVoiceNote", voice_note={"voice": f}))[1], "audio/ogg"
        )

    def test_animation_formats_and_emoji(self):
        for mime in ("image/gif", "video/mp4"):
            m = message(
                "messageAnimation",
                animation={"animation": {"size": 9}, "mime_type": mime},
                has_spoiler=True,
            )
            self.assertEqual(present(m)["media"]["mime"], mime)
            self.assertTrue(present(m)["media"]["spoiler"])
        self.assertEqual(present(message("messageAnimatedEmoji", emoji="👏"))["body"], "👏")


class Interactions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.call = AsyncMock()
        self.r = Reader(SimpleNamespace(path=None, call=self.call, state="ready"))
        self.r.opened = 42
        self.r.chats[42] = {"name": "demo", "replyMarkup": "8"}
        self.s = self.r.interactions
        self.m = message("messageText", text={"text": "demo"})
        self.r.message = AsyncMock(return_value=self.m)
        self.t = {"@type": "reactionTypeEmoji", "emoji": "❤"}
        self.keys = {
            "@type": "replyMarkupInlineKeyboard",
            "rows": [
                [
                    {
                        "text": "Next",
                        "type": {"@type": "inlineKeyboardButtonTypeCallback", "data": "YWJj"},
                    }
                ]
            ],
        }

    async def test_prepare_joins_pending_lookups_on_failure_and_cancellation(self):
        self.enterContext(patch("news_hub.interactions.MENU_BUDGET", 2))
        groups = [[dict(self.m, id=i)] for i in range(1, 9)]
        groups[0].append(dict(self.m, id=9))
        self.s.choices = AsyncMock(return_value={})
        for error in (
            TelegramError(429),
            TelegramError(401),
            TelegramError(400, channel_private=True),
            asyncio.CancelledError(),
        ):
            blocked = set()
            gate = asyncio.Event()

            async def properties(op, message_id, *, error=error, blocked=blocked, gate=gate, **kw):
                if message_id == 1:
                    await asyncio.sleep(0)
                    self.assertIn(9, blocked)
                    raise error
                blocked.add(message_id)
                try:
                    await gate.wait()
                finally:
                    blocked.remove(message_id)

            self.call.side_effect = properties
            messages = [{"mid": str(g[0]["id"]), "interactive": True} for g in groups]
            before = asyncio.all_tasks()
            try:
                with self.assertRaises(type(error)):
                    await self.s.prepare(groups, messages, 0, self.s.revision)
                self.assertFalse(blocked)
                self.assertFalse(asyncio.all_tasks() - before)
            finally:
                gate.set()
                await asyncio.gather(*(asyncio.all_tasks() - before), return_exceptions=True)

    async def test_menu_rights_and_explicit_scope(self):
        from news_hub.interactions import MenuAction

        self.call.return_value = {
            "can_be_pinned": True,
            "can_be_saved": True,
            "can_be_deleted_only_for_self": True,
        }
        menu = await self.s.menu(42, 8, 0)
        self.assertTrue(menu["copy"])
        self.assertFalse(menu["everyone"])
        action = MenuAction(action="deleteAll", stamp=menu["stamp"])
        with self.assertRaises(HTTPException):
            await self.s.apply(42, 8, action)
        self.assertFalse(any(c.args[0] == "deleteMessages" for c in self.call.await_args_list))
        action.action = "deleteSelf"
        await self.s.apply(42, 8, action)
        self.call.assert_awaited_with("deleteMessages", chat_id=42, message_ids=[8], revoke=False)

    async def test_menu_revalidates_message_and_topic(self):
        from news_hub.interactions import MenuAction

        self.call.return_value = {"can_be_pinned": True, "can_be_saved": True}
        self.r.chats[42]["protected"] = True
        menu = await self.s.menu(42, 8, 0)
        self.assertFalse(menu["copy"])
        action = MenuAction(action="pin", stamp=menu["stamp"])
        self.m["content"]["text"]["text"] = "edited"
        with self.assertRaises(HTTPException):
            await self.s.apply(42, 8, action)
        self.r.topic = 2
        with self.assertRaises(HTTPException):
            await self.s.apply(42, 8, action)
        self.assertFalse(any(c.args[0] == "pinChatMessage" for c in self.call.await_args_list))

    async def test_menu_edit_during_validation(self):
        from news_hub.interactions import MenuAction

        self.call.return_value = {"can_be_deleted_for_all_users": True}
        old = self.r.bundle([self.m])["menuStamp"]
        self.m["content"]["text"]["text"] = "edited"
        result = await self.s.menu(42, 8, 0, known=old)
        self.assertEqual(result["changed"]["body"], "edited")
        action = MenuAction(action="deleteAll", stamp=result["changed"]["menuStamp"])

        async def update(op, **kwargs):
            self.assertEqual(op, "getMessageProperties")
            self.s.update({"@type": "updateMessageContent", "chat_id": 42, "message_id": 8})
            return {"can_be_deleted_for_all_users": True}

        self.call.side_effect = update
        with self.assertRaises(HTTPException):
            await self.s.apply(42, 8, action)

    async def test_menu_paid_album_in_all_topics(self):
        from news_hub.interactions import MenuAction

        self.m.update(media_album_id="22", topic_id={"forum_topic_id": 5})
        paid = dict(self.m, id=9, is_paid_star_suggested_post=True)
        self.r.parts = AsyncMock(return_value=[self.m, paid])
        self.call.return_value = {"can_be_deleted_for_all_users": True}
        menu = await self.s.menu(42, 8, 0)
        self.assertEqual(menu["ids"], ["8", "9"])
        action = MenuAction(action="deleteAll", stamp=menu["stamp"])
        with self.assertRaises(HTTPException):
            await self.s.apply(42, 8, action)
        action.refund_warning_accepted = True
        await self.s.apply(42, 8, action)
        self.call.assert_awaited_with("deleteMessages", chat_id=42, message_ids=[8, 9], revoke=True)

    async def test_updated_album_pins_first_and_reacts_on_second(self):
        from fastapi import FastAPI

        from news_hub.interactions import register

        self.m.update(media_album_id="22", is_pinned=True)
        target = dict(self.m, id=9, is_pinned=False, reply_markup=self.keys)
        self.r.parts = AsyncMock(return_value=[self.m, target])
        self.call.return_value = {"can_be_saved": True}
        app = FastAPI()
        register(app, lambda: self.r)
        endpoints = {r.name: r.endpoint for r in app.routes}
        item = await endpoints["updated"](42, 8)
        self.assertEqual(item["interactionId"], "9")
        self.assertTrue(item["pinned"])
        self.assertTrue(item["menu"]["pinned"])
        self.assertTrue(item["menu"]["copy"])
        self.call.assert_any_await(
            "getMessageAvailableReactions", chat_id=42, message_id=9, row_size=8
        )
        self.r.update(
            {"@type": "updateChatHasProtectedContent", "chat_id": 42, "has_protected_content": True}
        )
        self.assertTrue((await endpoints["changes"](42))["protected"])
        self.assertFalse((await self.s.menu(42, 8, 0, known=item["menuStamp"]))["copy"])

    async def test_select_and_remove_allowed_reaction(self):
        self.call.return_value = {
            "top_reactions": [
                {"type": self.t},
                {"type": self.t},
                {"type": {"@type": "reactionTypePaid"}},
                {"type": {"@type": "reactionTypeEmoji", "emoji": "x"}, "needs_premium": True},
            ]
        }
        self.assertEqual(list(await self.s.choices(42, 8)), ["❤"])
        await self.s.react(42, 8, Reaction(key="❤", selected=True))
        self.call.assert_awaited_with(
            "addMessageReaction",
            chat_id=42,
            message_id=8,
            reaction_type=self.t,
            is_big=False,
            update_recent_reactions=True,
        )
        self.m["interaction_info"] = {
            "reactions": {"reactions": [{"type": self.t, "total_count": 2, "is_chosen": True}]}
        }
        self.assertTrue(self.r.bundle([self.m])["reactions"][0]["chosen"])
        self.call.reset_mock()
        await self.s.react(42, 8, Reaction(key="❤", selected=True))
        self.call.assert_not_awaited()
        await self.s.react(42, 8, Reaction(key="❤", selected=False))
        self.call.assert_awaited_once_with(
            "removeMessageReaction", chat_id=42, message_id=8, reaction_type=self.t
        )

    async def test_restricted_paid_and_stale_scope(self):
        self.call.return_value = {
            "unavailability_reason": {"@type": "restricted"},
            "top_reactions": [{"type": self.t}],
        }
        for value in ("❤", "paid"):
            with self.assertRaises(HTTPException):
                await self.s.react(42, 8, Reaction(key=value, selected=True))
        self.r.opened = 14
        with self.assertRaises(HTTPException):
            await self.s.current(42, 8)
        self.assertTrue(
            all(c.args[0] == "getMessageAvailableReactions" for c in self.call.await_args_list)
        )

    async def test_buttons_require_fresh_content(self):
        self.m["reply_markup"] = self.keys
        public = self.r.bundle([self.m])["keyboard"]
        self.assertNotIn("YWJj", str(public))
        click = Click(row=0, column=0, revision=public["revision"])
        self.m["content"]["text"]["text"] = "edited"
        with self.assertRaises(HTTPException):
            await self.s.press(42, 8, click)
        self.call.assert_not_awaited()
        click.revision = keyboard(self.m)["revision"]
        self.call.return_value = {"text": "reply", "show_alert": True}
        self.assertTrue((await self.s.press(42, 8, click))["alert"])
        self.call.assert_awaited_once_with(
            "getCallbackQueryAnswer",
            chat_id=42,
            message_id=8,
            payload={"@type": "callbackQueryPayloadData", "data": "YWJj"},
        )

    async def test_reply_keyboard_and_update_outside_feed(self):
        self.m["reply_markup"] = {
            "@type": "replyMarkupShowKeyboard",
            "rows": [[{"text": "Next", "type": {"@type": "keyboardButtonTypeText"}}]],
        }
        self.assertIsNone(keyboard(self.m))
        self.assertEqual((await self.s.reply_keyboard(42))["rows"][0][0]["kind"], "draft")
        self.r.update(
            {"@type": "updateChatReplyMarkup", "chat_id": 42, "reply_markup_message": None}
        )
        self.assertIsNone(await self.s.reply_keyboard(42))
        self.r.update({"@type": "updateMessageInteractionInfo", "chat_id": 42, "message_id": 8})
        self.assertEqual(self.s.changes[(42, 8)], 1)
        self.assertEqual(self.r.active, set())
