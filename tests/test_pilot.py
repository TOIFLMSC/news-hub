import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from news_hub import pilot, store
from news_hub.desktop import snapshot
from news_hub.reader import Reader


class Pilot(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite"
        store.migrate(self.path)
        store.migrate(self.path)
        with store.transaction(self.path) as db:
            for s in ("a", "b"):
                store.read_to(db, s, 0)
                db.execute("UPDATE sources SET active=1 WHERE id=?", (s,))
                for n in (1, 2, 3):
                    store.ingest(db, s, n, 10 * n + (s == "b"), "test", 1, kind="channel")

    def score(self, i, item):
        return SimpleNamespace(
            lease=item["lease"],
            score=0.2 if i == 2 else 0.7,
            event="a" * 64 if i in (0, 3) else item["key"],
            model="qwen",
            category="tech",
        )

    def test_topic_split_snapshots_old_feedback_once_and_projects_old_tabs(self):
        with store.transaction(self.path) as db:
            db.execute("DROP TRIGGER clear_broad")
            db.execute("DROP TABLE broad_topics")
            for i, topic in enumerate(("politics", "tech", "games"), 1):
                db.execute("INSERT INTO corrections VALUES('a',?,1,?)", (i, topic))
        store.migrate(self.path)
        with store.transaction(self.path) as db:
            for i, topic in enumerate(("military", "it", "tech"), 1):
                db.execute("INSERT INTO corrections VALUES('b',?,1,?)", (i, topic))
        store.migrate(self.path)
        with store.transaction(self.path) as db:
            self.assertEqual([r["broad"] for r in pilot.examples(db, True, 0)], [1, 1, 0, 0, 0, 0])
            counts = {}
            legacy = [k for k in pilot.TOPICS if k not in ("it", "military")]
            rows, _ = pilot.page(db, "all", "all", (-1, "", -1), order=legacy, counts=counts)
            self.assertEqual(counts, {"politics": 2, "tech": 3, "games": 1})
            self.assertEqual(len(rows), 6)
            counts = {}
            rows, _ = pilot.page(db, "all", "all", (-1, "", -1), counts=counts)
            self.assertEqual(counts, {"politics": 1, "military": 1, "tech": 2, "it": 1, "games": 1})
            self.assertEqual([r["mid"] for r in rows if r["broadTopic"]], ["1", "2"])
            db.execute("DELETE FROM corrections WHERE source='a' AND mid=1")
            store.ingest(db, "a", 2, 20, "updated", 2, kind="channel")
            self.assertEqual(db.execute("SELECT count(*) FROM broad_topics").fetchone()[0], 0)

    def test_topic_order_groups_before_pagination(self):
        import json

        with store.transaction(self.path) as db:
            for i, item in enumerate(store.claim(db, semantic=True)["items"]):
                score = self.score(i, item)
                score.category = ["tech", "ai", "games", "games", "ai", "games"][i]
                self.assertTrue(pilot.stage(db, score, 1))
            pilot.publish(db, 1, "qwen", 0, 1, 100)
            order = ("games", "tech", *[k for k in pilot.TOPICS if k not in ("tech", "games")])
            after = (-1, "", 0)
            out = []
            for _ in range(7):
                page, cursor = pilot.page(db, "all", "all", after, limit=1, order=order)
                out.extend((r["category"], r["source"], r["mid"]) for r in page)
                if not cursor:
                    break
                after = json.loads(cursor)
            self.assertEqual(
                out,
                [
                    ("games", "a", "2"),
                    ("games", "b", "3"),
                    ("tech", "a", "1"),
                    ("tech", "b", "2"),
                    ("ai", "b", "1"),
                    ("ai", "a", "3"),
                ],
            )
            db.execute("INSERT INTO corrections VALUES('b',2,1,'science')")
            page, _ = pilot.page(db, "all", "science", (-1, "", 0))
            self.assertEqual([i["source"] for i in page], ["a", "b"])
            self.assertEqual([i["manualTopic"] for i in page], [None, "science"])

    def test_corrected_resume_edit_and_delete(self):
        reader = Reader(SimpleNamespace(path=self.path, me=42, call=None, state="ready"))
        with store.transaction(self.path) as db:
            store.bind_owner(db, "42")
            store.read_to(db, "17", 0)
            db.execute("UPDATE sources SET active=1 WHERE id='17'")
            store.ingest(db, "17", 7, 10, "original", 10, kind="channel")
            db.execute("INSERT INTO corrections VALUES('17',7,10,'tech')")
            store.exclude(db, "17")
            store.resume(db, "17")
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE source='17'").fetchone())
            store.ingest(db, "17", 7, 10, "original", 10, kind="channel")
            self.assertEqual(pilot.examples(db, True, 0)[0]["body"], "original")
        reader.active.add(17)
        reader.update(
            {"@type": "updateMessageContent", "chat_id": 17, "message_id": 7, "new_content": {}}
        )
        with store.transaction(self.path) as db:
            self.assertFalse(pilot.examples(db, True, 0))
            store.ingest(db, "17", 7, 10, "updated", 52, kind="channel")
            db.execute("INSERT INTO corrections VALUES('17',7,52,'ai')")
            store.mark(db, "17", 7)
            store.read_to(db, "17", 7)
            self.assertEqual(pilot.examples(db, True, 0)[0]["topic"], "ai")
        reader.purge_deleted(17, [7])
        with store.transaction(self.path) as db:
            self.assertFalse(pilot.examples(db, True, 0))

    def test_promotional_copy_is_hidden_before_scoring_and_edits_reset_flag(self):
        with store.transaction(self.path) as db:
            store.ingest(
                db, "a", 3, 30, "Рекомендую подписаться на канал про технологии.", 2, kind="channel"
            )
            rows = pilot.page(db, "all", "all", (-1, "", 0))[0]
            self.assertEqual(len(rows), 5)
            self.assertIn(("b", "3"), [(r["source"], r["mid"]) for r in rows])
            self.assertTrue(pilot.page(db, "missed", "all", (-1, "", 0))[0][0]["ad"])
            for i, item in enumerate(store.claim(db, semantic=True)["items"]):
                self.assertTrue(pilot.stage(db, self.score(i, item), 1))
            self.assertTrue(pilot.publish(db, 1, "qwen", 0, 1, 200))
            self.assertEqual(pilot.stats(db)["counts"]["ads"], 1)
            store.ingest(
                db,
                "a",
                3,
                30,
                "Новые микросхемы уже доступны.\nПодпишитесь на канал",
                3,
                kind="channel",
            )
            self.assertEqual(len(pilot.page(db, "all", "all", (-1, "", 0))[0]), 6)
            self.assertNotIn("ads", pilot.stats(db)["counts"])

    def test_snapshot_group_pages_read_and_control(self):
        with store.transaction(self.path) as db:
            batch = store.claim(db, semantic=True)["items"]
            self.assertEqual(len({r["key"] for r in batch}), 6)
            for i, item in enumerate(batch):
                score = self.score(i, item)
                self.assertTrue(pilot.stage(db, score, 1))
                self.assertFalse(pilot.stage(db, score, 1))
            self.assertFalse(store.claim(db)["items"])
            self.assertFalse(store.feed(db))
            self.assertTrue(pilot.publish(db, 1, "qwen", 2, 1, 200))
            page, cursor = pilot.page(db, "all", "tech", (-1, "", 0), limit=1)
            self.assertEqual([(i["source"], i["mid"]) for i in page], [("a", "1"), ("b", "2")])
            self.assertTrue(cursor)
            missed = pilot.page(db, "missed", "all", (-1, "", 0))[0]
            self.assertEqual([i["mid"] for i in missed], ["2"])
            store.mark(db, "a", 1)
            self.assertEqual(pilot.page(db, "all", "all", (-1, "", 0))[0][0]["source"], "b")
            store.rate(db, "a", 2, "like")
            self.assertEqual(pilot.stats(db)["days"][0]["misses"], 1)
            store.rate(db, "a", 2, None)
            self.assertEqual(pilot.stats(db)["days"][0]["misses"], 0)
            store.read_to(db, "b", 3)
            self.assertEqual(len(pilot.page(db, "all", "all", (-1, "", 0))[0]), 1)
            self.assertEqual(len(pilot.page(db, "review", "all", (-1, "", 0))[0]), 6)

    def test_changed_profile_and_original_during_run(self):
        with store.transaction(self.path) as db:
            batch = store.claim(db, semantic=True)["items"]
            self.assertTrue(pilot.stage(db, self.score(1, batch[0]), 1))
            store.ingest(db, "a", 1, 10, "new", 2, kind="channel")
            self.assertFalse(db.execute("SELECT 1 FROM staging").fetchone())
            store.rate(db, "a", 3, "style")
            self.assertFalse(pilot.stage(db, self.score(2, batch[1]), 1))
            self.assertFalse(pilot.publish(db, 1, "qwen", 2, 1, 200))
            store.exclude(db, "b")
            self.assertEqual(len(store.claim(db, semantic=True)["items"]), 2)

    async def test_protection_after_exclusion_invalidates_other_predictions(self):
        reader = Reader(SimpleNamespace(path=self.path, me=42, call=None, state="ready"))
        with store.transaction(self.path) as db:
            store.bind_owner(db, "42")
            store.read_to(db, "17", 0)
            store.ingest(db, "17", 54, 100, "text", 10, kind="channel")
            store.rate(db, "17", 54, "like")
            store.exclude(db, "17")
            rows = store.claim(db, semantic=True)["items"]
            for i, item in enumerate(rows):
                pilot.stage(db, self.score(i, item), 2)
            pilot.publish(db, 2, "qwen", 1, 1, 20)
            self.assertTrue(store.feed(db))
        reader.excluded.add(17)
        reader.update({"@type": "updateSupergroup", "supergroup": {
            "id": 17, "is_channel": True, "status": {"@type": "chatMemberStatusMember"},
            "usernames": {"active_usernames": ["public"]},
        }})
        reader.remember({
            "id": 17, "title": "Public", "unread_count": 0,
            "type": {"@type": "chatTypeSupergroup", "supergroup_id": 17, "is_channel": True},
        })
        reader.update(
            {"@type": "updateChatHasProtectedContent", "chat_id": 17, "has_protected_content": True}
        )
        with store.transaction(self.path) as db:
            self.assertFalse(store.feed(db))
            self.assertNotIn(pilot.token("17", 54, 10), pilot.manifest(db))
            self.assertTrue(pilot.config(db)["requested"])
            self.assertEqual(len(pilot.page(db, "all", "all", (-1, "", 0))[0]), 6)

    async def test_permanent_delete_after_exclusion(self):
        reader = Reader(SimpleNamespace(path=self.path, me=42, call=None, state="ready"))
        with store.transaction(self.path) as db:
            store.bind_owner(db, "42")
            store.read_to(db, "17", 0)
            for mid in (54, 56, 58):
                store.ingest(db, "17", mid, 100, "text", 10, kind="channel")
                store.rate(db, "17", mid, "like")
            db.execute("INSERT INTO album_parts VALUES('17',55,56)")
            store.exclude(db, "17")
        reader.excluded.add(17)
        event = {
            "@type": "updateDeleteMessages",
            "chat_id": 17,
            "is_permanent": True,
            "message_ids": [54, 55],
        }
        reader.update(dict(event, from_cache=True))
        with store.transaction(self.path) as db:
            self.assertIn(pilot.token("17", 54, 10), pilot.manifest(db))
        reader.update(dict(event, from_cache=False))
        with store.transaction(self.path) as db:
            self.assertNotIn(pilot.token("17", 54, 10), pilot.manifest(db))
            self.assertNotIn(pilot.token("17", 56, 10), pilot.manifest(db))
            self.assertIn(pilot.token("17", 58, 10), pilot.manifest(db))
            self.assertTrue(pilot.config(db)["requested"])
        self.assertNotIn(17, reader.due)

    async def test_history_beyond_256_missing_chat_and_withdrawal(self):
        reader = Reader(SimpleNamespace(path=self.path, me=42, call=None))
        with store.transaction(self.path) as db:
            store.read_to(db, "17", 0)
            for n in range(257):
                store.ingest(db, "17", n + 1, n, "test", 1, kind="channel")
                store.rate(db, "17", n + 1, "like")
        p = await reader.examples(set(), semantic=True)
        q = await reader.examples(set(), offset=p["next"], semantic=True)
        self.assertEqual(len(p["labels"]) + len(q["labels"]), 257)
        self.assertFalse(q["texts"])
        key = next(iter(q["labels"]))
        from json import dumps

        path = self.path.parent / "examples.json"
        path.write_text(dumps({key: "private"}))
        with patch("news_hub.desktop.request", side_effect=[p, q]) as call:
            examples = snapshot(call, self.path.parent, 258)
        self.assertEqual(examples[0]["body"], "private")
        self.assertEqual(
            snapshot(
                lambda *_: {"labels": {}, "texts": {}, "meta": {}, "next": None},
                self.path.parent,
                259,
            ),
            [],
        )
        self.assertEqual(path.read_text(), "{}")
