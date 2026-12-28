import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from news_hub.reader import Reader
from news_hub.telegram import TelegramError


def topic(tid, unread=0, mute=None):
    return {
        "info": {"chat_id": 101, "forum_topic_id": tid},
        "unread_count": unread,
        "notification_settings": {"use_default_mute_for": mute is None, "mute_for": mute or 0},
    }


def page(*rows, cursor=0):
    return {
        "topics": list(rows),
        "total_count": 23,
        "next_offset_date": 0,
        "next_offset_message_id": 0,
        "next_offset_forum_topic_id": cursor,
    }


class ForumReadsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.r = Reader(SimpleNamespace(path=None, me=5, state="ready", call=AsyncMock()))
        self.r.full.add("main")
        self.r.remember(
            {
                "id": 101,
                "title": "Forum",
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": 11, "is_channel": False},
                "view_as_topics": True,
                "unread_count": 79,
                "last_read_inbox_message_id": 7,
                "positions": [{"list": {"@type": "chatListMain"}, "order": 5}],
            }
        )

    async def scan(self, *pages):
        self.r.call.side_effect = pages
        with patch("news_hub.forum_reads.PAGE_DELAY", 0):
            return await self.r.forums.scan(101)

    async def test_read_forum_with_stale_chat_badge(self):
        r = self.r
        before = r.directory("main")
        self.assertNotEqual(before["chats"][0]["unread"], 79)
        await self.scan(page(*(topic(i) for i in range(1, 24)), cursor=23), page(cursor=23))
        d = r.directory("main")
        self.assertEqual(d["chats"][0]["unread"], 0)
        self.assertEqual(d["counts"]["main"], 0)
        self.assertEqual(r.chats[101]["unread"], 79)
        self.assertEqual(r.chats[101]["boundary"], 7)
        self.assertTrue(all(c.args[0] == "getForumTopics" for c in r.call.await_args_list))
        r.update(
            {"@type": "updateChatIsMarkedAsUnread", "chat_id": 101, "is_marked_as_unread": True}
        )
        self.assertEqual(r.folder_counts()["main"], 1)

    async def test_explicit_forum_read_collects_every_page_before_writing(self):
        r = self.r
        chat = {"id": 101, "title": "Test", "view_as_topics": True,
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": 11},
                "unread_count": 0, "is_marked_as_unread": True}
        def last(tid, mid):
            return {"chat_id": 101, "id": mid, "topic_id": {"forum_topic_id": tid}}

        first = dict(topic(1, 3), last_message=last(1, 7))
        second = dict(topic(3, 2, 90), last_message=None)
        pages = [page(first, topic(2), cursor=2), page(first, second)]
        r.call.side_effect = [chat, *pages, {"messages": [last(3, 11)]}, {}, {}, {}]
        with patch("news_hub.forum_reads.PAGE_DELAY", 0):
            await r.read_all(101, "forum")
        calls = r.call.await_args_list
        self.assertEqual([c.args[0] for c in calls], [
            "getChat", "getForumTopics", "getForumTopics", "getForumTopicHistory",
            "viewMessages", "viewMessages", "toggleChatIsMarkedAsUnread",
        ])
        self.assertEqual(calls[2].kwargs["offset_forum_topic_id"], 2)
        for action, mid in zip(calls[4:6], (7, 11), strict=True):
            self.assertEqual(action.kwargs, {
                "chat_id": 101, "message_ids": [mid], "force_read": True,
                "source": {"@type": "messageSourceForumTopicHistory"},
            })
        self.assertIsNone(r.opened)
        self.assertIn(101, r.forums.due)

        for extra in ([page(first, cursor=2), page(first, cursor=2)],
                      [page(first, second), {"messages": [last(9, 11)]}],
                      [page(first, topic(3, -1))]):
            r.call.reset_mock()
            r.call.side_effect = [chat, *extra]
            with patch("news_hub.forum_reads.PAGE_DELAY", 0), self.assertRaises(TelegramError):
                await r.read_all(101, "forum")
            self.assertFalse(any(c.args[0] == "viewMessages" for c in r.call.await_args_list))

        async def moving(method, **kwargs):
            if method == "getChat":
                return chat
            if method != "getForumTopics":
                self.fail("No writes before the topic snapshot is complete")
            if not kwargs["offset_forum_topic_id"]:
                return page(first, cursor=2)
            r.update({"@type": "updateNewMessage", "message": last(4, 18)})
            return page()

        r.call.side_effect = moving
        with patch("news_hub.forum_reads.PAGE_DELAY", 0), self.assertRaises(TelegramError):
            await r.read_all(101, "forum")
        self.assertFalse(r.forums.collecting)

    async def test_directory_reuses_topic_preview_and_emits_changes(self):
        r = self.r
        d = r.directory("main")
        t = topic(2, 7)
        t.update(is_pinned=False, last_read_inbox_message_id=4)
        t["info"].update(name="Demo", is_general=False, is_closed=False, is_hidden=False)
        await self.scan(page(t, cursor=2), page())
        result = r.directory("main")["chats"][0]["topicPage"]
        self.assertEqual(result["topics"][0]["name"], "Demo")
        self.assertIsNone(result["next"])
        self.assertEqual((await r.unread(d["readRevision"]))["topicPages"]["101"], result)
        rev = r.read_revision
        t["info"]["name"] = "Changed"
        await self.scan(page(t))
        self.assertGreater(r.read_revision, rev)
        self.assertEqual((await r.unread(rev, "archive"))["topicPages"], {})

    async def test_count_topics_separately_and_keep_last_full_snapshot(self):
        r = self.r
        await self.scan(
            page(topic(1, 6), cursor=1), page(topic(2, 2), topic(3, 8, 100), cursor=3), page()
        )
        d = r.directory("main")
        self.assertEqual(d["chats"][0]["unread"], 2)
        self.assertEqual(d["counts"]["main"], 1)
        with self.assertRaises(TelegramError):
            await self.scan(page(topic(1), cursor=1), TelegramError(503))
        self.assertEqual(r.directory("main")["chats"][0]["unread"], 2)
        await self.scan(page(topic(1), cursor=1), page(topic(1), cursor=1))
        self.assertEqual(r.directory("main")["chats"][0]["unread"], 2)
        await self.scan(
            page(topic(3, 8, 100)),
        )
        delta = await r.unread(d["readRevision"])
        self.assertEqual(delta["changed"]["101"], 1)
        self.assertEqual(delta["topics"]["101"], {"3": 8})
        await self.scan(page(topic(3, 5, 100)))
        self.assertEqual((await r.unread(delta["readRevision"]))["topics"]["101"], {"3": 5})

    async def test_new_read_while_loading_invalidates_old_snapshot(self):
        r = self.r
        r.directory("main")
        await self.scan(page(topic(1, 4)))

        async def receive(*args, **kwargs):
            r.update(
                {
                    "@type": "updateChatReadInbox",
                    "chat_id": 101,
                    "last_read_inbox_message_id": 15,
                    "unread_count": 50,
                }
            )
            await asyncio.sleep(0)
            return page(topic(1, 9), topic(2, 5))

        r.call.side_effect = receive
        await r.forums.scan(101)
        self.assertEqual(r.directory("main")["chats"][0]["unread"], 1)
        self.assertEqual(r.chats[101]["boundary"], 15)
        await self.scan(page(topic(1)))
        self.assertEqual(r.folder_counts()["main"], 0)

    async def test_archive_forum_contributes_without_opening_folder(self):
        r = self.r
        r.chats[101]["positions"] = {"archive": 4}
        r.directory("main")
        self.assertIn(101, r.forums.due)
        await self.scan(page(topic(1, 7)))
        self.assertEqual(r.directory("main")["counts"]["archive"], 1)
        r.forums.due.clear()
        r.update(
            {
                "@type": "updateForumTopic",
                "chat_id": 101,
                "forum_topic_id": 1,
                "last_read_inbox_message_id": 12,
            }
        )
        self.assertIn(101, r.forums.due)
        await self.scan(page(topic(1)))
        self.assertEqual(r.directory("main")["counts"]["archive"], 0)

    async def test_busy_chat_finishes_scan_and_schedules_one_refresh(self):
        r = self.r
        r.directory("main")
        r.forums.due.clear()

        async def busy(*args, **kwargs):
            if not kwargs["offset_forum_topic_id"]:
                return page(topic(1, 4), cursor=1)
            r.update({"@type": "updateNewMessage", "message": {"chat_id": 101}})
            r.update(
                {
                    "@type": "updateChatReadInbox",
                    "chat_id": 101,
                    "last_read_inbox_message_id": 7,
                    "unread_count": 80,
                }
            )
            return page()

        r.call.side_effect = busy
        with patch("news_hub.forum_reads.PAGE_DELAY", 0):
            await r.forums.scan(101)
        self.assertEqual(r.forums.badge(101), 1)
        self.assertEqual(list(r.forums.due), [101])

    async def test_topic_read_during_second_page(self):
        r = self.r
        r.directory("main")
        await self.scan(page(topic(1)))
        r.forums.due.clear()

        async def changed(*args, **kwargs):
            if not kwargs["offset_forum_topic_id"]:
                return page(dict(topic(1, 7), last_read_inbox_message_id=5), cursor=1)
            r.update(
                {
                    "@type": "updateForumTopic",
                    "chat_id": 101,
                    "forum_topic_id": 1,
                    "last_read_inbox_message_id": 12,
                }
            )
            return page()

        r.call.side_effect = changed
        with patch("news_hub.forum_reads.PAGE_DELAY", 0):
            await r.forums.scan(101)
        self.assertIn(101, r.forums.due)
        self.assertEqual(r.forums.badge(101), 0)

    async def test_latest_topic_wins_across_pages_and_updates(self):
        r = self.r
        r.directory("main")

        def message(date):
            return {"date": date, "content": {"@type": "messageText", "text": {"text": "demo"}}}

        first = dict(topic(1), last_message=message(10))
        last = dict(topic(2), last_message=message(55))
        await self.scan(page(first, cursor=1), page(last))
        self.assertEqual(r.directory("main")["chats"][0]["date"], 55)
        rev = r.read_revision
        r.update(
            {
                "@type": "updateChatLastMessage",
                "chat_id": 101,
                "last_message": message(90),
                "positions": [{"list": {"@type": "chatListMain"}, "order": 6}],
            }
        )
        delta = await asyncio.wait_for(r.unread(rev), 1)
        self.assertEqual(delta["latest"]["101"]["date"], 90)
        self.assertEqual(r.directory("main")["chats"][0]["date"], 90)
