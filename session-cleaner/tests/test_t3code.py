"""T3 Code（agents_t3code）扫描、残留收集、清理与门禁单元测试。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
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
    def test_recursive_orphans_remove_projection_and_satellites(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _seed_t3_home(home)
            db = root / "statev2.sqlite"
            live, nested_live, missing, orphan, nested_orphan = (
                f"thread:subagent:{name}" for name in ("live", "nested-live", "missing", "dead", "nested-dead"))
            ids = {live, nested_live, missing, orphan, nested_orphan}
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("CREATE TABLE orchestration_v2_projection_subagents (thread_id TEXT, child_thread_id TEXT)")
                con.executemany("INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?)",
                                [(LIVE_TID, live), (live, nested_live), (DEL_TID, orphan), (orphan, nested_orphan)])
                con.executemany("INSERT INTO orchestration_v2_projection_threads (thread_id, title) VALUES (?, ?)",
                                [(tid, tid) for tid in ids])
                con.executemany("INSERT INTO provider_session_runtime VALUES (?, 'antigravity', 'stopped')",
                                [(tid,) for tid in ids])
                con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, 'antigravity', 'idle')",
                            (f"native-thread:{ORPHAN_AG_UUID}", nested_orphan))
            files = {}
            for tid in ids:
                norm = tid.replace(":", "-")
                files[tid] = [root / "logs" / "provider" / f"events.{norm}.log",
                              root / "attachments" / f"{norm}-file.txt"]
                for path in files[tid]:
                    path.write_bytes(b"fixture")

            state = agents_t3code.collect(home)
            self.assertEqual(state["cli_sessions"], [])
            self.assertIn({"label": "存活子代理", "count": 2}, state["live_breakdown"])
            self.assertEqual(set(agents_t3code._read_state(root)["orphans"]), {missing, orphan, nested_orphan})
            with mock.patch.object(agent_registry, "require_closed"):
                result = agents_t3code.clean(state["residues"])
            self.assertEqual(result["failed"], [])
            with closing(sqlite3.connect(db)) as con:
                for table in ("orchestration_v2_projection_threads", "provider_session_runtime"):
                    have = {tid for tid, in con.execute(f"SELECT thread_id FROM {table}")}
                    self.assertEqual(have & ids, {live, nested_live})
                self.assertEqual(con.execute(
                    "SELECT * FROM orchestration_v2_projection_subagents").fetchall(),
                    [(LIVE_TID, live), (live, nested_live)])
            self.assertTrue(all(path.exists() for tid in (live, nested_live) for path in files[tid]))
            self.assertTrue(all(not path.exists() for tid in (missing, orphan, nested_orphan) for path in files[tid]))
            acp = root / "providers" / "antigravity" / "hash01" / "antigravity-acp"
            self.assertFalse((acp / "conversations" / f"{ORPHAN_AG_UUID}.db").exists())
            self.assertTrue((acp / "conversations" / f"{LIVE_AG_UUID}.db").exists())

    def test_reattached_subagent_blocks_stale_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _seed_t3_home(home)
            tid = "thread:subagent:reattached"
            with closing(sqlite3.connect(root / "statev2.sqlite")) as con, con:
                con.execute("CREATE TABLE orchestration_v2_projection_subagents (thread_id TEXT, child_thread_id TEXT)")
                con.execute("INSERT INTO orchestration_v2_projection_threads (thread_id) VALUES (?)", (tid,))
            state = agents_t3code.collect(home)
            self.assertTrue(any(item["session_id"] == tid for item in state["residues"]))
            with closing(sqlite3.connect(root / "statev2.sqlite")) as con, con:
                con.execute("INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?)", (LIVE_TID, tid))
            with mock.patch.object(agent_registry, "require_closed"), self.assertRaises(ValueError):
                agents_t3code.clean(state["residues"])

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

    def test_pending_antigravity_id_uses_payload(self):
        for payload, keep_orphan in (
            (json.dumps({"nativeThreadRef": {"nativeId": LIVE_AG_UUID.upper()}}), False),
            ('{"nativeThreadRef":', True),
            (json.dumps({"nativeThreadRef": {"nativeId": "not-a-uuid"}}), True),
        ):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as td:
                home = Path(td)
                root = _seed_t3_home(home)
                with closing(sqlite3.connect(root / "statev2.sqlite")) as con, con:
                    con.execute("ALTER TABLE orchestration_v2_projection_provider_threads ADD payload_json TEXT")
                    con.execute("UPDATE orchestration_v2_projection_provider_threads "
                                "SET provider_thread_id='pending%3ARun%3A123', payload_json=? WHERE thread_id=?",
                                (payload, LIVE_TID))
                items = agents_t3code.collect(home)["residues"]
                self.assertFalse(any(LIVE_AG_UUID in item["location"] for item in items))
                with mock.patch.object(agent_registry, "require_closed"):
                    result = agents_t3code.clean(items)
                self.assertEqual(result["failed"], [])
                conv = root / "providers/antigravity/hash01/antigravity-acp/conversations"
                self.assertTrue((conv / f"{LIVE_AG_UUID}.db").exists())
                self.assertEqual((conv / f"{ORPHAN_AG_UUID}.db").exists(), keep_orphan)
                self.assertFalse((root / "logs/server.trace.ndjson.1").exists())

    def test_acp_clean_rechecks_provider_mapping_even_when_thread_ids_are_unchanged(self):
        for payload in (json.dumps({"nativeThreadRef": {"nativeId": ORPHAN_AG_UUID}}), "broken"):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as td:
                home = Path(td)
                root = _seed_t3_home(home)
                items = agents_t3code.collect(home)["residues"]
                with closing(sqlite3.connect(root / "statev2.sqlite")) as con, con:
                    con.execute("ALTER TABLE orchestration_v2_projection_provider_threads ADD payload_json TEXT")
                    con.execute("UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id='pending', payload_json=? "
                                "WHERE thread_id=?", (payload, LIVE_TID))
                with mock.patch.object(agent_registry, "require_closed"):
                    agents_t3code.clean(items)
                conv = root / "providers/antigravity/hash01/antigravity-acp/conversations"
                self.assertTrue((conv / f"{ORPHAN_AG_UUID}.db").exists())

    def test_bad_payload_blocks_acp_cleanup_even_with_legacy_id(self):
        for provider_id in (LIVE_AG_UUID, f"provider:antigravity:native-thread:{LIVE_AG_UUID}"):
            with self.subTest(provider_id=provider_id), tempfile.TemporaryDirectory() as td:
                home = Path(td)
                root = _seed_t3_home(home)
                with closing(sqlite3.connect(root / "statev2.sqlite")) as con, con:
                    con.execute("ALTER TABLE orchestration_v2_projection_provider_threads ADD payload_json TEXT")
                    con.execute("UPDATE orchestration_v2_projection_provider_threads "
                                "SET provider_thread_id=?, payload_json='broken' WHERE thread_id=?",
                                (provider_id, LIVE_TID))
                paths = [item["location"] for item in agents_t3code.collect(home)["residues"]]
                self.assertFalse(any(LIVE_AG_UUID in path for path in paths))
                self.assertFalse(any(ORPHAN_AG_UUID in path for path in paths))

    def test_v2_thread_projections_remove_only_nonlive_rows(self):
        tables = ["orchestration_v2_projection_" + suffix for suffix in (
            "checkpoints", "checkpoint_scopes", "context_handoffs", "messages", "nodes", "plans",
            "provider_sessions", "provider_session_bindings", "provider_turns",
            "run_attempts", "runs", "runtime_requests", "subagents", "turn_items",
            "thread_item_counts", "turn_item_counts",
        )] + ["orchestration_v2_turn_item_positions"]
        with tempfile.TemporaryDirectory() as td, mock.patch.object(agent_registry, "require_closed"):
            home = Path(td)
            root = _seed_t3_home(home)
            db = root / "statev2.sqlite"
            with closing(sqlite3.connect(db)) as con, con:
                for table in tables:
                    con.execute(f"CREATE TABLE {table} (thread_id TEXT, payload BLOB)")
                    con.executemany(f"INSERT INTO {table} VALUES (?, ?)",
                                    [(tid, b"data") for tid in (LIVE_TID, DEL_TID, "missing-thread")])
                con.execute("CREATE TABLE orchestration_v2_projection_metadata (projection_name TEXT)")
                con.execute("INSERT INTO orchestration_v2_projection_metadata VALUES ('global')")
            items = [r for r in agents_t3code.collect(home)["residues"]
                     if r["target"].get("table") in tables]
            self.assertEqual(len(items), 2 * len(tables))
            result = agents_t3code.clean(items + items)
            self.assertEqual(result["failed"], [])
            self.assertEqual(result["cleaned"], len(items))
            self.assertEqual(result["freed"], sum(item["size"] for item in items))
            self.assertEqual(agents_t3code.clean(items)["freed"], 0)
            with closing(sqlite3.connect(db)) as con:
                for table in tables:
                    self.assertEqual(con.execute(f"SELECT * FROM {table}").fetchall(), [(LIVE_TID, b"data")])
                self.assertEqual(con.execute("SELECT * FROM orchestration_v2_projection_metadata").fetchall(),
                                 [("global",)])

    def test_v2_projections_keep_references_to_live_threads(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(agent_registry, "require_closed"):
            home = Path(td)
            root = _seed_t3_home(home)
            db = root / "statev2.sqlite"
            runs = "orchestration_v2_projection_runs"
            subagents = "orchestration_v2_projection_subagents"
            with closing(sqlite3.connect(db)) as con, con:
                con.execute(f"CREATE TABLE {runs} (thread_id TEXT, run_id TEXT)")
                con.execute(f"INSERT INTO {runs} VALUES (?, 'shared'), (?, 'orphan')", (DEL_TID, DEL_TID))
                con.execute("CREATE TABLE orchestration_v2_projection_turn_items (thread_id TEXT, run_id TEXT)")
                con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?, 'shared')", (LIVE_TID,))
                con.execute(f"CREATE TABLE {subagents} (thread_id TEXT, child_thread_id TEXT)")
                con.execute(f"INSERT INTO {subagents} VALUES (?, ?), (?, 'missing')", (DEL_TID, LIVE_TID, DEL_TID))
            items = agents_t3code.collect(home)["residues"]
            self.assertEqual(agents_t3code.clean(items)["failed"], [])
            with closing(sqlite3.connect(db)) as con:
                self.assertEqual(con.execute(f"SELECT * FROM {runs}").fetchall(), [(DEL_TID, "shared")])
                self.assertEqual(con.execute(f"SELECT * FROM {subagents}").fetchall(), [(DEL_TID, LIVE_TID)])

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

    def test_t3_app_gate_matches_only_bundle_executable(self):
        marker = "/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)"
        app = agent_registry.T3CODE
        for command in (marker, marker.replace(" (Beta)", ""), '"' + marker + '" --flag'):
            with self.subTest(command=command):
                self.assertTrue(agent_registry.app_running(app, {123: (1, command)}))
        for command in (f"/bin/zsh -lc {marker}", f"python3 trace {marker}",
                        f"/usr/bin/python3 --path={marker}", "/Applications/T3 Code helper"):
            with self.subTest(command=command):
                self.assertFalse(agent_registry.app_running(app, {123: (1, command)}))

    def test_isolated_t3_acp_does_not_block_standalone_agy_cleanup(self):
        for flags in (
            "--gemini-dir /Users/me/.t3/userdata/providers/antigravity/acp",
            '--gemini-dir="/Users/Me Myself/.t3/userdata/providers/antigravity/acp"',
        ):
            table = {123: (1, f"/Users/me/.local/bin/agy acp {flags}")}
            self.assertFalse(agent_registry.cli_processes_running("antigravity_cli", table))
            table[124] = (1, "agy --gemini-dir /tmp/independent")
            self.assertTrue(agent_registry.cli_processes_running("antigravity_cli", table))
        for command in (
            "agy acp --gemini-dir /tmp/independent --path /Users/me/.t3/userdata/acp",
            "agy --gemini-dir /Users/me/.t3/userdata/acp",
            "agy acp --gemini-dir /Users/me/prefix.t3/userdata/acp",
        ):
            self.assertTrue(agent_registry.cli_processes_running("antigravity_cli", {123: (1, command)}))

    def test_detect_host_recognizes_t3code(self):
        chain = [
            "/usr/bin/python3 scripts/scan.py",
            "/Users/me/.t3/tools/antigravity-acp/darwin-arm64/antigravity acp",
            "/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)",
        ]
        self.assertEqual(agent_registry.detect_host(chain), "t3code")


if __name__ == "__main__":
    unittest.main()
