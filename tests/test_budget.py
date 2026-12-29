"""Production caps are per UTC month and independent of the test account."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from news_hub import budget, store
from news_hub.vision_meter import DOLLAR, Meter, Paused


class Allowance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "demo.db"
        store.migrate(self.path)
        self.meter = Meter(self.path, create=False)
        self.meter.feed_limit = budget.limit
        self.body = {
            "model": "gpt-6.2-sol",
            "max_output_tokens": 1600,
            "input": [{"content": [{"text": "sample"}]}],
        }

    def test_parallel_reservations_recheck_allowance(self):
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_budget SET cents=5")
        gate = Barrier(2)

        def attempt(n):
            gate.wait(timeout=4)
            try:
                self.meter.reserve("feed", str(n), self.body)
                return "ok"
            except Paused as exc:
                return str(exc)

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(attempt, range(2)), ["ok", "budget"])
        with store.transaction(self.path) as db:
            info = budget.status(db)
            self.assertGreater(info["reserved"], 0.03)
            self.assertEqual(info["spent"], 0)
            db.execute("UPDATE feed_budget SET cents=1")
            self.assertEqual(budget.status(db)["remaining"], 0)
        with self.assertRaisesRegex(Paused, "budget"):
            self.meter.reserve("feed", "third", self.body)

    def test_persist_and_rollover(self):
        with store.transaction(self.path) as db:
            self.assertEqual(budget.limit(db), 40 * DOLLAR)
            db.execute("UPDATE feed_budget SET cents=1234, revision=2")
            db.executemany(
                """INSERT INTO calls(id,kind,month,model,started,frames,reserved,state,cost)
                        VALUES(?,?,?,'test',0,0,?,?,?)""",
                [
                    ("older", "feed", "2001-01", 40 * DOLLAR, "ok", 40 * DOLLAR),
                    ("test", "bench", budget.status(db)["month"], DOLLAR, "ok", DOLLAR),
                    ("uncertain", "feed", budget.status(db)["month"], DOLLAR, "unknown", None),
                    ("known", "feed", budget.status(db)["month"], DOLLAR, "ok", 300000000),
                ],
            )
        store.migrate(self.path)
        with store.transaction(self.path) as db:
            stats = budget.status(db)
            self.assertEqual(stats["cents"], 1234)
            self.assertEqual(stats["revision"], 2)
            self.assertEqual(stats["remaining"], 11.04)
            self.assertEqual(stats["reserved"], 1)
            self.assertEqual(stats["spent"], 0.30)
            db.execute("UPDATE feed_budget SET cents=0")
        self.meter.reserve("bench", "next-test", self.body)
        with self.assertRaisesRegex(Paused, "budget"):
            self.meter.reserve("feed", "stopped", self.body)
