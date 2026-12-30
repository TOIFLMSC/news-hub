"""End-to-end view confirmations with a synthetic TDLib history and a temporary database."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from news_hub import store
from news_hub.albums import groups
from news_hub.api import Decision, create_app
from news_hub.feed_reads import MAX_UNREAD, flush
from news_hub.interactions import message_stamp
from news_hub.reader import Reader, original
from news_hub.telegram import TelegramError


def post(mid, cid=17, album="0"):
    return {
        "id": mid, "chat_id": cid, "date": mid, "is_channel_post": True,
        "can_be_saved": True, "media_album_id": album,
        "content": {"@type": "messageText", "text": {"text": f"demo {mid}"}},
    }


class FeedReads(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        store.migrate(self.path)
        self.tg = SimpleNamespace(path=self.path, me=1, state="ready", connection="Ready",
                                  stopping=False, call=AsyncMock(side_effect=self.call))
        app = create_app(self.path, "test", self.tg)
        self.decide = next(r.endpoint for r in app.routes if r.path == "/api/decision")
        self.exclude = next(r.endpoint for r in app.routes if r.path == "/api/exclude")
        self.timeline = next(r.endpoint for r in app.routes if r.path == "/api/timeline")
        self.r = self.tg.reader_state
        self.history, self.boundary, self.views = {}, {}, []
        self.page_limit = 100
        self.marked = False
        self.add_channel(17, [post(20), post(40), post(65)])

    def add_channel(self, cid, messages):
        self.history[cid] = sorted(messages, key=lambda m: m["id"], reverse=True) + [post(10, cid)]
        self.boundary[cid] = 10
        self.r.active.add(cid)
        self.r.checked.add(cid)
        self.r.chats[cid] = {"channel": True, "protected": False, "marked": False}
        with store.transaction(self.path) as db:
            store.read_to(db, str(cid), self.boundary[cid])
            db.execute("UPDATE sources SET active=1 WHERE id=?", (str(cid),))
            for group in groups(messages):
                original(db, group)

    def call(self, method, **args):
        cid = args["chat_id"]
        messages = self.history[cid]
        if method == "getChat":
            return {
                "id": cid, "title": "Synthetic channel",
                "type": {"@type": "chatTypeSupergroup", "is_channel": True, "supergroup_id": cid},
                "last_read_inbox_message_id": self.boundary[cid],
                "unread_count": sum(m["id"] > self.boundary[cid] for m in messages),
                "last_message": messages[0], "is_marked_as_unread": self.marked,
                "has_protected_content": False,
            }
        if method == "getChatHistory":
            anchor = args["from_message_id"]
            page = [m for m in messages if not anchor or m["id"] <= anchor]
            return {"messages": page[:self.page_limit], "total_count": 999}
        if method == "getMessage":
            for msg in messages:
                if msg["id"] == args["message_id"]:
                    return msg
            raise TelegramError(404)
        if method == "viewMessages":
            self.views.append(args)
            return {"@type": "ok"}
        raise AssertionError(method)

    async def seen(self, mid, cid=17, **kwargs):
        parts = next(g for g in groups(self.history[cid]) if g[-1]["id"] == mid)
        kwargs.setdefault("stamp", message_stamp(parts))
        await self.decide(Decision(source=str(cid), mid=mid, label="seen", revision=mid, **kwargs))

    def restart(self):
        store.migrate(self.path)
        self.r = self.tg.reader_state = Reader(self.tg)
        self.r.active.update(self.history)
        self.r.checked.update(self.history)
        for cid in self.history:
            self.r.remember(self.call("getChat", chat_id=cid))

    def ack(self, cid, mid):
        self.boundary[cid] = mid
        self.r.update({
            "@type": "updateChatReadInbox", "chat_id": cid, "last_read_inbox_message_id": mid,
            "unread_count": sum(m["id"] > mid for m in self.history[cid]),
        })

    async def test_private_album_vote_and_jump_survive_restart(self):
        self.add_channel(18, [dict(post(20, 18, "6"), can_be_saved=False), post(40, 18, "6")])
        group = {"@type": "updateSupergroup", "supergroup": {
            "id": 18, "is_channel": True, "status": {"@type": "chatMemberStatusMember"},
        }}
        def protected(method, **args):
            reply = self.call(method, **args)
            if method == "getChat" and args["chat_id"] == 18:
                reply["has_protected_content"] = True
            return reply

        self.tg.call.side_effect = protected
        self.r.remember(protected("getChat", chat_id=17))
        self.r.update(group)
        self.r.remember(protected("getChat", chat_id=18))
        await self.r.scan(18)
        data = await self.timeline()
        card = next(m for m in data["items"] if m["source"] == "18")
        self.assertTrue(card["rateable"])
        self.assertFalse(card["exportable"])
        self.assertTrue(all(not p["saveable"] for p in card["parts"]))
        await self.decide(Decision(
            source="18", mid=40, label="like", revision=40, stamp=card["menuStamp"]
        ))
        self.restart()
        self.r.update(group)
        self.r.remember(protected("getChat", chat_id=18))
        await self.r.scan(18)
        self.assertEqual([v["message_ids"] for v in self.views], [[20, 40]])
        await self.r.scan(18)
        self.assertEqual(len(self.views), 1)
        self.assertEqual(list((await self.r.examples(set()))["texts"].values()),
                         ["demo 20\ndemo 40"])

    async def test_skip_to_target_and_no_duplicate_before_ack(self):
        await self.seen(40)
        await self.r.scan(17)
        self.assertEqual(self.views, [{
            "chat_id": 17, "message_ids": [40],
            "source": {"@type": "messageSourceOther"}, "force_read": True,
        }])
        await self.seen(20)
        await self.r.scan(17)
        self.assertEqual(len(self.views), 1)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT read_until FROM sources").fetchone()[0], 10)
            self.assertEqual(db.execute("SELECT count(*) FROM feed_reads").fetchone()[0], 2)
            status = store.status(db)
            self.assertEqual((status["feedReadSent"], status["feedReadWaiting"],
                              status["feedReadAwaitingAck"]), (1, 1, 1))
        self.restart()
        await self.r.scan(17)
        self.assertEqual(len(self.views), 1)
        self.ack(17, 40)
        await self.r.scan(17)
        self.assertEqual(len(self.views), 1)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT read_until FROM sources").fetchone()[0], 40)
            self.assertEqual(db.execute("SELECT count(*) FROM feed_reads").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT mid FROM jobs").fetchone()[0], 65)
        self.assertIsNone(self.r.opened)

    async def test_later_vote_or_removal_wins_over_delayed_like(self):
        self.add_channel(18, [post(40, 18)])
        like = Decision(
            source="17", mid=40, label="like", revision=40, stamp=message_stamp([post(40)])
        )
        for label in ("dislike", "remove", "topic"):
            with self.subTest(label=label):
                started, release = asyncio.Event(), asyncio.Event()

                async def lookup(method, *, started=started, release=release, **args):
                    if (
                        method == "getMessage" and args["chat_id"] == 17
                        and args["message_id"] == 40 and not started.is_set()
                    ):
                        started.set()
                        await release.wait()
                    return self.call(method, **args)

                self.tg.call.side_effect = lookup
                first = asyncio.create_task(self.decide(like))
                await asyncio.wait_for(started.wait(), 2)
                second = asyncio.create_task(self.decide(like.model_copy(update={"label": label})))
                try:
                    # Both a different post and the same ID in another channel can finish.
                    await asyncio.wait_for(asyncio.gather(
                        self.decide(Decision(source="17", mid=20, label="style")),
                        self.decide(Decision(source="18", mid=40, label="repeat")),
                    ), 2)
                finally:
                    release.set()
                    await asyncio.gather(first, second)
                with store.transaction(self.path) as db:
                    ratings = {(s, m): v for s, m, v in db.execute(
                        "SELECT source,mid,label FROM ratings"
                    )}
                    expected = {("17", 20): "style", ("18", 40): "repeat"}
                    if label != "remove":
                        expected["17", 40] = label
                    self.assertEqual(ratings, expected)

    async def test_refresh_before_ack_hides_only_ordinary_feed_without_retiring_jobs(self):
        self.restart()
        await self.seen(40)
        for mode in ("all", "selected", "missed"):
            with store.transaction(self.path) as db:
                db.execute("UPDATE jobs SET score=?", (.1 if mode == "missed" else .9,))
            page = await self.timeline(mode=mode)
            self.assertEqual([m["mid"] for m in page["items"]], ["65"])
            self.assertEqual(page["topicCounts"], {"pending": 1})
            self.assertEqual(page["access"]["through"], {"17": "40"})
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT read_until FROM sources").fetchone()[0], 10)
            self.assertEqual([r[0] for r in db.execute("SELECT mid FROM jobs")], [20, 65])
        await self.r.scan(17)
        self.assertEqual([m["mid"] for m in (await self.timeline())["items"]], ["65"])
        self.ack(17, 40)
        self.assertEqual([m["mid"] for m in (await self.timeline())["items"]], ["65"])

    async def test_unchecked_restart_keeps_stamped_read_and_retries_like(self):
        self.add_channel(18, [post(20, 18), post(40, 18)])
        self.restart()
        self.r.checked.clear()
        self.r.chats.clear()
        await self.seen(40)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT mid FROM feed_reads").fetchone()[0], 40)
        await flush(self.r, 17)
        self.assertEqual(self.views, [])
        like = Decision(
            source="18", mid=40, label="like", revision=40, stamp=message_stamp([post(40, 18)])
        )
        with self.assertRaises(HTTPException) as error:
            await self.decide(like)
        self.assertEqual(error.exception.status_code, 503)
        await self.r.scan(17)
        await self.r.scan(18)
        await self.decide(like)
        await self.r.scan(18)
        self.assertEqual(
            [(v["chat_id"], v["message_ids"]) for v in self.views], [(17, [40]), (18, [40])]
        )

    async def test_inbox_update_during_like_is_retryable(self):
        self.restart()

        def update(method, **args):
            if method == "getMessage":
                self.ack(17, 20)
            return self.call(method, **args)

        self.tg.call.side_effect = update
        like = Decision(
            source="17", mid=40, label="like", revision=40, stamp=message_stamp([post(40)])
        )
        with self.assertRaises(HTTPException) as error:
            await self.decide(like)
        self.assertEqual(error.exception.status_code, 503)
        self.tg.call.side_effect = self.call
        await self.decide(like)
        await self.r.scan(17)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])

    async def test_quick_like_and_late_vote_after_compaction(self):
        self.add_channel(18, [post(20, 18), post(40, 18)])
        with store.transaction(self.path) as db:
            store.bind_owner(db, 1)
        await self.decide(Decision(
            source="17", mid=40, label="like", revision=40, stamp=message_stamp([post(40)])
        ))
        await self.r.scan(17)
        self.assertEqual([(v["chat_id"], v["message_ids"]) for v in self.views], [(17, [40])])
        self.ack(17, 40)
        self.ack(17, 20)
        self.assertEqual(self.r.chats[17]["boundary"], 40)
        self.assertEqual(self.r.chats[17]["unread"], 1)
        with store.transaction(self.path) as db:
            self.assertEqual([tuple(r) for r in db.execute(
                "SELECT source,mid FROM jobs ORDER BY source,mid"
            )], [("17", 65), ("18", 20), ("18", 40)])
            self.assertFalse(db.execute("SELECT 1 FROM posts WHERE source='17' AND mid=20").fetchone())
        await self.decide(Decision(
            source="17", mid=20, label="like", revision=20, stamp=message_stamp([post(20)])
        ))
        await self.r.scan(17)
        self.assertEqual(len(self.views), 1)
        with store.transaction(self.path) as db:
            self.assertEqual([tuple(r) for r in db.execute(
                "SELECT mid,label FROM ratings ORDER BY mid"
            )], [(20, "like"), (40, "like")])
            self.assertEqual(db.execute("SELECT body FROM posts WHERE source='17' AND mid=20").fetchone()[0], "")

    async def test_feed_status_distinguishes_read_deleted_and_unavailable(self):
        self.add_channel(18, [post(20, 18), post(40, 18)])
        before = await self.timeline(check=True)
        self.ack(17, 40)
        status = await self.timeline(check=True)
        self.assertNotEqual(before["signal"], status["signal"])
        self.assertEqual(set(status["access"]["sources"]), {"17", "18"})
        self.assertEqual(status["access"]["removed"], [])
        self.r.update({
            "@type": "updateDeleteMessages", "chat_id": 17, "message_ids": [20],
            "is_permanent": True, "from_cache": False,
        })
        self.r.unavailable(18)
        status = await self.timeline(check=True)
        self.assertEqual(status["access"]["sources"], ["17"])
        self.assertEqual(status["access"]["removed"], ["17/20"])
        self.restart()
        self.assertNotEqual(
            status["access"]["epoch"], (await self.timeline(check=True))["access"]["epoch"]
        )

    async def test_filtered_read_skips_other_topics_only_in_its_channel(self):
        self.add_channel(18, [post(20, 18), post(40, 18)])
        self.restart()
        with store.transaction(self.path) as db:
            db.execute("UPDATE jobs SET score=.9 WHERE mid=40")
            db.execute("UPDATE jobs SET score=.1 WHERE mid=20")
        selected = await self.timeline(mode="selected", category="pending")
        card = next(m for m in selected["items"] if m["source"] == "17")
        self.assertEqual(card["mid"], "40")
        await self.decide(Decision(
            source=card["source"], mid=card["mid"], label="seen",
            revision=card["revision"], stamp=card["menuStamp"],
        ))
        await self.r.scan(17)
        self.ack(17, 40)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])
        fresh = await self.timeline()
        self.assertEqual(
            {(m["source"], m["mid"]) for m in fresh["items"]},
            {("17", "65"), ("18", "20"), ("18", "40")},
        )
        self.assertEqual(fresh["topicCounts"], {"pending": 3})
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT seen FROM posts WHERE source='17' AND mid=20").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM ratings").fetchone()[0], 0)
        history = await self.r.history(17, 0, "inspect")
        self.assertEqual((history["boundary"], history["unread"]), ("40", 1))

    async def test_old_stamped_queue_only_advances_contiguous_prefix(self):
        await self.seen(40)
        with store.transaction(self.path) as db:
            db.execute("ALTER TABLE feed_reads DROP COLUMN jump")
        self.restart()
        await self.r.scan(17)
        self.assertEqual(self.views, [])
        await self.seen(40)
        await self.r.scan(17)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])

    async def test_like_on_changed_album_cannot_authorize_or_rate(self):
        album = [post(20, 18, "6"), post(40, 18, "6")]
        self.add_channel(18, album)
        stamp = message_stamp(album)
        album[0]["content"]["text"]["text"] = "updated"
        with self.assertRaises(HTTPException):
            await self.decide(Decision(source="18", mid=40, label="like", revision=40, stamp=stamp))
        await self.r.scan(18)
        self.assertEqual(self.views, [])
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ratings").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM feed_reads").fetchone()[0], 0)

    async def test_skip_with_large_backlog_and_offline_recovery(self):
        self.tg.connection = "Connecting"
        await self.seen(40)
        await self.r.scan(17)
        self.assertEqual(self.views, [])
        self.tg.connection = "Ready"
        self.history[17][:0] = [post(mid) for mid in range(3000, 70, -1)]
        self.restart()
        await self.r.scan(17)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])

    async def test_denied_flush_keeps_receipt_and_only_completes_after_recovery(self):
        await self.seen(20)
        for private in (False, True):
            def denied(method, *, private=private, **args):
                if method == "viewMessages":
                    raise TelegramError(403, channel_private=private)
                return self.call(method, **args)

            self.tg.call.side_effect = denied
            with self.assertRaises(TelegramError):
                await self.r.scan(17)
            self.assertNotIn(17, self.r.completed_scans)
            self.assertEqual(17 in self.r.checked, not private)
            with store.transaction(self.path) as db:
                self.assertEqual(db.execute("SELECT submitted FROM feed_reads").fetchone()[0], 0)
        self.tg.call.side_effect = self.call
        await self.r.scan(17)
        await self.r.scan(17)
        self.assertEqual([v["message_ids"] for v in self.views], [[20]])
        self.assertIn(17, self.r.completed_scans)

    async def test_invalidation_during_flush_prevents_completion(self):
        await self.seen(20)

        def invalidate(method, **args):
            if method == "viewMessages":
                self.r.invalidate_scan(17)
            return self.call(method, **args)

        self.tg.call.side_effect = invalidate
        await self.r.scan(17)
        self.assertNotIn(17, self.r.completed_scans)
        await self.r.scan(17)
        self.assertIn(17, self.r.completed_scans)
        self.assertEqual([v["message_ids"] for v in self.views], [[20]])

    async def test_unstamped_view_and_local_vote_do_not_supply_a_read(self):
        await self.decide(Decision(source="17", mid=20, label="seen"))
        await self.r.scan(17)
        self.assertEqual(self.views, [])
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM feed_reads").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT seen FROM posts WHERE mid=20").fetchone()[0], 1)
        self.ack(17, 40)
        with store.transaction(self.path) as db:
            store.rate(db, "17", 65, "like")
        await self.r.scan(17)
        self.assertEqual(self.views, [])

    async def test_new_confirmation_after_local_mark_or_vote_is_valid(self):
        await self.seen(20, stamp=None)
        with store.transaction(self.path) as db:
            store.rate(db, "17", 40, "like")
        await self.r.scan(17)
        self.assertEqual(self.views, [])
        await self.seen(20)
        await self.seen(40)
        await self.r.scan(17)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT label FROM ratings").fetchone()[0], "like")

    async def test_changed_revision_is_rejected(self):
        with self.assertRaises(HTTPException):
            await self.decide(Decision(source="17", mid=20, label="seen", revision=19))
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT seen FROM posts WHERE mid=20").fetchone()[0], 0)
        await self.seen(20)
        self.history[17][-2]["edit_date"] = 21
        await self.r.scan(17)
        self.assertEqual(self.views, [])

    async def test_revision_without_stamp_is_local_only(self):
        self.add_channel(18, [post(20, 18, "6"), post(40, 18, "6")])
        await self.seen(20, stamp=None)
        await self.seen(40, 18, stamp=None)
        self.restart()
        for cid in (17, 18):
            await self.r.scan(cid)
        self.assertEqual(self.views, [])
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadWaiting"], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM posts WHERE seen").fetchone()[0], 2)

    async def test_old_queue_cannot_skip_local_posts_or_album_parts(self):
        self.add_channel(18, [post(20, 18, "6"), post(40, 18, "6"), post(65, 18)])
        for cid in (17, 18):
            await self.seen(65, cid)
            with store.transaction(self.path) as db:
                db.execute("UPDATE feed_reads SET jump=0 WHERE source=?", (str(cid),))
            self.history[cid] = [post(65, cid), post(10, cid)]
            await flush(self.r, cid)
        self.assertEqual(self.views, [])

    async def test_retry_after_crash_rechecks_boundary_and_card(self):
        self.add_channel(18, [post(20, 18)])
        self.add_channel(19, [post(20, 19)])
        for cid in (17, 18, 19):
            await self.seen(20, cid)
        def response(method, **args):
            if method == "viewMessages":
                raise TelegramError(504)
            return self.call(method, **args)
        self.tg.call.side_effect = response
        with patch("news_hub.feed_reads.time.time", return_value=1000):
            for cid in (17, 18, 19):
                with self.assertRaises(TelegramError):
                    await flush(self.r, cid)
            self.restart()
            self.tg.call.side_effect = self.call
            await self.r.scan(17)
            self.assertEqual(self.views, [])
        self.boundary[18] = 20
        self.history[19][0]["content"]["text"]["text"] = "different"
        with patch("news_hub.feed_reads.time.time", return_value=2000):
            for cid in (17, 18, 19):
                await self.r.scan(cid)
        self.assertEqual([v["chat_id"] for v in self.views], [17])
        self.restart()
        await self.r.scan(17)
        self.assertEqual(len(self.views), 1)
        self.ack(17, 20)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT source FROM feed_reads").fetchone()[0], "19")

    async def test_interrupted_dispatch_recovers_once_after_restart(self):
        await self.seen(20)
        def interrupt(method, **args):
            if method == "viewMessages":
                raise asyncio.CancelledError
            return self.call(method, **args)
        self.tg.call.side_effect = interrupt
        with (
            patch("news_hub.feed_reads.time.time", return_value=1000),
            self.assertRaises(asyncio.CancelledError),
        ):
            await flush(self.r, 17)
        self.restart()
        self.tg.call.side_effect = self.call
        with patch("news_hub.feed_reads.time.time", return_value=2000):
            await asyncio.gather(flush(self.r, 17), flush(self.r, 17))
        self.assertEqual([v["message_ids"] for v in self.views], [[20]])
        with patch("news_hub.feed_reads.time.time", return_value=3000):
            await self.r.scan(17)
        self.assertEqual(len(self.views), 1)

    def legacy_schema(self, db):
        db.execute("DROP TABLE feed_reads")
        db.execute("DROP TABLE feed_read_state")

    def audit(self, db):
        db.execute(
            """INSERT INTO audit SELECT source,mid,revision,1,'ranker',0.8,0.5,
               'event','tech',published FROM posts"""
        )

    async def test_upgrade_ignores_edited_posts_and_missing_audit(self):
        self.add_channel(18, [post(20, 18, "6"), post(40, 18, "6")])
        self.add_channel(19, [post(20, 19)])
        self.add_channel(21, [post(20, 21)])
        self.add_channel(22, [post(20, 22, "6"), post(40, 22, "6")])
        with store.transaction(self.path) as db:
            self.audit(db)
            for cid, mid in ((17, 20), (18, 40), (19, 20), (21, 20), (22, 40)):
                store.mark(db, str(cid), mid)
            store.bind_owner(db, 1)
            for cid in (17, 18, 19):
                self.history[cid][-2]["edit_date"] = 51
                original(db, list(reversed(self.history[cid][:-1])) if cid == 18
                         else [self.history[cid][-2]])
                store.compact(db, str(cid))
            db.execute("DELETE FROM audit WHERE source='21'")
            db.execute(
                """INSERT INTO audit SELECT source,mid,revision,1,'ranker',0.8,0.5,
                   'event','tech',published FROM posts WHERE source='19'"""
            )
            self.legacy_schema(db)
        # An edit to an early part need not change the album's maximum revision.
        self.history[22][-2]["edit_date"] = 30
        self.restart()
        for cid in self.history:
            await flush(self.r, cid)
        self.assertEqual(self.views, [])

    async def test_upgrade_once_excludes_votes_ads_and_inactive_sources(self):
        self.add_channel(18, [post(20, 18), post(40, 18)])
        self.add_channel(19, [post(20, 19)])
        self.add_channel(21, [post(20, 21)])
        with store.transaction(self.path) as db:
            # Simulate the schema before the first migration, with only local views.
            self.audit(db)
            store.mark(db, "17", 20)
            store.mark(db, "17", 40)
            store.mark(db, "18", 20)
            store.mark(db, "19", 20)
            store.mark(db, "21", 20)
            db.execute("UPDATE sources SET active=0,excluded=1 WHERE id='19'")
            db.execute("INSERT INTO ratings VALUES('17',40,'like',40)")
            db.execute("INSERT INTO ratings VALUES('18',20,'ad',20)")
            self.legacy_schema(db)
        self.history[21][0]["edit_date"] = 28
        self.restart()
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadWaiting"], 2)
        await self.r.scan(21)
        await self.r.scan(17)
        self.assertEqual([v["message_ids"] for v in self.views], [[20]])
        self.ack(17, 20)
        self.r.update({"@type": "updateMessageEdited", "chat_id": 21, "message_id": 20})
        self.restart()
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadWaiting"], 0)
            self.assertEqual(store.status(db)["feedReadSent"], 1)

    async def test_zero_boundary_short_pages_and_missing_ids(self):
        self.add_channel(18, [post(20, 18), post(40, 18), post(60, 18)])
        self.boundary[18] = 0
        self.history[18].pop()
        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET read_until=0 WHERE id='18'")
        await self.seen(20, 18)
        await self.seen(40, 18)
        self.page_limit = 2
        self.restart()
        await flush(self.r, 18)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])
        self.assertEqual(self.views[0]["chat_id"], 18)
        await self.seen(20)
        await flush(self.r, 17)
        self.assertEqual([v["chat_id"] for v in self.views], [18, 17])
        self.boundary[17] = 20
        await self.r.scan(17)
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadAwaitingAck"], 1)

    async def test_album_requires_every_part_and_unchanged_stamp(self):
        album = [post(20, 18, "6"), post(40, 18, "6")]
        self.add_channel(18, album + [post(65, 18)])
        await self.seen(40, 18, stamp=message_stamp(album))
        self.history[18].remove(album[0])
        await flush(self.r, 18)
        self.assertEqual(self.views, [])
        self.history[18].insert(2, album[0])
        album[0]["content"]["text"]["text"] = "changed without a higher max revision"
        await flush(self.r, 18)
        self.assertEqual(self.views, [])
        album[0]["content"]["text"]["text"] = "demo 20"
        self.page_limit = 2
        await flush(self.r, 18)
        self.assertEqual([v["message_ids"] for v in self.views], [[20, 40]])

    async def test_album_part_edit_revokes_and_exclusion_survives_restart(self):
        self.add_channel(18, [post(20, 18, "6"), post(40, 18, "6")])
        await self.seen(40, 18)
        self.r.update({"@type": "updateMessageEdited", "chat_id": 18, "message_id": 20})
        await self.seen(20)
        await self.exclude("17")
        self.restart()
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadWaiting"], 0)

    async def test_upgrade_excludes_complete_and_partial_albums(self):
        self.add_channel(18, [post(20, 18, "6"), post(40, 18, "6")])
        self.add_channel(19, [post(40, 19, "7")])
        with store.transaction(self.path) as db:
            self.audit(db)
            store.mark(db, "18", 40)
            store.mark(db, "19", 40)
            self.legacy_schema(db)
        self.restart()
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadLegacy"], 0)
        self.history[19].insert(1, post(20, 19, "7"))
        for cid in (18, 19):
            await self.r.scan(cid)
        self.restart()
        self.assertEqual(self.views, [])
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadWaiting"], 0)

    async def test_new_album_cannot_cross_boundary_or_skip_missing_members(self):
        for cid in (18, 19, 21, 22):
            self.add_channel(cid, [post(20, cid, "6"), post(40, cid, "6")])
        for cid in (18, 19, 21, 22):
            await self.seen(40, cid)
        with store.transaction(self.path) as db:
            db.execute("DELETE FROM album_parts WHERE source='19' AND part=20")
        self.history[21][-1]["media_album_id"] = "6"
        self.restart()
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadLegacy"], 0)
            db.execute("DELETE FROM album_parts WHERE source='22' AND part=20")
        for cid in (18, 19, 21, 22):
            await flush(self.r, cid)
        self.assertEqual([(v["chat_id"], v["message_ids"]) for v in self.views], [(18, [20, 40])])

    async def test_duplicate_and_ad_signal_do_not_authorize(self):
        await self.seen(20)
        await self.seen(20)
        with store.transaction(self.path) as db:
            store.rate(db, "17", 20, "ad")
            db.execute("INSERT INTO ad_flags VALUES('17',40)")
        await self.seen(40)
        self.restart()
        await self.r.scan(17)
        self.assertEqual(self.views, [])
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadWaiting"], 0)

    async def test_incomplete_or_unknown_history_fails_closed(self):
        await self.seen(20)
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_reads SET jump=0")
        self.page_limit = 1
        await flush(self.r, 17)
        self.page_limit = 100
        for case in ("missing", "head", "unknown", "foreign", "manual", "limit"):
            def response(method, case=case, **args):
                data = self.call(method, **args)
                if method == "getChat":
                    if case == "manual":
                        data["is_marked_as_unread"] = True
                    if case == "limit":
                        data["unread_count"] = MAX_UNREAD + 1
                if method == "getChatHistory":
                    self.assertNotIn(case, ("manual", "limit"))
                    if case == "missing":
                        data["messages"].pop(1)
                    if case == "head":
                        data["messages"].pop(0)
                    if case == "unknown":
                        data["messages"][1] = None
                    if case == "foreign":
                        data["messages"][1] = post(40, 18)
                return data
            self.tg.call.side_effect = response
            await flush(self.r, 17)
            self.assertEqual(self.views, [], case)

    async def test_races_during_target_and_final_get_chat(self):
        await self.seen(20)
        for case in ("incoming", "manual", "disconnect", "revoke"):
            def response(method, case=case, **args):
                data = self.call(method, **args)
                if method == "getMessage":
                    if case == "incoming":
                        self.history[17].insert(0, post(88))
                    if case == "manual":
                        self.r.update({"@type": "updateChatIsMarkedAsUnread",
                                       "chat_id": 17, "is_marked_as_unread": True})
                    if case == "disconnect":
                        self.r.reset_prompt_proofs()
                    if case == "revoke":
                        with store.transaction(self.path) as db:
                            store.exclude(db, "17")
                return data
            self.tg.call.side_effect = response
            await flush(self.r, 17)
            self.assertEqual(self.views, [], case)
            self.r.chats[17]["marked"] = False

    async def test_target_must_belong_to_selected_channel_and_be_current(self):
        await self.seen(40)
        for target in (None, post(40, 18), post(20), dict(post(40), is_outgoing=True)):
            def response(method, target=target, **args):
                return target if method == "getMessage" else self.call(method, **args)

            self.tg.call.side_effect = response
            await flush(self.r, 17)
            self.assertEqual(self.views, [])
        self.tg.call.side_effect = self.call
        await flush(self.r, 17)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])

    async def test_missing_target_does_not_block_other_valid_impressions(self):
        await self.seen(20)
        await self.seen(40)
        self.history[17].remove(post(40))
        await flush(self.r, 17)
        self.assertEqual([v["message_ids"] for v in self.views], [[20]])

    async def test_rejected_target_cannot_hide_earlier_posts_even_after_restart(self):
        self.add_channel(18, [post(20, 18), post(40, 18), post(65, 18)])
        self.restart()
        for cid in (17, 18):
            await self.seen(40, cid)
        self.history[17].remove(post(40))
        self.history[18][1]["content"]["text"]["text"] = "changed"
        for cid in (17, 18):
            await flush(self.r, cid)
        self.assertEqual(self.views, [])
        for restart in (False, True):
            if restart:
                self.restart()
            page = await self.timeline()
            self.assertEqual(page["access"]["through"], {"17": "10", "18": "10"})
            self.assertEqual(
                {(m["source"], m["mid"]) for m in page["items"]},
                {("17", "20"), ("17", "65"), ("18", "20"), ("18", "65")},
            )
        self.history[18][1]["content"]["text"]["text"] = "demo 40"
        await flush(self.r, 18)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])
        self.assertEqual((await self.timeline())["access"]["through"], {"17": "10", "18": "40"})

    async def test_temporary_failure_keeps_provisional_boundary(self):
        self.restart()
        await self.seen(40)
        def unavailable(method, **args):
            if method == "getMessage":
                raise TelegramError(504)
            return self.call(method, **args)

        self.tg.call.side_effect = unavailable
        with self.assertRaises(TelegramError):
            await flush(self.r, 17)
        self.tg.call.side_effect = self.call
        self.restart()
        self.assertEqual((await self.timeline())["access"]["through"], {"17": "40"})
        await flush(self.r, 17)
        self.assertEqual([v["message_ids"] for v in self.views], [[40]])

    async def test_rejection_retries_but_timeout_is_held_until_ack(self):
        await self.seen(20)
        for error in (429, 504):
            def response(method, error=error, **args):
                data = self.call(method, **args)
                if method == "viewMessages":
                    raise TelegramError(error)
                return data
            self.tg.call.side_effect = response
            with self.assertRaises(TelegramError):
                await flush(self.r, 17)
            self.restart()
        self.tg.call.side_effect = self.call
        await self.r.scan(17)
        self.assertEqual(len(self.views), 2)
        self.ack(17, 20)
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["feedReadAwaitingAck"], 0)
