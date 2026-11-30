"""v2 路由直接调用，不监听端口，也不读取真实 Agent 数据。"""
import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agent_registry
import build_report
import residue
import server


class ServerV2Test(unittest.TestCase):
    def setUp(self):
        self.data = {"schema": 2, "agents": [
            {"key": key, "installed": True, "cli_sessions": [{"id": "allowed"}],
             "residues": [{"target": {"kind": "path", "path": "/forged"}}]}
            for key in ("codex", "claude", "antigravity_cli")
        ]}
        self.collected = residue.empty_collect()
        self.collected.update(live_count=5, live_size=100, cli_sessions=[{"id": "allowed"}])
        self.real_residue = residue.make(
            "codex", "gone", "log", "/fixture/log", 12, True,
            residue.path_target("/fixture/log"),
        )
        self.collected["residues"] = [self.real_residue]
        self.result = residue.make_result()
        self.result["cleaned"] = 1
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(server, "DATA", self.data))
        self.stack.enter_context(mock.patch.object(server, "TOKEN", "test-token"))
        self.stack.enter_context(mock.patch.object(server, "TPL", "const DATA = __REPORT_DATA__; const CFG = __DELETE_CONFIG__;"))
        self.collect = self.patch(server.residue, "collect_agent", return_value=self.collected)
        self.clean = self.patch(server.residue, "clean_agent", return_value=self.result)
        self.delete = self.patch(server.residue, "delete_cli_session", return_value=self.result)
        self.check = self.patch(server.guard, "check", return_value={"ok": True, "reason": None, "previous_count": 5})
        self.record = self.patch(server.guard, "record")
        self.running = self.patch(server.agent_registry, "running_apps", return_value=[])
        self.cli_running = self.patch(server.agent_registry, "cli_processes_running", return_value=False)
        self.host = self.patch(server.agent_registry, "host_info", return_value={"key": "zcode"})
        self.close = self.patch(server.close_agents, "close_one", return_value="closed")
        self.refresh = self.patch(server.agent_registry, "refresh_running")
        self.icons = self.patch(server.app_icons, "icons_for", return_value={"codex": "data:image/png;base64,fixture"})

    def patch(self, target, name, **kwargs):
        return self.stack.enter_context(mock.patch.object(target, name, **kwargs))

    def post(self, path="/clean", **kwargs):
        req = {"token": "test-token", "agent": "codex"}
        req.update(kwargs)
        return server.handle_post(path, "127.0.0.1:12345", req)

    def handler(self, path="/", body=b"", host="localhost:12345", length=None):
        handler = object.__new__(server.Handler)
        handler.path = path
        handler.headers = {"Host": host, "Content-Length": str(len(body)) if length is None else length}
        handler.rfile = io.BytesIO(body)
        handler._send = mock.Mock()
        return handler

    def test_bad_host_and_token_for_every_post_route(self):
        for path in ("/clean", "/delete", "/delete-cli-all", "/guard-ack", "/action"):
            for host in ("evil.example", "localhost.evil", "127.0.0.1@evil", "localhost:80:90", ""):
                with self.subTest(path=path, host=host):
                    status, _ = server.handle_post(path, host, {"token": "test-token"})
                    self.assertEqual(status, 403)
            for token in (None, "wrong", [], "非ASCII"):
                self.assertEqual(self.post(path, token=token)[0], 403)
        self.collect.assert_not_called()
        self.close.assert_not_called()
        self.assertEqual(self.post("/action")[0], 404)
        self.assertFalse(hasattr(server, "dispatch"))
        self.assertFalse(hasattr(server, "build_index"))

    def test_handler_rejects_bad_json_and_host(self):
        for body, length in ((b"{", None), (b"[]", None), (b"\xff", None), (b"", "bad"), (b"", "-1")):
            handler = self.handler("/clean", body, length=length)
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], 400)
        handler = self.handler("/clean", b"{", host="evil")
        handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0], 403)

    def test_http_handler_routes_authenticated_request(self):
        payload = json.dumps({"token": "test-token", "agent": "codex"}).encode()
        handler = self.handler("/clean", payload)
        handler.do_POST()
        status, body = handler._send.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["results"][0]["status"], "cleaned")

    def test_need_close_does_not_collect_or_close(self):
        self.running.return_value = ["ChatGPT"]
        status, body = self.post()
        self.assertEqual(status, 200)
        self.assertEqual(body["results"][0]["status"], "need_close")
        self.assertEqual(body["results"][0]["need_close"], ["ChatGPT"])
        self.collect.assert_not_called()
        self.close.assert_not_called()

    def test_host_cannot_be_closed(self):
        self.running.return_value = ["ChatGPT"]
        self.host.return_value = {"key": "codex"}
        _, body = self.post(close_apps=True)
        self.assertEqual(body["results"][0]["status"], "error")
        self.close.assert_not_called()
        self.collect.assert_not_called()

    def test_close_all_apps_before_collect(self):
        self.running.side_effect = [["ChatGPT", "Codex"], []]
        calls = mock.Mock()
        for name, child in (("running", self.running), ("close", self.close),
                            ("collect", self.collect), ("check", self.check),
                            ("clean", self.clean), ("record", self.record)):
            calls.attach_mock(child, name)
        _, body = self.post(close_apps=True)
        self.assertEqual(body["results"][0]["status"], "cleaned")
        self.assertEqual(self.close.call_args_list, [mock.call(agent_registry.CHATGPT), mock.call(agent_registry.CODEX_LEGACY)])
        self.assertEqual([c[0] for c in calls.mock_calls], [
            "running", "close", "close", "running", "collect", "check", "clean", "record", "collect", "check",
        ])

    def test_close_failure_or_unknown_process_state_stops_cleaning(self):
        for state in (None, ["ChatGPT"]):
            self.running.return_value = state
            self.close.return_value = "failed"
            _, body = self.post(close_apps=True)
            self.assertEqual(body["results"][0]["status"], "error")
        self.collect.assert_not_called()
        self.clean.assert_not_called()

    def test_guard_blocks(self):
        self.check.return_value = {"ok": False, "reason": "blocked", "previous_count": 100}
        _, body = self.post()
        entry = body["results"][0]
        self.assertEqual(entry["status"], "blocked")
        self.assertFalse(entry["agent_state"]["guard"]["ok"])
        self.clean.assert_not_called()
        self.record.assert_not_called()

    def test_clean_recomputes_instead_of_trusting_snapshot_or_request(self):
        after = residue.empty_collect()
        after.update(live_count=5, live_size=100)
        self.collect.side_effect = [self.collected, after]
        _, body = self.post(residues=[{"target": {"path": "/also-forged"}}], mode="rm")
        self.clean.assert_called_once_with("codex", [self.real_residue])
        self.record.assert_called_once_with("codex", 5)
        state = body["results"][0]["agent_state"]
        self.assertEqual(state["residue_count"], 0)
        self.assertEqual(state["live"], {"count": 5, "size": 100, "breakdown": []})
        self.assertEqual(self.data["agents"][0]["residues"][0]["target"]["path"], "/forged")

    def test_report_only_is_not_cleaned_or_counted(self):
        report_only = dict(self.real_residue, report_only=True, size=999)
        self.collected["residues"].append(report_only)
        _, body = self.post()
        self.clean.assert_called_once_with("codex", [self.real_residue])
        state = body["results"][0]["agent_state"]
        self.assertEqual(state["residue_count"], 1)
        self.assertEqual(state["residue_size"], 12)
        self.assertEqual(len(state["residues"]), 2)

    def test_nothing_to_clean(self):
        self.collected["residues"] = []
        _, body = self.post()
        self.assertEqual(body["results"][0]["status"], "nothing")
        self.clean.assert_not_called()
        self.assertEqual(self.collect.call_count, 2)

    def test_partial_failure_does_not_record_baseline(self):
        self.result["failed"] = [{"rid": "fixture", "error": "OSError"}]
        _, body = self.post()
        self.assertEqual(body["results"][0]["status"], "error")
        self.record.assert_not_called()
        self.assertEqual(self.collect.call_count, 2)

    def test_all_skips_running_agents_even_when_close_requested(self):
        self.data["agents"].append({"key": "cursor", "installed": False})
        self.running.side_effect = lambda key: ["ChatGPT"] if key == "codex" else []
        _, body = self.post(agent="*", close_apps=True)
        self.assertEqual([r["status"] for r in body["results"]], ["need_close", "cleaned", "cleaned"])
        self.assertEqual([c.args[0] for c in self.clean.call_args_list], ["claude", "antigravity_cli"])
        self.close.assert_not_called()

    def test_each_clean_step_redacts_exception_details(self):
        for step in (self.running, self.host, self.close, self.collect, self.check, self.clean, self.record):
            with self.subTest(step=step):
                self.running.side_effect = [["ChatGPT"], []]
                step.side_effect = RuntimeError("SECRET file contents")
                _, body = self.post(close_apps=True)
                entry = body["results"][0]
                self.assertEqual(entry["status"], "error")
                self.assertEqual(entry["error"], "RuntimeError")
                self.assertNotIn("SECRET", json.dumps(body))
                step.side_effect = None
        self.running.side_effect = None
        self.collect.side_effect = [self.collected, RuntimeError("SECRET refresh")]
        _, body = self.post()
        self.assertNotIn("SECRET", json.dumps(body))
        self.assertEqual(body["results"][0]["status"], "error")

    def test_all_continues_after_one_agent_fails(self):
        self.collect.side_effect = lambda key: self.collected if key != "codex" else (_ for _ in ()).throw(OSError("SECRET"))
        _, body = self.post(agent="*")
        self.assertEqual([r["status"] for r in body["results"]], ["error", "cleaned", "cleaned"])

    def test_delete_requires_cli_agent_and_snapshot_id(self):
        for key, sid in (("workbuddy", "allowed"), ("claude", "new"), ("unknown", "allowed"), ([], "allowed"), ("claude", [])):
            self.assertEqual(self.post("/delete", agent=key, session_id=sid)[0], 403)
        self.collect.assert_not_called()
        self.delete.assert_not_called()

    def test_delete_requires_current_cli_id(self):
        self.collected["cli_sessions"] = []
        self.assertEqual(self.post("/delete", agent="claude", session_id="allowed")[0], 403)
        self.delete.assert_not_called()

    def add_agent(self, key, sessions=None):
        self.data["agents"].append({"key": key, "installed": True,
                                    "cli_sessions": sessions or [{"id": "allowed"}]})

    def test_delete_all_cli_agents_and_preserve_startup_snapshot(self):
        self.add_agent("cursor")
        self.add_agent("antigravity")
        self.add_agent("zcode")
        original = copy.deepcopy(self.data)
        for key in residue.CLI_DELETABLE:
            status, body = self.post("/delete", agent=key, session_id="allowed", mode="rm")
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
            self.assertIn("agent_state", body)
            self.delete.assert_called_with(key, "allowed")
            self.record.assert_called_with(key, self.collected["live_count"])
        self.assertEqual(original, self.data)

    def test_antigravity_delete_needs_closed_app_unless_close_requested(self):
        self.add_agent("antigravity")
        # 第一次问「要不要退出」读了两次运行状态（判定 + 回填 need_close）
        self.running.side_effect = [["Antigravity"], ["Antigravity"]]
        status, body = self.post("/delete", agent="antigravity", session_id="allowed")
        self.assertEqual((status, body["status"], body["need_close"]), (409, "need_close", ["Antigravity"]))
        self.assertIn("退出 Antigravity", body["error"])
        self.delete.assert_not_called()
        self.close.assert_not_called()
        # 带上 close_apps：判定 → 退出前 → 退出后，共读三次运行状态
        self.running.side_effect = [["Antigravity"], ["Antigravity"], []]
        status, body = self.post("/delete", agent="antigravity", session_id="allowed", close_apps=True)
        self.assertEqual(status, 200)
        self.close.assert_called_once_with(agent_registry.BY_KEY["antigravity"].apps[0])
        self.delete.assert_called_once_with("antigravity", "allowed")

    def test_session_delete_never_closes_host_or_failed_app(self):
        self.add_agent("antigravity")
        self.running.return_value = ["Antigravity"]
        self.host.return_value = {"key": "antigravity"}
        status, _ = self.post("/delete", agent="antigravity", session_id="allowed", close_apps=True)
        self.assertEqual(status, 409)
        self.close.assert_not_called()
        self.host.return_value = {"key": "zcode"}
        self.close.return_value = "failed"
        status, body = self.post("/delete", agent="antigravity", session_id="allowed", close_apps=True)
        self.assertEqual(status, 409)
        self.assertEqual(body["need_close"], ["Antigravity"])
        self.delete.assert_not_called()

    def test_delete_all_closes_app_only_for_app_backed_sessions(self):
        self.add_agent("antigravity")
        self.running.side_effect = lambda key: (["Antigravity"] if not self.close.called else []) \
            if key == "antigravity" else ["Cursor"]
        self.collected["cli_sessions"] = [{"id": "allowed", "mtime": 0}]
        status, body = self.post("/delete-cli-all", agent="antigravity", close_apps=True)
        self.assertEqual((status, body["deleted"]), (200, 1))
        self.close.assert_called_once_with(agent_registry.BY_KEY["antigravity"].apps[0])
        # Cursor 列表里只有命令行会话：即使带了 close_apps 也不去退出 App
        self.close.reset_mock()
        cli = [{"id": "cli1", "project_id": "cli:/w", "mtime": 0}]
        self.add_agent("cursor", cli)
        self.collected["cli_sessions"] = cli
        status, body = self.post("/delete-cli-all", agent="cursor", close_apps=True)
        self.assertEqual((status, body["deleted"], body["skipped_need_close"]), (200, 1, 0))
        self.close.assert_not_called()

    def test_codex_hidden_app_session_needs_closed_app_but_exec_does_not(self):
        self.running.return_value = ["ChatGPT"]
        self.assertTrue(server._needs_close("codex", {"project_id": "app:hidden"}))
        self.assertFalse(server._needs_close("codex", {"project_id": None}))
        self.data["agents"][0]["cli_sessions"] = [{"id": "allowed", "project_id": "app:hidden"}]
        self.collected["cli_sessions"] = [{"id": "allowed", "project_id": "app:hidden", "mtime": 0}]
        status, body = self.post("/delete", agent="codex", session_id="allowed")
        self.assertEqual((status, body["status"]), (409, "need_close"))
        self.delete.assert_not_called()

    def test_delete_all_only_snapshot_ids_and_skips_recent(self):
        now = server.time.time()
        self.collected["cli_sessions"] = [
            {"id": "allowed", "mtime": now - 3600},
            {"id": "recent", "mtime": now - 60},
            {"id": "new", "mtime": now - 3600},
        ]
        self.data["agents"][1]["cli_sessions"] = [{"id": "allowed"}, {"id": "recent"}]
        status, body = self.post("/delete-cli-all", agent="claude")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual((body["deleted"], body["skipped_active"]), (1, 1))
        self.delete.assert_called_once_with("claude", "allowed")
        self.record.assert_called_with("claude", self.collected["live_count"])
        self.assertEqual(body["result"]["cleaned"], 1)

    def test_delete_all_rejects_non_cli_agents_and_unreadable(self):
        for key in ("workbuddy", "unknown", []):
            self.assertEqual(self.post("/delete-cli-all", agent=key)[0], 403)
        self.collect.assert_not_called()
        self.collected["read_ok"] = False
        self.assertEqual(self.post("/delete-cli-all", agent="claude")[0], 403)
        self.delete.assert_not_called()

    def test_cli_process_running_returns_clear_error_for_clean_and_delete(self):
        self.cli_running.return_value = True
        _, body = self.post("/clean", agent="antigravity_cli")
        entry = body["results"][0]
        self.assertEqual(entry["status"], "error")
        self.assertIn("Antigravity CLI 正在运行", entry["reason"])
        self.clean.assert_not_called()

        status, body = self.post("/delete", agent="antigravity_cli", session_id="allowed")
        self.assertEqual(status, 409)
        self.assertIn("Antigravity CLI 正在运行", body["error"])
        self.delete.assert_not_called()

        status, body = self.post("/delete-cli-all", agent="antigravity_cli")
        self.assertEqual(status, 409)
        self.assertIn("Antigravity CLI 正在运行", body["error"])

    def test_zcode_single_delete_rejects_recent_session_with_clear_error(self):
        self.add_agent("zcode")
        self.collected["cli_sessions"] = [{"id": "allowed", "mtime": int(server.time.time())}]
        status, body = self.post("/delete", agent="zcode", session_id="allowed")
        self.assertEqual(status, 409)
        self.assertIn("10 分钟", body["error"])
        self.delete.assert_not_called()

    def test_delete_all_continues_after_failure_and_redacts(self):
        self.collected["cli_sessions"] = [{"id": "a", "mtime": 0}, {"id": "b", "mtime": 0}]
        self.data["agents"][1]["cli_sessions"] = [{"id": "a"}, {"id": "b"}]
        self.delete.side_effect = [ValueError("SECRET"), self.result]
        status, body = self.post("/delete-cli-all", agent="claude")
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(self.delete.call_count, 2)
        self.assertEqual(body["result"]["failed"], [{"rid": "claude:session:a", "error": "ValueError"}])
        self.assertNotIn("SECRET", json.dumps(body))

    def test_delete_all_child_removed_with_parent_is_not_failure(self):
        parent_child = [{"id": "parent", "mtime": 0}, {"id": "child", "mtime": 0}]
        self.collected["cli_sessions"] = parent_child
        self.data["agents"][1]["cli_sessions"] = [{"id": "parent"}, {"id": "child"}]

        def delete(key, sid):
            if sid == "child":
                raise ValueError("会话不在当前可删除集合中")
            # 父会话删除时子 Agent 一并删掉
            self.collected["cli_sessions"] = []
            return self.result

        self.delete.side_effect = delete
        status, body = self.post("/delete-cli-all", agent="claude")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["result"]["failed"], [])

    def test_cursor_ide_delete_requires_closed_app(self):
        self.data["agents"].append({"key": "cursor", "installed": True,
                                    "cli_sessions": [{"id": "ide1"}, {"id": "cli1"}]})
        self.collected["cli_sessions"] = [{"id": "ide1", "project_id": "ide:ws", "mtime": 0},
                                          {"id": "cli1", "project_id": "cli:/w", "mtime": 0}]
        self.running.return_value = ["Cursor"]
        status, body = self.post("/delete", agent="cursor", session_id="ide1")
        self.assertEqual(status, 409)
        self.assertIn("退出 Cursor", body["error"])
        self.delete.assert_not_called()
        status, body = self.post("/delete-cli-all", agent="cursor")
        self.assertEqual((body["deleted"], body["skipped_need_close"]), (1, 1))
        self.delete.assert_called_once_with("cursor", "cli1")

    def test_delete_redacts_exceptions(self):
        self.delete.side_effect = ValueError("SECRET")
        status, body = self.post("/delete", agent="claude", session_id="allowed")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "ValueError")
        self.assertNotIn("SECRET", json.dumps(body))

    def test_ack_requires_readable_live_set(self):
        self.collected["read_ok"] = False
        status, _ = self.post("/guard-ack")
        self.assertEqual(status, 403)
        self.record.assert_not_called()
        self.collected["read_ok"] = True
        self.assertEqual(self.post("/guard-ack")[0], 200)
        self.record.assert_called_once_with("codex", 5)

    def test_ack_redacts_exceptions(self):
        for step in (self.collect, self.record, self.check):
            step.side_effect = OSError("SECRET")
            status, body = self.post("/guard-ack")
            self.assertEqual(status, 500)
            self.assertNotIn("SECRET", json.dumps(body))
            step.side_effect = None

    def test_unknown_agents_are_rejected(self):
        for path in ("/clean", "/guard-ack"):
            for key in ("unknown", [], None):
                self.assertEqual(self.post(path, agent=key)[0], 403)
        self.collect.assert_not_called()

    def test_get_injects_icons_running_state_and_v2_endpoints(self):
        self.data["title"] = "</script><script>alert(1)</script>"
        handler = self.handler()
        handler.do_GET()
        status, html, ctype = handler._send.call_args.args
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertNotIn("</script>", html)
        blob, cfg = html.removeprefix("const DATA = ").split("; const CFG = ")
        self.assertEqual(json.loads(blob)["icons"], self.icons.return_value)
        self.assertEqual(json.loads(cfg.removesuffix(";")), {"token": "test-token", "enabled": True,
                         "endpoints": {"clean": "/clean", "delete": "/delete", "delete_all": "/delete-cli-all", "ack": "/guard-ack"}})
        self.refresh.assert_called_once_with(self.data)
        self.icons.assert_called_once_with(self.data["agents"])
        for path, host, expected in (("/index.html", "localhost", 404), ("/", "evil", 403)):
            handler = self.handler(path, host=host)
            handler.do_GET()
            self.assertEqual(handler._send.call_args.args[0], expected)

    def test_schema_rejected_by_server_and_static_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scan.json"
            for schema in (None, 1, "2", 3):
                data = {"schema": schema, "agents": []}
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, "重新扫描"):
                    server.load(str(path))
                with self.assertRaisesRegex(ValueError, "重新扫描"):
                    build_report.render_readonly(data)
            path.write_text(json.dumps(self.data))
            loaded, template = server.load(str(path))
            self.assertEqual(loaded["schema"], 2)
            self.assertIn("__REPORT_DATA__", template)

    def test_static_report_injects_icons_and_null_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            template = Path(tmp) / "template.html"
            template.write_text(server.TPL)
            with mock.patch.object(build_report, "TEMPLATE", template):
                html = build_report.render_readonly(copy.deepcopy(self.data))
        self.assertIn('"icons": {"codex": "data:image/png;base64,fixture"}', html)
        self.assertTrue(html.endswith("const CFG = null;"))

    def test_entrypoints_require_marker_before_loading_or_starting(self):
        for module in (server, build_report):
            with mock.patch.object(module.cleanup_claude_config, "verify_cleanup_marker", return_value=False), \
                    mock.patch.object(sys, "argv", [module.__name__, "/fixture/scan.json"]), \
                    mock.patch.object(server, "find_existing_servers") as find, \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    module.main()
                self.assertEqual(raised.exception.code, 1)
                find.assert_not_called()

    def test_schema_failure_precedes_server_side_effects_and_report_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "scan.json"
            snapshot.write_text('{"agents": []}')
            output = Path(tmp) / "report.html"
            for module in (server, build_report):
                stderr = io.StringIO()
                with mock.patch.object(module.cleanup_claude_config, "verify_cleanup_marker", return_value=True), \
                        mock.patch.object(sys, "argv", [module.__name__, str(snapshot), str(output)]), \
                        mock.patch.object(server, "find_existing_servers") as find, \
                        mock.patch.object(server, "ThreadingHTTPServer") as http, \
                        contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit):
                        module.main()
                    self.assertIn("重新扫描", stderr.getvalue())
                    find.assert_not_called()
                    http.assert_not_called()
                    self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
