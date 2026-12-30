import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException

from news_hub import rich, store
from news_hub.http_reader import Access, register
from news_hub.reader import Reader, body, present
from news_hub.telegram import TelegramError


def post(mid):
    return {
        "id": mid,
        "date": mid,
        "chat_id": 101,
        "content": {"@type": "messageText", "text": {"text": "demo"}},
    }


class FastOpen(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "fixture.db"
        store.migrate(path)
        self.r = Reader(SimpleNamespace(path=path, me=1, state="ready", call=AsyncMock()))
        self.c = {
            "id": 101,
            "title": "Test",
            "type": {"@type": "chatTypeSupergroup", "supergroup_id": 4, "is_channel": True},
            "last_message": post(27),
            "unread_count": 6,
            "last_read_inbox_message_id": 21,
        }
        self.r.remember(self.c)
        self.r.opened = 55

    async def test_read_all_skips_pending_and_checks_chat_type(self):
        r = self.r
        self.c["last_message"]["sending_state"] = {"@type": "messageSendingStatePending"}
        r.call.side_effect = [
            self.c,
            {"messages": [self.c["last_message"], post(26)]},
            {"@type": "ok"},
        ]
        await r.read_all(101)
        r.call.assert_awaited_with(
            "viewMessages",
            chat_id=101,
            message_ids=[26],
            force_read=True,
            source={"@type": "messageSourceChatHistory"},
        )
        self.assertEqual(r.opened, 55)
        self.c["type"]["is_channel"] = False
        r.call.side_effect = [self.c]
        with self.assertRaises(TelegramError):
            await r.read_all(101)
        self.assertEqual(r.call.await_count, 4)

    async def test_only_manual_flag(self):
        self.c.update(last_message=None, unread_count=0, is_marked_as_unread=True)
        self.r.call.side_effect = [self.c, {}]
        await self.r.read_all(101)
        self.r.call.assert_awaited_with(
            "toggleChatIsMarkedAsUnread", chat_id=101, is_marked_as_unread=False
        )

    async def test_read_through_does_not_include_a_newer_post(self):
        r = self.r
        self.c.update(last_message=post(28), unread_count=7)
        r.call.side_effect = [self.c, post(27), {}]
        self.assertEqual(await r.read_all(101, through=27), 27)
        r.call.assert_awaited_with(
            "viewMessages",
            chat_id=101,
            message_ids=[27],
            force_read=True,
            source={"@type": "messageSourceChatHistory"},
        )
        r.call.reset_mock()
        r.call.side_effect = [self.c, dict(post(27), chat_id=102)]
        with self.assertRaises(TelegramError):
            await r.read_all(101, through=27)
        self.assertEqual(r.call.await_count, 2)

    async def test_tail_uses_the_requested_channel_post_and_ignores_warmed_page(self):
        r = self.r
        r.page = AsyncMock(return_value=[post(i) for i in range(28, 6, -1)])
        r.interactions.prepare = AsyncMock()
        await r.preview_channel(101)
        r.opened = 101
        data = await r.history(101, 27, "first", tail=True)
        r.page.assert_awaited_with(101, 27, 0)
        self.assertEqual(data["messages"][-1]["mid"], "27")
        self.assertFalse(data["gap"])
        r.page.return_value = [post(26)]
        with self.assertRaises(TelegramError):
            await r.history(101, 27, "first", tail=True)
        r.opened = 102
        with self.assertRaises(TelegramError):
            await r.history(101, 27, "first", tail=True)

    async def test_chat_read_requires_explicit_scope(self):
        for kind in ("chatTypePrivate", "chatTypeBasicGroup", "chatTypeSupergroup"):
            self.c["type"] = {"@type": kind}
            self.r.call.side_effect = [self.c, {}]
            self.assertEqual(await self.r.read_all(101, "chat"), 27)
            self.r.call.assert_awaited_with(
                "viewMessages", chat_id=101, message_ids=[27],
                source={"@type": "messageSourceChatHistory"}, force_read=True,
            )
        self.assertEqual(self.r.opened, 55)

    async def test_channel_preview_no_open_no_views_and_reuse(self):
        r = self.r
        r.page = AsyncMock(return_value=[post(i) for i in range(27, 15, -1)])
        r.interactions.prepare = AsyncMock()
        data = await r.preview_channel(101)
        self.assertEqual(r.opened, 55)
        self.assertEqual(data["boundary"], "21")
        self.assertEqual(len(data["messages"]), 12)
        self.assertEqual(r.page.await_args.args[1], 21)
        r.call.assert_not_awaited()
        r.interactions.prepare.assert_not_awaited()
        r.opened = 101
        first = await r.history(101, 0, "first")
        self.assertEqual(first["messages"], data["messages"])
        self.assertEqual(r.page.await_count, 1)
        r.interactions.prepare.assert_awaited_once()
        await r.preview_channel(101)
        r.update(
            {
                "@type": "updateChatReadInbox",
                "chat_id": 101,
                "last_read_inbox_message_id": 25,
                "unread_count": 2,
            }
        )
        r.page.reset_mock()
        await r.history(101, 0, "first")
        self.assertEqual(r.page.await_args_list[0].args[1], 25)
        r.chats[101]["channel"] = False
        with self.assertRaises(TelegramError):
            await r.preview_channel(101)

    async def test_rich_scope_is_rechecked_after_load(self):
        r = self.r
        r.opened = 101
        r.topic = 2
        m = dict(
            post(3),
            topic_id={"forum_topic_id": 3},
            content={"@type": "messageRichMessage", "message": {"is_full": False}},
        )
        r.message = AsyncMock(return_value=m)
        app = FastAPI()
        register(app, SimpleNamespace(state="ready", reader_state=r), Access())
        route = next(x.endpoint for x in app.routes if x.name == "rich_post")
        with self.assertRaises(HTTPException):
            await route(101, 3, 2)
        r.call.assert_not_awaited()

        async def switch(*args, **kwargs):
            r.topic = 2
            return {"is_full": True, "blocks": []}

        r.topic = 3
        r.call.side_effect = switch
        with self.assertRaises(HTTPException):
            await route(101, 3, 3)
        r.call.assert_awaited_once()

    async def test_read_receipt_only_compacts_the_confirmed_channel(self):
        r = self.r
        r.active.update({101, 102})
        with store.transaction(r.path) as db:
            for cid in ("101", "102"):
                store.read_to(db, cid, 21)
                for mid in (22, 27, 28):
                    store.ingest(db, cid, mid, mid, "sample", 1, kind="channel")
                store.rate(db, cid, 22, "like")

        async def receive(method, **args):
            if method == "getChat":
                return self.c
            self.assertEqual(args["message_ids"], [27])
            r.update(
                {
                    "@type": "updateChatReadInbox",
                    "chat_id": 101,
                    "last_read_inbox_message_id": 27,
                    "unread_count": 1,
                }
            )

        r.call.side_effect = receive
        self.assertEqual(await r.read_all(101), 27)
        self.assertEqual(r.chats[101]["unread"], 1)
        with store.transaction(r.path) as db:
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute("SELECT source,mid FROM jobs ORDER BY source,mid")
                ],
                [("101", 28), ("102", 27), ("102", 28)],
            )
            self.assertEqual(db.execute("SELECT count(*) FROM ratings").fetchone()[0], 2)

    def test_structured_post_and_nested_media_indices(self):
        def bold(s):
            return {"@type": "richTextBold", "text": {"@type": "richTextPlain", "text": s}}

        photo = {
            "@type": "pageBlockPhoto",
            "photo": {
                "sizes": [
                    {"type": "m", "photo": {"id": 9, "size": 120}, "width": 800, "height": 420}
                ]
            },
        }
        blocks = [
            {"@type": "pageBlockSectionHeading", "size": 2, "text": bold("Обзор")},
            {
                "@type": "pageBlockList",
                "items": [
                    {
                        "label": "☐",
                        "has_checkbox": True,
                        "is_checked": True,
                        "blocks": [
                            {"@type": "pageBlockParagraph", "text": bold("Пункт")},
                            {
                                "@type": "pageBlockDetails",
                                "header": bold("Детали"),
                                "blocks": [photo],
                            },
                        ],
                    },
                    {
                        "type": "I",
                        "value": 2,
                        "label": "II.",
                        "blocks": [
                            {
                                "@type": "pageBlockBlockQuote",
                                "blocks": [
                                    {"@type": "pageBlockParagraph", "text": bold("Пояснение")}
                                ],
                            }
                        ],
                    },
                ],
            },
            {
                "@type": "pageBlockTable",
                "caption": bold("Таблица"),
                "cells": [
                    [
                        {
                            "text": bold("Итог"),
                            "is_header": True,
                            "colspan": 2,
                            "align": {"@type": "pageBlockHorizontalAlignmentRight"},
                        },
                        {"text": None},
                    ]
                ],
            },
            dict(photo, caption={"@type": "pageBlockCaption", "text": bold("Подпись")}),
        ]
        msg = dict(post(1), content={"@type": "messageRichMessage", "message": {"blocks": blocks}})
        rows = present(msg)["blocks"]
        self.assertEqual(body(msg), "Обзор\n☑ Пункт\nДетали\nII. Пояснение\nТаблица\nИтог\nПодпись")
        self.assertEqual(rows[0]["level"], 2)
        self.assertEqual(rows[3]["entities"][0]["offset"], 0)
        self.assertEqual(rows[-3]["cells"][0][0]["align"], "right")
        self.assertEqual(rows[-3]["cells"][0][0]["cols"], 2)
        self.assertEqual(len(rows[-3]["cells"][0]), 1)
        self.assertEqual(rows[-1]["kind"], "mediaCaption")
        self.assertEqual(
            rich.plain(
                {
                    "blocks": [
                        {"@type": "pageBlockList", "items": [{"label": "I.", "blocks": [photo]}]},
                        {"@type": "pageBlockParagraph", "text": bold("После списка")},
                    ]
                }
            ),
            "После списка",
        )
        self.assertEqual(sum("media" in row for row in rows), 2)
        for i, row in enumerate(rows):
            self.assertEqual(bool(rich.attachment(msg, i)), "media" in row)
        self.assertIsNone(rich.attachment(msg, len(rows)))

    async def test_rich_post(self):
        m = post(5)

        def plain(s):
            return {"@type": "richTextPlain", "text": s}

        blocks = [
            {
                "@type": "pageBlockParagraph",
                "text": {
                    "@type": "richTexts",
                    "texts": [
                        {"@type": "richTextCustomEmoji", "alternative_text": "🎁"},
                        {
                            "@type": "richTextUrl",
                            "url": "https://example.org",
                            "text": {"@type": "richTextBold", "text": plain("Призы")},
                        },
                    ],
                },
            },
            {
                "@type": "pageBlockButtonRow",
                "buttons": [
                    {
                        "text": plain("Участвовать"),
                        "type": {
                            "@type": "inlineKeyboardButtonTypeUrl",
                            "url": "https://example.org/join",
                        },
                    }
                ],
            },
            {
                "@type": "pageBlockPhoto",
                "photo": {
                    "sizes": [
                        {"type": "m", "photo": {"id": 8, "size": 123}, "width": 400, "height": 300}
                    ]
                },
                "caption": {"text": plain("Фото")},
            },
        ]
        m["content"] = {
            "@type": "messageRichMessage",
            "message": {"blocks": blocks, "is_full": True},
        }
        data = present(m)
        self.assertEqual(body(m), "🎁Призы\nУчаствовать\nФото")
        self.assertEqual(data["blocks"][0]["entities"][0]["offset"], 2)
        self.assertEqual(data["blocks"][1]["url"], "https://example.org/join")
        self.assertEqual(data["blocks"][2]["media"]["width"], 400)
        self.assertNotIn("blocks", present(dict(m, restriction_info={"reason": "x"})))
        m["content"]["message"] = {"blocks": [], "is_full": False}
        self.r.call.return_value = {"is_full": True, "blocks": blocks}
        full = await self.r.expand_rich(m)
        self.assertEqual(body(full), data["body"])
        self.r.call.assert_awaited_once_with("getFullRichMessage", chat_id=101, message_id=5)
