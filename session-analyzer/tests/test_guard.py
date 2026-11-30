"""guard.py：存活集合读不出即停；存活数下降默认是用户自己删的，不拦也不问。"""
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

    def test_read_failure_blocks_even_with_baseline(self):
        guard.record("codex", 5, self.store)
        result = guard.check("codex", 5, False, self.store)
        self.assertFalse(result["ok"])
        self.assertIn("读不到", result["reason"])

    def test_drop_to_zero_passes_as_user_deleted(self):
        guard.record("codex", 3, self.store)
        result = guard.check("codex", 0, True, self.store)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["reason"])
        self.assertEqual(result["previous_count"], 3)

    def test_any_drop_passes_without_manual_ack(self):
        for previous, count in ((120, 40), (120, 110), (12, 4), (30, 1), (8, 8), (3, 9)):
            with self.subTest(previous=previous, count=count):
                guard.record("codex", previous, self.store)
                result = guard.check("codex", count, True, self.store)
                self.assertTrue(result["ok"])
                self.assertIsNone(result["reason"])
                self.assertEqual(result["previous_count"], previous)

    def test_check_never_writes_the_baseline(self):
        guard.record("codex", 120, self.store)
        guard.check("codex", 0, True, self.store)
        guard.check("codex", 5, False, self.store)
        self.assertEqual(guard._load(self.store), {"codex": 120})

    def test_store_permissions(self):
        guard.record("codex", 1, self.store)
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
