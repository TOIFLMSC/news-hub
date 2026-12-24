import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException

from news_hub.interactions import Click, Reaction, keyboard
from news_hub.reader import Reader, media, present


def message(kind="messageVideoNote", **content):
    return {"chat_id": 42, "id": 8, "date": 1, "content": {"@type": kind, **content}}


class Attachments(unittest.TestCase):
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
