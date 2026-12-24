"""Exercise the Linux recovery journal in a temporary, unprivileged fixture."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from news_hub import store

if sys.platform == "linux":
    kit = Path(__file__).resolve().parents[1] / "deploy" / "pull-cd"
    sys.path.insert(0, str(kit))
    from controller import Controller

    sys.path.pop(0)


@unittest.skipUnless(sys.platform == "linux", "Linux release controller")
class Recovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cd = cd = Controller(
            {"name": "fixture", "health_url": "http://127.0.0.1:18879/healthz"}
        )
        for field in ("data", "releases", "run", "pending", "predeploy", "state_file"):
            setattr(cd, field, root / getattr(cd, field).name)
        cd.root = root
        cd.adapter = kit.parent / "adapter.py"
        cd.service = Mock(return_value=True)
        cd.healthy = Mock(return_value=True)
        cd.data.mkdir()
        cd.run.mkdir()
        self.db = cd.data / "news.sqlite3"
        store.migrate(self.db)
        self.add_post(1)
        cd.snapshot(cd.run / "snapshot")
        self.add_post(2)

    def add_post(self, mid):
        with store.transaction(self.db) as db:
            store.ingest(db, "demo", mid, mid, "sample", 1, kind="channel")

    def records(self):
        with store.transaction(self.db) as db:
            return [r[0] for r in db.execute("SELECT mid FROM posts ORDER BY mid")]

    def test_interruption_before_admission_rolls_back(self):
        cd = self.cd
        cd.save(cd.state(), "switching", live="a" * 40, target="b" * 40)
        cd.poll()
        self.assertEqual(self.records(), [1])
        self.assertEqual(cd.state()["live"], "a" * 40)
        self.assertEqual(cd.state()["rejected"], "b" * 40)
        self.assertEqual(cd.state()["phase"], "idle")
        cd.service.assert_called_with("start")

    def test_failure_after_admission_retains_writes(self):
        cd = self.cd
        cd.save(cd.state(), "admitted", previous="a" * 40, live="b" * 40)
        cd.healthy.return_value = False
        with self.assertRaisesRegex(RuntimeError, "after admission"):
            cd.poll()
        self.assertEqual(self.records(), [1, 2])
        self.assertEqual(cd.state()["phase"], "blocked")
        self.assertEqual(cd.state()["live"], "b" * 40)
        cd.service.assert_called_with("stop")
