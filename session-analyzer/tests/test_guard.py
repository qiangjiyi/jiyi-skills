"""guard.py：存活集合异常即停。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import guard  # noqa: E402


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "live_counts.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_run_passes(self):
        self.assertTrue(guard.check("codex", 0, True, self.store)["ok"])

    def test_read_failure_blocks(self):
        self.assertFalse(guard.check("codex", 5, False, self.store)["ok"])

    def test_drop_to_zero_blocks(self):
        guard.record("codex", 3, self.store)
        self.assertFalse(guard.check("codex", 0, True, self.store)["ok"])

    def test_sharp_drop_blocks_small_drop_passes(self):
        guard.record("codex", 120, self.store)
        self.assertFalse(guard.check("codex", 40, True, self.store)["ok"])
        self.assertTrue(guard.check("codex", 110, True, self.store)["ok"])
        guard.record("claude", 12, self.store)
        self.assertTrue(guard.check("claude", 4, True, self.store)["ok"])  # 降幅 8 ≤ 10

    def test_store_permissions(self):
        guard.record("codex", 1, self.store)
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
