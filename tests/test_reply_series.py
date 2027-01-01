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
from news_hub.recommendations import Change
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
        self.feed = next(r.endpoint for r in app.routes if r.path == "/api/feed")
        self.timeline = next(r.endpoint for r in app.routes if r.path == "/api/timeline")
        self.topic = next(r.endpoint for r in app.routes if r.path == "/api/pilot/topic")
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

    async def series_change(self):
        anchor = (await self.timeline(mode="selected"))["items"][0]
        items = await self.sequence(anchor["replyRef"])
        items.insert(3, anchor)
        return Change(
            topicSchema=2,
            series="selected",
            items=[
                dict(m, stamp=m["menuStamp"], category="politics", expected=m["manualTopic"])
                for m in items
            ],
        )

    async def test_confirm_legacy_context_and_preserve_history_on_undo(self):
        with store.transaction(self.path) as db:
            db.execute(
                "INSERT INTO corrections SELECT source,mid,revision,'politics' FROM posts WHERE mid=3"
            )
            db.execute("INSERT INTO broad_topics SELECT * FROM corrections")
        context = await self.sequence(await self.ref())
        self.assertTrue(next(m for m in context if m["mid"] == "3")["broadTopic"])
        change = await self.series_change()
        target = next(item for item in change.items if item.mid == 3)
        target.expectedBroad = False
        with self.assertRaises(HTTPException):
            await self.topic(change)
        target.expectedBroad = True
        await self.topic(change)
        for item in change.items:
            item.category, item.expected = item.expected, item.category
            item.expectedBroad = False
        target.restoreBroad = True
        await self.topic(change)
        snap = await self.r.examples(set(), semantic=True, topics=True)
        self.assertEqual([v["broadTopic"] for v in snap["meta"].values()], ["politics"])

    async def test_series_corrections_undo_and_learning_without_votes(self):
        with store.transaction(self.path) as db:
            db.execute("DELETE FROM posts WHERE mid=1")
            db.execute(
                "INSERT INTO corrections SELECT source,mid,revision,'ai' FROM posts WHERE mid=2"
            )
            db.execute(
                "INSERT INTO bookmarks SELECT source,mid,published,'ai' FROM posts WHERE mid=2"
            )
            version = db.execute("SELECT version FROM pilot").fetchone()[0]
        change = await self.series_change()
        self.assertEqual(change.items[1].expected, "ai")
        result = await self.topic(change)
        self.assertEqual(result["topicCounts"], {"politics": 1})
        snapshot = await self.r.examples(set(), semantic=True, topics=True)
        self.assertEqual(snapshot["version"], version + 1)
        self.assertEqual([v["topic"] for v in snapshot["meta"].values()], ["politics"] * 6)
        self.assertEqual(list(snapshot["labels"].values()), [None] * 6)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 7)
            self.assertEqual(db.execute("SELECT category FROM bookmarks").fetchone()[0], "politics")
            store.mark(db, "101", 4)
        for item in change.items:
            item.category, item.expected = item.expected, item.category
        await self.topic(change)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM corrections").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT category FROM bookmarks").fetchone()[0], "ai")
            self.assertEqual(db.execute("SELECT sum(seen) FROM posts").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT count(*) FROM jobs WHERE mid IN (1,4)").fetchone()[0], 0
            )

            original(db, [self.rows[1]])
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE mid=1").fetchone()[0], 1)

    async def test_context_album_is_one_example_and_edits_retire_it(self):
        self.rows[1]["media_album_id"] = self.rows[2]["media_album_id"] = "123"
        self.rows[2].pop("reply_to")
        self.rows[3]["reply_to"]["message_id"] = 1
        with store.transaction(self.path) as db:
            db.execute("DELETE FROM posts WHERE mid IN (1,2)")
        change = await self.series_change()
        self.assertEqual(sorted(item.mid for item in change.items), [2, 3, 4, 5, 6, 7])
        await self.topic(change)
        with store.transaction(self.path) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM corrections WHERE mid=2").fetchone()[0], 1
            )
        self.r.changed_content(101, 1)
        with store.transaction(self.path) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM corrections WHERE mid=2").fetchone()[0], 0
            )

    async def test_series_in_story_keeps_unrelated_manual_topic_and_visible_counts(self):
        self.r.active.add(102)
        self.r.checked.add(102)
        self.r.chats[102] = {"channel": True, "name": "Other", "avatar": None}
        with store.transaction(self.path) as db:
            store.read_to(db, "102", 0)
            db.execute("UPDATE sources SET active=1")
            original(db, [dict(message(4), chat_id=102, date=self.rows[4]["date"] - 10)])
            db.execute("UPDATE jobs SET score=.05 WHERE source='102'")
            db.execute(
                "INSERT INTO predictions SELECT source,mid,revision,1,'tech','event' FROM posts WHERE mid=4"
            )
            db.execute(
                "INSERT INTO corrections SELECT source,mid,revision,'economy' FROM posts WHERE source='102'"
            )
        result = await self.topic(await self.series_change())
        self.assertEqual(result["topics"], {"4": "economy"})
        self.assertEqual(result["topicCounts"], {"economy": 1})
        with store.transaction(self.path) as db:
            self.assertEqual(
                [
                    tuple(r)
                    for r in db.execute(
                        "SELECT source,category FROM corrections WHERE mid=4 ORDER BY source"
                    )
                ],
                [("101", "politics"), ("102", "economy")],
            )

    async def test_series_preconditions_rollback_every_member(self):
        change = await self.series_change()
        for failure in ("foreign", "duplicate", "broken", "edited", "ad", "concurrent"):
            trial = change.model_copy(deep=True)
            last = trial.items[-1]
            self.rows[6] = message(6, 5)
            self.rows[6]["date"] = last.revision
            if failure == "foreign":
                last.source = "102"
            elif failure == "duplicate":
                last.mid = 2
            elif failure == "broken":
                self.rows[6]["reply_to"]["message_id"] = 99
            elif failure == "edited":
                self.rows[6]["edit_date"] = last.revision + 1
            elif failure == "ad":
                with store.transaction(self.path) as db:
                    db.execute("INSERT INTO ad_flags VALUES('101',6)")
            else:
                last.expected = "ai"
            with self.assertRaises(HTTPException, msg=failure) as exc:
                await self.topic(trial)
            self.assertEqual(exc.exception.status_code, 409)
            with store.transaction(self.path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM corrections").fetchone()[0], 0)
                db.execute("DELETE FROM ad_flags")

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

    async def test_feed_and_timeline_preserve_jobs_when_original_is_forbidden(self):
        r = self.r
        r.active.add(202)
        r.checked.add(202)
        r.chats[101]["protected"] = False
        r.chats[202] = dict(r.chats[101], name="Other")
        other = dict(message(1), chat_id=202)
        # Prefetch must return the stored revision even across a wall-clock second.
        following = dict(message(2), chat_id=202)
        del r.message

        async def lookup(method, chat_id, message_id):
            if chat_id == 101:
                await asyncio.sleep(0)
                if message_id == 2:
                    # An earlier in-flight request can report a missing post after
                    # access to the whole channel has already been lost.
                    await asyncio.sleep(0)
                    self.assertNotIn(101, r.checked)
                    raise TelegramError(404)
                raise denied
            if message_id == 2 and not args.get("prefetch"):
                raise TelegramError(404)
            return other if message_id == 1 else following

        r.call.side_effect = lookup
        for endpoint, args in (
            (self.feed, {}),
            (self.timeline, {}),
            (self.timeline, {"batch": 4}),
            (self.timeline, {"prefetch": True}),
            (self.timeline, {"batch": 4, "prefetch": True}),
        ):
            for denied in (TelegramError(403), TelegramError(400, channel_private=True)):
                with self.subTest(route=endpoint.__name__, args=args, code=denied.code):
                    r.checked.add(101)
                    r.blocked.discard(101)
                    with store.transaction(self.path) as db:
                        store.read_to(db, "202", 0)
                        db.execute("UPDATE sources SET active=1")
                        db.execute("DELETE FROM posts WHERE source='101' AND mid>2")
                        for item in (other, following):
                            original(db, [item])
                        db.execute("UPDATE jobs SET score=0.9")
                        before = [tuple(row) for row in db.execute("SELECT * FROM jobs ORDER BY source,mid")]
                    result = await endpoint(**args)
                    items = result if endpoint is self.feed else result["items"]
                    expected = [("202", "1")]
                    if args.get("prefetch"):
                        expected.append(("202", "2"))
                    self.assertEqual([(m["source"], m["mid"]) for m in items], expected)
                    self.assertEqual(r.checked, {202})
                    if endpoint is self.timeline:
                        self.assertTrue(result["warming"])
                        self.assertTrue(result["retry"])
                    with store.transaction(self.path) as db:
                        jobs = [tuple(row) for row in db.execute("SELECT * FROM jobs ORDER BY source,mid")]
                        self.assertEqual(jobs, before if args.get("prefetch") else before[:-1])
                        self.assertEqual(db.execute("SELECT count(*) FROM posts").fetchone()[0], len(jobs))

    async def test_blocked_channel_does_not_fill_feed_window(self):
        r = self.r
        r.unavailable(101)
        r.active.add(202)
        r.checked.add(202)
        r.chats[202] = dict(r.chats[101], name="Other", protected=False)
        other = dict(message(1), chat_id=202)
        del r.message

        async def lookup(method, chat_id, message_id):
            if chat_id == 101:
                raise TelegramError(403)
            return other

        r.call.side_effect = lookup
        with store.transaction(self.path) as db:
            store.read_to(db, "202", 0)
            db.execute("UPDATE sources SET active=1")
            for mid in range(9, 101):
                original(db, [message(mid)])
            original(db, [other])
            db.execute("UPDATE jobs SET score=0.9")
            db.execute("UPDATE posts SET published=1 WHERE source='101'")
        self.assertEqual([m["source"] for m in await self.feed()], ["202"])
        r.call.assert_awaited_once_with("getMessage", chat_id=202, message_id=1)
        r.call.reset_mock()
        r.checked.add(101)
        r.blocked.discard(101)
        self.assertEqual([m["source"] for m in await self.feed()], ["202"])
        self.assertEqual(r.call.await_count, 2)
        r.call.assert_awaited_with("getMessage", chat_id=202, message_id=1)
        self.assertEqual(r.checked, {202})

    async def test_topic_rejects_inaccessible_original(self):
        change = Change(
            items=[{"source": "101", "mid": 1, "revision": self.rows[1]["date"], "category": "ai"}]
        )
        for code in (401, 429):
            self.r.message.side_effect = TelegramError(code)
            with self.assertRaises(TelegramError) as caught:
                await self.topic(change)
            self.assertEqual(caught.exception.code, code)
        self.r.message.side_effect = TelegramError(400, channel_private=True)
        with self.assertRaises(HTTPException) as caught:
            await self.topic(change)
        self.assertEqual(caught.exception.status_code, 409)
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM corrections").fetchone())

    async def test_auth_and_rate_limit_errors_propagate(self):
        ref = await self.ref()
        self.r.chats[101]["protected"] = False
        with store.transaction(self.path) as db:
            db.execute("UPDATE jobs SET score=0.9")
        for endpoint, args in (
            (self.feed, {}),
            (self.timeline, {}),
            (self.timeline, {"batch": 4}),
            (self.timeline, {"batch": 4, "prefetch": True}),
            (self.timeline, {"series": ref}),
        ):
            for error in (TelegramError(401), TelegramError(429), asyncio.CancelledError()):
                with self.subTest(route=endpoint.__name__, args=args, error=error):
                    self.r.message.side_effect = error
                    with self.assertRaises(type(error)) as caught:
                        await endpoint(**args)
                    self.assertIs(caught.exception, error)
                    self.assertEqual(self.r.checked, {101})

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
            # Only change the reply target. A new timestamp would edit the frozen job.
            original(db, [dict(message(7, 1), date=self.rows[7]["date"])])
            items = store.claim(db, semantic=True, frozen=True)["items"]
            self.assertEqual(len(items), 6)
            self.assertNotIn("topicParent", items[0])
            self.assertEqual(items[1]["topicParent"], items[0]["key"])
            self.assertNotIn("topicParent", items[3])
            self.assertEqual(items[-1]["topicParent"], items[0]["key"])
            self.assertEqual(items[1]["body"], "demo 3")
            store.mark(db, "101", 3)
            self.assertIsNone(db.execute("SELECT 1 FROM topic_replies WHERE mid=3").fetchone())
