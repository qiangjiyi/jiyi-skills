"""auto_clean.py 核心安全边界单元测试。"""
import json
import os
import sqlite3
import tempfile
import sys
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import agent_delete  # noqa: E402
import auto_clean  # noqa: E402
import residue  # noqa: E402


class TestAutoCleanBoundaries(unittest.TestCase):
    def test_ui_deletable_agents_excluded_from_auto_session_delete(self):
        # 界面有删除能力的 Agent 绝不能在自动删除存活会话白名单里
        for ui_agent in ("workbuddy", "t3code", "doubao", "grok"):
            self.assertNotIn(ui_agent, auto_clean.AUTO_DELETE_SESSION_AGENTS)
        for cli_agent in ("antigravity", "antigravity_cli", "zcode", "cursor", "claude", "codex"):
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
                    "live": {"read_ok": True, "live_count": 3, "live_size": 1024,
                             "live_breakdown": [{"label": "桌面", "count": 3}]},
                    "residue_details": {"数据库行": 5},
                    "session_titles": ["无头 <测试>"],
                },
                {
                    "key": "t3code", "name": "T3 Code", "residues_cleaned": 0,
                    "sessions_deleted": 0, "bytes_freed": 0, "skipped_reasons": [], "failed": 0,
                    "live": {"read_ok": True, "live_count": 2, "live_size": 0},
                },
            ],
        }
        md = auto_clean.render_markdown(sample)
        self.assertIn("2026-12-04 11:16:00", md)
        self.assertIn("Claude Code", md)
        self.assertIn("2.0 KB", md)
        self.assertIn("| T3 Code | 2 | 0 B | 0 | 0 |", md)
        self.assertIn("3（桌面 3）", md)
        self.assertIn("数据库行 5 条", md)
        self.assertIn("会话共 3 个", md)
        self.assertIn("Claude 全局配置 **1** 条", md)
        self.assertIn("清理后存活会话", md)
        self.assertIn("本机 `statev2.sqlite`", md)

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


class TestContextSync(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = home / "hub.db"
        cli = home / "agent-autoloop"
        cli.touch()
        stack.enter_context(patch.object(auto_clean, "HUB_DB", self.db))
        stack.enter_context(patch.object(auto_clean, "AUTOLOOP_BIN", cli))
        stack.enter_context(patch.object(auto_clean, "read_watermark", return_value="fixture"))
        stack.enter_context(patch.object(auto_clean.subprocess, "run", return_value=SimpleNamespace(
            returncode=0, stdout="排上了：第 10 轮。", stderr="")))
        stack.enter_context(patch.dict(os.environ, {"CONTEXT_ORGANIZE_WAIT_SEC": "8",
                                                    "CONTEXT_ORGANIZE_GRACE_SEC": "15"}))
        self.now = 0
        stack.enter_context(patch.object(auto_clean.time, "monotonic", side_effect=lambda: self.now))
        stack.enter_context(patch.object(auto_clean.time, "sleep", side_effect=self.advance))
        self.on_sleep = lambda: None
        with closing(sqlite3.connect(self.db)) as con, con:
            con.executescript("""
                CREATE TABLE run_data (id TEXT, rule TEXT, state TEXT, summary TEXT, error TEXT,
                                       created_at TEXT, finished_at TEXT);
                CREATE VIEW runs AS SELECT * FROM run_data;
                CREATE TABLE run_events (run_id TEXT, event_id TEXT);
                CREATE TABLE events (id TEXT, type TEXT, received_at TEXT);
            """)
            con.executemany("INSERT INTO run_data VALUES (?, ?, ?, ?, NULL, ?, ?)", [
                ("10", auto_clean.COLLECT_RULE, "done", "收集完成", "start", "finish"),
                ("100", auto_clean.COLLECT_RULE, "cancelled", "其他收集", "start", "other"),
                ("9", auto_clean.ORGANIZE_RULE, "done", "上轮已完成", "old", None),
                ("999", auto_clean.ORGANIZE_RULE, "failed", "不相关", "later", None),
            ])
            con.executemany("INSERT INTO events VALUES (?, 'context.collected', ?)",
                            [("old-event", "old"), ("other-event", "other")])
            con.executemany("INSERT INTO run_events VALUES (?, ?)",
                            [("9", "old-event"), ("999", "other-event")])

    def advance(self, seconds):
        self.now += seconds
        self.on_sleep()

    def add_organize(self, state):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO events VALUES ('current-event', 'context.collected', 'finish')")
            con.execute("INSERT INTO run_events VALUES ('11', 'current-event')")
            con.execute("INSERT INTO run_data VALUES ('11', ?, ?, NULL, NULL, 'finish', NULL)",
                        (auto_clean.ORGANIZE_RULE, state))

    def test_waits_for_correlated_organize_success(self):
        self.add_organize("claimed")

        def finish():
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute("UPDATE run_data SET state='done' WHERE id='11'")

        self.on_sleep = finish
        report = auto_clean.trigger_context_sync()
        self.assertEqual(report["run_id"], 10)
        self.assertEqual(self.now, 2)
        self.assertNotIn("organize_skip_reason", report)

    def test_organize_failure_unknown_and_timeout_protect_agy(self):
        for state, reason, elapsed in (("failed", "失败", 0), ("cancelled", "失败", 0),
                                       ("unknown", "状态不明", 0), ("claimed", "超时", 8)):
            with self.subTest(state=state):
                with closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("DELETE FROM run_data WHERE id='11'")
                    con.execute("DELETE FROM run_events WHERE run_id='11'")
                    con.execute("DELETE FROM events WHERE id='current-event'")
                self.now = 0
                self.add_organize(state)
                report = auto_clean.trigger_context_sync()
                self.assertTrue(report["ok"])
                self.assertIn(reason, report["organize_skip_reason"])
                self.assertEqual(self.now, elapsed)

    def test_no_correlated_organize_continues_after_grace(self):
        with patch.dict(os.environ, {"CONTEXT_ORGANIZE_WAIT_SEC": "900"}):
            report = auto_clean.trigger_context_sync()
        self.assertNotIn("organize_skip_reason", report)
        self.assertEqual(self.now, 15)

    def test_old_organize_and_delayed_current_run_are_both_awaited(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE run_data SET state='claimed' WHERE id='9'")

        def advance_runs():
            if self.now == 2:
                self.add_organize("queued")
            with closing(sqlite3.connect(self.db)) as con, con:
                if self.now == 4:
                    con.execute("UPDATE run_data SET state='done' WHERE id='11'")
                if self.now == 6:
                    con.execute("UPDATE run_data SET state='done' WHERE id='9'")

        self.on_sleep = advance_runs
        with patch.dict(os.environ, {"CONTEXT_ORGANIZE_GRACE_SEC": "3"}):
            report = auto_clean.trigger_context_sync()
        self.assertNotIn("organize_skip_reason", report)
        self.assertEqual(self.now, 6)

    def test_old_organize_without_current_run_only_waits_for_grace(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE run_data SET state='claimed' WHERE id='9'")
        with patch.dict(os.environ, {"CONTEXT_ORGANIZE_WAIT_SEC": "900"}):
            report = auto_clean.trigger_context_sync()
        self.assertIn("上一轮", report["organize_skip_reason"])
        self.assertEqual(self.now, 15)

    def test_custom_grace_without_organize(self):
        with patch.dict(os.environ, {"CONTEXT_ORGANIZE_GRACE_SEC": "3"}):
            report = auto_clean.trigger_context_sync()
        self.assertNotIn("organize_skip_reason", report)
        self.assertEqual(self.now, 3)

    def test_organize_database_failure_is_conservative(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DROP TABLE run_events")
        self.assertIn("状态不明", auto_clean.trigger_context_sync()["organize_skip_reason"])


class TestCleanupReport(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(auto_clean, "check_organize_health", return_value=None))
        self.sync = stack.enter_context(patch.object(auto_clean, "trigger_context_sync", return_value={"ok": True}))
        self.ps = stack.enter_context(patch.object(auto_clean.agent_registry, "_ps_table", return_value={}))
        stack.enter_context(patch.object(auto_clean.time, "time", return_value=2000))
        stack.enter_context(patch.object(auto_clean, "HOME", self.home))
        stack.enter_context(patch.object(auto_clean, "CONTEXT_STATE", self.home / "context_state.json"))
        self.guards = stack.enter_context(patch.object(auto_clean.guard, "record"))
        stack.enter_context(patch.object(auto_clean.guard, "check", return_value={"ok": True}))
        self.agents = {"zcode"}
        stack.enter_context(patch.object(auto_clean.agent_registry, "is_installed",
                                        side_effect=lambda spec: spec.key in self.agents))
        self.collect = stack.enter_context(patch.object(residue, "collect_agent", return_value=residue.empty_collect()))
        self.clean = stack.enter_context(patch.object(residue, "clean_agent"))
        self.delete = stack.enter_context(patch.object(residue, "delete_cli_session"))

    def fixture_items(self):
        entries = []
        for name in ("good", "failed"):
            path = self.home / name
            path.write_bytes(b"test bytes")
            entries.append(residue.make("zcode", name, "satellite", name, 99, True, residue.path_target(path)))
        self.collect.return_value = {**residue.empty_collect(), "residues": entries,
                                     "cli_sessions": [{"id": "old", "mtime": 100, "size": 12}]}
        return entries

    def test_legacy_and_current_result_counts(self):
        entries = self.fixture_items()
        failed = [{"rid": entries[1]["rid"], "error": "OSError"}]
        for legacy, failures, expected_bytes, expected_sessions in (
            (True, [], 2 * 99 + 12, 1),
            (True, failed, 99, 0),
            (False, [], 20 + 7, 1),
            (False, failed, 10 + 3, 0),
        ):
            with self.subTest(legacy=legacy, failures=failures):
                self.clean.return_value = {"cleaned": 1 if failures else 2, "failed": failures}
                self.delete.return_value = {"cleaned": 0 if failures else 1, "failed": failures}
                if not legacy:
                    self.clean.return_value["freed"] = 10 if failures else 20
                    self.delete.return_value["freed"] = 3 if failures else 7
                report = auto_clean.run_clean()
                totals = report["totals"]
                self.assertEqual(totals["residues_cleaned"], self.clean.return_value["cleaned"])
                self.assertEqual(totals["sessions_deleted"], expected_sessions)
                self.assertEqual(totals["bytes_freed"], expected_bytes)
                self.assertIn("ZCode", auto_clean.render_markdown(report))

    def test_rm_and_trash_measure_only_successful_file_removals(self):
        for mode in ("rm", "trash"):
            with self.subTest(mode=mode):
                entries = self.fixture_items()
                # 同一路径重复出现，以及其余路径的操作失败。
                items = [entries[0], entries[1], entries[0]]
                outcomes = []

                def clean(_key, _items, mode):
                    result = residue.make_result()
                    residue.clean_path_residues(items, mode, result)
                    outcomes.append(result)
                    return result

                def remove(path):
                    if path.name == "failed":
                        raise PermissionError
                    path.unlink()

                self.clean.side_effect = clean
                self.delete.return_value = {"cleaned": 1, "freed": 0, "failed": []}
                primitive = "hard_delete" if mode == "rm" else "move_to_trash"
                with patch.object(agent_delete, primitive, side_effect=remove):
                    report = auto_clean.run_clean(mode=mode)
                self.assertEqual(report["totals"]["residues_cleaned"], 1)
                self.assertEqual(report["totals"]["bytes_freed"], 10)
                self.assertEqual(outcomes[0]["trashed_bytes"], 10 if mode == "trash" else 0)
                self.assertTrue((self.home / "failed").exists())

    def test_successful_path_clean_matches_dry_run_in_both_modes(self):
        for mode in ("rm", "trash"):
            with self.subTest(mode=mode):
                items = self.fixture_items()
                self.collect.return_value["cli_sessions"] = []
                for item in items:
                    item["size"] = Path(item["target"]["path"]).stat().st_size

                def clean(_key, candidates, mode):
                    result = residue.make_result()
                    residue.clean_path_residues(candidates, mode, result)
                    return result

                self.clean.side_effect = clean
                preview = auto_clean.run_clean(dry_run=True)
                with patch.object(agent_delete, "move_to_trash", side_effect=Path.unlink):
                    actual = auto_clean.run_clean(mode=mode)
                self.assertEqual(actual["totals"], preview["totals"])

    def test_dry_run_and_skip_sync_never_wait(self):
        self.fixture_items()
        self.delete.return_value = {"cleaned": 1, "freed": 12, "failed": []}
        auto_clean.CONTEXT_STATE.write_text(json.dumps({"_since": 1000}))
        with patch.object(auto_clean, "_wait_for_organize") as wait:
            dry = auto_clean.run_clean(dry_run=True)
            self.clean.assert_not_called()
            self.delete.assert_not_called()
            self.assertEqual(dry["totals"]["residues_cleaned"], 2)
            self.assertEqual(dry["totals"]["bytes_freed"], 210)
            auto_clean.run_clean(skip_sync=True)
            wait.assert_not_called()
        self.sync.assert_not_called()
        self.assertEqual(self.ps.call_count, 2)

    def test_skip_sync_watermark_boundary_and_missing_watermark(self):
        self.collect.return_value = {**residue.empty_collect(), "cli_sessions": [
            {"id": "older", "mtime": 900.1, "size": 1},
            {"id": "equal", "mtime": 900.5, "size": 1},
            {"id": "newer", "mtime": 1000, "size": 1},
            {"id": "unknown", "mtime": 0, "size": 1},
        ]}
        self.delete.return_value = {"cleaned": 1, "freed": 1, "failed": []}
        missing = auto_clean.run_clean(skip_sync=True)
        self.delete.assert_not_called()
        self.assertIn("水位线不可读", auto_clean.render_markdown(missing))
        auto_clean.CONTEXT_STATE.write_text(json.dumps({"_since": 900.5}))
        report = auto_clean.run_clean(skip_sync=True)
        self.delete.assert_called_once_with("zcode", "older", mode="rm")
        self.assertIn("3 个会话水位线之后有改动或时间不明", auto_clean.render_markdown(report))

    def test_context_state_path_fallback_and_override(self):
        work = self.home / "tools/work-autoloop/var/context_state.json"
        personal = self.home / "Projects/active/jiyi-autoloop/var/context_state.json"
        with patch.dict(os.environ, {"CONTEXT_STATE_FILE": ""}):
            work.parent.mkdir(parents=True)
            work.touch()
            self.assertEqual(auto_clean._context_state_path(self.home), work)
            personal.parent.mkdir(parents=True)
            personal.touch()
            self.assertEqual(auto_clean._context_state_path(self.home), personal)
        with patch.dict(os.environ, {"CONTEXT_STATE_FILE": str(work)}):
            self.assertEqual(auto_clean._context_state_path(self.home), work)

    def test_recent_organize_session_is_protected_after_success(self):
        self.agents = {"antigravity_cli"}
        self.collect.return_value = {**residue.empty_collect(), "cli_sessions": [
            {"id": "organize", "mtime": 1500, "size": 1},
            {"id": "older", "mtime": 100, "size": 1},
        ]}
        self.delete.return_value = {"cleaned": 1, "freed": 1, "failed": []}
        report = auto_clean.run_clean()
        self.delete.assert_called_once_with("antigravity_cli", "older", mode="rm")
        self.assertIn("1 个 10 分钟内活跃会话已保护", auto_clean.render_markdown(report))

    def test_antigravity_headless_automatic_cleanup_with_app_and_organize_gates(self):
        self.agents = {"antigravity"}
        self.collect.return_value = {
            **residue.empty_collect(), "live_count": 3,
            "cli_sessions": [{"id": "old-cli", "mtime": 100}, {"id": "active-cli", "mtime": 1999}],
        }
        remaining = {**residue.empty_collect(), "live_count": 2}
        self.delete.return_value = {"cleaned": 1, "freed": 10, "failed": []}
        with patch.object(auto_clean.agent_registry, "running_apps", return_value=["Antigravity"]), \
             patch.object(auto_clean, "_detect_agent_activity", return_value=None), \
             patch.object(auto_clean, "_auto_quit_agent_apps", return_value=(True, [])) as quit_app:
            with patch.object(auto_clean, "_is_host_agent", return_value=True):
                protected = auto_clean.run_clean()
            self.assertIn("当前宿主", " ".join(protected["agents"][0]["skipped_reasons"]))
            self.sync.return_value = {"ok": True, "organize_skip_reason": "整理超时"}
            blocked = auto_clean.run_clean()
            self.assertIn("整理超时", " ".join(blocked["agents"][0]["skipped_reasons"]))
            quit_app.assert_not_called()
            self.delete.assert_not_called()
            self.sync.return_value = {"ok": True}
            self.collect.side_effect = [self.collect.return_value, remaining]
            report = auto_clean.run_clean()
        quit_app.assert_called_once_with("antigravity", ["Antigravity"])
        self.delete.assert_called_once_with("antigravity", "old-cli", mode="rm")
        self.assertEqual(report["totals"]["sessions_deleted"], 1)
        self.assertEqual(report["agents"][0]["live"]["live_count"], 2)

    def test_running_chatgpt_with_active_task_skips_and_marks_reason(self):
        self.agents = {"codex"}
        self.collect.return_value = {**residue.empty_collect(), "cli_sessions": [
            {"id": "exec", "mtime": 100, "size": 1, "project_id": None},
        ]}
        # 模拟 ~/.codex/sqlite/codex.db-wal 最近 10 分钟有写入
        wal = self.home / ".codex" / "sqlite" / "codex.db-wal"
        wal.parent.mkdir(parents=True, exist_ok=True)
        wal.write_bytes(b"wal")
        os.utime(wal, (1950, 1950))
        self.delete.side_effect = ValueError
        with patch.object(auto_clean.agent_registry, "running_apps", return_value=["ChatGPT"]), \
             patch.object(auto_clean, "_auto_quit_agent_apps") as auto_quit:
            entry = auto_clean.run_clean()["agents"][0]
        auto_quit.assert_not_called()
        self.delete.assert_not_called()
        self.assertEqual(entry["sessions_deleted"], 0)
        self.assertEqual(entry["failed"], 0)
        self.assertIn("检测到活跃会话/任务，已跳过（ChatGPT）", entry["skipped_reasons"])

    def test_running_non_host_app_without_activity_auto_quits_and_cleans(self):
        self.agents = {"codex"}
        self.collect.return_value = {**residue.empty_collect(), "cli_sessions": [
            {"id": "exec", "mtime": 100, "size": 12, "project_id": None},
        ]}
        self.delete.return_value = {"cleaned": 1, "freed": 12, "failed": []}
        with patch.object(auto_clean.agent_registry, "running_apps", return_value=["ChatGPT"]), \
             patch.object(auto_clean, "_auto_quit_agent_apps", return_value=(True, [])) as auto_quit:
            report = auto_clean.run_clean()
        auto_quit.assert_called_once_with("codex", ["ChatGPT"])
        self.delete.assert_called_once_with("codex", "exec", mode="rm")
        entry = report["agents"][0]
        self.assertEqual(entry["sessions_deleted"], 1)
        self.assertIn("无活跃任务，已自动退出 ChatGPT 并清理", entry["skipped_reasons"])
        self.assertEqual(report["totals"]["skipped_agents"], [])

    def test_running_non_host_app_dry_run_does_not_quit(self):
        self.agents = {"codex"}
        self.collect.return_value = {**residue.empty_collect(), "cli_sessions": [
            {"id": "exec", "mtime": 100, "size": 12, "project_id": None},
        ]}
        with patch.object(auto_clean.agent_registry, "running_apps", return_value=["ChatGPT"]), \
             patch.object(auto_clean, "_auto_quit_agent_apps") as auto_quit:
            report = auto_clean.run_clean(dry_run=True)
        auto_quit.assert_not_called()
        self.delete.assert_not_called()
        entry = report["agents"][0]
        self.assertEqual(entry["sessions_deleted"], 1)
        self.assertIn("无活跃任务，正式执行时将自动退出 ChatGPT 并清理", entry["skipped_reasons"])

    def test_running_non_host_app_quit_failure_skips_conservatively(self):
        self.agents = {"cursor"}
        entries = [residue.make("cursor", "dead", "satellite", "dead", 99, True,
                                residue.path_target(self.home / "dead"))]
        self.collect.return_value = {**residue.empty_collect(), "residues": entries}
        with patch.object(auto_clean.agent_registry, "running_apps", return_value=["Cursor"]), \
             patch.object(auto_clean, "_auto_quit_agent_apps", return_value=(False, ["Cursor"])):
            entry = auto_clean.run_clean()["agents"][0]
        self.clean.assert_not_called()
        self.assertEqual(entry["residues_cleaned"], 0)
        self.assertIn("无活跃任务，自动退出 Cursor 失败，已跳过", entry["skipped_reasons"])

    def test_host_app_is_never_quit_even_without_activity(self):
        self.agents = {"t3code"}
        entries = [residue.make("t3code", "dead", "log", "logs/x.log", 99, True,
                                residue.path_target(self.home / "x.log"))]
        self.collect.return_value = {**residue.empty_collect(), "residues": entries}
        with patch.object(auto_clean.agent_registry, "running_apps", return_value=["T3 Code"]), \
             patch.object(auto_clean.agent_registry, "ancestor_commands",
                          return_value=["/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)"]), \
             patch.object(auto_clean, "_auto_quit_agent_apps") as auto_quit:
            entry = auto_clean.run_clean()["agents"][0]
        auto_quit.assert_not_called()
        self.clean.assert_not_called()
        self.assertIn("当前宿主 T3 Code 运行中，已保护跳过", entry["skipped_reasons"])

    def test_t3code_active_run_in_state_db_prevents_auto_quit(self):
        self.agents = {"t3code"}
        db = self.home / ".t3" / "userdata" / "statev2.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, state TEXT)")
            con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('r1', 'running')")
        os.utime(db, (100, 100))
        entries = [residue.make("t3code", "dead", "log", "logs/x.log", 99, True,
                                residue.path_target(self.home / "x.log"))]
        self.collect.return_value = {**residue.empty_collect(), "residues": entries}
        with patch.object(auto_clean.agent_registry, "running_apps", return_value=["T3 Code"]), \
             patch.object(auto_clean, "_auto_quit_agent_apps") as auto_quit:
            entry = auto_clean.run_clean()["agents"][0]
        auto_quit.assert_not_called()
        self.clean.assert_not_called()
        self.assertIn("检测到活跃会话/任务，已跳过（T3 Code）", entry["skipped_reasons"])

    def test_running_agy_cli_allows_old_sessions_when_organize_ok(self):
        self.agents = {"antigravity_cli"}
        self.collect.return_value = {**residue.empty_collect(), "cli_sessions": [
            {"id": "recent", "mtime": 1500, "size": 5},
            {"id": "stale", "mtime": 100, "size": 20},
        ]}
        self.delete.return_value = {"cleaned": 1, "freed": 20, "failed": []}
        with patch.object(auto_clean.agent_registry, "cli_processes_running", return_value=True):
            report = auto_clean.run_clean()
        self.delete.assert_called_once_with("antigravity_cli", "stale", mode="rm", allow_running=True)
        entry = report["agents"][0]
        self.assertEqual(entry["sessions_deleted"], 1)
        self.assertIn("1 个 10 分钟内活跃会话已保护", entry["skipped_reasons"])

    def test_running_agy_cli_still_blocked_when_organize_failed(self):
        self.agents = {"antigravity_cli"}
        self.sync.return_value["organize_skip_reason"] = "中台整理失败（run=12）"
        self.collect.return_value = {**residue.empty_collect(), "cli_sessions": [
            {"id": "stale", "mtime": 100, "size": 20},
        ]}
        with patch.object(auto_clean.agent_registry, "cli_processes_running", return_value=True):
            entry = auto_clean.run_clean()["agents"][0]
        self.delete.assert_not_called()
        self.assertEqual(entry["sessions_deleted"], 0)
        self.assertTrue(any("中台整理失败" in r for r in entry["skipped_reasons"]))

    def test_cursor_sdk_active_run_prevents_auto_quit(self):
        self.agents = {"cursor"}
        store = self.home / ".cursor" / "projects" / "enc" / "sdk-agent-store" / "ws1"
        store.mkdir(parents=True, exist_ok=True)
        db = store / "index.db"
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE agents (agent_id TEXT, status TEXT, active_run_id TEXT, updated_at INTEGER)")
            con.execute("INSERT INTO agents VALUES ('a1', 'idle', 'run-1', 100)")
        os.utime(db, (100, 100))
        entries = [residue.make("cursor", "dead", "satellite", "dead", 99, True,
                                residue.path_target(self.home / "dead"))]
        self.collect.return_value = {**residue.empty_collect(), "residues": entries}
        with patch.object(auto_clean.agent_registry, "running_apps", return_value=["Cursor"]), \
             patch.object(auto_clean, "_auto_quit_agent_apps") as auto_quit:
            entry = auto_clean.run_clean()["agents"][0]
        auto_quit.assert_not_called()
        self.clean.assert_not_called()
        self.assertIn("检测到活跃会话/任务，已跳过（Cursor）", entry["skipped_reasons"])

    def test_cursor_molten_db_or_wal_write_prevents_auto_quit(self):
        self.agents = {"cursor"}
        db = self.home / "Library" / "Application Support" / "Cursor" / "molten" / "molten-search-index.sqlite"
        db.parent.mkdir(parents=True)
        wal = db.with_name(db.name + "-wal")
        entries = [residue.make("cursor", "dead", "satellite", "dead", 99, True,
                                residue.path_target(self.home / "dead"))]
        self.collect.return_value = {**residue.empty_collect(), "residues": entries}
        for path in (db, wal):
            path.touch()
            os.utime(path, (100, 100))
        self.assertIsNone(auto_clean._detect_agent_activity("cursor", 2000, self.collect.return_value, self.home))
        for path in (db, wal):
            with self.subTest(path=path.name), \
                 patch.object(auto_clean.agent_registry, "running_apps", return_value=["Cursor"]), \
                 patch.object(auto_clean, "_auto_quit_agent_apps") as auto_quit:
                os.utime(path, (1800, 1800))
                entry = auto_clean.run_clean()["agents"][0]
                os.utime(path, (100, 100))
                auto_quit.assert_not_called()
                self.clean.assert_not_called()
                self.assertIn("检测到活跃会话/任务，已跳过（Cursor）", entry["skipped_reasons"])

    def test_agy_cli_delete_allow_running_protects_recent_brain_dir(self):
        import agents_agy_cli

        root = self.home / ".gemini" / "antigravity-cli"
        db = root / "conversation_summaries.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        old_sid = "11111111-1111-4111-8111-111111111111"
        active_sid = "22222222-2222-4222-8222-222222222222"
        with closing(sqlite3.connect(db)) as con, con:
            con.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, workspace_uris TEXT, last_modified_time INTEGER)"
            )
            con.executemany("INSERT INTO conversation_summaries VALUES (?, ?, '', '[]', ?)", [
                (old_sid, "old", 100),
                (active_sid, "active", 100),
            ])
        for sid in (old_sid, active_sid):
            conv = root / "conversations" / f"{sid}.pb"
            conv.parent.mkdir(parents=True, exist_ok=True)
            conv.write_bytes(b"pb")
            os.utime(conv, (100, 100))
            brain_file = root / "brain" / sid / "note.md"
            brain_file.parent.mkdir(parents=True, exist_ok=True)
            brain_file.write_text("hi", encoding="utf-8")
            os.utime(brain_file, (100, 100))
            os.utime(brain_file.parent, (100, 100))
        # 刷新 active_sid 的 brain 目录内文件为最新时间
        os.utime(root / "brain" / active_sid / "note.md", None)

        with patch.object(agents_agy_cli.agent_registry, "cli_processes_running", return_value=True):
            with self.assertRaises(ValueError):
                agents_agy_cli.delete_cli_session(active_sid, "rm", home=self.home, allow_running=True)
            res = agents_agy_cli.delete_cli_session(old_sid, "rm", home=self.home, allow_running=True)
        self.assertEqual(res["failed"], [])
        self.assertFalse((root / "conversations" / f"{old_sid}.pb").exists())
        self.assertTrue((root / "conversations" / f"{active_sid}.pb").exists())

    def test_organize_failure_skips_only_agy(self):
        self.agents.add("antigravity_cli")
        self.fixture_items()
        self.sync.return_value["organize_skip_reason"] = "整理失败"
        self.clean.return_value = {"cleaned": 2, "freed": 20, "failed": []}
        self.delete.return_value = {"cleaned": 1, "freed": 12, "failed": []}
        report = auto_clean.run_clean()
        self.assertEqual(self.clean.call_args.args[0], "zcode")
        self.clean.assert_called_once()
        self.delete.assert_called_once_with("zcode", "old", mode="rm")
        self.assertEqual(report["totals"]["bytes_freed"], 32)
        self.assertIn("整理失败", auto_clean.render_markdown(report))
        self.ps.assert_called_once()

    def test_clean_and_session_exceptions_do_not_abort_other_agents_or_sessions(self):
        self.agents.add("cursor")
        self.fixture_items()
        self.collect.return_value["cli_sessions"].append({"id": "other", "mtime": 100, "size": 1})
        self.clean.side_effect = [ValueError, {"cleaned": 2, "freed": 20}]
        self.delete.side_effect = [OSError, *[{"cleaned": 1, "freed": 1}] * 3]
        report = auto_clean.run_clean()
        self.assertEqual(report["totals"]["sessions_deleted"], 3)
        self.assertEqual(report["totals"]["residues_cleaned"], 2)
        self.assertEqual(report["totals"]["bytes_freed"], 23)
        self.assertEqual(report["agents"][0]["failed"], 2)
        self.assertIn("残留清理失败", auto_clean.render_markdown(report))
        self.assertIn("无界面会话删除失败", auto_clean.render_markdown(report))


if __name__ == "__main__":
    unittest.main()
