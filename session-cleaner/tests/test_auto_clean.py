"""auto_clean.py 核心安全边界单元测试。"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import auto_clean  # noqa: E402


class TestAutoCleanBoundaries(unittest.TestCase):
    def test_ui_deletable_agents_excluded_from_auto_session_delete(self):
        # 界面有删除能力的 Agent 绝不能在自动删除存活会话白名单里
        for ui_agent in ("antigravity", "workbuddy", "t3code", "doubao", "grok"):
            self.assertNotIn(ui_agent, auto_clean.AUTO_DELETE_SESSION_AGENTS)
        for cli_agent in ("antigravity_cli", "zcode", "cursor", "claude", "codex"):
            self.assertIn(cli_agent, auto_clean.AUTO_DELETE_SESSION_AGENTS)

    def test_fail_closed_when_context_sync_fails(self):
        with patch.object(auto_clean, "trigger_context_sync", side_effect=RuntimeError("hub offline")):
            with self.assertRaises(RuntimeError) as ctx:
                auto_clean.run_clean(dry_run=False, skip_sync=False)
            self.assertIn("hub offline", str(ctx.exception))

    def test_render_markdown_summary(self):
        sample = {
            "dry_run": False,
            "sync": {"summary": "收集到 2 个会话", "watermark": "2026-12-04 11:16:00", "elapsed_sec": 6.1},
            "claude_config": {"removed": 1},
            "totals": {
                "residues_cleaned": 5,
                "sessions_deleted": 3,
                "bytes_freed": 2048,
                "skipped_agents": ["T3 Code（需先退出 T3 Code）"],
            },
            "agents": [
                {
                    "key": "claude",
                    "name": "Claude Code",
                    "residues_cleaned": 5,
                    "sessions_deleted": 3,
                    "bytes_freed": 2048,
                    "skipped_reasons": [],
                    "failed": 0,
                }
            ],
        }
        md = auto_clean.render_markdown(sample)
        self.assertIn("2026-12-04 11:16:00", md)
        self.assertIn("Claude Code", md)
        self.assertIn("2.0 KB", md)
        self.assertIn("T3 Code", md)

    def test_render_markdown_includes_organize_failure_alert(self):
        sample = {
            "dry_run": False,
            "sync": {"summary": "收集完成", "watermark": "2026-12-04 11:30:00"},
            "organize_alert": {"run_id": 999, "state": "failed", "error": "rate limit"},
            "claude_config": {"status": "skipped", "removed": 0},
            "totals": {
                "installed_agents": 2,
                "residues_cleaned": 0,
                "sessions_deleted": 0,
                "bytes_freed": 0,
                "skipped_agents": [],
            },
            "agents": [],
        }
        md = auto_clean.render_markdown(sample)
        self.assertIn("999", md)
        self.assertIn("rate limit", md)
        self.assertIn("补发重整", md)


if __name__ == "__main__":
    unittest.main()
