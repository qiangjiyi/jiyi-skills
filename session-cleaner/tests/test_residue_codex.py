#!/usr/bin/env python3
"""Codex 新存储回归：全部使用临时 home，不访问真实 App / Agent 数据。"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agent_common
import agent_delete
import agent_registry
import codex_state_db as state
import residue
import residue_codex as collector

LIVE = "11111111-1111-4111-8111-111111111111"
GONE = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
UNTOUCHED_KEYS = ("electron-thread-read-state-v1", "draft-thread-identities-v1")
CATALOG = "44444444-4444-4444-8444-444444444444"
CLOUD = "55555555-5555-4555-8555-555555555555"


class CodexFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.root = self.home / ".codex"
        self.root.mkdir()
        self.state = self.root / state.STATE_NAME
        self.create_db("state_5.sqlite", ["CREATE TABLE threads (id TEXT PRIMARY KEY)"])
        self.sql("state_5.sqlite", "INSERT INTO threads VALUES (?)", (LIVE,))
        self.create_db(state.STATE_NAME, ["CREATE TABLE settings (scope TEXT, key TEXT, value TEXT)"])
        self.initial = {}
        self.add_state_fixtures()
        gate = mock.patch.object(agent_registry, "require_closed")
        self.gate = gate.start()
        self.addCleanup(gate.stop)

    def create_db(self, name, statements):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        try:
            for sql in statements:
                con.execute(sql)
            con.commit()
        finally:
            con.close()

    def sql(self, name, query, args=()):
        con = sqlite3.connect(self.root / name)
        try:
            rows = con.execute(query, args).fetchall()
            con.commit()
            return rows
        finally:
            con.close()

    def setting(self, key, value, scope="app", raw=None):
        text = state.dumps(value) if raw is None else raw
        self.sql(state.STATE_NAME, "INSERT INTO settings VALUES (?, ?, ?)", (scope, key, text))
        self.initial[(scope, key)] = text

    def add_state_fixtures(self):
        values = (True, {"route": "中文", "uuid": OTHER}, "本地 client")
        for (prefix, _), value in zip(state.ROW_PREFIXES.items(), values):
            for tid in (LIVE, GONE):
                self.setting(prefix + tid, value)
        keys = sorted(state.DICT_KEYS) + [prefix + "hash" for prefix in state.DICT_PREFIXES]
        for key in keys:
            self.setting(key, {LIVE: {"text": "存活原文", "projectId": GONE},
                               GONE: {"text": "残留"}, "sentinel": [GONE]})
        self.sql(state.STATE_NAME, "DELETE FROM settings WHERE key = 'thread-descriptions-v1'")
        self.setting("thread-descriptions-v1", {LIVE: "存活标题", GONE: "状态标题", OTHER: "其他标题"})
        for key in sorted(state.LIST_KEYS):
            self.setting(key, [LIVE, GONE, GONE, {"unknown": GONE}, "sentinel"])
        # 键或值不是裸会话 id 的 dict：按各自规则取 id，取不到的条目原样保留。
        self.sql(state.STATE_NAME, "DELETE FROM settings WHERE key IN (?, ?, ?)",
                 ("prompt-history", "thread-user-activity-times-v1", "client-thread-bindings-v1"))
        self.setting("prompt-history", {GONE: ["敏感提示词保持原文"], LIVE: ["存活提示词"]})
        self.setting("thread-user-activity-times-v1", {
            state.dumps(["local", GONE]): 1, state.dumps(["local", LIVE]): 2,
            state.dumps(["remote", GONE]): 3, "坏键": 4})
        self.setting("client-thread-bindings-v1", {
            "client-new-thread:a": GONE, "client-new-thread:b": LIVE, "other:c": GONE})
        for key in UNTOUCHED_KEYS:
            self.setting(key, {GONE: [GONE], "new-conversation": GONE})
        self.setting("codex-writing-block-deleted-thread-v1:" + GONE, True, raw="true ")
        self.setting("unlisted-thread-ids", [GONE], raw='[ "' + GONE + '" ]')
        self.setting("thread-descriptions-v1-unknown", {GONE: "unknown"})
        self.setting("thread-reference-capability:not-a-thread", True)

    def settings(self):
        return {(scope, key): raw for scope, key, raw in self.sql(
            state.STATE_NAME, "SELECT scope, key, value FROM settings")}

    def file(self, name, data=b"fixture\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def no_backup(self, path):
        self.assertEqual(list(path.parent.glob(path.name + ".session-analyzer.bak*")), [])

    def all_bytes(self):
        return {str(path.relative_to(self.home)): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.home.rglob("*") if path.is_file()}


class StateTests(CodexFixture):
    def test_read_only_references(self):
        before = self.all_bytes()
        refs = state.read_references(self.state)
        self.assertEqual(before, self.all_bytes())
        keys = {r["key"] for r in refs}
        self.assertTrue(keys.isdisjoint(UNTOUCHED_KEYS))
        self.assertFalse(any("deleted-thread" in r["key"] for r in refs))
        self.assertNotIn("敏感提示词保持原文", repr(refs))
        by_key = {r["key"]: r for r in refs}
        self.assertEqual(by_key["prompt-history"]["ids"], {GONE, LIVE})
        self.assertEqual(by_key["prompt-history"]["sizes"][GONE],
                         len(state.dumps({GONE: ["敏感提示词保持原文"]}).encode()))
        self.assertEqual(by_key["thread-user-activity-times-v1"]["ids"], {GONE, LIVE})
        self.assertEqual(by_key["client-thread-bindings-v1"]["ids"], {GONE, LIVE})

    def test_three_whitelists_keep_other_values_byte_for_byte(self):
        result = state.prune(self.state, {GONE, LIVE})
        after = self.settings()
        self.assertFalse(result["failed"])
        self.assertGreater(result["removed_total"], 0)
        for (scope, key), raw in self.initial.items():
            if any(key == prefix + GONE for prefix in state.ROW_PREFIXES):
                self.assertNotIn((scope, key), after)
            elif key in state.DICT_KEYS or key.startswith(state.DICT_PREFIXES):
                rule = state.DICT_KEYS.get(key, state._key_tid)
                original = json.loads(raw)
                expected = {k: v for k, v in original.items() if rule(k, v) != GONE}
                self.assertLess(len(expected), len(original))
                self.assertEqual(after[(scope, key)], state.dumps(expected))
            elif key in state.LIST_KEYS:
                expected = [value for value in json.loads(raw) if value != GONE]
                self.assertEqual(after[(scope, key)], state.dumps(expected))
            else:
                self.assertEqual(after[(scope, key)], raw)
        self.no_backup(self.state)
        self.gate.assert_called_with("codex")

    def test_unknown_keys_and_deletion_markers_survive(self):
        before = self.settings()
        state.prune(self.state, {GONE, OTHER})
        after = self.settings()
        for pair in before:
            if pair[1] in UNTOUCHED_KEYS or pair[1].startswith("codex-writing-block-"):
                self.assertEqual(after[pair], before[pair])

    def test_noncanonical_and_duplicate_keys_skipped(self):
        bad = {
            "thread-project-assignments": '{ "' + GONE + '": "原文" }',
            "thread-project-membership-host-ids": '{"' + GONE + '":1,"' + GONE + '":2}',
            "thread-descriptions-v1": '{"' + GONE + '":"\\u4e2d"}',
            "heartbeat-thread-permissions-by-id": '{"' + GONE + '":NaN}',
        }
        for key, raw in bad.items():
            self.sql(state.STATE_NAME, "UPDATE settings SET value = ? WHERE key = ?", (raw, key))
        result = state.prune(self.state, {GONE})
        self.assertEqual({r["key"] for r in result["failed"]}, set(bad))
        after = self.settings()
        for key, raw in bad.items():
            self.assertEqual(after[("app", key)], raw)
        self.assertNotIn(("app", "thread-reference-capability:" + GONE), after)

    def test_unknown_shapes_untouched(self):
        for key in state.DICT_KEYS:
            self.sql(state.STATE_NAME, "UPDATE settings SET value = ? WHERE key = ?",
                     (state.dumps([GONE]), key))
        for prefix in state.ROW_PREFIXES:
            self.sql(state.STATE_NAME, "UPDATE settings SET value = 'null' WHERE key = ?",
                     (prefix + GONE,))
        before = self.settings()
        state.prune(self.state, {GONE})
        after = self.settings()
        for pair, raw in before.items():
            if pair[1] in state.DICT_KEYS or pair[1] in {p + GONE for p in state.ROW_PREFIXES}:
                self.assertEqual(after[pair], raw)

    def test_noop_and_repeat_prune_write_nothing(self):
        before = self.state.read_bytes()
        result = state.prune(self.state, {LIVE})
        self.assertEqual(result["removed_total"], 0)
        self.assertEqual(self.state.read_bytes(), before)
        state.prune(self.state, {GONE})
        once = self.state.read_bytes()
        result = state.prune(self.state, {GONE})
        self.assertEqual(result["removed_total"], 0)
        self.assertEqual(self.state.read_bytes(), once)
        self.no_backup(self.state)

    def test_running_app_refuses_without_any_write(self):
        before = self.all_bytes()
        self.gate.side_effect = ValueError("App 仍在运行")
        with self.assertRaises(ValueError):
            state.prune(self.state, {GONE})
        self.assertEqual(self.all_bytes(), before)

    def test_threads_change_rolls_back_state_transaction(self):
        before = self.settings()
        original = state.check_live

        def change_threads(root, live):
            self.sql("state_5.sqlite", "INSERT INTO threads VALUES (?)", (GONE,))
            return original(root, live)

        with mock.patch.object(state, "check_live", side_effect=change_threads):
            with self.assertRaises(ValueError):
                state.prune(self.state, {GONE})
        self.assertEqual(self.settings(), before)
        self.no_backup(self.state)

    def test_sql_failure_rolls_back_all_keys(self):
        self.sql(state.STATE_NAME, """CREATE TRIGGER reject_delete BEFORE DELETE ON settings
                 BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
        before = self.settings()
        with self.assertRaises(sqlite3.Error):
            state.prune(self.state, {GONE})
        self.assertEqual(self.settings(), before)

    def test_scopes(self):
        self.setting("pinned-thread-ids", [GONE, LIVE], scope="second")
        self.setting("pinned-thread-ids", [GONE], scope=None)
        state.prune(self.state, {GONE})
        self.assertEqual(json.loads(self.settings()[("second", "pinned-thread-ids")]), [LIVE])
        self.assertEqual(json.loads(self.settings()[(None, "pinned-thread-ids")]), [])



class CollectorTests(CodexFixture):
    def setUp(self):
        super().setUp()
        self.add_files()
        self.add_databases()

    def add_files(self):
        self.live_files = []
        self.gone_files = []
        for tid, files in ((LIVE, self.live_files), (GONE, self.gone_files)):
            for name in (
                f"sessions/2026/11/27/rollout-2026-11-27T09-00-00-{tid}.jsonl",
                f"archived_sessions/rollout-2026-10-01T09-00-00-{tid}.jsonl",
                f"shell_snapshots/{tid}.123456789.sh",
                f"thread-writer-locks/{tid}.lock",
                f"visualizations/2026/11/27/{tid}/output.html",
            ):
                files.append(self.file(name, (tid + "\n").encode()))
        self.file("memory/MEMORY.md", b"user memory")
        self.file("sessions/not-a-rollout.jsonl", GONE.encode())
        self.file(f"shell_snapshots/{GONE}.unknown.sh", b"unknown format")
        self.index = self.file("session_index.jsonl", (
            json.dumps({"id": LIVE, "thread_name": "存活索引标题"}, ensure_ascii=False) + "\r\n" +
            json.dumps({"id": GONE, "thread_name": "索引优先标题"}, ensure_ascii=False) + "\n" +
            json.dumps({"id": GONE, "thread_name": "重复行"}, ensure_ascii=False) + "\n"
        ).encode() + b"invalid \xff\n[]\n42\n{\"id\":[]}\n")

    def add_databases(self):
        for name, tables in collector.DB_TABLES.items():
            statements = []
            for table in tables:
                host = ", host_id TEXT" if name == "sqlite/codex.db" else ""
                if table == "thread_turn_summaries":
                    host = ", host_key TEXT"
                title = ", display_title TEXT" if table == "local_thread_catalog" else ""
                statements.append(f"CREATE TABLE {table} (thread_id TEXT, body TEXT{host}{title})")
            self.create_db(name, statements)
            for table in tables:
                for tid in (LIVE, GONE):
                    values = [tid, "日志正文里提到 " + GONE]
                    if name == "sqlite/codex.db":
                        values.append("local")
                    if table == "thread_turn_summaries":
                        values.append("local:host")
                    if table == "local_thread_catalog":
                        values.append("catalog 标题")
                    self.sql(name, f"INSERT INTO {table} VALUES ({','.join('?' for _ in values)})", values)
                if name == "sqlite/codex.db":
                    values = [GONE, "cloud data", "chatgpt:account"]
                    if table == "local_thread_catalog":
                        values.append("cloud title")
                    self.sql(name, f"INSERT INTO {table} VALUES ({','.join('?' for _ in values)})", values)
                if table == "thread_turn_summaries":
                    self.sql(name, f"INSERT INTO {table} VALUES (?, ?, ?)", (GONE, "cloud", "cloud:account"))
        self.sql("sqlite/codex.db", "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?)",
                 (CATALOG, "data", "local", "仅 catalog 标题"))
        self.sql("logs_2.sqlite", "INSERT INTO logs VALUES (?, ?)", (None, GONE))

    def test_collect_is_readonly_and_counts_categories_titles_sizes(self):
        before = self.all_bytes()
        result = collector.collect(self.home)
        self.assertEqual(before, self.all_bytes())
        self.gate.assert_not_called()
        self.assertTrue(result["read_ok"])
        self.assertEqual(result["live_count"], 1)
        self.assertEqual(result["live_breakdown"], [])
        self.assertEqual(result["cli_sessions"], [])
        self.assertEqual(result["live_size"], sum(p.stat().st_size for p in self.live_files[:2]))
        entries = result["residues"]
        self.assertEqual(len(entries), len({r["rid"] for r in entries}))
        self.assertNotIn(LIVE, {r["session_id"] for r in entries})
        self.assertEqual({r["category"] for r in entries},
                         {"ui_state", "db_row", "log", "index", "satellite", "output_dir"})
        for item in entries:
            self.assertGreater(item["size"], 0)
            if item["session_id"] == GONE:
                self.assertEqual(item["title"], "索引优先标题")
            elif item["session_id"] == OTHER:
                self.assertEqual(item["title"], "其他标题")
            elif item["session_id"] == CATALOG:
                self.assertEqual(item["title"], "仅 catalog 标题")
            self.assertEqual(item["reversible"], item["target"]["kind"] == "path")

    def test_clean_all_preserves_live_cloud_report_and_unknown_data(self):
        before_live = {p: p.read_bytes() for p in self.live_files}
        state_before = self.settings()
        index_before = self.index.read_bytes()
        expected_index = b"".join(line for line in index_before.splitlines(keepends=True)
                                  if GONE.encode() not in line)
        data = collector.collect(self.home)
        result = collector.clean(data["residues"], mode="rm")
        self.assertEqual(result["failed"], [])
        self.assertFalse(any(r["report_only"] for r in data["residues"]))
        self.assertEqual(result["cleaned"], len(data["residues"]))
        self.assertGreater(result["hard_deleted"], 0)
        self.assertEqual(result["trashed_bytes"], 0)
        for path, raw in before_live.items():
            self.assertEqual(path.read_bytes(), raw)
        self.assertTrue(all(not path.exists() for path in self.gone_files))
        self.assertEqual(self.index.read_bytes(), expected_index)
        self.no_backup(self.index)
        self.assertEqual((self.root / "memory/MEMORY.md").read_bytes(), b"user memory")
        self.assertTrue((self.root / f"shell_snapshots/{GONE}.unknown.sh").exists())
        for name, tables in collector.DB_TABLES.items():
            self.no_backup(self.root / name)
            for table in tables:
                rows = self.sql(name, f"SELECT * FROM {table}")
                self.assertTrue(any(row[0] == LIVE for row in rows))
                if name == "sqlite/codex.db":
                    self.assertEqual([row[2] for row in rows if row[0] == GONE], ["chatgpt:account"])
                elif table == "thread_turn_summaries":
                    self.assertEqual([row[2] for row in rows if row[0] == GONE], ["cloud:account"])
                else:
                    self.assertFalse(any(row[0] == GONE for row in rows))
        self.assertIn((None, GONE), self.sql("logs_2.sqlite", "SELECT * FROM logs"))
        for pair, raw in state_before.items():
            if pair[1] in UNTOUCHED_KEYS or pair[1].startswith("codex-writing-block-"):
                self.assertEqual(self.settings()[pair], raw)
        self.no_backup(self.state)
        self.assertEqual(collector.collect(self.home)["residues"], [])

    def test_clean_running_app_rejects_before_files_or_backups(self):
        data = collector.collect(self.home)
        before = self.all_bytes()
        self.gate.side_effect = ValueError("App 运行中")
        with self.assertRaises(ValueError):
            collector.clean(data["residues"], "rm")
        self.assertEqual(before, self.all_bytes())

    def test_unreadable_live_set_reports_failure_without_residues(self):
        self.sql("state_5.sqlite", "DROP TABLE threads")
        data = collector.collect(self.home)
        self.assertFalse(data["read_ok"])
        self.assertEqual(data["residues"], [])
        (self.root / "state_5.sqlite").unlink()
        self.assertFalse(collector.collect(self.home)["read_ok"])
        self.assertFalse((self.root / "state_5.sqlite").exists())

    def test_missing_ro_connection_fails_closed(self):
        with mock.patch.object(agent_common, "ro_connect", return_value=None):
            self.assertFalse(collector.collect(self.home)["read_ok"])

    def test_empty_live_table_is_readable(self):
        self.sql("state_5.sqlite", "DELETE FROM threads")
        result = collector.collect(self.home)
        self.assertTrue(result["read_ok"])
        self.assertEqual(result["live_count"], 0)
        self.assertEqual(result["live_size"], 0)

    def test_threads_change_after_collect_rejects_before_writes(self):
        entries = collector.collect(self.home)["residues"]
        self.sql("state_5.sqlite", "INSERT INTO threads VALUES (?)", (GONE,))
        before = self.all_bytes()
        with self.assertRaises(ValueError):
            collector.clean(entries, "rm")
        self.assertEqual(self.all_bytes(), before)

    def test_database_group_rolls_back_when_threads_change(self):
        entries = [r for r in collector.collect(self.home)["residues"]
                   if r["target"]["path"] == str(self.root / "sqlite/codex.db")]
        before = {table: self.sql("sqlite/codex.db", f"SELECT * FROM {table}")
                  for table in collector.DB_TABLES["sqlite/codex.db"]}
        original = collector._table_filter

        def change_threads(con, table):
            self.sql("state_5.sqlite", "INSERT OR IGNORE INTO threads VALUES (?)", (GONE,))
            return original(con, table)

        with mock.patch.object(collector, "_table_filter", side_effect=change_threads):
            with self.assertRaises(ValueError):
                collector.clean(entries, "rm")
        for table, rows in before.items():
            self.assertEqual(self.sql("sqlite/codex.db", f"SELECT * FROM {table}"), rows)

    def test_database_failure_rolls_back_group_and_reports_generic_error(self):
        self.sql("sqlite/codex.db", """CREATE TRIGGER reject_delete BEFORE DELETE ON automation_runs
                 BEGIN SELECT RAISE(ABORT, 'secret data must not be exposed'); END""")
        entries = [r for r in collector.collect(self.home)["residues"]
                   if r["target"]["path"] == str(self.root / "sqlite/codex.db")]
        result = collector.clean(entries, "rm")
        self.assertEqual(result["cleaned"], 0)
        self.assertEqual(result["hard_deleted"], 0)
        self.assertTrue(result["failed"])
        self.assertNotIn("secret", repr(result))
        self.assertEqual(len(self.sql("sqlite/codex.db", "SELECT * FROM local_thread_catalog")), 4)

    def test_index_change_during_cleanup_rejects_replace(self):
        entries = [r for r in collector.collect(self.home)["residues"] if r["category"] == "index"]
        original = collector.tempfile.mkstemp

        def change_threads(*args, **kwargs):
            self.sql("state_5.sqlite", "INSERT INTO threads VALUES (?)", (GONE,))
            return original(*args, **kwargs)

        before = self.index.read_bytes()
        with mock.patch.object(collector.tempfile, "mkstemp", side_effect=change_threads):
            with self.assertRaises(ValueError):
                collector.clean(entries, "rm")
        self.assertEqual(self.index.read_bytes(), before)

    def test_legacy_files_require_new_state_and_strict_24_hours(self):
        old = [self.file(".codex-global-state.json"), self.file("sqlite/codex-dev.db")]
        timestamp = 1800000000
        os.utime(self.state, (timestamp, timestamp))
        for age, expected in ((86401, 2), (86400, 0), (86399, 0), (-1, 0)):
            for path in old:
                os.utime(path, (timestamp - age, timestamp - age))
            entries = collector.collect(self.home)["residues"]
            self.assertEqual(sum(r["category"] == "legacy_file" for r in entries), expected)
        self.state.unlink()
        for path in old:
            os.utime(path, (timestamp - 90000, timestamp - 90000))
        self.assertFalse(any(r["category"] == "legacy_file"
                             for r in collector.collect(self.home)["residues"]))

    def test_legacy_files_use_path_cleaner(self):
        old = [self.file(".codex-global-state.json"), self.file("sqlite/codex-dev.db")]
        timestamp = self.state.stat().st_mtime - 90000
        for path in old:
            os.utime(path, (timestamp, timestamp))
        entries = [r for r in collector.collect(self.home)["residues"] if r["category"] == "legacy_file"]
        self.assertTrue(all(r["reversible"] for r in entries))
        result = collector.clean(entries, "rm")
        self.assertEqual(result["cleaned"], 2)
        self.assertTrue(all(not path.exists() for path in old))

    def test_unknown_tables_columns_and_keys_are_ignored(self):
        self.sql("sqlite/codex.db", "DROP TABLE automation_runs")
        self.sql("sqlite/codex.db", "CREATE TABLE automation_runs (id TEXT)")
        self.sql("sqlite/codex.db", "INSERT INTO automation_runs VALUES (?)", (GONE,))
        self.sql("sqlite/codex.db", "CREATE TABLE unknown_table (thread_id TEXT)")
        self.sql("sqlite/codex.db", "INSERT INTO unknown_table VALUES (?)", (GONE,))
        self.sql(state.STATE_NAME, "ALTER TABLE settings ADD COLUMN unknown TEXT")
        entries = collector.collect(self.home)["residues"]
        self.assertFalse(any(r["category"] == "ui_state" for r in entries))
        self.assertFalse(any(r["target"].get("table") in ("automation_runs", "unknown_table") for r in entries))
        collector.clean(entries, "rm")
        self.assertEqual(self.sql("sqlite/codex.db", "SELECT * FROM automation_runs"), [(GONE,)])
        self.assertEqual(self.sql("sqlite/codex.db", "SELECT * FROM unknown_table"), [(GONE,)])

    def test_symlink_targets_are_not_collected(self):
        outside = self.home / "outside"
        outside.mkdir()
        external = outside / f"rollout-time-{GONE}.jsonl"
        external.write_bytes(b"must remain")
        link = self.root / "sessions" / external.name
        link.symlink_to(external)
        entries = collector.collect(self.home)["residues"]
        self.assertFalse(any(r["target"]["path"] == str(link) for r in entries))
        collector.clean(entries, "rm")
        self.assertEqual(external.read_bytes(), b"must remain")

    def test_empty_directory_cleanup_uses_injected_home(self):
        empty = self.root / "sessions/old/empty"
        empty.mkdir(parents=True)
        entries = collector.collect(self.home)["residues"]
        original = agent_delete.prune_empty_dirs
        roots_seen = []

        def prune(roots, *args, **kwargs):
            roots_seen.extend(roots)
            return original(roots, *args, **kwargs)

        with mock.patch.object(agent_delete, "prune_empty_dirs", side_effect=prune):
            collector.clean(entries, "rm")
        self.assertFalse(empty.exists())
        self.assertTrue(roots_seen)
        for root in roots_seen:
            root.relative_to(self.home)


class CliSessionTests(CodexFixture):
    def setUp(self):
        super().setUp()
        for column in ("source TEXT", "archived INTEGER", "rollout_path TEXT", "cwd TEXT",
                       "title TEXT", "name TEXT", "updated_at INTEGER", "updated_at_ms INTEGER"):
            self.sql("state_5.sqlite", f"ALTER TABLE threads ADD COLUMN {column}")
        self.sql("state_5.sqlite", "UPDATE threads SET source = 'vscode', archived = 0")
        CollectorTests.add_files(self)
        CollectorTests.add_databases(self)
        self.add_thread(GONE, rollout_path=str(self.gone_files[0]))
        self.child_tables = ("thread_dynamic_tools", "thread_attachments", "guardian_review_feedback",
                             "thread_read_receipts")
        for table in self.child_tables:
            foreign = " REFERENCES threads(id) ON DELETE CASCADE" if table != "thread_read_receipts" else ""
            self.sql("state_5.sqlite", f"CREATE TABLE {table} (thread_id TEXT{foreign}, body BLOB)")
            for sid in (LIVE, GONE):
                self.sql("state_5.sqlite", f"INSERT INTO {table} VALUES (?, ?)", (sid, b"\x00\xffkeep"))
        self.sql("state_5.sqlite", "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)")
        for pair in ((GONE, LIVE), (LIVE, GONE), (GONE, GONE), (LIVE, LIVE)):
            self.sql("state_5.sqlite", "INSERT INTO thread_spawn_edges VALUES (?, ?)", pair)
        clock = mock.patch.object(collector.time, "time", return_value=1800000000)
        clock.start()
        self.addCleanup(clock.stop)

    def add_thread(self, sid, **values):
        row = {"id": sid, "source": "exec", "archived": 0, "name": "任务名称\n第二行",
               "title": "原标题", "cwd": "/项目/原样 ", "rollout_path": None,
               "updated_at": 1700000000, "updated_at_ms": 1700000000123}
        row.update(values)
        self.sql("state_5.sqlite", f"INSERT INTO threads ({','.join(row)}) "
                 f"VALUES ({','.join('?' for _ in row)})", tuple(row.values()))

    def test_breakdown_priority_order_and_readonly(self):
        self.add_thread(OTHER, archived=1)
        self.add_thread(CATALOG, source="cli")
        self.add_thread(CLOUD, source="future")
        self.add_thread("archived-app", source="vscode", archived=1)
        self.add_thread("null-source", source=None)
        before = self.all_bytes()
        current = collector.collect(self.home)
        self.assertEqual(current["live_breakdown"], [
            {"label": "App 侧栏", "count": 1}, {"label": "终端", "count": 1},
            {"label": "命令行任务", "count": 1}, {"label": "其他", "count": 2},
            {"label": "已归档", "count": 2},
        ])
        self.assertEqual(sum(item["count"] for item in current["live_breakdown"]), current["live_count"])
        self.assertEqual([item["id"] for item in current["cli_sessions"]], [GONE])
        self.assertEqual(self.all_bytes(), before)
        self.gate.assert_not_called()

    def test_cli_fields_sorting_title_and_seconds_fallback(self):
        self.add_thread(OTHER, name="", title="标题" * 50 + "\n忽略", updated_at_ms=None,
                        updated_at=1700000001)
        self.add_thread(CATALOG, name=None, title="标题首行\r忽略", updated_at_ms=0)
        self.add_thread(CLOUD, name=None, title=None)
        current = collector.collect(self.home)
        self.assertEqual(current["live_breakdown"], [
            {"label": "App 侧栏", "count": 1}, {"label": "命令行任务", "count": 4}])
        sessions = current["cli_sessions"]
        self.assertEqual([item["id"] for item in sessions], [OTHER, GONE, CLOUD, CATALOG])
        self.assertEqual(sessions[0]["title"], ("标题" * 50)[:80])
        self.assertEqual(sessions[1], {
            "id": GONE, "title": "任务名称", "cwd": "/项目/原样 ", "mtime": 1700000000.123,
            "size": self.gone_files[0].stat().st_size, "project_id": None})
        self.assertEqual(sessions[2]["title"], "")
        self.assertEqual(sessions[3]["title"], "标题首行")
        self.assertEqual(sessions[3]["mtime"], 0)
        self.sql("state_5.sqlite", "ALTER TABLE threads DROP COLUMN updated_at_ms")
        sessions = {item["id"]: item for item in collector.collect(self.home)["cli_sessions"]}
        self.assertEqual(sessions[GONE]["mtime"], 1700000000)

    def add_hidden_columns(self):
        for column in ("thread_source TEXT", "project_id TEXT"):
            self.sql("state_5.sqlite", f"ALTER TABLE threads ADD COLUMN {column}")

    def test_hidden_app_sessions_split_and_listed(self):
        self.add_hidden_columns()
        self.add_thread(OTHER, source="vscode", thread_source=None, name=None, title="<paseo-system>")
        self.add_thread(CATALOG, source="vscode", thread_source="user", name=None, title="无项目")
        self.add_thread(CLOUD, source="vscode", thread_source="user", project_id="p1")
        before = self.all_bytes()
        current = collector.collect(self.home)
        self.assertEqual(current["live_breakdown"], [
            {"label": "App 侧栏", "count": 2}, {"label": "外部客户端", "count": 1},
            {"label": "侧栏不可见", "count": 1}, {"label": "命令行任务", "count": 1}])
        sessions = {item["id"]: item for item in current["cli_sessions"]}
        self.assertEqual(set(sessions), {GONE, OTHER, CATALOG})
        self.assertEqual(sessions[OTHER]["title"], "外部客户端 · <paseo-system>")
        self.assertEqual(sessions[CATALOG]["title"], "侧栏不可见 · 无项目")
        self.assertEqual(sessions[OTHER]["project_id"], collector.APP_HIDDEN)
        self.assertIsNone(sessions[GONE]["project_id"])
        self.assertEqual(self.all_bytes(), before)

    def test_unreadable_sidebar_treats_app_sessions_as_visible(self):
        self.add_hidden_columns()
        self.add_thread(OTHER, source="vscode")
        for key in state.SIDEBAR_KEYS:
            self.sql(state.STATE_NAME, "DELETE FROM settings WHERE key = ?", (key,))
        current = collector.collect(self.home)
        self.assertEqual([item["id"] for item in current["cli_sessions"]], [GONE])
        self.assertEqual(current["live_breakdown"][0], {"label": "App 侧栏", "count": 2})
        self.setting("projectless-thread-ids", {"bad": "shape"})
        self.assertEqual([item["id"] for item in collector.collect(self.home)["cli_sessions"]], [GONE])

    def test_delete_hidden_app_session_and_recheck_sidebar(self):
        self.add_hidden_columns()
        self.add_thread(OTHER, source="vscode")
        original = collector.collect

        def assign_after_scan(home):
            current = original(home)
            self.sql(state.STATE_NAME, "UPDATE settings SET value = ? WHERE key = 'pinned-thread-ids'",
                     (state.dumps([LIVE, OTHER]),))
            return current

        with mock.patch.object(collector, "collect", side_effect=assign_after_scan):
            with self.assertRaisesRegex(ValueError, "可删除集合"):
                collector.delete_cli_session(OTHER, "rm", home=self.home)
        self.sql(state.STATE_NAME, "UPDATE settings SET value = ? WHERE key = 'pinned-thread-ids'",
                 (state.dumps([LIVE]),))
        result = collector.delete_cli_session(OTHER, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertEqual(self.sql("state_5.sqlite", "SELECT id FROM threads WHERE id = ?", (OTHER,)), [])
        self.assertEqual(len(self.sql("state_5.sqlite", "SELECT id FROM threads WHERE id = ?", (LIVE,))), 1)
        with self.assertRaisesRegex(ValueError, "可删除集合"):
            collector.delete_cli_session(LIVE, "rm", home=self.home)

    def test_rollout_size_only_regular_files_inside_root(self):
        outside = self.home / "outside.jsonl"
        outside.write_bytes(b"outside")
        link = self.root / "linked.jsonl"
        link.symlink_to(outside)
        for path in (outside, link, self.root / "sessions", self.root / "missing.jsonl",
                     self.root / ".." / "outside.jsonl"):
            with self.subTest(path=path):
                self.sql("state_5.sqlite", "UPDATE threads SET rollout_path = ? WHERE id = ?", (str(path), GONE))
                before = self.all_bytes()
                sessions = collector.collect(self.home)["cli_sessions"]
                self.assertEqual(sessions[0]["size"], 0)
                self.assertEqual(self.all_bytes(), before)

    def test_missing_classification_columns_leave_collect_readable(self):
        for column in ("source", "archived"):
            with self.subTest(column=column):
                self.sql("state_5.sqlite", f"ALTER TABLE threads RENAME COLUMN {column} TO old_column")
                before = self.all_bytes()
                current = collector.collect(self.home)
                self.assertTrue(current["read_ok"])
                self.assertEqual(current["live_count"], 2)
                self.assertEqual(current["live_breakdown"], [])
                self.assertEqual(current["cli_sessions"], [])
                self.assertEqual(self.all_bytes(), before)
                self.sql("state_5.sqlite", f"ALTER TABLE threads RENAME COLUMN old_column TO {column}")

    def test_delete_cleans_children_and_residues_preserving_other_data(self):
        before_live = {path: path.read_bytes() for path in self.live_files}
        live_thread = self.sql("state_5.sqlite", "SELECT * FROM threads WHERE id = ?", (LIVE,))
        live_children = {table: self.sql("state_5.sqlite", f"SELECT * FROM {table} WHERE thread_id = ?", (LIVE,))
                         for table in self.child_tables}
        db_rows = {(name, table): self.sql(name, f"SELECT * FROM {table} WHERE thread_id = ?", (LIVE,))
                   for name, tables in collector.DB_TABLES.items() for table in tables}
        settings = self.settings()
        index_before = self.index.read_bytes()
        result = collector.delete_cli_session(GONE, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertGreaterEqual(result["hard_deleted"], 8)
        self.assertGreaterEqual(result["cleaned"], 8)
        self.assertEqual(result["trashed_bytes"], 0)
        self.assertIn(str(self.gone_files[0]), result["removed"])
        self.assertEqual(self.sql("state_5.sqlite", "SELECT * FROM threads WHERE id = ?", (GONE,)), [])
        self.assertEqual(self.sql("state_5.sqlite", "SELECT * FROM threads WHERE id = ?", (LIVE,)), live_thread)
        for table in self.child_tables:
            self.assertEqual(self.sql("state_5.sqlite", f"SELECT * FROM {table}"), live_children[table])
        self.assertEqual(self.sql("state_5.sqlite", "SELECT * FROM thread_spawn_edges"), [(LIVE, LIVE)])
        for (name, table), rows in db_rows.items():
            self.assertEqual(self.sql(name, f"SELECT * FROM {table} WHERE thread_id = ?", (LIVE,)), rows)
            con = agent_common.ro_connect(self.root / name)
            try:
                _, where = collector._table_filter(con, table)
                self.assertEqual(con.execute(f"SELECT * FROM {table} WHERE ({where}) AND thread_id = ?",
                                             (GONE,)).fetchall(), [])
            finally:
                con.close()
        for path, raw in before_live.items():
            self.assertEqual(path.read_bytes(), raw)
        self.assertTrue(all(not path.exists() for path in self.gone_files))
        self.assertEqual(self.index.read_bytes(), b"".join(
            line for line in index_before.splitlines(keepends=True) if GONE.encode() not in line))
        for pair, raw in settings.items():
            if GONE not in pair[1] and GONE not in raw:
                self.assertEqual(self.settings()[pair], raw)
        self.assertEqual(json.loads(self.settings()[("app", "prompt-history")]), {LIVE: ["存活提示词"]})
        remaining = collector.collect(self.home)["residues"]
        self.assertNotIn(GONE, {item["session_id"] for item in remaining})
        self.assertIn(OTHER, {item["session_id"] for item in remaining})
        self.assertIn(CATALOG, {item["session_id"] for item in remaining})
        self.assertEqual(list(self.home.rglob("*.session-analyzer.bak*")), [])

    def test_missing_child_tables_and_default_home(self):
        for table in (*self.child_tables, "thread_spawn_edges"):
            self.sql("state_5.sqlite", f"DROP TABLE {table}")
        with mock.patch.object(residue, "HOME", self.home):
            result = collector.delete_cli_session(GONE, "rm")
        self.assertEqual(result["failed"], [])
        self.assertFalse(self.gone_files[0].exists())

    def test_default_rm_mode_and_merged_counts(self):
        expected = residue.make_result()
        expected.update(removed=["/fixture/removed"], freed=123, trashed_bytes=123, hard_deleted=7,
                        cleaned=9, failed=[{"rid": "/fixture/path", "error": "OSError"}])
        with mock.patch.object(collector, "clean", return_value=expected) as clean:
            result = collector.delete_cli_session(GONE, home=self.home)
        entries, mode = clean.call_args.args
        self.assertEqual(mode, "rm")
        self.assertTrue(entries)
        self.assertEqual({item["session_id"] for item in entries}, {GONE})
        self.assertGreater(result["freed"], expected["freed"])
        self.assertEqual(result, {**expected, "freed": result["freed"], "hard_deleted": 15, "cleaned": 17})

    def test_trash_moves_files_and_counts_bytes_without_touching_real_trash(self):
        trash = self.home / "fixture-trash"
        trash.mkdir()
        files = {path: path.read_bytes() for path in self.gone_files}
        moved = {}

        def move_to_trash(path):
            destination = trash / str(len(moved))
            path.rename(destination)
            moved[path] = destination

        with mock.patch.object(agent_delete, "move_to_trash", side_effect=move_to_trash):
            result = collector.delete_cli_session(GONE, "trash", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["trashed_bytes"], sum(len(raw) for raw in files.values()))
        for path, raw in files.items():
            self.assertFalse(path.exists())
            destination = moved[path] if path in moved else moved[path.parent] / path.name
            self.assertEqual(destination.read_bytes(), raw)
        self.assertEqual(list(self.home.rglob("*.session-analyzer.bak*")), [])

    def test_rejected_requests_write_nothing(self):
        cases = ((OTHER, "rm"), (LIVE, "rm"), (GONE, "unknown"))
        for sid, mode in cases:
            with self.subTest(sid=sid, mode=mode):
                before = self.all_bytes()
                with self.assertRaises(ValueError):
                    collector.delete_cli_session(sid, mode, home=self.home)
                self.assertEqual(self.all_bytes(), before)
        before = self.all_bytes()
        self.gate.side_effect = ValueError("App 仍在运行")
        with mock.patch.object(collector, "collect") as collect:
            with self.assertRaises(ValueError):
                collector.delete_cli_session(GONE, "rm", home=self.home)
            collect.assert_not_called()
        self.assertEqual(self.all_bytes(), before)

    def test_active_archived_and_non_exec_rejected_without_writes(self):
        for column, value in (("updated_at_ms", 1800000000000), ("updated_at_ms", 1799999400000),
                              ("updated_at_ms", 1800000001000), ("archived", 1), ("source", "cli")):
            with self.subTest(column=column, value=value):
                self.sql("state_5.sqlite", f"UPDATE threads SET {column} = ? WHERE id = ?", (value, GONE))
                before = self.all_bytes()
                message = "会话 10 分钟内仍有活动" if column == "updated_at_ms" else "可删除集合"
                with self.assertRaisesRegex(ValueError, message):
                    collector.delete_cli_session(GONE, "rm", home=self.home)
                self.assertEqual(self.all_bytes(), before)
                self.sql("state_5.sqlite", "UPDATE threads SET updated_at_ms = 1700000000123, "
                         "archived = 0, source = 'exec' WHERE id = ?", (GONE,))

    def test_unreadable_live_set_rejects_without_writes(self):
        self.sql("state_5.sqlite", "ALTER TABLE threads RENAME TO unreadable_threads")
        before = self.all_bytes()
        with self.assertRaises(ValueError):
            collector.delete_cli_session(GONE, "rm", home=self.home)
        self.assertEqual(self.all_bytes(), before)

    def test_transaction_rechecks_source_archive_activity_and_existence(self):
        original = collector.collect
        for update in ("UPDATE threads SET source = 'vscode' WHERE id = ?",
                       "UPDATE threads SET archived = 1 WHERE id = ?",
                       "UPDATE threads SET updated_at_ms = 1800000000000 WHERE id = ?",
                       "DELETE FROM threads WHERE id = ?"):
            with self.subTest(update=update):
                before = None

                def change_after_scan(home):
                    nonlocal before
                    current = original(home)
                    self.sql("state_5.sqlite", update, (GONE,))
                    before = self.all_bytes()
                    return current

                with mock.patch.object(collector, "collect", side_effect=change_after_scan):
                    with self.assertRaises(ValueError):
                        collector.delete_cli_session(GONE, "rm", home=self.home)
                self.assertEqual(self.all_bytes(), before)
                self.sql("state_5.sqlite", "DELETE FROM threads WHERE id = ?", (GONE,))
                self.add_thread(GONE, rollout_path=str(self.gone_files[0]))

    def test_transaction_failure_rolls_back_children_and_sanitizes_error(self):
        self.sql("state_5.sqlite", """CREATE TRIGGER reject_delete BEFORE DELETE ON threads
                 BEGIN SELECT RAISE(ABORT, 'secret prompt must not be exposed'); END""")
        before = {name: raw for name, (raw, _) in self.all_bytes().items()}
        with mock.patch.object(collector, "clean") as clean:
            result = collector.delete_cli_session(GONE, "rm", home=self.home)
            clean.assert_not_called()
        self.assertEqual(result["hard_deleted"], 0)
        self.assertEqual(result["cleaned"], 0)
        self.assertEqual(result["failed"], [{"rid": str(self.root / "state_5.sqlite"), "error": "IntegrityError"}])
        self.assertEqual({name: raw for name, (raw, _) in self.all_bytes().items()}, before)
        self.assertNotIn("secret", repr(result))


if __name__ == "__main__":
    unittest.main()
