"""misc collector 回归：只用临时 HOME，进程门禁打桩，清理使用 rm。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agent_common as c
import agent_delete
import agent_registry
import agents_cloud
import agents_cursor
import residue
import residue_misc as misc

LIVE = "11111111-1111-4111-8111-111111111111"
DEAD = "22222222-2222-4222-8222-222222222222"
CLI = "33333333-3333-4333-8333-333333333333"
ACTIVE = "44444444-4444-4444-8444-444444444444"
CLOUD = "55555555-5555-4555-8555-555555555555"
ZLIVE, ZDEAD, ZACTIVE = "sess_" + LIVE, "sess_" + DEAD, "sess_" + ACTIVE
OLD = time.time() - 7200
OLD_MS = int(OLD * 1000)


def write(path: Path, value="data") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    return path


def database(path: Path, schema: str) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(schema)
    return con


def age(path: Path) -> None:
    for current, dirs, files in os.walk(path, topdown=False):
        for name in dirs + files:
            os.utime(Path(current) / name, (OLD, OLD))
        os.utime(current, (OLD, OLD))


def query(path: Path, sql: str):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


class MiscTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.running = mock.patch.object(agent_registry, "running_apps", return_value=[])
        self.running.start()
        self.addCleanup(self.running.stop)
        misc._SCANS.clear()
        # 禁止测试意外进入 Finder 或默认真实 HOME 的删除分支。
        trash = mock.patch.object(agent_delete, "move_to_trash", side_effect=AssertionError("no Finder"))
        trash.start()
        self.addCleanup(trash.stop)

    def collect(self, key):
        out = misc.collect(key, self.home)
        self.assertTrue(out["read_ok"])
        if key not in residue.CLI_DELETABLE:
            self.assertEqual(out["cli_sessions"], [])
        ids = [r["rid"] for r in out["residues"]]
        self.assertEqual(len(ids), len(set(ids)))
        return out

    def clean(self, key, items=None):
        if items is None:
            items = self.collect(key)["residues"]
        result = misc.clean(key, items, "rm")
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["trashed_bytes"], 0)
        self.assertNotIn("backups", result)
        self.assertEqual(list(self.home.rglob("*.session-analyzer.bak*")), [])
        return result

    def zcode(self):
        self.zroot = self.home / ".zcode" / "cli"
        self.zdb = self.zroot / "db" / "db.sqlite"
        con = database(self.zdb, """
            CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, time_updated INTEGER);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT,
                                  time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT,
                               time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE session_entry (id TEXT PRIMARY KEY, session_id TEXT,
                                        time_created INTEGER, time_updated INTEGER, data TEXT);
        """)
        con.execute("INSERT INTO session VALUES (?,NULL,?)", (ZLIVE, OLD_MS))
        for sid in (ZLIVE, ZDEAD, ZACTIVE):
            for table in misc.ZCODE_TABLES:
                con.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?)", (sid, sid, OLD_MS, OLD_MS, "正文"))
        con.commit()
        con.close()
        self.tasks = self.home / ".zcode" / "v2" / "tasks-index.sqlite"
        con = database(self.tasks, """
            CREATE TABLE tasks (workspace_key TEXT, task_id TEXT, deleted INTEGER,
                                PRIMARY KEY(workspace_key, task_id));
        """)
        for sid in (ZLIVE, ZDEAD, ZACTIVE):
            con.execute("INSERT INTO tasks VALUES ('ws',?,0)", (sid,))
        con.execute("INSERT INTO tasks VALUES ('deleted',?,1)", (ZDEAD,))
        con.commit()
        con.close()
        for sid in (ZLIVE, ZDEAD, ZACTIVE):
            for sub in misc.ZCODE_DIRS:
                write(self.zroot / sub / sid / "nested" / "file")
            write(self.zroot / "rollout" / f"model-io-{sid}.jsonl")
        (self.zroot / "exec" / ZLIVE / "empty").mkdir()
        write(self.zroot / "exec" / "shell-snapshots" / "keep.sh")
        age(self.home)
        # 更新深层文件、父目录仍旧；所有同 sid 的数据库行与卫星均应受保护。
        os.utime(self.zroot / "agents" / ZACTIVE / "nested" / "file", None)

    def test_zcode_collect_orphans_and_recent_session_data(self):
        self.zcode()
        before = {p: p.read_bytes() for p in (self.zdb, self.tasks)}
        out = self.collect("zcode")
        self.assertEqual(out["live_count"], 1)
        self.assertGreater(out["live_size"], 0)
        self.assertEqual([s["id"] for s in out["cli_sessions"]], [ZLIVE])
        self.assertEqual({r["session_id"] for r in out["residues"]}, {ZDEAD})
        self.assertEqual(len(out["residues"]), 9)  # 4 卫星 + rollout + 3 正文表 + tasks
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertFalse(list(self.home.rglob("*.bak")))

    def test_zcode_delete_cli_session_cascades_and_blocks_recent(self):
        self.zcode()
        child = "sess_subagent_agent_" + "9" * 8 + "-1"
        con = sqlite3.connect(self.zdb)
        con.execute("INSERT INTO session VALUES (?,?,?)", (child, ZLIVE, OLD_MS))
        con.commit()
        con.close()

        out = self.collect("zcode")
        self.assertEqual(out["live_count"], 2)
        # 子 Agent 随父会话一起删除，不单独列在 cli_sessions 里
        self.assertEqual([s["id"] for s in out["cli_sessions"]], [ZLIVE])
        self.assertEqual(out["live_breakdown"], [{"label": "主会话", "count": 1}, {"label": "子 Agent", "count": 1}])

        # 最近 10 分钟内更新的会话拒绝删除
        con = sqlite3.connect(self.zdb)
        con.execute("UPDATE session SET time_updated=? WHERE id=?", (int(time.time() * 1000), ZLIVE))
        con.commit()
        con.close()
        with self.assertRaisesRegex(ValueError, "10 分钟"):
            misc.delete_cli_session("zcode", ZLIVE, "rm", home=self.home)

        # 恢复为旧会话后可删除，级联清掉父+子会话、卫星文件与 tasks 索引行
        con = sqlite3.connect(self.zdb)
        con.execute("UPDATE session SET time_updated=? WHERE id=?", (OLD_MS, ZLIVE))
        con.commit()
        con.close()
        result = misc.delete_cli_session("zcode", ZLIVE, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertGreater(result["cleaned"], 0)
        self.assertEqual(query(self.zdb, "SELECT id FROM session"), [])
        self.assertEqual(query(self.tasks, f"SELECT task_id FROM tasks WHERE task_id='{ZLIVE}'"), [])
        self.assertFalse((self.zroot / "artifacts" / ZLIVE).exists())
        self.assertEqual(self.collect("zcode")["cli_sessions"], [])

    def test_zcode_clean_preserves_live_and_active(self):
        self.zcode()
        with mock.patch.object(agent_registry, "require_closed", side_effect=AssertionError("ZCode gate")):
            result = self.clean("zcode")
        self.assertEqual(result["cleaned"], 9)
        self.assertEqual(result["hard_deleted"], 4)
        self.assertEqual(self.collect("zcode")["residues"], [])
        for table in misc.ZCODE_TABLES:
            self.assertEqual({r[0] for r in query(self.zdb, f"SELECT session_id FROM {table}")}, {ZLIVE, ZACTIVE})
        self.assertEqual(query(self.tasks, "SELECT deleted FROM tasks WHERE workspace_key='deleted'"), [(1,)])
        self.assertTrue((self.zroot / "exec" / ZLIVE / "empty").is_dir())
        self.assertTrue((self.zroot / "exec" / "shell-snapshots" / "keep.sh").is_file())
        self.assertTrue((self.zroot / "agents" / ZACTIVE).is_dir())

    def test_zcode_clean_rechecks_activity_in_file_and_database(self):
        self.zcode()
        items = self.collect("zcode")["residues"]
        touched = self.zroot / "artifacts" / ZDEAD / "nested" / "file"
        os.utime(touched, None)
        self.assertEqual(self.clean("zcode", items)["cleaned"], 0)
        age(self.home)
        items = self.collect("zcode")["residues"]
        con = sqlite3.connect(self.zdb)
        con.execute("UPDATE part SET time_updated=? WHERE session_id=?", (int(time.time() * 1000), ZDEAD))
        con.commit()
        con.close()
        self.clean("zcode", [r for r in items if r["session_id"] == ZDEAD])
        self.assertTrue(touched.exists())
        self.assertEqual(len(query(self.zdb, f"SELECT * FROM message WHERE session_id='{ZDEAD}'")), 1)

    def test_zcode_clean_deletes_committed_wal_rows(self):
        self.zcode()
        items = self.collect("zcode")["residues"]
        con = sqlite3.connect(self.zdb)
        self.addCleanup(con.close)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("INSERT INTO message VALUES ('wal',?,?,?,?)", (ZDEAD, OLD_MS, OLD_MS, "WAL"))
        con.commit()
        self.clean("zcode", items)
        self.assertEqual(query(self.zdb, "SELECT data FROM message WHERE id='wal'"), [])

    def test_zcode_live_session_restored_before_write_lock_is_not_deleted(self):
        self.zcode()
        items = [r for r in self.collect("zcode")["residues"] if not r["reversible"]]
        original = sqlite3.connect
        zdb_uri = self.zdb.as_uri()

        def restore(target, *args, **kwargs):
            if isinstance(target, str) and target.startswith(zdb_uri) and "mode=rw" in target:
                con = original(self.zdb)
                con.execute("INSERT OR IGNORE INTO session VALUES (?,NULL,?)", (ZDEAD, OLD_MS))
                con.commit()
                con.close()
            return original(target, *args, **kwargs)

        with mock.patch.object(misc.sqlite3, "connect", side_effect=restore):
            self.assertEqual(self.clean("zcode", items)["cleaned"], 0)
        self.assertEqual(len(query(self.zdb, "SELECT * FROM message")), 3)

    def workbuddy(self):
        self.wroot = self.home / ".workbuddy"
        self.used = self.home / "WorkBuddy" / "2026-11-01-01-01-01"
        self.unused = self.home / "WorkBuddy" / "2026-11-02-01-01-01"
        self.remembered = self.home / "WorkBuddy" / "2026-11-03-01-01-01"
        for wd in (self.used, self.unused, self.remembered):
            write(wd / "output.txt", "产物")
        write(self.remembered / ".workbuddy" / "memory" / "keep.md", "长期记忆")
        write(self.remembered / ".workbuddy" / "cache.json", "{}")
        con = database(self.wroot / "workbuddy.db", "CREATE TABLE sessions(id TEXT, cwd TEXT, transport TEXT);")
        con.execute("INSERT INTO sessions VALUES (?,?, 'local')", (LIVE, str(self.used)))
        con.execute("INSERT INTO sessions VALUES (?,?, 'cloud')", (CLOUD, str(self.used)))
        con.commit()
        con.close()
        write(self.wroot / "projects" / "enc" / f"{CLI}.jsonl", json.dumps({"cwd": str(self.used)}))
        for sid in (LIVE, DEAD, CLI, CLOUD):
            for sub in ("file-history", "workspace/sessions"):
                write(self.wroot / sub / sid / "data")
            for sub in ("artifact-index", "file-tree-manifests"):
                write(self.wroot / sub / f"{sid}.json", "{}")
        (self.wroot / "file-history" / LIVE / "empty").mkdir()
        self.indexes = [
            write(self.wroot / "user" / "sidebar-list-snapshot.json", json.dumps(
                {"version": 3, "items": [{"id": s} for s in (LIVE, DEAD, CLI, CLOUD)] + [{"id": ["unknown"]}]})),
            write(self.wroot / "app" / "sessions.json", json.dumps(
                {"sessions": [{"conversationId": s} for s in (LIVE, DEAD, CLI, CLOUD)]})),
            write(self.wroot / "storage" / "user" / "conversationContextUsage.json", json.dumps(
                {s: {} for s in (LIVE, DEAD, CLI, CLOUD)})),
        ]
        write(self.wroot / "memory" / "keep.md", "global memory")
        write(self.wroot / "SOUL.md", "soul")
        write(self.home / "WorkBuddy" / "not-a-timestamp" / "keep")

    def test_workbuddy_collect_union_indexes_and_memory(self):
        self.workbuddy()
        out = self.collect("workbuddy")
        self.assertEqual(out["live_count"], 3)
        self.assertEqual({r["session_id"] for r in out["residues"]}, {DEAD, None})
        self.assertEqual(len(out["residues"]), 10)
        self.assertTrue(all("memory" not in r["location"] for r in out["residues"]))
        self.assertTrue(self.unused.exists())
        self.assertFalse(list(self.home.rglob("*.bak")))

    def test_workbuddy_clean_preserves_live_and_memory(self):
        self.workbuddy()
        result = self.clean("workbuddy")
        self.assertEqual(result["cleaned"], 10)
        self.assertEqual(result["hard_deleted"], 3)
        self.assertEqual(self.collect("workbuddy")["residues"], [])
        self.assertFalse(self.unused.exists())
        self.assertEqual((self.remembered / ".workbuddy" / "memory" / "keep.md").read_text(), "长期记忆")
        self.assertEqual((self.used / "output.txt").read_text(), "产物")
        self.assertTrue((self.wroot / "file-history" / LIVE / "empty").is_dir())
        for p in self.indexes:
            obj = json.loads(p.read_text())
            self.assertNotIn(DEAD, json.dumps(obj))
            for sid in (LIVE, CLI, CLOUD):
                self.assertIn(sid, json.dumps(obj))
        self.assertTrue((self.wroot / "memory" / "keep.md").exists())
        self.assertTrue((self.wroot / "SOUL.md").exists())

    def test_workbuddy_running_or_unknown_process_table_refuses(self):
        self.workbuddy()
        items = self.collect("workbuddy")["residues"]
        for running in (["WorkBuddy"], None):
            with mock.patch.object(agent_registry, "running_apps", return_value=running):
                with self.assertRaises(ValueError):
                    misc.clean("workbuddy", items, "rm")
        self.assertTrue(self.unused.exists())

    def test_workbuddy_restored_jsonl_and_unknown_cwd_protect_workdirs(self):
        self.workbuddy()
        items = self.collect("workbuddy")["residues"]
        write(self.wroot / "projects" / "enc" / f"{DEAD}.jsonl", "{}")
        self.assertEqual(self.clean("workbuddy", items)["cleaned"], 0)
        self.assertTrue(self.unused.exists())

    def cursor(self):
        self.dot = self.home / ".cursor"
        self.gs = self.home / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage"
        self.cdb = self.gs / "state.vscdb"
        con = database(self.cdb, """
            CREATE TABLE composerHeaders (composerId TEXT PRIMARY KEY);
            CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB);
        """)
        con.execute("INSERT INTO composerHeaders VALUES (?)", (LIVE,))
        for sid in (LIVE, DEAD, CLI):
            for prefix in agents_cursor.KV_PREFIXES:
                con.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (f"{prefix}:{sid}:item", "x"))
        for key in (f"unknown:{DEAD}", "agentKv:blob:sha", "composerData:empty-state-draft"):
            con.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (key, "keep"))
        con.commit()
        con.close()
        con = database(self.gs / "conversation-search.db", """
            CREATE TABLE conversations (fts_rowid INTEGER PRIMARY KEY, id TEXT);
            CREATE VIRTUAL TABLE conversation_fts USING fts5(title, body);
            CREATE TABLE conversation_search_candidates (id TEXT PRIMARY KEY);
        """)
        for rowid, sid in enumerate((LIVE, DEAD, CLI), 1):
            con.execute("INSERT INTO conversations VALUES (?,?)", (rowid, sid))
            con.execute("INSERT INTO conversation_fts(rowid,title,body) VALUES (?,?,?)", (rowid, sid, sid))
            con.execute("INSERT INTO conversation_search_candidates VALUES (?)", (sid,))
        con.commit()
        con.close()
        for sid in (LIVE, DEAD, CLI):
            write(self.dot / "projects" / "enc" / "agent-transcripts" / sid / "transcript")
        write(self.dot / "chats" / "hash" / CLI / "meta.json", "{}")
        write(self.dot / "chats" / "hash" / DEAD / "store.db")
        write(self.dot / "rules" / "keep.md")
        write(self.dot / "projects" / "enc" / "mcp-auth.json", "{}")
        age(self.home)

    def test_cursor_collect_union_and_prefix_whitelist(self):
        self.cursor()
        out = self.collect("cursor")
        self.assertEqual(out["live_count"], 2)
        self.assertEqual({r["session_id"] for r in out["residues"]}, {DEAD})
        self.assertEqual(len(out["residues"]), len(agents_cursor.KV_PREFIXES) + 4)
        self.assertFalse(any("agentKv" in r["location"] for r in out["residues"]))

    def cursor_molten(self, *rows):
        db = self.home / "Library" / "Application Support" / "Cursor" / "molten" / "molten-search-index.sqlite"
        with closing(database(db, """
            CREATE TABLE sessions (
                id INTEGER PRIMARY KEY, session_id TEXT, host TEXT, root TEXT, title TEXT,
                updated_at TEXT, workspace TEXT, project TEXT, pr_url TEXT, side_chat INTEGER, branches TEXT
            );
        """)) as con, con:
            con.executemany(
                "INSERT INTO sessions (session_id, host, title, updated_at, workspace) VALUES (?, ?, ?, ?, ?)",
                [(sid, host, "会话", str(OLD_MS), str(self.home)) for sid, host in rows],
            )
        return db

    def test_cursor_molten_counts_dedupes_and_protects_local_sessions(self):
        self.cursor()
        with closing(sqlite3.connect(self.cdb)) as con, con:
            con.execute("ALTER TABLE composerHeaders ADD COLUMN isArchived INTEGER")
            con.execute("UPDATE composerHeaders SET isArchived=1 WHERE composerId=?", (LIVE,))
        initial_residues = self.collect("cursor")["residues"]
        db = self.cursor_molten((LIVE, "local"), (DEAD, "local"), (DEAD, "local"),
                                (CLOUD, "cloud"), (ACTIVE, "remote"), ("../bad", "local"),
                                ("   ", "local"), ("", "local"), (None, "local"))
        index_bytes = db.read_bytes()
        self.assertEqual(self.clean("cursor", initial_residues)["cleaned"], 0)
        out = self.collect("cursor")
        self.assertEqual(out["live_count"], 3)
        self.assertEqual(out["live_breakdown"], [
            {"label": "IDE", "count": 2}, {"label": "命令行", "count": 1}])
        self.assertEqual([s["id"] for s in out["cli_sessions"]], [CLI])
        self.assertEqual(out["residues"], [])
        for sid in (LIVE, DEAD):
            with self.assertRaisesRegex(ValueError, "不是可删除"):
                misc.delete_cli_session("cursor", sid, "rm", home=self.home)
        self.assertEqual(db.read_bytes(), index_bytes)

    def test_cursor_molten_note_replaces_missing_headers_warning(self):
        self.cursor()
        self.cursor_molten((DEAD, "local"), (CLOUD, "cloud"))
        with closing(sqlite3.connect(self.cdb)) as con, con:
            con.execute("DELETE FROM composerHeaders")
            con.execute("INSERT INTO composerHeaders VALUES ('empty-state-draft')")
        out = self.collect("cursor")
        self.assertEqual(out["note"], agents_cursor.MOLTEN_IDE_NOTE)
        self.assertEqual(out["live_count"], 2)
        self.assertEqual({r["session_id"] for r in out["residues"]}, {LIVE})
        self.clean("cursor")
        self.assertIn(("agentKv:blob:sha",), query(self.cdb, "SELECT key FROM cursorDiskKV"))
        self.assertTrue((self.dot / "projects" / "enc" / "agent-transcripts" / DEAD).exists())
        self.assertIn((DEAD,), query(self.gs / "conversation-search.db", "SELECT id FROM conversations"))

        with closing(sqlite3.connect(self.cdb)) as con, con:
            con.execute("DROP TABLE composerHeaders")
        self.assertEqual(self.collect("cursor")["note"], agents_cursor.MOLTEN_IDE_NOTE)

    def test_cursor_content_without_headers_retains_unresolved_ide_data(self):
        self.cursor()
        self.cursor_molten((CLOUD, "cloud"))
        with closing(sqlite3.connect(self.cdb)) as con, con:
            con.execute("DELETE FROM composerHeaders")
            con.execute("INSERT INTO cursorDiskKV VALUES ('composer.content.hash', 'keep')")
        out = self.collect("cursor")
        self.assertTrue(out["read_ok"])
        self.assertIn("引用关系未确认", out["note"])
        self.assertEqual([s["id"] for s in out["cli_sessions"]], [CLI])
        self.assertTrue(out["residues"])
        self.assertTrue(all("/chats/" in item["location"] for item in out["residues"]))

    def test_cursor_unreadable_molten_blocks_residue_and_session_cleanup(self):
        self.cursor()
        self.cursor_molten((DEAD, "local")).write_text("not sqlite")
        out = misc.collect("cursor", self.home)
        self.assertFalse(out["read_ok"])
        self.assertEqual(out["residues"], [])
        self.assertEqual(out["cli_sessions"], [])

    def test_cursor_molten_reads_committed_sessions_from_wal(self):
        db = self.cursor_molten()
        with closing(sqlite3.connect(db)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            with writer:
                writer.execute("INSERT INTO sessions (session_id, host) VALUES (?, 'local')", (LIVE,))
            self.assertTrue(db.with_name(db.name + "-wal").is_file())
            out = self.collect("cursor")
            self.assertEqual(out["live_breakdown"], [{"label": "IDE", "count": 1}])
            self.assertEqual(out["cli_sessions"], [])

    def test_cursor_live_count_skips_draft_and_breaks_down(self):
        self.cursor()
        archived = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        sub = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        con = sqlite3.connect(self.cdb)
        con.execute("ALTER TABLE composerHeaders ADD COLUMN isArchived INTEGER")
        con.execute("ALTER TABLE composerHeaders ADD COLUMN isSubagent INTEGER")
        con.executemany("INSERT INTO composerHeaders VALUES (?,?,?)", [
            ("empty-state-draft", 0, 0), (archived, 1, 0), (sub, 0, 1)])
        con.commit()
        con.close()
        out = self.collect("cursor")
        self.assertEqual(out["live_count"], 4)
        self.assertEqual(out["live_breakdown"], [
            {"label": "IDE", "count": 1}, {"label": "子 Agent", "count": 1},
            {"label": "已归档", "count": 1}, {"label": "命令行", "count": 1}])
        # 草稿占位不计数，但它的 KV 仍受保护
        self.assertFalse(any("empty-state-draft" in r["location"] for r in out["residues"]))

    def test_cursor_cli_sessions_listed_and_deletable(self):
        self.cursor()
        chat = self.dot / "chats" / "hash" / CLI
        (chat / "meta.json").write_text(json.dumps({"cwd": "/w", "updatedAtMs": OLD * 1000}))
        age(self.home)
        transcript = self.dot / "projects" / "enc" / "agent-transcripts" / CLI
        out = self.collect("cursor")
        self.assertEqual([(s["id"], s["cwd"], s["project_id"]) for s in out["cli_sessions"]
                          if s["project_id"].startswith("cli:")], [(CLI, "/w", "cli:/w")])

        result = misc.delete_cli_session("cursor", CLI, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertFalse(chat.exists())
        self.assertFalse(transcript.exists())
        self.assertNotIn(CLI, [s["id"] for s in self.collect("cursor")["cli_sessions"]])
        # 不在当前可删集合里的 id 拒删
        with self.assertRaises(ValueError):
            misc.delete_cli_session("cursor", DEAD, "rm", home=self.home)
        with self.assertRaises(ValueError):
            misc.delete_cli_session("zcode", CLI, "rm", home=self.home)

    def test_cursor_only_archived_ide_sessions_can_be_deleted(self):
        self.cursor()
        archived, sub, draft = (
            "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "cccccccc-cccc-4ccc-8ccc-cccccccccccc")
        con = sqlite3.connect(self.cdb)
        for col in ("workspaceId TEXT", "isArchived INTEGER", "isSubagent INTEGER",
                    "lastUpdatedAt INTEGER", "createdAt INTEGER", "value TEXT"):
            con.execute(f"ALTER TABLE composerHeaders ADD COLUMN {col}")
        con.execute("UPDATE composerHeaders SET workspaceId='ws', isArchived=0, isSubagent=0, "
                    "lastUpdatedAt=?, value=?", (OLD_MS, json.dumps({"name": "活着的"})))
        con.executemany("INSERT INTO composerHeaders VALUES (?,?,?,?,?,?,?)", [
            (archived, "ws", 1, 0, OLD_MS, OLD_MS, json.dumps({"name": "归档的"})),
            (sub, "ws", 0, 1, OLD_MS, OLD_MS, "{}"),
            (draft, "ws", 0, 0, OLD_MS, OLD_MS, json.dumps({"isDraft": True})),
        ])
        con.commit()
        con.close()
        listed = {s["id"]: s for s in self.collect("cursor")["cli_sessions"]}
        self.assertEqual(set(listed), {archived, CLI})
        self.assertEqual(listed[archived]["title"], "已归档 · 归档的")
        self.assertEqual(listed[archived]["project_id"], "ide:ws")

        with mock.patch.object(agent_registry, "running_apps", return_value=["Cursor"]):
            with self.assertRaises(ValueError):
                misc.delete_cli_session("cursor", archived, "rm", home=self.home)
        self.assertIn(archived, {r[0] for r in query(self.cdb, "SELECT composerId FROM composerHeaders")})

        with mock.patch.object(agent_registry, "running_apps", return_value=[]):
            with self.assertRaises(ValueError):
                misc.delete_cli_session("cursor", LIVE, "rm", home=self.home)
            result = misc.delete_cli_session("cursor", archived, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertGreater(result["hard_deleted"], 0)
        ids = {r[0] for r in query(self.cdb, "SELECT composerId FROM composerHeaders")}
        self.assertIn(LIVE, ids)
        self.assertNotIn(archived, ids)
        keys = {r[0] for r in query(self.cdb, "SELECT key FROM cursorDiskKV")}
        self.assertTrue(any(LIVE in k for k in keys))
        self.assertTrue((self.dot / "projects" / "enc" / "agent-transcripts" / LIVE).exists())

    def test_cursor_archived_drafts_listed_and_deletable(self):
        # Cursor 界面的已归档列表不显示草稿，这些行只能在这里看到和删掉；未归档的新建草稿仍是界面占位，不列
        self.cursor()
        archived_draft = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        fresh_draft = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        con = sqlite3.connect(self.cdb)
        for col in ("workspaceId TEXT", "isArchived INTEGER", "isSubagent INTEGER",
                    "lastUpdatedAt INTEGER", "createdAt INTEGER", "value TEXT"):
            con.execute(f"ALTER TABLE composerHeaders ADD COLUMN {col}")
        con.executemany("INSERT INTO composerHeaders VALUES (?,?,?,?,?,?,?)", [
            (archived_draft, "empty-window", 1, 0, OLD_MS, OLD_MS, json.dumps({"isDraft": True})),
            (fresh_draft, "ws1", 0, 0, OLD_MS, OLD_MS, json.dumps({"isDraft": True})),
        ])
        con.commit()
        con.close()
        out = self.collect("cursor")
        self.assertEqual({b["label"]: b["count"] for b in out["live_breakdown"]}["已归档草稿"], 1)
        listed = {s["id"]: s for s in out["cli_sessions"]}
        self.assertIn(archived_draft, listed)
        self.assertNotIn(fresh_draft, listed)
        self.assertEqual(listed[archived_draft]["title"], "已归档草稿 · (草稿)")
        self.assertEqual(listed[archived_draft]["cwd"], "(无工作区窗口)")
        self.assertEqual(listed[archived_draft]["project_id"], "ide:empty-window")

        with mock.patch.object(agent_registry, "running_apps", return_value=["Cursor"]):
            with self.assertRaises(ValueError):
                misc.delete_cli_session("cursor", archived_draft, "rm", home=self.home)
        with mock.patch.object(agent_registry, "running_apps", return_value=[]):
            result = misc.delete_cli_session("cursor", archived_draft, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        headers = {r[0] for r in query(self.cdb, "SELECT composerId FROM composerHeaders")}
        self.assertNotIn(archived_draft, headers)
        self.assertIn(fresh_draft, headers)

    def test_cursor_cli_recent_session_is_refused(self):
        self.cursor()
        chat = self.dot / "chats" / "hash" / CLI
        (chat / "meta.json").write_text(json.dumps({"updatedAtMs": int(time.time() * 1000)}))
        with self.assertRaises(ValueError):
            misc.delete_cli_session("cursor", CLI, "rm", home=self.home)
        self.assertTrue(chat.exists())

    def test_cursor_clean_indexes_fts_and_paths(self):
        self.cursor()
        result = self.clean("cursor")
        self.assertEqual(result["cleaned"], 12)
        self.assertEqual(result["hard_deleted"], 11)
        self.assertEqual(self.collect("cursor")["residues"], [])
        keys = {r[0] for r in query(self.cdb, "SELECT key FROM cursorDiskKV")}
        self.assertIn("agentKv:blob:sha", keys)
        self.assertIn(f"unknown:{DEAD}", keys)
        for sid in (LIVE, CLI):
            self.assertTrue((self.dot / "projects" / "enc" / "agent-transcripts" / sid).exists())
            self.assertIn(f"composerData:{sid}:item", keys)
        self.assertEqual(query(self.cdb, "SELECT composerId FROM composerHeaders"), [(LIVE,)])
        search = self.gs / "conversation-search.db"
        self.assertEqual({r[0] for r in query(search, "SELECT id FROM conversations")}, {LIVE, CLI})
        self.assertEqual(len(query(search, "SELECT * FROM conversation_fts")), 2)
        self.assertEqual(len(query(search, "SELECT * FROM conversation_search_candidates")), 2)
        self.assertTrue((self.dot / "rules" / "keep.md").exists())

    def test_cursor_ide_running_or_unavailable_refuses(self):
        self.cursor()
        items = self.collect("cursor")["residues"]
        for running in (["Cursor"], None):
            with mock.patch.object(agent_registry, "running_apps", return_value=running):
                with self.assertRaises(ValueError):
                    misc.clean("cursor", items, "rm")
        self.assertTrue((self.dot / "chats" / "hash" / DEAD).exists())

    def test_cursor_cli_only_does_not_require_app_exit_and_rechecks_recent(self):
        chat = self.home / ".cursor" / "chats" / "hash" / DEAD
        write(chat / "store.db")
        age(self.home)
        items = self.collect("cursor")["residues"]
        with mock.patch.object(agent_registry, "require_closed", side_effect=AssertionError("CLI gate")):
            os.utime(chat / "store.db", None)
            self.assertEqual(self.clean("cursor", items)["cleaned"], 0)
            self.assertTrue(chat.exists())
            age(self.home)
            self.assertEqual(self.clean("cursor")["cleaned"], 1)
        self.assertEqual(self.collect("cursor")["residues"], [])
        self.assertFalse(chat.parent.exists())

    def test_cursor_acp_sessions_scanned_protected_and_deleted_while_ide_running(self):
        self.cursor()
        acp_old = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
        acp_live = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        old_dir = self.dot / "acp-sessions" / acp_old
        live_dir = self.dot / "acp-sessions" / acp_live
        write(old_dir / "meta.json", json.dumps({"schemaVersion": 1, "cwd": "/repo/acp"}))
        write(live_dir / "meta.json", json.dumps({"schemaVersion": 1, "cwd": "/repo/acp"}))
        old_transcript = self.dot / "projects" / "enc" / "agent-transcripts" / acp_old
        write(old_transcript / f"{acp_old}.jsonl", json.dumps({
            "role": "user", "message": {"content": [{"type": "text", "text": "hello acp"}]},
        }))
        age(self.home)
        # 仅刷新 live_dir 内文件 mtime，模拟正在活跃的 ACP 会话
        os.utime(live_dir / "meta.json", None)

        out = self.collect("cursor")
        acp_sessions = {s["id"]: s for s in out["cli_sessions"] if s["project_id"].startswith("acp:")}
        self.assertEqual(set(acp_sessions), {acp_old, acp_live})
        self.assertEqual(acp_sessions[acp_old]["project_id"], "acp:/repo/acp")
        self.assertIn("hello acp", acp_sessions[acp_old]["title"])

        # agents_cursor.scan 同样能扫到 ACP 会话
        with mock.patch.object(agent_registry, "is_installed", return_value=True):
            scanned = agents_cursor.scan(dot=self.dot, user=self.gs.parent)
        self.assertIn("acp:/repo/acp", {p["id"] for p in scanned["projects"]})

        # 活跃 ACP 会话被拒绝删除
        with self.assertRaises(ValueError):
            misc.delete_cli_session("cursor", acp_live, "rm", home=self.home)
        self.assertTrue(live_dir.exists())

        # 旧 ACP 会话即使 Cursor IDE 运行中也允许删除
        with mock.patch.object(agent_registry, "running_apps", return_value=["Cursor"]):
            result = misc.delete_cli_session("cursor", acp_old, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertFalse(old_dir.exists())
        self.assertFalse(old_transcript.exists())
        self.assertTrue(live_dir.exists())

    def _make_sdk_store(self, encoded="enc-cwd", ws_hash="ws123"):
        store = self.dot / "projects" / encoded / "sdk-agent-store" / ws_hash
        db = store / "index.db"
        con = database(db, """
            CREATE TABLE agents (
                agent_id TEXT PRIMARY KEY,
                workspace_ref TEXT,
                status TEXT,
                active_run_id TEXT,
                name TEXT,
                created_at INTEGER,
                updated_at INTEGER
            );
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY,
                agent_id TEXT,
                status TEXT
            );
            CREATE TABLE run_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT,
                payload TEXT
            );
        """)
        return store, db, con

    def test_cursor_sdk_agent_store_scan_protect_and_delete(self):
        self.cursor()
        store, db, con = self._make_sdk_store()
        sdk_old = "12121212-1212-4121-8121-121212121212"
        sdk_active_run = "34343434-3434-4343-8343-343434343434"
        sdk_running_status = "56565656-5656-4565-8565-565656565656"
        sdk_recent_wal = "78787878-7878-4787-8787-787878787878"
        con.executemany("INSERT INTO agents VALUES (?,?,?,?,?,?,?)", [
            (sdk_old, "file:///repo/sdk", "idle", "", "旧 SDK 会话", OLD_MS, OLD_MS),
            (sdk_active_run, "file:///repo/sdk", "idle", "run-live", "有 active_run_id", OLD_MS, OLD_MS),
            (sdk_running_status, "file:///repo/sdk", "running", None, "运行态 status", OLD_MS, OLD_MS),
            (sdk_recent_wal, "file:///repo/sdk", "idle", None, "WAL 近期更新", OLD_MS, OLD_MS),
        ])
        con.executemany("INSERT INTO runs VALUES (?,?,?)", [
            ("run-old", sdk_old, "completed"),
            ("run-live", sdk_active_run, "completed"),
        ])
        con.executemany("INSERT INTO run_events(run_id, payload) VALUES (?,?)", [
            ("run-old", "ev1"),
            ("run-live", "ev2"),
        ])
        con.commit()
        con.close()

        for aid in (sdk_old, sdk_active_run, sdk_running_status, sdk_recent_wal):
            write(store / "agents" / aid / "store.db", "db")
            write(store / "agents" / aid / "store.db-wal", "wal")
            write(store / "agents" / aid / "store.db-shm", "shm")
        age(self.home)
        os.utime(store / "agents" / sdk_recent_wal / "store.db-wal", None)

        self.assertTrue(agents_cursor.sdk_has_active_tasks(self.dot))
        out = self.collect("cursor")
        sdk_sessions = {s["id"]: s for s in out["cli_sessions"] if s["project_id"].startswith("sdk:")}
        self.assertEqual(set(sdk_sessions), {sdk_old, sdk_active_run, sdk_running_status, sdk_recent_wal})
        self.assertEqual(sdk_sessions[sdk_old]["project_id"], "sdk:enc-cwd/ws123")
        self.assertFalse(sdk_sessions[sdk_old].get("active"))
        self.assertTrue(sdk_sessions[sdk_active_run].get("active"))
        self.assertTrue(sdk_sessions[sdk_running_status].get("active"))
        self.assertTrue(sdk_sessions[sdk_recent_wal].get("active"))

        # 三个活跃 SDK 会话均严格拒绝删除
        for protected_id in (sdk_active_run, sdk_running_status, sdk_recent_wal):
            with self.assertRaises(ValueError):
                misc.delete_cli_session("cursor", protected_id, "rm", home=self.home)
            self.assertTrue((store / "agents" / protected_id).exists())

        # 旧 SDK 会话即使 Cursor IDE 运行中也允许删除，并同时清掉目录与三张表记录
        with mock.patch.object(agent_registry, "running_apps", return_value=["Cursor"]):
            result = misc.delete_cli_session("cursor", sdk_old, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertFalse((store / "agents" / sdk_old).exists())
        self.assertEqual(query(db, f"SELECT agent_id FROM agents WHERE agent_id='{sdk_old}'"), [])
        self.assertEqual(query(db, f"SELECT run_id FROM runs WHERE agent_id='{sdk_old}'"), [])
        self.assertEqual(query(db, "SELECT run_id FROM run_events WHERE run_id='run-old'"), [])
        # 同库中其他 agent 数据保持完整
        self.assertEqual(len(query(db, "SELECT agent_id FROM agents")), 3)
        self.assertEqual(query(db, "SELECT run_id FROM run_events WHERE run_id='run-live'"), [("run-live",)])

    def test_cursor_sdk_index_db_lock_skips_without_corrupting(self):
        self.cursor()
        store, db, con = self._make_sdk_store()
        sdk_old = "90909090-9090-4909-8909-909090909090"
        con.execute("INSERT INTO agents VALUES (?,?,?,?,?,?,?)",
                    (sdk_old, "file:///repo/sdk", "idle", "", "被锁测试", OLD_MS, OLD_MS))
        con.execute("INSERT INTO runs VALUES ('r1', ?, 'completed')", (sdk_old,))
        con.execute("INSERT INTO run_events(run_id, payload) VALUES ('r1', 'e1')")
        con.commit()
        con.close()
        write(store / "agents" / sdk_old / "store.db", "db")
        age(self.home)

        # 另一连接持有写锁，触发 BEGIN IMMEDIATE 锁冲突
        locker = sqlite3.connect(db)
        self.addCleanup(locker.close)
        locker.execute("BEGIN EXCLUSIVE")
        real_connect = sqlite3.connect
        with mock.patch.object(agents_cursor.sqlite3, "connect",
                               side_effect=lambda p, timeout=3, **kw: real_connect(p, timeout=0.05, **kw)):
            result = misc.delete_cli_session("cursor", sdk_old, "rm", home=self.home)
        locker.rollback()

        self.assertTrue(result["failed"])
        self.assertTrue((store / "agents" / sdk_old / "store.db").exists())
        self.assertEqual(query(db, f"SELECT agent_id FROM agents WHERE agent_id='{sdk_old}'"), [(sdk_old,)])

    def cloud(self, key):
        support = self.home / "Library" / "Application Support"
        if key == "doubao":
            self.cache = support / "Doubao" / "sdk_storage" / "log"
            write(self.cache / "run.log")
            write(self.home / ".doubao" / "chats" / "2026-11-27" / "hello" / "output")
            write(self.cache.parent / "uid" / "drive_download_tmp" / "file")
            self.preserved = write(self.cache.parent / "uid" / "im.db", "encrypted")
            self.expected = 3
        else:
            self.cache = support / "Grok Bot" / "attachment-image-cache"
            write(self.cache / "image")
            write(support / "Grok Bot" / "link-preview-cache" / "link")
            write(self.home / ".grokbot" / "attachment-staging" / "file")
            self.preserved = write(support / "Grok Bot" / "settings.json", "{}")
            self.expected = 3

    def check_cloud_collect(self, key):
        self.cloud(key)
        out = self.collect(key)
        self.assertEqual(out["live_count"], 0)
        self.assertEqual(out["live_size"], 0)
        self.assertEqual(len(out["residues"]), self.expected)
        self.assertTrue(all(r["category"] == "local_cache" and r["reversible"] for r in out["residues"]))
        with mock.patch.object(agent_registry, "is_installed", return_value=True):
            legacy = agents_cloud.scan(key, self.home)
        self.assertEqual({s["id"] for p in legacy["projects"] for s in p["sessions"]},
                         {r["target"]["id"] for r in out["residues"]})
        self.assertTrue(self.preserved.exists())

    def check_cloud_clean(self, key):
        self.cloud(key)
        with mock.patch.object(agents_cloud, "delete", wraps=agents_cloud.delete) as delete:
            result = self.clean(key)
        self.assertEqual(delete.call_count, self.expected)
        self.assertEqual(result["cleaned"], self.expected)
        self.assertEqual(self.collect(key)["residues"], [])
        self.assertTrue(self.cache.is_dir())
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertTrue(self.preserved.exists())

    def test_doubao_collect_local_cache_only(self):
        self.check_cloud_collect("doubao")

    def test_doubao_clean_keeps_cache_directories_and_encrypted_db(self):
        self.check_cloud_clean("doubao")

    def test_grok_collect_local_cache_only(self):
        self.check_cloud_collect("grok")

    def test_grok_clean_keeps_cache_directories_and_settings(self):
        self.check_cloud_clean("grok")

    def test_invalid_authority_blocks_all_local_collectors(self):
        for key, path in (
            ("zcode", ".zcode/cli/db/db.sqlite"),
            ("workbuddy", ".workbuddy/workbuddy.db"),
            ("cursor", "Library/Application Support/Cursor/User/globalStorage/state.vscdb"),
        ):
            with self.subTest(key=key):
                write(self.home / path, "not sqlite")
                out = misc.collect(key, self.home)
                self.assertFalse(out["read_ok"])
                self.assertEqual(out["residues"], [])
                with self.assertRaises(ValueError):
                    misc.clean(key, [], "rm")

    def test_report_only_and_forged_target_are_not_executed(self):
        self.workbuddy()
        items = self.collect("workbuddy")["residues"]
        victim = write(self.home / "user-project" / "precious")
        for r in items:
            r["report_only"] = True
        self.clean("workbuddy", items)
        self.assertTrue(self.unused.exists())
        items = self.collect("workbuddy")["residues"]
        path_item = next(r for r in items if r["target"]["kind"] == "path")
        path_item["target"]["path"] = str(victim)
        self.clean("workbuddy", [path_item])
        self.assertTrue(victim.exists())

    def test_symlink_target_never_traversed_or_removed(self):
        self.workbuddy()
        outside = self.home / "outside"
        write(outside / "keep")
        link = self.wroot / "file-history" / ACTIVE
        link.symlink_to(outside, target_is_directory=True)
        self.clean("workbuddy")
        self.assertTrue(link.is_symlink())
        self.assertTrue((outside / "keep").exists())

    def test_prune_roots_are_rebased_to_supplied_home(self):
        self.workbuddy()
        with mock.patch.object(agent_delete, "prune_empty_dirs", wraps=agent_delete.prune_empty_dirs) as prune:
            self.clean("workbuddy")
        prune.assert_called_once()
        roots = prune.call_args.args[0]
        self.assertTrue(roots)
        self.assertTrue(all(p.is_relative_to(self.home) for p in roots))


if __name__ == "__main__":
    unittest.main()
