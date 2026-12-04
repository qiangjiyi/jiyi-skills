"""T3 Code（agents_t3code）扫描、残留收集、清理与门禁单元测试。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import agent_registry  # noqa: E402
import agents_t3code  # noqa: E402
import residue  # noqa: E402

LIVE_TID = "11111111-1111-1111-1111-111111111111"
LIVE_IMPORT = "import:codex:22222222-2222-2222-2222-222222222222"
DEL_TID = "import:claudeAgent:33333333-3333-3333-3333-333333333333"
LIVE_AG_UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
ORPHAN_AG_UUID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _seed_t3_home(home: Path) -> Path:
    root = home / ".t3" / "userdata"
    root.mkdir(parents=True)
    db = root / "statev2.sqlite"
    con = sqlite3.connect(db)
    con.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE projection_projects (
            project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT, deleted_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT,
            deleted_at TEXT, archived_at TEXT, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_threads (
            provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, provider TEXT, status TEXT
        );
        CREATE TABLE provider_session_runtime (
            thread_id TEXT PRIMARY KEY, provider_name TEXT, status TEXT
        );
        CREATE TABLE orchestration_events (
            sequence INTEGER PRIMARY KEY, aggregate_kind TEXT, stream_id TEXT, event_type TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_command_receipts (
            command_id TEXT PRIMARY KEY, aggregate_kind TEXT, aggregate_id TEXT, command_type TEXT
        );
        CREATE TABLE orchestration_v2_effect_outbox (
            effect_id TEXT PRIMARY KEY, thread_id TEXT, effect_type TEXT
        );
    """)
    proj_dir = home / "demo-project"
    proj_dir.mkdir()
    con.execute("INSERT INTO projection_projects VALUES (?, ?, ?, NULL)",
                ("proj-1", "demo-project", str(proj_dir)))
    # 2 条存活 + 1 条已删除
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, NULL, NULL, ?, ?)",
        (LIVE_TID, "proj-1", "原生存活会话", "2026-11-30T09:00:00Z", "2026-11-30T09:10:00Z"),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, NULL, NULL, ?, ?)",
        (LIVE_IMPORT, "proj-1", "导入存活会话", "2026-11-29T09:00:00Z", "2026-11-29T09:10:00Z"),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, NULL, ?, ?)",
        (DEL_TID, "proj-1", "Deleted thread", "2026-11-30T09:11:00Z",
         "2026-11-28T09:00:00Z", "2026-11-30T09:11:00Z"),
    )
    # provider_threads：存活 antigravity + 已删 claudeAgent
    con.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
        (f"provider-thread:provider:antigravity:native-thread:{LIVE_AG_UUID}",
         LIVE_TID, "antigravity", "idle"),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
        (f"provider-thread:provider:claudeAgent:native-thread:33333333-3333-3333-3333-333333333333",
         DEL_TID, "claudeAgent", "idle"),
    )
    # runtime / events / receipts / outbox
    con.execute("INSERT INTO provider_session_runtime VALUES (?, 'codex', 'stopped')", (LIVE_IMPORT,))
    con.execute("INSERT INTO provider_session_runtime VALUES (?, 'claudeAgent', 'stopped')", (DEL_TID,))
    con.execute("INSERT INTO orchestration_events VALUES (1, 'project', 'proj-1', 'project.created', '{}')")
    con.execute("INSERT INTO orchestration_events VALUES (2, 'thread', ?, 'thread.created', '{}')", (LIVE_TID,))
    con.execute("INSERT INTO orchestration_events VALUES (3, 'thread', ?, 'thread.created', '{}')", (DEL_TID,))
    con.execute("INSERT INTO orchestration_events VALUES (4, 'thread', ?, 'thread.deleted', '{}')", (DEL_TID,))
    con.execute("INSERT INTO orchestration_command_receipts VALUES ('c1', 'thread', ?, 'thread.create')", (LIVE_TID,))
    con.execute("INSERT INTO orchestration_command_receipts VALUES ('c2', 'thread', ?, 'thread.delete')", (DEL_TID,))
    con.execute("INSERT INTO orchestration_v2_effect_outbox VALUES ('e1', ?, 'thread-content.purge')", (DEL_TID,))
    con.commit()
    con.close()

    # 内置隔离 antigravity-acp：1 存活 + 1 孤儿
    acp = root / "providers" / "antigravity" / "hash01" / "antigravity-acp"
    (acp / "conversations").mkdir(parents=True)
    (acp / "brain" / LIVE_AG_UUID).mkdir(parents=True)
    (acp / "brain" / ORPHAN_AG_UUID).mkdir(parents=True)
    (acp / "annotations").mkdir(parents=True)
    (acp / "conversations" / f"{LIVE_AG_UUID}.db").write_bytes(b"live-db")
    (acp / "conversations" / f"{ORPHAN_AG_UUID}.db").write_bytes(b"orphan-db")
    (acp / "conversations" / f"{ORPHAN_AG_UUID}.db-wal").write_bytes(b"orphan-wal")
    (acp / "brain" / LIVE_AG_UUID / "note.md").write_text("keep")
    (acp / "brain" / ORPHAN_AG_UUID / "note.md").write_text("drop")
    (acp / "annotations" / f"{ORPHAN_AG_UUID}.pbtxt").write_text("drop")

    # logs/provider + 轮转 trace 日志
    (root / "logs" / "provider").mkdir(parents=True)
    (root / "logs" / "provider" / f"events.{LIVE_TID}.log").write_text("live-log")
    (root / "logs" / "provider" / f"events.{DEL_TID.replace(':', '-')}.log").write_text("del-log")
    (root / "logs" / "server.trace.ndjson").write_text("active-trace")
    (root / "logs" / "server.trace.ndjson.1").write_text("rotated-trace-1")

    # attachments：1 存活 + 1 已删
    (root / "attachments").mkdir(parents=True)
    (root / "attachments" / f"{LIVE_TID}-att1.png").write_bytes(b"keep-png")
    (root / "attachments" / f"{DEL_TID.replace(':', '-')}-att2.txt").write_bytes(b"drop-txt")

    # 记忆与配置文件（绝不可碰）
    (root / "settings.json").write_text('{"theme":"dark"}')
    return root


class TestT3Code(unittest.TestCase):
    def test_scan_and_collect(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _seed_t3_home(home)

            scanned = agents_t3code.scan(root)
            self.assertEqual(scanned["key"], "t3code")
            self.assertEqual(scanned["session_count"], 2)
            self.assertEqual(scanned["project_count"], 1)

            got = residue.collect_agent("t3code", home)
            self.assertTrue(got["read_ok"])
            self.assertEqual(got["live_count"], 2)
            self.assertEqual(
                got["live_breakdown"],
                [{"label": "原生会话", "count": 1}, {"label": "导入会话", "count": 1}],
            )
            rids = {r["location"] for r in got["residues"]}
            # 6 张表的已删会话行
            for tbl in (
                "orchestration_v2_projection_threads",
                "provider_session_runtime",
                "orchestration_v2_projection_provider_threads",
                "orchestration_events",
                "orchestration_command_receipts",
                "orchestration_v2_effect_outbox",
            ):
                self.assertIn(f"statev2.sqlite › {tbl}", rids)
            # 内置 antigravity 孤儿（不含存活的 LIVE_AG_UUID）
            self.assertTrue(any(ORPHAN_AG_UUID in loc and loc.endswith(".db") for loc in rids))
            self.assertTrue(any(ORPHAN_AG_UUID in loc and loc.endswith(".db-wal") for loc in rids))
            self.assertTrue(any(f"brain/{ORPHAN_AG_UUID}" in loc for loc in rids))
            self.assertFalse(any(LIVE_AG_UUID in loc for loc in rids))
            # 日志与附件（不含活跃 trace 与存活日志/附件）
            self.assertIn(f"logs/provider/events.{DEL_TID.replace(':', '-')}.log", rids)
            self.assertIn("logs/server.trace.ndjson.1", rids)
            self.assertNotIn("logs/server.trace.ndjson", rids)
            self.assertIn(f"attachments/{DEL_TID.replace(':', '-')}-att2.txt", rids)
            self.assertNotIn(f"attachments/{LIVE_TID}-att1.png", rids)

    def test_clean_removes_residues_and_preserves_live(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _seed_t3_home(home)
            got = agents_t3code.collect(home)
            self.assertGreater(len(got["residues"]), 0)

            with mock.patch.object(agent_registry, "require_closed", return_value=None):
                res = agents_t3code.clean(got["residues"], mode="rm")

            self.assertEqual(res["failed"], [])
            self.assertGreater(res["cleaned"], 0)
            self.assertGreater(res["hard_deleted"], 0)

            # 再次 collect 应当零残留，且存活会话完好
            after = agents_t3code.collect(home)
            self.assertTrue(after["read_ok"])
            self.assertEqual(after["live_count"], 2)
            self.assertEqual(after["residues"], [])

            # 存活文件与配置毫发无伤
            acp = root / "providers" / "antigravity" / "hash01" / "antigravity-acp"
            self.assertTrue((acp / "conversations" / f"{LIVE_AG_UUID}.db").is_file())
            self.assertTrue((acp / "brain" / LIVE_AG_UUID / "note.md").is_file())
            self.assertFalse((acp / "conversations" / f"{ORPHAN_AG_UUID}.db").exists())
            self.assertFalse((acp / "brain" / ORPHAN_AG_UUID).exists())
            self.assertTrue((root / "logs" / "server.trace.ndjson").is_file())
            self.assertFalse((root / "logs" / "server.trace.ndjson.1").exists())
            self.assertTrue((root / "attachments" / f"{LIVE_TID}-att1.png").is_file())
            self.assertTrue((root / "settings.json").is_file())

    def test_clean_blocked_when_running_or_live_changed(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _seed_t3_home(home)
            got = agents_t3code.collect(home)

            # T3 Code 运行中拒绝清理
            with mock.patch.object(agent_registry, "running_apps", return_value=["T3 Code"]):
                with self.assertRaises(ValueError):
                    agents_t3code.clean(got["residues"], mode="rm")

            # 扫描后若存活会话集合发生变化，拒绝清理
            con = sqlite3.connect(root / "statev2.sqlite")
            con.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, NULL, NULL, ?, ?)",
                ("new-live-tid", "proj-1", "新会话", "2026-11-30T09:15:00Z", "2026-11-30T09:15:00Z"),
            )
            con.commit()
            con.close()
            with mock.patch.object(agent_registry, "require_closed", return_value=None):
                with self.assertRaises(ValueError):
                    agents_t3code.clean(got["residues"], mode="rm")

    def test_read_ok_false_when_db_missing_or_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".t3" / "userdata").mkdir(parents=True)
            got = agents_t3code.collect(home)
            self.assertFalse(got["read_ok"])

    def test_detect_host_recognizes_t3code(self):
        chain = [
            "/usr/bin/python3 scripts/scan.py",
            "/Users/me/.t3/tools/antigravity-acp/darwin-arm64/antigravity acp",
            "/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)",
        ]
        self.assertEqual(agent_registry.detect_host(chain), "t3code")


if __name__ == "__main__":
    unittest.main()
