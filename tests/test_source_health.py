"""Synthetic access failures and recovery. No Telegram client or model."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from news_hub import albums, pilot, source_health, store
from news_hub.api import create_app
from news_hub.reader import Reader
from news_hub.telegram import TelegramError


def message(cid, mid):
    return {
        "chat_id": cid, "id": mid, "date": mid, "is_channel_post": True,
        "can_be_saved": True,
        "content": {"@type": "messageText", "text": {"text": "private body"}},
    }


class SourceHealth(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        store.migrate(self.path)
        self.tg = SimpleNamespace(
            path=self.path, me=1, state="ready", stopping=False,
            call=AsyncMock(side_effect=self.rpc), background=lambda work: work.close(),
        )
        self.app = create_app(self.path, "synthetic", self.tg)
        self.r = self.tg.reader_state
        self.failures = {}
        self.pages = {17: [30, 10], 18: [30, 10], 19: [30, 10]}
        with store.transaction(self.path) as db:
            for cid in self.pages:
                store.read_to(db, str(cid), 10)
            db.execute("UPDATE sources SET active=1")
        self.r.start()

    def rpc(self, method, **args):
        cid = args["chat_id"]
        if (method, cid) in self.failures:
            raise self.failures[method, cid]
        if method == "getChat":
            return {
                "id": cid, "title": f"Channel {cid}", "unread_count": 1,
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": cid, "is_channel": True},
                "last_read_inbox_message_id": 10, "last_message": message(cid, 30),
            }
        if method == "getChatHistory":
            return {"messages": [message(cid, mid) for mid in self.pages[cid]]}
        raise AssertionError(method)

    def membership(self, cid, role, public=True):
        self.r.update({"@type": "updateSupergroup", "supergroup": {
            "id": cid, "is_channel": True, "status": {"@type": "chatMemberStatus" + role},
            "usernames": {"active_usernames": ["public"] if public else []},
        }})

    def summary(self):
        with store.transaction(self.path) as db:
            return source_health.summary(db, self.r)

    async def test_two_temporarily_unavailable_sources_and_repeated_scans(self):
        known = set()
        for cid, count in ((17, 7), (18, 9), (19, 120)):
            self.membership(cid, "Member")
            await self.r.scan(cid)
            with store.transaction(self.path) as db:
                db.executemany(
                    "INSERT INTO posts(source,mid,published,body,revision) VALUES(?,?,?,?,?)",
                    [(str(cid), mid, mid, "private body", mid) for mid in range(100, 100 + count)],
                )
                db.execute("INSERT INTO ratings SELECT source,mid,'like',revision FROM posts "
                           "WHERE source=? AND mid>=100", (str(cid),))
            known.update(pilot.token(str(cid), mid, mid) for mid in range(100, 100 + count))
        self.assertEqual((await self.r.examples(known, semantic=True))["labels"].keys(), known)
        with patch("news_hub.source_health.time.time", return_value=1000) as now:
            for cid, code in ((17, 403), (18, 400)):
                self.failures["getChatHistory", cid] = TelegramError(code, channel_private=True)
                for _ in range(2):
                    with self.assertRaises(TelegramError):
                        await self.r.scan(cid)
            self.assertEqual(self.r.transient_sources, {17, 18})
            self.assertEqual(self.r.checked, {19})
            self.assertFalse(self.r.denied_sources)
            self.assertAlmostEqual(self.r.due[17], self.r.due[18], delta=1)
            for _ in range(7):
                self.assertEqual(len((await self.r.examples(known, semantic=True))["labels"]), 120)
            now.return_value = 1300
            report = self.summary()
            self.assertEqual((report["transient"], report["denied"], report["affected"]), (2, 0, 16))
            self.assertEqual(len(report["incidents"]), 2)
            for incident, cid, code, count in zip(report["incidents"], (18, 17), (400, 403), (9, 7)):
                self.assertEqual(incident["name"], f"Channel {cid}")
                self.assertEqual(incident["reason"], "getChatHistory")
                self.assertEqual(incident["code"], code)
                self.assertEqual(incident["retries"], 1)
                self.assertEqual(incident["affected"], count)
                self.assertEqual(incident["duration"], 300)
                self.assertIsNone(incident["outcome"])
            self.failures.clear()
            for cid in (17, 18):
                epoch = self.r.access_epoch[cid]
                await self.r.scan(cid)
                self.assertGreater(self.r.access_epoch[cid], epoch)
            self.assertEqual((await self.r.examples(known, semantic=True))["labels"].keys(), known)
            self.assertEqual(self.summary()["affected"], 0)
            for incident in self.summary()["incidents"]:
                self.assertEqual(incident["outcome"], "recovered")
                self.assertEqual(incident["ended"], 1300)
                self.assertNotIn("source", incident)

    async def test_restart_and_only_valid_history_restores_access(self):
        await self.r.scan(17)
        self.failures["getMessage", 17] = TelegramError(403)
        with self.assertRaises(TelegramError):
            await self.r.message(17, 30)
        store.migrate(self.path)
        self.r = Reader(self.tg)
        self.r.start()
        self.assertEqual(self.r.transient_sources, {17})
        self.assertIsNone(self.summary()["incidents"][0]["name"])
        await self.r.chat(17)
        self.assertEqual(self.r.transient_sources, {17})
        self.pages[17] = []
        with store.transaction(self.path) as db:
            db.execute("UPDATE scans SET synced=0 WHERE source='17'")
        await self.r.scan(17)
        self.assertEqual(self.r.transient_sources, {17})
        self.assertIsNone(self.summary()["incidents"][0]["ended"])
        self.pages[17] = [30, 10]
        await self.r.scan(17)
        self.assertFalse(self.r.transient_sources)
        incident, = self.summary()["incidents"]
        self.assertEqual(incident["reason"], "getMessage")
        self.assertEqual(incident["outcome"], "recovered")

    async def test_initial_scan_error_does_not_block_access_even_after_restart(self):
        for cid, method, code in ((17, "getChat", 429), (18, "getChatHistory", 504)):
            self.failures[method, cid] = TelegramError(code)
            with self.assertRaises(TelegramError):
                await self.r.scan(cid)
        self.assertFalse(self.r.blocked)
        self.assertEqual(self.r.transient_sources, {17, 18})
        self.r = Reader(self.tg)
        self.r.start()
        self.assertFalse(self.r.blocked)
        self.assertEqual(self.r.transient_sources, {17, 18})
        incidents = self.summary()["incidents"]
        self.assertEqual([(i["reason"], i["code"]) for i in incidents],
                         [("getChatHistory", 504), ("getChat", 429)])
        self.failures.clear()
        for cid in (17, 18):
            await self.r.scan(cid)
        self.assertFalse(self.r.transient_sources)
        self.assertTrue(all(i["outcome"] == "recovered" for i in self.summary()["incidents"]))
        self.failures["getChatHistory", 17] = TelegramError(504)
        with self.assertRaises(TelegramError):
            await self.r.scan(17)
        self.assertFalse(self.r.transient_sources)
        self.assertIn(17, self.r.checked)
        self.assertEqual(len(self.summary()["incidents"]), 2)

    async def test_mismatched_history_cannot_end_an_incident(self):
        await self.r.scan(17)
        self.r.unavailable(17, reason="getMessage", code=403)
        self.tg.call.side_effect = lambda method, **args: (
            {"messages": [message(18, 30)]} if method == "getChatHistory" else self.rpc(method, **args)
        )
        with self.assertRaises(TelegramError):
            await self.r.scan(17)
        self.assertEqual(self.r.transient_sources, {17})
        self.assertIsNone(self.summary()["incidents"][0]["ended"])

    async def test_confirmed_denial_overrides_transient_until_fresh_history(self):
        await self.r.scan(17)
        self.membership(17, "Left")
        self.assertFalse(self.r.denied_sources)
        self.r.unavailable(17, reason="getChat", code=403)
        self.membership(17, "Banned")
        self.assertEqual(self.r.denied_sources, {17})
        self.assertFalse(self.r.transient_sources)
        incident, = self.summary()["incidents"]
        self.assertEqual(incident["kind"], "denied")
        self.assertEqual(incident["lastReason"], "chatMemberStatusBanned")
        self.assertIsNone(incident["name"])
        self.membership(17, "Member")
        self.assertEqual(self.r.transient_sources, {17})
        self.assertFalse(self.r.denied_sources)
        await self.r.scan(17)
        self.assertFalse(self.r.transient_sources)
        self.assertEqual(self.summary()["incidents"][0]["outcome"], "recovered")
        self.membership(17, "Left", public=False)
        self.assertEqual(self.r.denied_sources, {17})
        self.assertEqual(self.summary()["incidents"][0]["reason"], "chatMemberStatusLeft")

    async def test_exclude_resume_exit_and_protected_public_revocation(self):
        for cid in (17, 18, 19):
            await self.r.scan(cid)
        endpoints = {route.path: route.endpoint for route in self.app.routes}
        await endpoints["/api/exclude"]("17")
        await endpoints["/api/resume"]("17")
        await self.r.scan(17)
        self.r.left_channel(18)
        self.membership(19, "Member")
        self.r.update({"@type": "updateChatHasProtectedContent", "chat_id": 19,
                       "has_protected_content": True})
        self.assertFalse(self.r.transient_sources | self.r.denied_sources)
        self.assertEqual(self.r.active, {17})
        self.assertEqual(self.r.excluded, {19})
        self.assertEqual(self.r.left, {18})
        incidents = self.summary()["incidents"]
        self.assertEqual([i["outcome"] for i in incidents], ["revoked", "left", "excluded"])
        self.assertIsNone(incidents[1]["name"])
        self.assertEqual(incidents[0]["reason"], "updateChatHasProtectedContent")

    async def test_journal_is_bounded_and_untrusted_values_are_discarded(self):
        await self.r.scan(17)
        self.r.unavailable(17, reason="secret token", code="private body")
        with store.transaction(self.path) as db:
            for idx in range(source_health.MAX_INCIDENTS + 2):
                source_health.record(db, idx + 100, "transient", "getChat", 403)
                source_health.finish(db, idx + 100, "recovered")
            rows = db.execute("SELECT * FROM source_incidents").fetchall()
            self.assertEqual(len(rows), source_health.MAX_INCIDENTS)
            self.assertNotIn("secret token", repr([tuple(r) for r in rows]))
            self.assertNotIn("private body", repr([tuple(r) for r in rows]))
            self.assertNotIn("Channel", repr([tuple(r) for r in rows]))
            self.assertEqual(source_health.restore(db, self.r.active), ({17}, set()))
            report = source_health.summary(db, None)
            self.assertEqual(len(report["incidents"]), source_health.RECENT)
            self.assertIsNone(report["incidents"][0]["ended"])
            self.assertEqual(report["incidents"][0]["reason"], "unavailable")
            self.assertIsNone(report["incidents"][0]["code"])
            self.assertNotIn("source", json.dumps(report))
            self.assertTrue(all(x["name"] is None for x in report["incidents"]))

    async def test_failed_diagnostic_write_does_not_grant_access(self):
        await self.r.scan(17)
        with store.transaction(self.path) as db:
            db.execute("CREATE TRIGGER fail_journal BEFORE INSERT ON source_incidents "
                       "BEGIN SELECT RAISE(ABORT,'suppressed'); END")
        self.failures["getChat", 17] = TelegramError(403)
        with (
            self.assertLogs("news_hub.source_health", level="WARNING") as logs,
            self.assertRaises(TelegramError),
        ):
            await self.r.chat(17)
        self.assertNotIn("suppressed", repr(logs.output))
        self.assertEqual(self.r.transient_sources, {17})
        self.assertNotIn(17, self.r.checked)

    async def test_journal_rollback_cannot_undo_access_revocation(self):
        for cid in (17, 18, 19):
            await self.r.scan(cid)
        with store.transaction(self.path) as db:
            db.execute("CREATE TRIGGER fail_journal BEFORE INSERT ON source_incidents "
                       "BEGIN SELECT RAISE(ROLLBACK,'fault'); END")
        exclude = next(r.endpoint for r in self.app.routes if r.path == "/api/exclude")
        with self.assertLogs("news_hub.source_health", level="WARNING") as logs:
            self.r.left_channel(17)
            self.r.revoke(18)
            await exclude("19")
        self.assertNotIn("fault", repr(logs.output))
        self.assertFalse(self.r.active)
        self.assertNotIn(17, self.r.chats)
        with store.transaction(self.path) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT id FROM left_channels")], ["17"])
            self.assertFalse(db.execute("SELECT 1 FROM posts WHERE source='17' AND body!=''").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM jobs").fetchone())
            self.assertEqual(
                [tuple(r) for r in db.execute("SELECT active,excluded FROM sources ORDER BY id")],
                [(0, 0), (0, 1), (0, 1)],
            )

    async def test_journal_rollback_cannot_undo_history_commit(self):
        self.r.unavailable(17, reason="getChat", code=403)
        with store.transaction(self.path) as db:
            db.execute("CREATE TRIGGER fail_journal BEFORE UPDATE ON source_incidents "
                       "BEGIN SELECT RAISE(ROLLBACK,'fault'); END")
        with self.assertLogs("news_hub.source_health", level="WARNING"):
            await self.r.scan(17)
        self.assertIn(17, self.r.checked)
        self.assertIn(17, self.r.completed_scans)
        self.assertFalse(self.r.transient_sources)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT synced FROM scans WHERE source='17'").fetchone()[0], 30)
            self.assertEqual(db.execute("SELECT mid FROM jobs WHERE source='17'").fetchone()[0], 30)
            db.execute("DROP TRIGGER fail_journal")
        await self.r.scan(17)
        self.assertEqual(self.summary()["incidents"][0]["outcome"], "recovered")

    async def test_incomplete_history_on_start_and_after_access_loss(self):
        self.pages[17] = []
        await self.r.scan(17)
        self.assertEqual(self.r.transient_sources, {17})
        self.assertFalse(self.r.blocked)
        self.assertEqual(self.summary()["incidents"][0]["reason"], "incompleteHistory")
        self.pages[17] = [30, 10]
        await self.r.scan(17)
        self.assertEqual(self.summary()["incidents"][0]["outcome"], "recovered")
        self.pages[17] = []
        await self.r.scan(17)
        self.assertIn(17, self.r.completed_scans)
        self.r.unavailable(17, reason="getChatHistory", code=403)
        await self.r.scan(17)
        self.assertEqual(self.r.transient_sources, {17})
        self.assertNotIn(17, self.r.checked)
        self.assertIsNone(self.summary()["incidents"][0]["outcome"])
        self.pages[17] = [30, 10]
        await self.r.scan(17)
        self.assertEqual(self.summary()["incidents"][0]["outcome"], "recovered")

    async def test_empty_continuation_after_access_loss_preserves_cursor_until_fresh_history(self):
        self.pages[17] = [30]
        await self.r.scan(17)
        self.failures["getChatHistory", 17] = TelegramError(403)
        with self.assertRaises(TelegramError):
            await self.r.scan(17)
        self.failures.clear()
        self.pages[17] = []
        await self.r.scan(17)
        self.assertEqual(self.r.transient_sources, {17})
        self.assertNotIn(17, self.r.checked)
        self.assertNotIn(17, self.r.completed_scans)
        self.assertIsNone(self.summary()["incidents"][0]["ended"])
        with store.transaction(self.path) as db:
            self.assertEqual(tuple(db.execute(
                "SELECT cursor,high,synced FROM scans WHERE source='17'"
            ).fetchone()), (30, 30, 0))

        pages = iter([[], [30], [20, 10]])
        anchors = []

        def restored(method, **args):
            if method == "getChatHistory":
                anchors.append(args["from_message_id"])
                return {"messages": [message(17, mid) for mid in next(pages)]}
            return self.rpc(method, **args)

        self.tg.call.side_effect = restored
        await self.r.scan(17)
        self.assertEqual(anchors, [30, 0, 30])
        self.assertEqual(self.r.completed_scans, {17})
        self.assertFalse(self.r.transient_sources)
        self.assertEqual(self.summary()["incidents"][0]["outcome"], "recovered")
        with store.transaction(self.path) as db:
            self.assertEqual([row[0] for row in db.execute(
                "SELECT mid FROM jobs WHERE source='17' ORDER BY mid"
            )], [20, 30])

    async def test_empty_end_and_single_anchor_are_valid_with_history_proof(self):
        for cid in (17, 18, 19):
            self.pages[cid] = [30]
            await self.r.scan(cid)
        self.pages[17] = []
        await self.r.scan(17)
        self.r.unavailable(18, reason="getChatHistory", code=403)
        await self.r.scan(18)
        self.r.unavailable(19, reason="getChatHistory", code=403)
        pages = iter([[], [30], []])
        self.tg.call.side_effect = lambda method, **args: (
            {"messages": [message(19, mid) for mid in next(pages)]}
            if method == "getChatHistory" else self.rpc(method, **args)
        )
        await self.r.scan(19)
        self.assertEqual(self.r.completed_scans, {17, 18, 19})
        self.assertFalse(self.r.transient_sources)
        self.assertTrue(all(row["outcome"] == "recovered" for row in self.summary()["incidents"]))

    async def test_head_with_older_messages_keeps_them_if_second_page_is_empty(self):
        self.pages[17] = [30]
        await self.r.scan(17)
        self.r.unavailable(17, reason="getChatHistory", code=403)
        pages = iter([[], [30, 20, 10], []])
        self.tg.call.side_effect = lambda method, **args: (
            {"messages": [message(17, mid) for mid in next(pages)]}
            if method == "getChatHistory" else self.rpc(method, **args)
        )
        await self.r.scan(17)
        self.assertIn(17, self.r.completed_scans)
        with store.transaction(self.path) as db:
            self.assertEqual([row[0] for row in db.execute(
                "SELECT mid FROM jobs WHERE source='17' ORDER BY mid"
            )], [20, 30])

    async def test_overlapping_head_and_cursor_process_one_album_in_order(self):
        self.pages[17] = [30]
        await self.r.scan(17)
        self.r.unavailable(17, reason="getChatHistory", code=403)
        album = [dict(message(17, mid), media_album_id="7") for mid in (20, 19)]
        page = [message(17, 30), *album, message(17, 10)]
        pages = iter([[], page, page])
        self.tg.call.side_effect = lambda method, **args: (
            {"messages": next(pages)} if method == "getChatHistory" else self.rpc(method, **args)
        )
        with patch("news_hub.reader.albums.groups", wraps=albums.groups) as groups:
            await self.r.scan(17)
        self.assertEqual([m["id"] for m in groups.call_args.args[0]], [20, 19, 10])
        with store.transaction(self.path) as db:
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT part,mid FROM album_parts WHERE source='17' ORDER BY part"
            )], [(19, 20), (20, 20)])
            self.assertEqual([row[0] for row in db.execute(
                "SELECT mid FROM jobs WHERE source='17' ORDER BY mid"
            )], [20, 30])

    async def test_affected_excludes_stale_ratings_and_restores_valid_reposts(self):
        for cid in (17, 18):
            await self.r.scan(cid)
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO ratings SELECT source,mid,'like',revision FROM posts")
            db.execute("INSERT INTO origin_links VALUES('17',30,30,'18',30,30)")
            self.assertEqual(source_health.affected(db, "17"), 0)
            db.execute("INSERT INTO stale_examples VALUES('18',30,30)")
            self.assertEqual(source_health.affected(db, "17"), 1)
            self.assertEqual(source_health.affected(db, "18"), 0)
            self.assertEqual([r["source"] for r in pilot.examples(db, True, 0, True)], ["17"])
        self.r.revoke(17)
        self.assertEqual(self.summary()["incidents"][0]["affected"], 1)

    async def test_adjustments_count_only_unlabelled_rows_once(self):
        await self.r.scan(17)
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO posts VALUES('17',40,40,'',40,1)")
            db.execute("INSERT INTO ratings VALUES('17',30,'like',30)")
            for mid in (30, 40):
                db.execute("INSERT INTO corrections VALUES('17',?,?,'tech')", (mid, mid))
                db.execute("INSERT INTO ad_exceptions VALUES('17',?,?)", (mid, mid))
        self.r.unavailable(17, reason="getChat", code=403)
        report = self.summary()
        self.assertEqual((report["affected"], report["adjustments"]), (1, 1))
        await self.r.scan(17)
        self.assertEqual(self.summary()["adjustments"], 0)
