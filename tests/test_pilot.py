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
