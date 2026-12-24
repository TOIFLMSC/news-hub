import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import adapter


class BackupTest(unittest.TestCase):
    def test_missing_live_data_is_not_a_valid_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            copy = data / "snapshot"
            copy.mkdir()
            with self.assertRaises(FileNotFoundError):
                adapter.snapshot(data, copy)
            with patch.dict("os.environ", PULL_CD_BOOTSTRAP="1"):
                adapter.snapshot(data, copy)
            self.assertIsNone(adapter.verify(copy))
