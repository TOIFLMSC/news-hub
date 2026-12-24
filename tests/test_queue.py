import tempfile
import unittest
from pathlib import Path

from news_hub import store
from news_hub.worker import predict


class Pipeline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "news.sqlite3"
        store.migrate(self.path)
        with store.transaction(self.path) as db:
            store.read_to(db, "a", 100)
            for n in range(100, 105):
                store.ingest(db, "a", n, 106 - n, "космос звёзды", 1, kind="channel")

    def test_first_rating_and_exclusion(self):
        with store.transaction(self.path) as db:
            self.assertEqual(store.claim(db)["items"], [])
            store.rate(db, "a", 101, "dislike")
            store.rate(db, "a", 101, "dislike")
            self.assertEqual(store.status(db)["queued"], 3)
            store.rate(db, "a", 101, None)
            self.assertEqual(store.status(db)["sources"], 1)
            store.rate(db, "a", 101, "like")
            batch = store.claim(db)
            self.assertEqual(len(batch["examples"]), 1)
            self.assertEqual(len(batch["items"]), 3)
            self.assertEqual(store.claim(db)["items"], [])
        with store.transaction(self.path) as db:
            for result in predict(batch):
                self.assertTrue(store.finish(db, **result))
                self.assertFalse(store.finish(db, **result))
            self.assertEqual([r["mid"] for r in store.feed(db)], ["104", "103", "102"])
            store.read_to(db, "a", 102)
            store.read_to(db, "a", 99)
            store.mark(db, "a", 103)
            self.assertEqual([r["mid"] for r in store.feed(db)], ["104"])
            store.exclude(db, "a")
            self.assertFalse(store.feed(db))
            self.assertEqual(db.execute("SELECT count(*) FROM ratings").fetchone()[0], 1)

    def test_exclusion_survives_replayed_rating(self):
        with store.transaction(self.path) as db:
            store.rate(db, "a", 101, "like")
            store.exclude(db, "a")
            with self.assertRaises(ValueError):
                store.rate(db, "a", 101, "like")
            self.assertEqual(store.status(db)["sources"], 0)
            self.assertFalse(store.claim(db)["items"])
            store.resume(db, "a")
            self.assertEqual(len(store.claim(db)["items"]), 3)

    def test_changed_profile_refreshes_results_and_revokes_leases(self):
        with store.transaction(self.path) as db:
            store.rate(db, "a", 101, "like")
            first, second, _ = predict(store.claim(db))
            self.assertTrue(store.finish(db, **first))
            store.rate(db, "a", 101, "dislike")
            self.assertFalse(store.finish(db, **second))
            self.assertEqual(len(store.feed(db)), 1)
            new = store.claim(db)
            self.assertEqual(len(new["items"]), 3)
            for item in predict(new):
                self.assertTrue(store.finish(db, **item))
            self.assertFalse(store.feed(db))
            store.rate(db, "a", 101, None)
            self.assertEqual(store.status(db)["queued"], 3)

    def test_lease_retry_and_revocation(self):
        with store.transaction(self.path) as db:
            store.rate(db, "a", 101, "like")
            old = store.claim(db)
            db.execute("UPDATE jobs SET expires=0")
            retry = store.claim(db)
            self.assertEqual(len(retry["items"]), 3)
            for item in predict(old):
                self.assertFalse(store.finish(db, **item))
            store.read_to(db, "a", 102)
            store.ingest(db, "a", 103, 3, "исправлено", 2, kind="channel")
            store.mark(db, "a", 104)
            for item in predict(retry):
                self.assertFalse(store.finish(db, **item))
            job = store.claim(db)
            self.assertEqual(len(job["items"]), 1)
            store.exclude(db, "a")
            self.assertFalse(store.finish(db, **next(predict(job))))

    def test_same_mid_is_scoped_to_one_channel(self):
        with store.transaction(self.path) as db:
            store.read_to(db, "b", 100)
            for mid in range(101, 103):
                store.ingest(db, "b", mid, mid, "космос", 1, kind="channel")
            for source in ("a", "b"):
                store.rate(db, source, 101, "like")
            for result in predict(store.claim(db)):
                self.assertTrue(store.finish(db, **result))
            store.mark(db, "a", 102)
            store.exclude(db, "a")
            self.assertEqual([(p["source"], p["mid"]) for p in store.feed(db)], [("b", "102")])
            store.read_to(db, "a", 104)
            self.assertEqual(len(store.feed(db)), 1)

    def test_unknown_status_and_private_messages(self):
        with store.transaction(self.path) as db:
            with self.assertRaises(ValueError):
                store.ingest(db, "p", 13, 1, "private", 1, kind="private")
            for mid in (100, 101):
                store.ingest(db, "b", mid, 100, "news", 1, kind="channel")
            store.rate(db, "b", 100, "repeat")
            self.assertFalse(store.claim(db)["items"])
            store.read_to(db, "b", 0)
            batch = store.claim(db)
            self.assertFalse(batch["examples"])
            self.assertEqual(len(batch["items"]), 1)
            self.assertEqual(next(predict(batch))["score"], 0.5)
