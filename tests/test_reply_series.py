import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException

from news_hub import albums, store
from news_hub.api import create_app
from news_hub.reader import original, window_id
from news_hub.telegram import TelegramError


def message(mid, parent=None):
    m = {
        "id": mid,
        "chat_id": 101,
        "date": int(time.time()) - 200 + mid,
        "is_channel_post": True,
        "can_be_saved": True,
        "sender_id": {"@type": "messageSenderChat", "chat_id": 101},
        "content": {"@type": "messageText", "text": {"text": f"demo {mid}"}},
    }
    if parent:
        m["reply_to"] = {
            "@type": "messageReplyToMessage",
            "chat_id": 101,
            "message_id": parent,
            "quote": {"text": {"text": f"excerpt {parent}"}},
        }
    return m


class Timeline(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        store.migrate(self.path)
        tg = SimpleNamespace(me=5, path=self.path, state="ready", call=AsyncMock())
        app = create_app(self.path, "test", tg)
        self.timeline = next(r.endpoint for r in app.routes if r.path == "/api/timeline")
        self.r = r = tg.reader_state
        r.active.add(101)
        r.checked.add(101)
        r.chats[101] = {"channel": True, "name": "Demo", "avatar": None}
        self.rows = {i: message(i, i - 1) for i in range(1, 9)}
        r.message = AsyncMock(side_effect=lambda cid, mid: self.rows[mid])
        r.page = AsyncMock(return_value=list(self.rows.values()))
        with store.transaction(self.path) as db:
            store.read_to(db, "101", 0)
            db.execute("UPDATE sources SET active=1")
            for item in self.rows.values():
                original(db, [item])
            db.execute("UPDATE jobs SET score=CASE WHEN mid=4 THEN 0.85 ELSE 0.2 END")

    async def ref(self):
        page = await self.timeline(mode="selected", batch=4)
        self.assertEqual(len(page["items"]), 1)
        return page["items"][0]["replyRef"]

    async def sequence(self, ref):
        return (await self.timeline(series=ref))["replySeries"]

    async def test_chain_scoped_to_window_read_only_and_current_selection(self):
        ref = await self.ref()
        items = await self.sequence(ref)
        self.assertEqual([m["mid"] for m in items], ["1", "2", "3", "5", "6"])
        self.assertFalse(any(m["rateable"] for m in items))
        tok = window_id.set("other")
        try:
            self.assertEqual(await self.sequence(ref), [])
        finally:
            window_id.reset(tok)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT sum(seen) FROM posts").fetchone()[0], 0)
            db.execute("UPDATE pilot SET threshold=.9")
        self.assertEqual(await self.sequence(ref), [])
        with store.transaction(self.path) as db:
            db.execute("UPDATE pilot SET threshold=.5")
            store.mark(db, "101", 4)
        self.assertTrue(await self.sequence(ref))
        with store.transaction(self.path) as db:
            store.mark(db, "101", 3)
        self.assertEqual(await self.sequence(ref), [])
        self.r.tg.call.assert_not_called()

    async def test_redaction_of_excluded_ancestor_and_own_quote(self):
        ref = await self.ref()
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO ad_flags VALUES('101',2)")
        items = await self.sequence(ref)
        self.assertEqual(items[0]["mid"], "3")
        self.assertIsNone(items[0]["replyTo"])
        self.assertEqual(items[0]["reply"], "")
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO ad_flags VALUES('101',3)")
        (card,) = (await self.timeline(mode="selected"))["items"]
        self.assertIsNone(card["replyTo"])
        self.assertNotIn("replyRef", card)
        self.assertEqual(await self.sequence(ref), [])

    async def test_boundaries(self):
        ref = await self.ref()
        p = self.rows[3]
        for change in ({"chat_id": 202}, {"can_be_saved": False}, {"date": p["date"] - 172801}):
            self.rows[3] = dict(p, **change)
            self.assertEqual(await self.sequence(ref), [])
        self.rows[3] = p
        self.rows[4]["reply_to"]["chat_id"] = 202
        (card,) = (await self.timeline(mode="selected"))["items"]
        self.assertNotIn("replyRef", card)
        self.assertFalse(card["replyTo"]["pending"])
        self.assertEqual(await self.sequence(ref), [])
        self.rows[4]["reply_to"]["chat_id"] = 101
        self.assertIsNone(albums.parent([dict(self.rows[4], forward_info={"origin": {}})]))
        self.r.checked.clear()
        self.assertEqual(await self.sequence(ref), [])

    async def test_fast_page_and_seen(self):
        self.r.checked.clear()
        cold = await self.timeline(batch=4)
        self.assertEqual(cold["items"], [])
        self.assertTrue(cold["warming"])
        self.r.checked.add(101)
        ready = await self.timeline(check=True)
        self.assertNotEqual(ready["signal"], cold["signal"])
        self.r.message.assert_not_called()
        page = await self.timeline(batch=4)
        self.assertEqual([m["mid"] for m in page["items"]], ["1", "2", "3", "4"])
        rest = await self.timeline(batch=12, omit="".join(m["feedKey"] for m in page["items"]))
        self.assertEqual([m["mid"] for m in rest["items"]], ["5", "6", "7", "8"])
        self.assertEqual(rest["topicCounts"], page["topicCounts"])
        with store.transaction(self.path) as db:
            store.mark(db, "101", 2)
        self.assertEqual(await self.timeline(check=True), ready)
        self.assertNotIn("2", [m["mid"] for m in (await self.timeline(batch=4))["items"]])
        with store.transaction(self.path) as db:
            original(db, [message(9)])
        self.assertNotEqual(await self.timeline(check=True), ready)
        for bad in ({"omit": "x" * 16}, {"omit": "0" * 17}, {"batch": 100}):
            with self.assertRaises(HTTPException):
                await self.timeline(**bad)

    async def test_cached_page_revoked_and_deleted_counts(self):
        page = await self.timeline(batch=4)
        args = {"batch": 12, "cursor": page["next"], "prefetch": True}
        next_page = await self.timeline(**args)
        self.r.message.reset_mock()
        check = await self.timeline(check=True, **args)
        self.assertEqual(check["pageStamp"], next_page["pageStamp"])
        with store.transaction(self.path) as db:
            store.rate(db, "101", 6, "ad")
        self.assertNotEqual(
            (await self.timeline(check=True, **args))["pageStamp"], check["pageStamp"]
        )
        self.r.message.assert_not_called()
        self.r.message.side_effect = TelegramError(404)
        failed = await self.timeline(batch=4)
        self.assertEqual(failed["items"], [])
        self.assertEqual(sum(failed["topicCounts"].values()), 3)
        self.assertTrue(failed["retry"])

    async def test_quoted_ad_invalidates_next_page_and_concurrent_delete_retries(self):
        page = await self.timeline(batch=4)
        args = {"batch": 12, "cursor": page["next"], "prefetch": True}
        old = await self.timeline(**args)
        with store.transaction(self.path) as db:
            store.rate(db, "101", 4, "ad")
        new = await self.timeline(**args)
        self.assertEqual([m["mid"] for m in old["items"]], [m["mid"] for m in new["items"]])
        self.assertNotEqual(old["pageStamp"], new["pageStamp"])
        self.assertIsNone(new["items"][0]["replyTo"])

        async def removed(cid, mid):
            if mid == 1:
                with store.transaction(self.path) as db:
                    db.execute("DELETE FROM posts WHERE source='101' AND mid=1")
                raise TelegramError(404)
            return self.rows[mid]

        self.r.message.side_effect = removed
        partial = await self.timeline(batch=4)
        self.assertTrue(partial["retry"])
        self.assertEqual(sum(partial["topicCounts"].values()), 6)

    async def test_partial_page_can_recover(self):
        async def slow(cid, mid):
            if mid == 1:
                raise TelegramError(503)
            if mid == 2:
                await asyncio.sleep(20)
            if mid == 3:
                return dict(self.rows[mid], chat_id=202)
            return self.rows[mid]

        self.r.message.side_effect = slow
        page = await asyncio.wait_for(self.timeline(batch=4, prefetch=True), 3)
        self.assertTrue(page["retry"])
        self.assertEqual([m["mid"] for m in page["items"]], ["4"])
        self.r.message.side_effect = lambda cid, mid: self.rows[mid]
        recovered = await self.timeline(batch=4, omit=page["items"][0]["feedKey"])
        self.assertEqual([m["mid"] for m in recovered["items"]], ["1", "2", "3", "5"])
        self.assertFalse(recovered["retry"])

    async def test_frozen_manifest_limits_and_expiration(self):
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO workset SELECT source,mid FROM jobs WHERE mid BETWEEN 2 AND 7")
            db.execute("INSERT INTO ad_flags VALUES('101',4)")
            db.execute("INSERT INTO album_parts VALUES('101',1,2)")
            original(db, [message(7, 1)])
            items = store.claim(db, semantic=True, frozen=True)["items"]
            self.assertEqual(len(items), 6)
            self.assertNotIn("topicParent", items[0])
            self.assertEqual(items[1]["topicParent"], items[0]["key"])
            self.assertNotIn("topicParent", items[3])
            self.assertEqual(items[-1]["topicParent"], items[0]["key"])
            self.assertEqual(items[1]["body"], "demo 3")
            store.mark(db, "101", 3)
            self.assertIsNone(db.execute("SELECT 1 FROM topic_replies WHERE mid=3").fetchone())
