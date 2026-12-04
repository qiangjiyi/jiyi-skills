"""Antigravity App / agy CLI 回归：仅临时目录，绝不调用 Finder 或真实进程表。"""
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
import agents_agy_cli as cli
import agyhub_summaries as proto
import residue_antigravity as app

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"
D = "44444444-4444-4444-8444-444444444444"


def varint(value):
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def field(number, value):
    return varint((number << 3) | 2) + varint(len(value)) + value


def index(*ids):
    return b"".join(field(1, field(1, sid.encode()) + field(2, field(1, b"title"))) for sid in ids)


def write(path, content=b"data", age=3600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    modified = time.time() - age
    os.utime(path, (modified, modified))
    return path


def satellites(root, sid):
    paths = [write(root / "conversations" / f"{sid}{suffix}") for suffix in app.CONVERSATION_SUFFIXES]
    paths.extend([write(root / "annotations" / f"{sid}.pbtxt"),
                  write(root / "presence" / f"{sid}.lock")])
    brain = root / "brain" / sid
    write(brain / "task.md")
    (brain / "empty-placeholder").mkdir()
    paths.append(brain)
    return paths


def make_db(root, entries, *, fts="internal"):
    root.mkdir(parents=True, exist_ok=True)
    db = root / "conversation_summaries.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT,
            workspace_uris TEXT, last_modified_time INTEGER);
        CREATE TABLE conversation_parents (conversation_id TEXT, parent_conversation_id TEXT);
        CREATE TABLE search_schema_version (version INTEGER);
        INSERT INTO search_schema_version VALUES (1);
    """)
    for sid, cwd in entries:
        con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                    (sid, "", "targetneedle" if sid == A else "keepneedle",
                     json.dumps([Path(cwd).as_uri(), "file:///ignored"]) if cwd else "[]",
                     int((time.time() - 3600) * 1000)))
    con.executemany("INSERT INTO conversation_parents VALUES (?, ?)", [(A, B), (B, A), (B, C)])
    if fts == "internal":
        con.execute("CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id UNINDEXED, preview)")
        con.execute("INSERT INTO conversations_fts SELECT conversation_id, preview FROM conversation_summaries")
    elif fts == "external":
        con.execute("CREATE VIRTUAL TABLE conversations_fts USING fts5("
                    "conversation_id UNINDEXED, preview, content='conversation_summaries')")
        con.execute("INSERT INTO conversations_fts(conversations_fts) VALUES ('rebuild')")
    elif fts == "contentless":
        con.execute("CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id, preview, content='')")
    elif fts == "unknown":
        con.execute("CREATE VIRTUAL TABLE conversations_fts USING fts5(body)")
    con.commit()
    con.close()
    return db


def snapshot(root):
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in root.rglob("*") if path.is_file() and not path.is_symlink()}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.root = self.home / ".gemini" / self.agent_folder
        self.root.mkdir(parents=True)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(agent_registry, "cli_processes_running", return_value=False).start()
        mock.patch.object(agent_registry, "require_closed").start()
        mock.patch.object(agent_registry, "is_installed", return_value=True).start()
        mock.patch.object(agent_delete, "prune_roots", return_value={
            self.agent_folder.replace("-", "_"): [self.root / folder for folder in
                                                   ("brain", "conversations", "annotations")]
        }).start()
        mock.patch.object(agent_delete, "move_to_trash", side_effect=AssertionError("禁止 Finder")).start()

    def assert_no_backups(self, result):
        self.assertNotIn("backups", result)
        self.assertEqual([p for p in self.home.rglob("*.session-analyzer.bak*")], [])


class AppTests(Fixture):
    agent_folder = "antigravity"

    def setUp(self):
        super().setUp()
        make_db(self.root, [(A, None)])
        write(self.root / "agyhub_summaries_proto.pb", index(B))
        self.storage = self.home / "Library/Application Support/Antigravity/app_storage.json"

    def test_live_union_and_all_orphan_satellites(self):
        live_a = satellites(self.root, A)
        live_b = satellites(self.root, B)
        orphan = satellites(self.root, C)
        write(self.root / "conversations" / f"{D}.db.backup")
        write(self.root / "brain" / "memory" / "keep.md")
        before = snapshot(self.home)
        state = app.collect(self.home)
        self.assertTrue(state["read_ok"])
        self.assertEqual(state["live_count"], 2)
        self.assertEqual(state["live_size"], sum(c.dir_size(p) for p in live_a + live_b))
        self.assertEqual({r["target"]["path"] for r in state["residues"]}, {str(p) for p in orphan})
        self.assertEqual({r["category"] for r in state["residues"]}, {"satellite"})
        self.assertEqual(before, snapshot(self.home))
        result = app.clean(state["residues"], "rm")
        self.assertFalse(result["failed"])
        self.assertTrue(all(not p.exists() for p in orphan))
        self.assertTrue(all(p.exists() for p in live_a + live_b))
        self.assertTrue((self.root / "brain" / B / "empty-placeholder").is_dir())
        self.assertTrue((self.root / "brain/memory/keep.md").is_file())

    def test_layout_keys_removed_and_live_preserved(self):
        obj = {app.LAYOUT_PREFIX + sid: {"tabs": [sid]} for sid in (A, B, C, D)}
        obj.update({"unrelated": C, app.LAYOUT_PREFIX + "not-a-uuid": 1})
        original = json.dumps(obj, indent=2).encode()
        write(self.storage, original)
        state = app.collect(self.home)
        rows = state["residues"]
        self.assertEqual({r["session_id"] for r in rows}, {C, D})
        self.assertTrue(all(r["category"] == "ui_state" and not r["reversible"] for r in rows))
        with mock.patch.object(c, "write_json_atomic", wraps=c.write_json_atomic) as atomic:
            result = app.clean(rows, "rm")
        atomic.assert_called_once()
        self.assertEqual(result["hard_deleted"], 2)
        self.assert_no_backups(result)
        del obj[app.LAYOUT_PREFIX + C]
        del obj[app.LAYOUT_PREFIX + D]
        self.assertEqual(json.loads(self.storage.read_text()), obj)

    def test_events_report_only_and_live_references_protected(self):
        write(self.storage, json.dumps({app.LAYOUT_PREFIX + C: {}}))
        folder = self.root / "sidecar_data/swarm/swarm_board/events"
        orphan = write(folder / "orphan.json", json.dumps({"timestampMs": 1, "payload": {"id": C}}))
        mixed = write(folder / "mixed.json", json.dumps({"payload": [A, C]}))
        unknown = write(folder / "unknown.json", json.dumps({"payload": D}))
        state = app.collect(self.home)
        events = [r for r in state["residues"] if r["report_only"]]
        self.assertEqual([r["target"]["path"] for r in events], [str(orphan)])
        app.clean(state["residues"], "rm")
        self.assertTrue(all(p.exists() for p in (orphan, mixed, unknown)))

    def test_unreadable_source_never_produces_orphans(self):
        satellites(self.root, C)
        for malformed in (b"\x0a\xff", b"\x10\x01", b"\x0a\x40\x0a\x01x"):
            write(self.root / "agyhub_summaries_proto.pb", malformed)
            state = app.collect(self.home)
            self.assertFalse(state["read_ok"])
            self.assertEqual(state["residues"], [])
        (self.root / "agyhub_summaries_proto.pb").unlink()
        write(self.root / "conversation_summaries.db", b"bad database")
        self.assertFalse(app.collect(self.home)["read_ok"])

    def test_missing_and_empty_sources_are_distinct(self):
        (self.root / "agyhub_summaries_proto.pb").unlink()
        (self.root / "conversation_summaries.db").unlink()
        self.assertFalse(app.collect(self.home)["read_ok"])
        write(self.root / "agyhub_summaries_proto.pb", b"")
        self.assertTrue(app.collect(self.home)["read_ok"])

    def test_app_guard_precedes_all_writes(self):
        satellites(self.root, C)
        state = app.collect(self.home)
        before = snapshot(self.home)
        with mock.patch.object(agent_registry, "require_closed", side_effect=ValueError("running")) as guard:
            with self.assertRaises(ValueError):
                app.clean(state["residues"], "rm")
        guard.assert_called_once_with("antigravity")
        self.assertEqual(before, snapshot(self.home))


    def test_live_sessions_flag_db_only_row(self):
        state = app.collect(self.home)
        listed = {s["id"]: s for s in state["cli_sessions"]}
        # 库里有、侧栏索引里没有的行如实标出，界面里看不到的它也能在这里删
        self.assertEqual(listed[A]["title"], "仅数据库 · targetneedle")
        self.assertEqual((listed[A]["source"], listed[A]["project_id"]), ("App", "(no-workspace)"))
        self.assertEqual((listed[B]["title"], listed[B]["source"]), ("title", "索引"))
        self.assertEqual(state["live_count"], len(listed))


class AppDeleteTests(Fixture):
    """网页点名删除 Antigravity App 的存活会话。"""
    agent_folder = "antigravity"

    def setUp(self):
        super().setUp()
        self.pb = self.root / "agyhub_summaries_proto.pb"
        self.storage = self.home / "Library/Application Support/Antigravity/app_storage.json"

    def seed(self):
        # A 主会话（索引 + 库 + 文件 + 布局键）；B 是 A 的子 Agent（只在库里，带文件）；C 无关的空会话
        make_db(self.root, [(A, None), (B, None), (C, None)])
        with closing(sqlite3.connect(self.root / "conversation_summaries.db")) as con, con:
            for col in ("parent_conversation_id TEXT", "step_count INTEGER", "source TEXT"):
                con.execute(f"ALTER TABLE conversation_summaries ADD COLUMN {col}")
            con.executemany(
                "UPDATE conversation_summaries SET parent_conversation_id=?, step_count=?, source=? "
                "WHERE conversation_id=?",
                [(None, 923, "", A), (A, 4, "", B), (None, 0, "CORTEX_TRAJECTORY_SOURCE_CLI", C)])
        write(self.pb, index(A, C))
        self.files = {sid: satellites(self.root, sid) for sid in (A, B, C)}
        write(self.storage, json.dumps({app.LAYOUT_PREFIX + A: {}, app.LAYOUT_PREFIX + C: {}, "unrelated": 1}))

    def assert_live(self, expected):
        state = app.collect(self.home)
        self.assertTrue(state["read_ok"])
        self.assertEqual({s["id"] for s in state["cli_sessions"]}, expected)
        self.assertEqual(state["live_count"], len(expected))
        return state

    def test_live_sessions_show_steps_source_and_flags(self):
        self.seed()
        listed = {s["id"]: s for s in self.assert_live({A, B, C})["cli_sessions"]}
        self.assertEqual((listed[A]["steps"], listed[A]["source"]), (923, "App"))
        # B 只在库里、不在索引里：标题取数据库预览
        self.assertEqual(listed[B]["title"], "子 Agent · keepneedle")
        self.assertEqual((listed[C]["steps"], listed[C]["source"]), (0, "CLI/ACP"))
        self.assertEqual(listed[C]["title"], "空会话 · title")
        self.assertEqual(listed[A]["size"], sum(c.dir_size(p) for p in self.files[A]) + len(index(A)))

    def test_delete_removes_every_location_and_cascades_children(self):
        self.seed()
        result = app.delete_cli_session(A, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertEqual({sid for sid, _ in proto.strict_records(self.pb.read_bytes())}, {C})
        self.assertEqual({r["conversation_id"] for r in app._summary_rows(self.root)}, {C})
        self.assertTrue(all(not p.exists() for p in self.files[A] + self.files[B]))
        self.assertTrue(all(p.exists() for p in self.files[C]))
        obj = json.loads(self.storage.read_text())
        self.assertNotIn(app.LAYOUT_PREFIX + A, obj)
        self.assertIn(app.LAYOUT_PREFIX + C, obj)
        self.assertEqual(obj["unrelated"], 1)
        # 删完没有留下孤儿：子 Agent 跟着父会话一起走
        self.assertEqual(self.assert_live({C})["residues"], [])
        self.assert_no_backups(result)

    def test_delete_child_alone_keeps_parent(self):
        self.seed()
        result = app.delete_cli_session(B, "rm", home=self.home)
        self.assertEqual(result["failed"], [])
        self.assertEqual({r["conversation_id"] for r in app._summary_rows(self.root)}, {A, C})
        self.assertTrue(all(not p.exists() for p in self.files[B]))
        self.assertTrue(all(p.exists() for p in self.files[A] + self.files[C]))
        self.assert_live({A, C})

    def test_delete_requires_closed_app_known_id_and_mode(self):
        self.seed()
        before = snapshot(self.home)
        with mock.patch.object(agent_registry, "require_closed", side_effect=ValueError("running")) as guard:
            with self.assertRaises(ValueError):
                app.delete_cli_session(A, "rm", home=self.home)
        guard.assert_called_once_with("antigravity")
        for sid, mode in ((D, "rm"), (A, "undo")):
            with self.subTest(sid=sid, mode=mode), self.assertRaises(ValueError):
                app.delete_cli_session(sid, mode, home=self.home)
        self.assertEqual(before, snapshot(self.home))

    def test_delete_refuses_recently_updated_files(self):
        self.seed()
        write(self.root / "conversations" / f"{A}.pb", age=0)
        before = snapshot(self.home)
        with self.assertRaises(ValueError):
            app.delete_cli_session(A, "rm", home=self.home)
        self.assertEqual(before, snapshot(self.home))


class AppOrphanTests(Fixture):
    agent_folder = "antigravity"

    def make_parents(self, parents, *, fts="internal"):
        db = make_db(self.root, [(sid, None) for sid in parents], fts=fts)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("ALTER TABLE conversation_summaries ADD COLUMN parent_conversation_id TEXT")
            con.executemany("UPDATE conversation_summaries SET parent_conversation_id=? WHERE conversation_id=?",
                            [(parent, sid) for sid, parent in parents.items()])
        return db

    def assert_breakdown(self, state, expected):
        self.assertTrue(state["read_ok"])
        self.assertEqual(state["live_breakdown"], [{"label": label, "count": count} for label, count in expected])
        self.assertEqual(sum(item["count"] for item in state["live_breakdown"]), state["live_count"])

    def test_live_children_and_proto_only_main(self):
        self.make_parents({A: None, B: A, C: B})
        write(self.root / "agyhub_summaries_proto.pb", index(A, B, C, D))
        before = snapshot(self.home)
        state = app.collect(self.home)
        self.assert_breakdown(state, [("主会话", 2), ("子 Agent", 2)])
        self.assertEqual(state["residues"], [])
        self.assertEqual(before, snapshot(self.home))

    def test_multilevel_orphans_and_satellites(self):
        self.make_parents({C: B, B: A, A: D})
        pb = write(self.root / "agyhub_summaries_proto.pb", index(A, B))
        orphan_files = satellites(self.root, C)
        before = snapshot(self.home)
        state = app.collect(self.home)
        self.assert_breakdown(state, [])
        self.assertEqual(state["live_count"], 0)
        self.assertEqual(state["live_size"], 0)
        indexes = [r for r in state["residues"] if r["category"] == "index"]
        summaries = [r for r in state["residues"] if r["category"] == "db_row"]
        self.assertEqual({r["session_id"] for r in indexes}, {A, B})
        self.assertEqual({r["session_id"] for r in summaries}, {A, B, C})
        self.assertTrue(all(not r["reversible"] for r in indexes + summaries))
        self.assertTrue(all(r["location"] == f'{pb} › {r["session_id"]}' for r in indexes))
        self.assertTrue(all(r["location"] == f'{self.root / "conversation_summaries.db"} › conversation_summaries'
                            for r in summaries))
        self.assertEqual(sum(r["size"] for r in indexes), len(index(A, B)))
        self.assertEqual({r["target"]["path"] for r in state["residues"] if r["category"] == "satellite"},
                         {str(path) for path in orphan_files})
        self.assertEqual(before, snapshot(self.home))
        with mock.patch.object(app, "collect", wraps=app.collect) as collect:
            result = app.clean(state["residues"], "rm")
        collect.assert_called_once_with(self.home)
        self.assertFalse(result["failed"])
        self.assertEqual(pb.read_bytes(), b"")
        self.assertEqual(app._summary_rows(self.root), [])
        self.assertTrue(all(not path.exists() for path in orphan_files))
        self.assert_no_backups(result)

    def test_cli_parent_protects_child_and_app_peer_stays_raw(self):
        self.make_parents({A: D, B: C})
        make_db(self.home / ".gemini/antigravity-cli", [(C, None)])
        state = app.collect(self.home)
        self.assert_breakdown(state, [("子 Agent", 1)])
        self.assertEqual({r["session_id"] for r in state["residues"]}, {A})
        self.assertEqual(app.peer_live_ids(self.home, "antigravity"), {A, B})

    def test_legacy_db_without_parent_column(self):
        make_db(self.root, [(A, None), (B, None)])
        write(self.root / "agyhub_summaries_proto.pb", index(B, C))
        state = app.collect(self.home)
        self.assert_breakdown(state, [("主会话", 3)])
        self.assertEqual(state["residues"], [])

    def test_missing_parent_metadata_does_not_invent_orphans(self):
        self.make_parents({A: "", B: None})
        state = app.collect(self.home)
        self.assert_breakdown(state, [("主会话", 2)])
        self.assertEqual(state["residues"], [])

    def test_parent_cycle_reaches_fixed_point_without_deletion(self):
        self.make_parents({A: B, B: A})
        state = app.collect(self.home)
        self.assert_breakdown(state, [("子 Agent", 2)])
        self.assertEqual(state["residues"], [])

    def test_clean_preserves_other_bytes_rows_and_fts(self):
        db = self.make_parents({A: D, B: None, C: B})
        kept = index(B) + field(2, field(1, B.encode()) + b"\x10\x05") + index(C)
        pb = write(self.root / "agyhub_summaries_proto.pb",
                   index(A) + kept + field(2, field(1, A.encode()) + b"\x10\x06") + index(A))
        live_files = satellites(self.root, B)
        before_files = snapshot(self.root / "brain")
        with closing(sqlite3.connect(db)) as con, con:
            kept_rows = con.execute("SELECT * FROM conversation_summaries WHERE conversation_id!=?", (A,)).fetchall()
            kept_parents = con.execute("SELECT * FROM conversation_parents WHERE conversation_id!=? AND parent_conversation_id!=?",
                                       (A, A)).fetchall()
            kept_fts = con.execute("SELECT rowid, * FROM conversations_fts WHERE conversation_id!=?", (A,)).fetchall()
        state = app.collect(self.home)
        self.assert_breakdown(state, [("主会话", 1), ("子 Agent", 1)])
        self.assertEqual(state["live_size"], sum(c.dir_size(path) for path in live_files))
        with mock.patch.object(app, "_write_bytes_atomic", wraps=app._write_bytes_atomic) as atomic:
            result = app.clean(list(reversed(state["residues"])))
        atomic.assert_called_once()
        self.assertFalse(result["failed"])
        self.assertEqual(pb.read_bytes(), kept)
        self.assertEqual(snapshot(self.root / "brain"), before_files)
        with closing(sqlite3.connect(db)) as con, con:
            self.assertEqual(con.execute("SELECT * FROM conversation_summaries").fetchall(), kept_rows)
            self.assertEqual(con.execute("SELECT * FROM conversation_parents").fetchall(), kept_parents)
            self.assertEqual(con.execute("SELECT rowid, * FROM conversations_fts").fetchall(), kept_fts)
            self.assertEqual(con.execute("SELECT rowid FROM conversations_fts WHERE conversations_fts MATCH 'targetneedle'").fetchall(), [])
            self.assertEqual(len(con.execute("SELECT rowid FROM conversations_fts WHERE conversations_fts MATCH 'keepneedle'").fetchall()), 2)
            self.assertEqual(con.execute("SELECT * FROM search_schema_version").fetchall(), [(1,)])
        self.assert_no_backups(result)

    def test_clean_external_content_fts(self):
        db = self.make_parents({A: D, B: None}, fts="external")
        result = app.clean(app.collect(self.home)["residues"], "rm")
        self.assertFalse(result["failed"])
        with closing(sqlite3.connect(db)) as con, con:
            self.assertEqual(con.execute("SELECT rowid FROM conversations_fts WHERE conversations_fts MATCH 'targetneedle'").fetchall(), [])
            self.assertEqual(len(con.execute("SELECT rowid FROM conversations_fts WHERE conversations_fts MATCH 'keepneedle'").fetchall()), 1)
        self.assert_no_backups(result)

    def test_restored_parent_skips_stale_orphans_and_satellites(self):
        self.make_parents({A: D, B: A})
        pb = write(self.root / "agyhub_summaries_proto.pb", index(A, B))
        satellites(self.root, A)
        state = app.collect(self.home)
        pb.write_bytes(index(A, B, D))
        before = snapshot(self.home)
        result = app.clean(state["residues"], "rm")
        self.assertFalse(result["failed"])
        self.assertEqual(result["cleaned"], 0)
        self.assertEqual(before, snapshot(self.home))

    def test_recheck_unknown_proto_fails_without_writes(self):
        self.make_parents({A: D})
        pb = write(self.root / "agyhub_summaries_proto.pb", index(A))
        state = app.collect(self.home)
        pb.write_bytes(b"\x10\x01")
        before = snapshot(self.home)
        result = app.clean(state["residues"], "rm")
        self.assertEqual({r["rid"] for r in result["failed"]}, {r["rid"] for r in state["residues"]})
        self.assertEqual(before, snapshot(self.home))

    def test_unknown_fts_preserves_database(self):
        self.make_parents({A: D}, fts="unknown")
        before = snapshot(self.home)
        result = app.clean(app.collect(self.home)["residues"], "rm")
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(before, snapshot(self.home))
        self.assert_no_backups(result)

    def test_orphan_clean_respects_app_guard_and_report_only(self):
        self.make_parents({A: D})
        write(self.root / "agyhub_summaries_proto.pb", index(A))
        items = app.collect(self.home)["residues"]
        before = snapshot(self.home)
        with mock.patch.object(agent_registry, "require_closed", side_effect=ValueError("running")):
            with self.assertRaises(ValueError):
                app.clean(items, "rm")
        self.assertEqual(before, snapshot(self.home))
        for item in items:
            item["report_only"] = True
        result = app.clean(items, "rm")
        self.assertFalse(result["failed"])
        self.assertEqual(result["cleaned"], 0)
        self.assertEqual(before, snapshot(self.home))

    def test_proto_changed_before_write_is_preserved(self):
        self.make_parents({A: D})
        pb = write(self.root / "agyhub_summaries_proto.pb", index(A))
        items = [r for r in app.collect(self.home)["residues"] if r["category"] == "index"]
        remove = proto.validated_remove_entries

        def concurrent_change(data, ids):
            updated = remove(data, ids)
            pb.write_bytes(index(A, B))
            return updated

        with mock.patch.object(proto, "validated_remove_entries", side_effect=concurrent_change):
            result = app.clean(items, "rm")
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(pb.read_bytes(), index(A, B))
        self.assertEqual(len(app._summary_rows(self.root)), 1)
        self.assert_no_backups(result)


class CLITests(Fixture):
    agent_folder = "antigravity-cli"

    def setUp(self):
        super().setUp()
        self.cwd = self.home / "project with spaces"
        self.cwd.mkdir()
        self.missing = self.home / "missing-project"
        self.db = make_db(self.root, [(A, self.cwd), (B, self.missing), (C, None)])
        self.paths_a = satellites(self.root, A)
        self.paths_b = satellites(self.root, B)
        self.cache = write(self.root / "cache/last_conversations.json", json.dumps({
            str(self.cwd): A, "/second": A, str(self.missing): B}))
        self.proto = write(self.root / "jetbox_summaries_proto.pb", index(A, B, C))
        write(self.root / "settings.json", '{"keep":true}')
        write(self.root / "history.jsonl", A)
        write(self.home / ".gemini/GEMINI.md", "memory")

    def delete(self, sid=A):
        return cli.delete_cli_session(sid, "rm", home=self.home)

    def test_scan_groups_and_summary_without_files(self):
        before = snapshot(self.home)
        agent = cli.scan(self.root)
        self.assertEqual(agent["session_count"], 3)
        projects = {p["id"]: p for p in agent["projects"]}
        self.assertEqual(set(projects), {str(self.cwd), str(self.missing), "(no-workspace)"})
        self.assertFalse(projects[str(self.cwd)]["orphan"])
        self.assertTrue(projects[str(self.missing)]["orphan"])
        self.assertEqual(projects[str(self.cwd)]["sessions"][0]["title"], "targetneedle")
        self.assertEqual(projects["(no-workspace)"]["sessions"][0]["size"], 0)
        self.assertEqual(before, snapshot(self.home))

    def test_collect_live_residues_logs_and_read_only(self):
        orphan = satellites(self.root, D)
        stale = write(self.root / "log/old.log", age=31 * 86400)
        recent = write(self.root / "log/recent.log", age=29 * 86400)
        other = write(self.root / "log/not-log.txt", age=31 * 86400)
        (self.root / "cli.log").symlink_to(stale)
        (self.root / "log/link.log").symlink_to(stale)
        before = snapshot(self.home)
        state = cli.collect(self.home)
        self.assertTrue(state["read_ok"])
        self.assertEqual(state["live_count"], 3)
        sessions = {s["id"]: s for s in state["cli_sessions"]}
        self.assertEqual(set(sessions), {A, B, C})
        self.assertEqual(sessions[A]["project_id"], str(self.cwd))
        self.assertEqual(sessions[C]["project_id"], "(no-workspace)")
        self.assertEqual(state["live_size"], sum(s["size"] for s in sessions.values()))
        self.assertEqual({r["target"]["path"] for r in state["residues"]}, {str(p) for p in orphan + [stale]})
        log = next(r for r in state["residues"] if r["category"] == "log")
        self.assertIsNone(log["session_id"])
        self.assertEqual(before, snapshot(self.home))
        result = cli.clean(state["residues"], "rm")
        self.assertFalse(result["failed"])
        self.assertTrue(recent.exists() and other.exists())
        self.assertTrue((self.root / "cli.log").is_symlink())
        self.assertTrue((self.root / "brain" / B / "empty-placeholder").exists())

    def assert_deleted(self, result):
        self.assertFalse(result["failed"])
        self.assertTrue(all(not p.exists() for p in self.paths_a))
        self.assertTrue(all(p.exists() for p in self.paths_b))
        with sqlite3.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT conversation_id FROM conversation_summaries ORDER BY conversation_id").fetchall(), [(B,), (C,)])
            self.assertEqual(con.execute("SELECT * FROM conversation_parents").fetchall(), [(B, C)])
            self.assertEqual(con.execute("SELECT * FROM conversations_fts WHERE conversation_id=?", (A,)).fetchall(), [])
            self.assertEqual(con.execute("SELECT rowid FROM conversations_fts WHERE conversations_fts MATCH 'targetneedle'").fetchall(), [])
            self.assertEqual(len(con.execute("SELECT rowid FROM conversations_fts WHERE conversations_fts MATCH 'keepneedle'").fetchall()), 2)
            self.assertEqual(con.execute("SELECT * FROM search_schema_version").fetchall(), [(1,)])
        self.assertEqual(json.loads(self.cache.read_text()), {str(self.missing): B})
        self.assertEqual(self.proto.read_bytes(), index(B, C))
        self.assertTrue((self.root / "history.jsonl").exists())
        self.assertTrue((self.home / ".gemini/GEMINI.md").exists())
        self.assert_no_backups(result)

    def test_delete_removes_all_locations_and_preserves_others(self):
        before = {str(p): p.read_bytes() for p in self.paths_b if p.is_file()}
        result = self.delete()
        self.assert_deleted(result)
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.paths_b if p.is_file()})
        self.assertEqual({s["id"] for s in cli.collect(self.home)["cli_sessions"]}, {B, C})

    def test_external_content_fts_deleted_before_summary(self):
        self.db.unlink()
        make_db(self.root, [(A, self.cwd), (B, self.missing), (C, None)], fts="external")
        self.assert_deleted(self.delete())

    def test_summary_only_session_is_deletable(self):
        result = self.delete(C)
        self.assertFalse(result["failed"])
        self.assertEqual({s["id"] for s in cli.collect(self.home)["cli_sessions"]}, {A, B})

    def test_running_or_unknown_process_table_rejects_every_write(self):
        write(self.root / "log/old.log", age=31 * 86400)
        state = cli.collect(self.home)
        for running in (True, None):
            before = snapshot(self.home)
            with mock.patch.object(agent_registry, "cli_processes_running", return_value=running):
                with self.assertRaises(ValueError):
                    self.delete()
                with self.assertRaises(ValueError):
                    cli.clean(state["residues"], "rm")
            self.assertEqual(before, snapshot(self.home))

    def test_recent_presence_conversation_and_wal_reject(self):
        for path in [self.root / "presence" / f"{A}.lock",
                     self.root / "conversations" / f"{A}.db",
                     self.root / "conversations" / f"{A}.db-wal"]:
            os.utime(path, None)
            before = snapshot(self.home)
            with self.assertRaisesRegex(ValueError, "10 分钟"):
                self.delete()
            self.assertEqual(before, snapshot(self.home))
            old = time.time() - 3600
            os.utime(path, (old, old))

    def test_recollect_refuses_unknown_or_disappeared_id(self):
        with self.assertRaises(ValueError):
            self.delete(D)
        with self.assertRaises(ValueError):
            self.delete("../../outside")
        cli.collect(self.home)
        with sqlite3.connect(self.db) as con:
            con.execute("DELETE FROM conversation_summaries WHERE conversation_id=?", (A,))
        before = snapshot(self.home)
        with self.assertRaises(ValueError):
            self.delete()
        self.assertEqual(before, snapshot(self.home))

    def test_malformed_proto_preserved_and_reported(self):
        malformed = b"\x0a\x7f\x0a\x24" + A.encode()
        self.proto.write_bytes(malformed)
        result = self.delete()
        self.assertEqual(self.proto.read_bytes(), malformed)
        self.assertTrue(any("proto" in r["error"] for r in result["failed"]))
        self.assert_no_backups(result)
        self.assertEqual({s["id"] for s in cli.collect(self.home)["cli_sessions"]}, {B, C})

    def test_unknown_fts_and_cache_fail_before_removing_files(self):
        for kind in ("unknown", "contentless"):
            self.db.unlink()
            make_db(self.root, [(A, self.cwd), (B, self.missing)], fts=kind)
            before = snapshot(self.home)
            with self.assertRaises(ValueError):
                self.delete()
            self.assertEqual(before, snapshot(self.home))
        self.db.unlink()
        make_db(self.root, [(A, self.cwd)], fts="internal")
        self.cache.write_text("[]")
        before = snapshot(self.home)
        with self.assertRaises(ValueError):
            self.delete()
        self.assertEqual(before, snapshot(self.home))

    def test_database_failure_rolls_back_all_tables(self):
        with sqlite3.connect(self.db) as con:
            con.execute("CREATE TRIGGER refuse_delete BEFORE DELETE ON conversation_summaries "
                        "BEGIN SELECT RAISE(ABORT, 'private content'); END")
        result = self.delete()
        self.assertTrue(result["failed"])
        self.assertNotIn("private content", json.dumps(result))
        with sqlite3.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 3)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM conversation_parents").fetchone()[0], 3)
            self.assertEqual(len(con.execute("SELECT rowid FROM conversations_fts WHERE conversations_fts MATCH 'targetneedle'").fetchall()), 1)
        self.assertEqual(self.proto.read_bytes(), index(A, B, C))
        self.assertIn(A, self.cache.read_text())

    def test_file_failure_keeps_indexes_for_retry(self):
        with mock.patch.object(agent_delete, "remove_path", side_effect=OSError("private content")):
            result = self.delete()
        self.assertTrue(result["failed"])
        self.assertNotIn("private content", json.dumps(result))
        self.assertEqual(cli.collect(self.home)["live_count"], 3)
        self.assert_no_backups(result)

    def test_unreadable_and_missing_summary_do_not_infer_orphans(self):
        self.db.unlink()
        self.assertFalse(cli.collect(self.home)["read_ok"])
        self.assertEqual(cli.collect(self.home)["residues"], [])
        write(self.db, b"corrupt")
        self.assertFalse(cli.collect(self.home)["read_ok"])
        self.assertEqual(cli.scan(self.root)["session_count"], 0)

    def test_symlink_satellites_are_not_followed(self):
        outside = write(self.home / "outside.txt")
        (self.root / "annotations" / f"{D}.pbtxt").symlink_to(outside)
        self.assertEqual(cli.collect(self.home)["residues"], [])
        target = self.root / "presence" / f"{A}.lock"
        target.unlink()
        target.symlink_to(outside)
        before = snapshot(self.home)
        with self.assertRaises(ValueError):
            self.delete()
        self.assertEqual(before, snapshot(self.home))

    def test_collect_skips_recent_orphan_residue_until_inactive(self):
        orphan = write(self.root / "conversations" / f"{D}.db", b"recent", age=10)
        self.assertEqual(cli.collect(self.home)["residues"], [])
        old = time.time() - 3600
        os.utime(orphan, (old, old))
        state = cli.collect(self.home)
        self.assertEqual({r["session_id"] for r in state["residues"]}, {D})
        result = cli.clean(state["residues"], "rm")
        self.assertEqual(result["failed"], [])
        self.assertFalse(orphan.exists())


class CliProcessGateTests(unittest.TestCase):
    def test_cli_processes_running_ignores_shells_and_arguments(self):
        table = {
            100: (1, "/bin/zsh -c ls ~/.gemini/antigravity-cli"),
            101: (1, "python3 /tmp/tool.py --dir /Users/me/.gemini/antigravity-cli"),
            102: (1, "/Applications/Antigravity.app/Contents/MacOS/Antigravity"),
        }
        self.assertFalse(agent_registry.cli_processes_running("antigravity_cli", table=table))
        table[103] = (1, "/Users/me/.local/bin/agy chat")
        self.assertTrue(agent_registry.cli_processes_running("antigravity_cli", table=table))
        table_cmd = {104: (1, "agy --resume")}
        self.assertTrue(agent_registry.cli_processes_running("antigravity_cli", table=table_cmd))


class PeerLiveTests(Fixture):
    """App 侧栏会显示 agy 建的会话：两端互相引用时，任何一端存活都不算残留。"""
    agent_folder = "antigravity"

    def test_cli_live_sessions_protect_app_side_data(self):
        make_db(self.root, [(A, None)])
        cli_root = self.home / ".gemini" / "antigravity-cli"
        make_db(cli_root, [(C, None)])
        cli_owned = satellites(self.root, C)       # App 目录里属于 CLI 会话的文件
        app_owned_in_cli = satellites(cli_root, A)  # CLI 目录里属于 App 会话的文件
        state = app.collect(self.home)
        self.assertTrue(state["read_ok"])
        self.assertEqual(state["live_count"], 1)
        self.assertFalse({str(p) for p in cli_owned} & {r["target"]["path"] for r in state["residues"]})
        cli_state = cli.collect(self.home)
        self.assertFalse({str(p) for p in app_owned_in_cli}
                         & {r["target"]["path"] for r in cli_state["residues"]})


class ProtoTests(unittest.TestCase):
    def test_strict_removal_preserves_bytes_and_handles_empty(self):
        original = index(A, B, A, C)
        updated, removed = proto.validated_remove_entries(original, {A})
        self.assertEqual(updated, index(B, C))
        self.assertEqual(removed, [A, A])
        self.assertEqual(proto.validated_remove_entries(index(A), {A}), (b"", [A]))
        self.assertEqual(proto.validated_remove_entries(b"", {A}), (b"", []))

    def test_rejects_truncation_unknown_schema_and_inconsistent_roundtrip(self):
        for data in (b"\x0a\xff", b"\x0a\x05\x0a\x01a", b"\x10\x01", field(1, field(2, b""))):
            with self.assertRaises(ValueError):
                proto.validated_remove_entries(data, {A})
        with mock.patch.object(proto, "remove_entries", return_value=(index(C), [A])):
            with self.assertRaises(ValueError):
                proto.validated_remove_entries(index(A, B), {A})


class ProtoAuxRecordTests(unittest.TestCase):
    """2026-11 起 App 侧栏索引顶层多出 field2 附加记录 {1: uuid, 2: 时间戳}。"""

    @staticmethod
    def _ld(field, payload):
        return bytes([(field << 3) | 2, len(payload)]) + payload

    def test_aux_records_are_tolerated_and_removed_with_entry(self):
        import agyhub_summaries as a
        keep, drop = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
        def entry(sid):
            return self._ld(1, self._ld(1, sid.encode()) + self._ld(2, b""))
        def aux(sid):
            return self._ld(2, self._ld(1, sid.encode()) + bytes([0x10, 0x05]))
        data = entry(keep) + entry(drop) + aux(keep) + aux(drop)
        self.assertEqual([sid for sid, _ in a.strict_records(data)], [keep, drop])
        updated, removed = a.validated_remove_entries(data, {drop})
        self.assertEqual(removed, [drop])
        self.assertEqual(updated, entry(keep) + aux(keep))


if __name__ == "__main__":
    unittest.main()
