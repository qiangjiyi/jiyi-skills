from __future__ import annotations

import json
import os
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agent_delete
import residue
import residue_claude as claude


LIVE = "11111111-1111-4111-8111-111111111111"
DELETED = "22222222-2222-4222-8222-222222222222"
CLI = "33333333-3333-4333-8333-333333333333"
CONTINUED = "44444444-4444-4444-8444-444444444444"
ORPHAN = "55555555-5555-4555-8555-555555555555"
DESKTOP = "66666666-6666-4666-8666-666666666666"
ARCHIVED = "77777777-7777-4777-8777-777777777777"
BTW = "88888888-8888-4888-8888-888888888888"


class ClaudeResidueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / ".claude"
        self.project = self.root / "projects" / "encoded"
        self.index = (self.home / "Library" / "Application Support" / "Claude"
                      / "claude-code-sessions" / "account" / "organization")
        home_patch = mock.patch.object(agent_delete, "HOME", self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        proc_patch = mock.patch.object(agent_delete, "_proc_name", return_value=None)
        self.proc = proc_patch.start()
        self.addCleanup(proc_patch.stop)

    def write(self, path, content="data"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def session(self, sid, age=3600):
        path = self.write(self.project / f"{sid}.jsonl", json.dumps({
            "type": "user", "cwd": str(self.home / "work"),
            "message": {"content": [{"type": "text", "text": "问题 " + sid}]},
        }) + "\n")
        # 默认是一小时前的会话，避开 10 分钟活跃保护
        old = time.time() - age
        os.utime(path, (old, old))
        return path

    def desktop(self, sid=LIVE, local_id=DESKTOP, **fields):
        return self.write(self.index / f"local_{local_id}.json", json.dumps({
            "cliSessionId": sid, "sessionId": "local_" + local_id, **fields,
        }))

    def mark_deleted(self, sid=DELETED):
        return self.write(self.index / f"deleted_{sid}", "1795734000000")

    def satellites(self, sid):
        paths = [self.project / sid]
        paths.extend(self.root / sub / sid for sub in ("session-env", "file-history", "tasks"))
        for path in paths:
            self.write(path / "payload.txt")
        paths.append(self.write(self.root / "todos" / f"{sid}-agent-one.json", "[]"))
        return paths

    def collect(self):
        return claude.collect(self.home)

    def test_desktop_deleted_cli_and_continuation_are_classified_read_only(self):
        files = {sid: self.session(sid) for sid in (LIVE, DELETED, CLI, CONTINUED)}
        satellites = self.satellites(DELETED)
        self.write(self.project / LIVE / "subagents" / "agent.jsonl", "live satellite")
        self.desktop(lastAssistantCliSessionId=CONTINUED, isArchived=True)
        self.mark_deleted()
        self.mark_deleted(DESKTOP)
        # 活索引优先于旧删除标记，包括续聊引用。
        self.mark_deleted(LIVE)
        self.mark_deleted(CONTINUED)
        self.write(self.index / "archived-sessions.idx", "not json")
        self.write(self.index / "waiting-input", "not json")
        before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
                  for p in self.home.rglob("*") if p.is_file()}

        result = self.collect()

        self.assertTrue(result["read_ok"])
        self.assertEqual(result["live_count"], 3)
        expected_size = sum(files[sid].stat().st_size for sid in (LIVE, CLI, CONTINUED))
        expected_size += len("live satellite")
        self.assertEqual(result["live_size"], expected_size)
        self.assertEqual([s["id"] for s in result["cli_sessions"]], [CLI])
        self.assertEqual(set(result["cli_sessions"][0]), {"id", "title", "cwd", "mtime", "size", "project_id"})
        self.assertEqual(result["cli_sessions"][0]["project_id"], "encoded")
        self.assertEqual(result["cli_sessions"][0]["cwd"], str(self.home / "work"))
        expected_paths = {str(path) for path in [files[DELETED], *satellites]}
        self.assertEqual({r["target"]["path"] for r in result["residues"]}, expected_paths)
        for item in result["residues"]:
            self.assertEqual(item["category"], "satellite")
            self.assertTrue(item["reversible"])
            self.assertEqual(item["title"], "问题 " + DELETED)
        after = {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
                 for p in self.home.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_absent_desktop_index_means_all_sessions_are_cli(self):
        for sid in (LIVE, CLI):
            self.session(sid)
        result = self.collect()
        self.assertTrue(result["read_ok"])
        self.assertEqual(result["live_count"], 2)
        self.assertEqual({s["id"] for s in result["cli_sessions"]}, {LIVE, CLI})
        self.assertEqual(result["residues"], [])
        self.assertEqual(result["live_breakdown"], [{"label": "命令行", "count": 2}])

    def test_live_breakdown_classifies_desktop_btw_cli_archived(self):
        for sid in (LIVE, BTW, ARCHIVED, CLI, DELETED):
            self.session(sid)
        self.desktop(LIVE, local_id="aaaa1111-1111-4111-8111-111111111111")
        self.desktop(BTW, local_id="bbbb2222-2222-4222-8222-222222222222",
                     forkedFromSessionId=LIVE)
        self.desktop(ARCHIVED, local_id="cccc3333-3333-4333-8333-333333333333",
                     isArchived=True)
        self.mark_deleted()

        result = self.collect()

        self.assertTrue(result["read_ok"])
        self.assertEqual(result["live_count"], 4)
        self.assertEqual(result["live_breakdown"], [
            {"label": "桌面", "count": 1},
            {"label": "btw 旁支", "count": 1},
            {"label": "命令行", "count": 1},
            {"label": "已归档", "count": 1},
        ])
        self.assertEqual(sum(item["count"] for item in result["live_breakdown"]),
                         result["live_count"])
        self.assertEqual([s["id"] for s in result["cli_sessions"]], [CLI])
        # 桌面版已删除只进残留，不计入 live_breakdown 任一类。
        self.assertEqual({r["session_id"] for r in result["residues"]}, {DELETED})

    def test_any_unarchived_index_keeps_sid_out_of_archived(self):
        self.session(LIVE)
        self.desktop(LIVE, local_id="arch1", isArchived=True)
        self.desktop(LIVE, local_id="arch2", isArchived=False)
        result = self.collect()
        self.assertEqual(result["live_breakdown"], [{"label": "桌面", "count": 1}])

        self.desktop(LIVE, local_id="arch3", isArchived=True, forkedFromSessionId=CLI)
        result = self.collect()
        self.assertEqual(result["live_breakdown"], [{"label": "btw 旁支", "count": 1}])

    def test_archived_btw_with_missing_parent_is_residue(self):
        path = self.session(BTW)
        satellites = self.satellites(BTW)
        index = self.desktop(BTW, local_id=BTW, isArchived=True,
                             forkedFromSessionId="local_" + DESKTOP)

        result = self.collect()

        self.assertEqual(result["live_count"], 0)
        self.assertEqual(result["cli_sessions"], [])
        locations = {r["location"] for r in result["residues"]}
        self.assertEqual(locations, {str(p) for p in [path, *satellites, index]})
        self.assertEqual({r["category"] for r in result["residues"]
                          if r["location"] == str(index)}, {"index"})

        claude.clean(result["residues"], "rm")
        for removed in [path, *satellites, index]:
            self.assertFalse(removed.exists())

    def test_archived_btw_with_live_parent_is_deletable_cli_session(self):
        self.session(LIVE)
        parent = self.desktop(LIVE, local_id=DESKTOP)
        path = self.session(BTW)
        index = self.desktop(BTW, local_id=BTW, isArchived=True,
                             forkedFromSessionId="local_" + DESKTOP)

        result = self.collect()

        self.assertEqual(result["residues"], [])
        self.assertEqual(result["live_breakdown"], [
            {"label": "桌面", "count": 1}, {"label": "已归档", "count": 1}])
        self.assertEqual([s["id"] for s in result["cli_sessions"]], [BTW])
        self.assertTrue(result["cli_sessions"][0]["title"].startswith("已归档旁支 · "))

        deleted = claude.delete_cli_session(BTW, "rm")
        self.assertEqual(deleted["failed"], [])
        self.assertFalse(path.exists())
        self.assertFalse(index.exists())
        self.assertTrue(parent.exists())
        with self.assertRaises(ValueError):
            claude.delete_cli_session(LIVE, "rm")

    def test_unarchived_btw_or_plain_archived_stay_untouched(self):
        self.session(BTW)
        self.desktop(BTW, local_id=BTW, forkedFromSessionId="local_" + DESKTOP)
        self.session(ARCHIVED)
        self.desktop(ARCHIVED, local_id=ARCHIVED, isArchived=True)

        result = self.collect()

        self.assertEqual(result["residues"], [])
        self.assertEqual(result["cli_sessions"], [])
        self.assertEqual(result["live_count"], 2)

    def test_indexes_from_multiple_accounts_are_unioned(self):
        self.session(LIVE)
        self.session(CONTINUED)
        self.desktop()
        other = self.index.parents[1] / "other-account" / "other-org"
        self.write(other / "local_second.json", json.dumps({"lastAssistantCliSessionId": CONTINUED}))
        self.assertEqual(self.collect()["cli_sessions"], [])
        self.assertEqual(self.collect()["live_count"], 2)

    def test_unreadable_or_malformed_index_fails_closed(self):
        self.session(CLI)
        path = self.desktop()
        for raw in ("{broken", "[]", '{"cliSessionId": []}', "\ufffd"):
            with self.subTest(raw=raw):
                path.write_text(raw)
                self.assertEqual(self.collect(), residue.empty_collect(read_ok=False))
        self.desktop()
        real_iterdir = Path.iterdir

        def unreadable(path):
            if path == self.index:
                raise PermissionError("private contents")
            return real_iterdir(path)

        with mock.patch.object(Path, "iterdir", unreadable):
            self.assertEqual(self.collect(), residue.empty_collect(read_ok=False))
            with self.assertRaises(ValueError):
                claude.delete_cli_session(CLI, "rm")

    def test_unreadable_project_cannot_create_false_orphans(self):
        self.session(LIVE)
        self.satellites(LIVE)
        real_iterdir = Path.iterdir

        def unreadable(path):
            if path == self.project:
                raise PermissionError()
            return real_iterdir(path)

        with mock.patch.object(Path, "iterdir", unreadable):
            self.assertEqual(self.collect(), residue.empty_collect(read_ok=False))

    def test_orphans_are_uuid_only_and_based_on_jsonl_presence(self):
        self.session(LIVE)
        self.satellites(LIVE)
        # 即使 projects 留有同名卫星目录，没有 jsonl 仍属孤儿。
        (self.project / ORPHAN).mkdir()
        expected = set()
        for sub in ("session-env", "file-history", "tasks"):
            path = self.root / sub / ORPHAN
            self.write(path / "payload.txt")
            expected.add(str(path))
            self.write(self.root / sub / "unknown" / "keep.txt")
        result = self.collect()
        self.assertEqual({r["target"]["path"] for r in result["residues"]}, expected)

    def test_stale_process_state_keeps_live_and_unqueryable_processes(self):
        for filename in ("10.json", "11.json", "12.json", "13.json", "other.json", "14.txt"):
            self.write(self.root / "sessions" / filename, "{}")
        (self.root / "sessions" / "15.json").mkdir()
        self.proc.side_effect = lambda pid: {10: "", 11: "python", 12: "/bin/Claude", 13: None}[pid]
        result = self.collect()
        self.assertEqual({Path(r["target"]["path"]).name for r in result["residues"]},
                         {"10.json", "11.json"})

    def test_clean_keeps_markers_live_satellites_and_memory(self):
        deleted_file = self.session(DELETED)
        removed = self.satellites(DELETED)
        self.session(LIVE)
        self.desktop()
        marker = self.mark_deleted()
        desktop_marker = self.mark_deleted(DESKTOP)
        for sub in ("session-env", "file-history", "tasks"):
            (self.root / sub / LIVE).mkdir()
        memory = self.write(self.project / "memory" / "MEMORY.md", "keep memory")
        empty_project = self.root / "projects" / "empty-project"
        empty_project.mkdir()

        result = claude.clean(self.collect()["residues"], "rm")

        self.assertEqual(result["failed"], [])
        self.assertEqual(result["cleaned"], 6)
        self.assertEqual(result["trashed_bytes"], 0)
        for path in [deleted_file, *removed, empty_project]:
            self.assertFalse(path.exists())
        for path in (marker, desktop_marker):
            self.assertEqual(path.read_text(), "1795734000000")
        self.assertEqual(memory.read_text(), "keep memory")
        for sub in ("session-env", "file-history", "tasks"):
            self.assertTrue((self.root / sub / LIVE).is_dir())

    def test_deleted_title_uses_first_user_message(self):
        path = self.session(DELETED)
        rows = [[], {"type": "assistant", "message": {"content": "assistant"}},
                {"type": "user", "message": {"content": "first user"}}]
        path.write_text("\n".join(json.dumps(row) for row in rows))
        self.mark_deleted()
        self.assertEqual(self.collect()["residues"][0]["title"], "first user")

    def test_delete_rejects_desktop_deleted_and_unknown_ids(self):
        for sid in (LIVE, CONTINUED, DELETED):
            self.session(sid)
        self.desktop(lastAssistantCliSessionId=CONTINUED)
        self.mark_deleted()
        with mock.patch.object(agent_delete, "delete_claude_sessions") as delete:
            for sid in (LIVE, CONTINUED, DELETED, CLI, "../escape"):
                with self.subTest(sid=sid), self.assertRaises(ValueError):
                    claude.delete_cli_session(sid, "rm")
            delete.assert_not_called()

    def test_delete_rechecks_index_after_previous_collect(self):
        self.session(CLI)
        self.assertEqual(self.collect()["cli_sessions"][0]["id"], CLI)
        self.desktop(CLI)
        with self.assertRaises(ValueError):
            claude.delete_cli_session(CLI, "rm")

    def test_delete_cli_removes_satellites_todos_and_history_rows(self):
        path = self.session(CLI)
        satellites = self.satellites(CLI)
        kept = self.session(LIVE)
        kept_todo = self.write(self.root / "todos" / f"{LIVE}-agent.json", "[]")
        history = self.write(self.root / "history.jsonl", "\n".join(
            json.dumps({"sessionId": sid, "project": str(self.home / "work")})
            for sid in (CLI, LIVE)
        ) + "\n")
        result = claude.delete_cli_session(CLI, "rm")

        self.assertEqual(set(result), set(residue.make_result()))
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["hard_deleted"], 1)
        self.assertEqual(list(self.root.glob("history.jsonl.session-analyzer.bak*")), [])
        self.assertNotIn(CLI, history.read_text())
        self.assertIn(LIVE, history.read_text())
        for deleted in [path, *satellites]:
            self.assertFalse(deleted.exists())
            self.assertIn(str(deleted), result["removed"])
        self.assertTrue(kept.exists())
        self.assertTrue(kept_todo.exists())

    def test_delete_rejects_recently_active_session(self):
        path = self.session(CLI, age=60)
        self.assertEqual([x["id"] for x in self.collect()["cli_sessions"]], [CLI])
        with self.assertRaises(ValueError):
            claude.delete_cli_session(CLI, "rm")
        self.assertTrue(path.exists())

    def test_delete_failure_details_are_not_exposed(self):
        self.session(CLI)
        with mock.patch.object(agent_delete, "delete_claude_sessions", return_value={
            "removed": [], "history_rows": 0, "errors": ["secret content"],
        }):
            result = claude.delete_cli_session(CLI, "rm")
        self.assertEqual(len(result["failed"]), 1)
        self.assertNotIn("secret content", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
