#!/usr/bin/env python3
"""在本机提供 v2 残留报告与清理接口。

用法：server.py <scan.json>
仅监听 127.0.0.1 的随机端口；POST 校验 Host 和随机 token。
清理集合在执行时重新收集，快照只用于 Agent 和 F7 会话的授权范围。
"""
import atexit
import fcntl
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_registry  # noqa: E402
import app_icons  # noqa: E402
import cleanup_claude_config  # noqa: E402
import close_agents  # noqa: E402
import guard  # noqa: E402
import residue  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "..", "assets", "report_template.html")
TOKEN = secrets.token_urlsafe(24)

# 单实例约束：同一时刻本机只允许一个 session-analyzer server。
# 重启时主动 kill 旧实例，避免 (1) 浏览器叠多个相同标签页 (2) 旧 token 残留
# 导致"按钮看起来还能用"的安全口子。锁文件内容是 "pid:port"。
SINGLETON_LOCK_PATH = "/tmp/session-analyzer-server.lock"

DATA = {}
TPL = ""
# 串行执行写操作，避免两个请求交错收集 / 清理 / 更新护栏基线。
ACTION_LOCK = threading.Lock()


def tab_already_open(url: str) -> bool:
    """探测 Safari / Chrome 是否已开过该 URL 的标签页。
    命中就不重复 webbrowser.open，避免多个 server 启动时叠标签页。
    macOS only（其它平台直接返回 False，让 webbrowser.open 走默认路径）。"""
    if sys.platform != "darwin":
        return False
    for app in ("Safari", "Google Chrome"):
        try:
            # 显式 return "true" / "false" 字符串，避免 AppleScript 在多 tab 时返回
            # 列表、单 tab 时返回带引号字符串字面量这两种不一致的输出形式。
            if app == "Safari":
                inner = '(URL of every tab of every window)'
            else:
                inner = '(URL of tabs of windows)'
            # 先判断是否在运行：直接 tell 一个没开的 App 会把它启动起来（每次唤起 Safari 的根因）
            script = (
                f'if application "{app}" is running then\n'
                f'tell application "{app}" to return (({inner}) as string) contains "{url}"\n'
                f'end if\nreturn "false"'
            )
            out = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=3,
            )
            if out.returncode == 0 and out.stdout.strip().lower() == "true":
                return True
        except (subprocess.TimeoutExpired, FileNotFoundError, Exception):
            continue
    return False


def kill_old_server(pid: int, port: int) -> None:
    """SIGTERM → 0.5s → SIGKILL。等不到就强杀。"""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    for _ in range(10):  # 最多等 0.5s
        time.sleep(0.05)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def find_existing_servers() -> list:
    """扫 ps 找其它正在跑的 session-analyzer server 进程（不含自己）。
    用来对付「旧版本残留 / lock 文件丢失」的情况——锁文件只能挡住同版本重启，
    挡不住旧 server 没锁时仍占着端口。
    """
    # 用 realpath 比较：skill 常经软链接启动，命令行里的路径可能是链接路径也可能是真实路径
    script = os.path.realpath(__file__)
    my_pid = os.getpid()
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            capture_output=True, text=True, timeout=3,
        )
    except Exception:
        return []
    hits = []
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line or "server.py" not in line:
            continue
        parts = line.split()
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == my_pid:
            continue
        # 只针对同一份 server.py，避免误伤同名的其它进程
        if not any(t.endswith("server.py") and os.path.realpath(t) == script for t in parts[1:]):
            continue
        hits.append(pid)
    return hits


def load(src: str):
    with open(src, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or data.get("schema") != 2:
        raise ValueError("快照版本不支持，请重新扫描（需要 schema=2）。")
    with open(TEMPLATE, encoding="utf-8") as f:
        tpl = f.read()
    return data, tpl


def _snapshot_agent(key):
    if not isinstance(key, str) or key not in agent_registry.BY_KEY:
        return None
    return next((a for a in DATA.get("agents", [])
                 if a.get("key") == key and a.get("installed")), None)


def _agent_state(key, collected, checked=None):
    items = collected["residues"]
    todo = [r for r in items if not r.get("report_only")]
    if checked is None:
        checked = guard.check(key, collected["live_count"], collected["read_ok"])
    return {
        "live": {"count": collected["live_count"], "size": collected["live_size"],
                 "breakdown": collected.get("live_breakdown", [])},
        "guard": checked,
        "residues": items,
        "residue_count": len(todo),
        "residue_size": sum(r["size"] for r in todo),
        "cli_sessions": collected["cli_sessions"],
        "residue_note": collected.get("note", ""),
    }


def _error(exc):
    # 异常字符串可能包含文件内容、提示词或密钥，不传给浏览器。
    return {"ok": False, "error": type(exc).__name__, "reason": "操作失败，请重新扫描后重试。"}


def _close_running(key):
    """close_apps 时退出该 Agent 的 App。返回 None 表示已全部退出，否则返回错误 entry。"""
    running = agent_registry.running_apps(key)
    if running is None:
        return {"agent": key, "status": "error", "reason": "无法读取 App 运行状态，已停止清理。"}
    if not running:
        return None
    if agent_registry.host_info()["key"] == key:
        return {"agent": key, "status": "error", "need_close": running,
                "reason": "不能关闭当前宿主 App，请换一个 Agent 运行后重试。"}
    apps = {app.display: app for app in agent_registry.BY_KEY[key].apps}
    for name in running:
        if close_agents.close_one(apps[name]) not in ("closed", "not_running"):
            break
    # close_one 的结果之外再次检查，进程表未知也不能继续。
    if agent_registry.running_apps(key) != []:
        return {"agent": key, "status": "error", "need_close": running,
                "reason": "App 未全部退出，已停止清理。"}
    return None


def _cli_process_block(key, verb="清理"):
    """命令行端（如 agy）进程仍在运行或进程表不可读时返回明确原因，避免被 _error 吞成通用报错。"""
    spec = agent_registry.BY_KEY[key]
    if not spec.process_markers:
        return None
    running = agent_registry.cli_processes_running(key)
    if running is None:
        return f"无法读取进程运行状态，已停止{verb}。"
    if running:
        return f"{spec.name} 正在运行，请先退出所有相关命令行进程后再{verb}。"
    return None


def _clean_one(key, close_apps):
    entry = {"agent": key}
    try:
        if close_apps:
            failed = _close_running(key)
            if failed:
                return failed
        else:
            running = agent_registry.running_apps(key)
            if running is None:
                return dict(entry, status="error", reason="无法读取 App 运行状态，已停止清理。")
            if running:
                return dict(entry, status="need_close", need_close=running,
                            reason="请先退出这些 App，再清理残留。")
        cli_blocked = _cli_process_block(key, "清理")
        if cli_blocked:
            return dict(entry, status="error", reason=cli_blocked)

        collected = residue.collect_agent(key)
        checked = guard.check(key, collected["live_count"], collected["read_ok"])
        if not checked["ok"]:
            return dict(entry, status="blocked", reason=checked["reason"],
                        agent_state=_agent_state(key, collected, checked))
        todo = [r for r in collected["residues"] if not r.get("report_only")]
        result = residue.clean_agent(key, todo) if todo else residue.make_result()
        if not result["failed"]:
            guard.record(key, collected["live_count"])
        entry["result"] = result
        entry["agent_state"] = _agent_state(key, residue.collect_agent(key))
        if result["failed"]:
            return dict(entry, status="error", reason="部分残留清理失败，请重新扫描后重试。")
        return dict(entry, status="cleaned" if todo else "nothing", reason=None)
    except Exception as exc:
        error = _error(exc)
        return dict(entry, status="error", error=error["error"], reason=error["reason"])


def handle_clean(req):
    key = req.get("agent")
    if key == "*":
        keys = [a["key"] for a in DATA.get("agents", []) if _snapshot_agent(a.get("key"))]
    elif _snapshot_agent(key):
        keys = [key]
    else:
        return 403, {"ok": False, "error": "未知或未安装的 Agent。"}
    close_apps = key != "*" and req.get("close_apps") is True
    return 200, {"ok": True, "results": [_clean_one(k, close_apps) for k in keys]}


def _session_touches_app(key, session):
    """删这个会话会不会改 App 自己的数据库 / 索引（App 运行中会回写）。

    Cursor 只有界面会话要退出；Codex 是侧栏看不到的 App 会话要退出；
    Antigravity 的 hub 运行中会把内存里的索引写回，所有会话都要退出。"""
    if key == "antigravity":
        return True
    if key == "codex":
        return session.get("project_id") == "app:hidden"
    return key == "cursor" and str(session.get("project_id", "")).startswith("ide:")


def _needs_close(key, session):
    return _session_touches_app(key, session) and agent_registry.running_apps(key) != []


def handle_delete(req):
    key = req.get("agent")
    snapshot = _snapshot_agent(key)
    sid = req.get("session_id")
    if (not snapshot or key not in residue.CLI_DELETABLE
            or not isinstance(sid, str) or not sid
            or sid not in [s["id"] for s in snapshot.get("cli_sessions", [])]):
        return 403, {"ok": False, "error": "不允许删除该会话。"}
    try:
        cli_blocked = _cli_process_block(key, "删除")
        if cli_blocked:
            return 409, {"ok": False, "error": cli_blocked}
        collected = residue.collect_agent(key)
        current = [s for s in collected["cli_sessions"] if s["id"] == sid]
        if not current:
            return 403, {"ok": False, "error": "会话不在当前可删除的会话集合中。"}
        if _needs_close(key, current[0]):
            if req.get("close_apps") is not True:
                return 409, {"ok": False, "status": "need_close",
                             "need_close": agent_registry.running_apps(key) or [],
                             "error": f"请先退出 {agent_registry.BY_KEY[key].name} 再删除该会话。"}
            failed = _close_running(key)
            if failed:
                return 409, dict(failed, ok=False, error=failed["reason"])
        if (key in ("zcode", "antigravity_cli")
                or (key == "cursor" and not _session_touches_app(key, current[0]))):
            if time.time() - (current[0].get("mtime") or 0) < CLI_ACTIVE_SECONDS:
                return 409, {"ok": False, "error": "该会话最近 10 分钟内仍有活动（可能正在运行），暂不允许删除。"}
        result = residue.delete_cli_session(key, sid)
        after = residue.collect_agent(key)
        # 用户亲手删的会话，存活数下降是预期内的，更新基线免得下次清理被 guard 误拦。
        if not result["failed"] and after["read_ok"]:
            guard.record(key, after["live_count"])
        state = _agent_state(key, after)
        return 200, {"ok": not bool(result["failed"]), "result": result, "agent_state": state}
    except Exception as exc:
        return (403 if isinstance(exc, ValueError) else 500), _error(exc)


# 一键删除时跳过近期有写入的会话：可能正是当前在跑的这个 Agent 会话。
CLI_ACTIVE_SECONDS = 600


def handle_delete_all(req):
    key = req.get("agent")
    snapshot = _snapshot_agent(key)
    if not snapshot or key not in residue.CLI_DELETABLE:
        return 403, {"ok": False, "error": "不允许删除该 Agent 的会话。"}
    try:
        cli_blocked = _cli_process_block(key, "删除")
        if cli_blocked:
            return 409, {"ok": False, "error": cli_blocked}
        # 只有列表里确实有「要退出 App 才能删」的会话时才替用户退出，命令行会话不惊动 App。
        if (req.get("close_apps") is True
                and any(_session_touches_app(key, s) for s in snapshot.get("cli_sessions", []))):
            failed = _close_running(key)
            if failed:
                return 409, dict(failed, ok=False, error=failed["reason"])
        collected = residue.collect_agent(key)
        if not collected["read_ok"]:
            return 403, {"ok": False, "error": "读不到存活会话记录，不能删除。"}
        # 只删页面打开时就列出、且现在仍是命令行会话的；之后新出现的不碰。
        allowed = {s["id"] for s in snapshot.get("cli_sessions", [])}
        now = time.time()
        targets, skipped, need_close = [], 0, 0
        for session in collected["cli_sessions"]:
            if session["id"] not in allowed:
                continue
            if now - (session.get("mtime") or 0) < CLI_ACTIVE_SECONDS:
                skipped += 1
                continue
            if _needs_close(key, session):
                need_close += 1
                continue
            targets.append(session["id"])
        total = residue.make_result()
        for sid in targets:
            try:
                result = residue.delete_cli_session(key, sid)
            except Exception as exc:
                # 子 Agent 会随父会话一起删掉，轮到它时已不在存活集合里，不算失败。
                try:
                    gone = sid not in {s["id"] for s in residue.collect_agent(key)["cli_sessions"]}
                except Exception:
                    gone = False
                if not gone:
                    total["failed"].append({"rid": f"{key}:session:{sid}", "error": type(exc).__name__})
                continue
            for field in ("cleaned", "trashed_bytes", "hard_deleted", "freed"):
                total[field] += result.get(field, 0)
            total["removed"].extend(result.get("removed", []))
            total["failed"].extend(result.get("failed", []))
        after = residue.collect_agent(key)
        # 已删掉的都是用户点名要删的，部分失败也按实际存活数更新基线。
        if after["read_ok"]:
            guard.record(key, after["live_count"])
        return 200, {"ok": not total["failed"], "result": total, "deleted": len(targets),
                     "skipped_active": skipped, "skipped_need_close": need_close,
                     "agent_state": _agent_state(key, after)}
    except Exception as exc:
        return 500, _error(exc)


def handle_guard_ack(req):
    key = req.get("agent")
    if not _snapshot_agent(key):
        return 403, {"ok": False, "error": "未知或未安装的 Agent。"}
    try:
        collected = residue.collect_agent(key)
        if not collected["read_ok"]:
            return 403, {"ok": False, "error": "读不到存活会话记录，不能确认。"}
        guard.record(key, collected["live_count"])
        return 200, {"ok": True, "agent_state": _agent_state(key, collected)}
    except Exception as exc:
        return 500, _error(exc)


def _host_allowed(host):
    name, separator, port = (host or "").partition(":")
    return name in ("127.0.0.1", "localhost") and (not separator or port.isdecimal())


def handle_post(path, host, req):
    if not _host_allowed(host):
        return 403, {"ok": False, "error": "Host 不被允许。"}
    if not isinstance(req, dict):
        return 400, {"ok": False, "error": "请求格式错误。"}
    token = req.get("token")
    if not isinstance(token, str) or not secrets.compare_digest(token.encode(), TOKEN.encode()):
        return 403, {"ok": False, "error": "token 校验失败。"}
    route = {"/clean": handle_clean, "/delete": handle_delete,
             "/delete-cli-all": handle_delete_all, "/guard-ack": handle_guard_ack}.get(path)
    if route is None:
        return 404, {"ok": False, "error": "not found"}
    with ACTION_LOCK:
        return route(req)


def render_report():
    agent_registry.refresh_running(DATA)
    DATA["icons"] = app_icons.icons_for(DATA.get("agents", []))
    # 会话标题可能含 </script>，不能让扫描文本逃出内嵌 JSON。
    blob = json.dumps(DATA, ensure_ascii=False).replace("<", "\\u003c")
    cfg = json.dumps({"token": TOKEN, "enabled": True, "endpoints": {
        "clean": "/clean", "delete": "/delete", "delete_all": "/delete-cli-all", "ack": "/guard-ack",
    }})
    return TPL.replace("__REPORT_DATA__", blob).replace("__DELETE_CONFIG__", cfg)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not _host_allowed(self.headers.get("Host")):
            self._send(403, json.dumps({"ok": False, "error": "Host 不被允许。"}))
        elif self.path == "/":
            try:
                self._send(200, render_report(), "text/html; charset=utf-8")
            except Exception as exc:
                self._send(500, json.dumps(_error(exc), ensure_ascii=False))
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not _host_allowed(self.headers.get("Host")):
            self._send(403, json.dumps({"ok": False, "error": "Host 不被允许。"}))
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 0 or n > 1024 * 1024:
                raise ValueError
            req = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, UnicodeError):
            self._send(400, json.dumps({"ok": False, "error": "请求格式错误。"}))
            return
        status, body = handle_post(self.path, self.headers.get("Host"), req)
        self._send(status, json.dumps(body, ensure_ascii=False))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    if not cleanup_claude_config.verify_cleanup_marker(Path(sys.argv[1])):
        print("服务已阻止：Claude 配置清理未成功完成。", file=sys.stderr)
        sys.exit(1)
    global DATA, TPL
    try:
        DATA, TPL = load(sys.argv[1])
    except ValueError:
        print("服务已阻止：快照版本或格式不支持，请重新扫描（需要 schema=2）。", file=sys.stderr)
        sys.exit(1)

    # 单实例约束：先 ps 扫一遍同 path 的其它 server 进程，发现就 kill 掉。
    # 这比单纯 flock 更稳——旧版本残留、lock 文件丢失都不会绕过这一道。
    existing = find_existing_servers()
    if existing:
        print(f"检测到已有 session-analyzer server 在跑（PID {existing}），正在停止旧实例…")
        for old_pid in existing:
            kill_old_server(old_pid, 0)
        time.sleep(0.3)  # 等旧进程把端口让出来

    # 再抢文件锁做最后一道防线（同版本反复启时挡住自己）
    # a+ 不截断：抢锁失败时还要从文件里读旧实例的 pid
    lock_fd = open(SINGLETON_LOCK_PATH, "a+")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # 同版本快速重启场景——读 lock 文件拿旧 pid 杀掉
        lock_fd.seek(0)
        old = lock_fd.read().strip()
        lock_fd.close()
        try:
            old_pid, _ = old.split(":")
            kill_old_server(int(old_pid), 0)
        except (ValueError, AttributeError):
            pass
        lock_fd = open(SINGLETON_LOCK_PATH, "w+")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    url = "http://127.0.0.1:%d/" % port
    # 拿到端口后立刻把 pid:port 写进锁文件，供下次启动时 kill 旧实例用
    lock_fd.truncate(0)
    lock_fd.write(f"{os.getpid()}:{port}")
    lock_fd.flush()

    total = sum(a.get("session_count", 0) for a in DATA.get("agents", []))
    print("会话分析报告服务已启动：" + url)
    print("共 %d 个会话，跨 %d 个 Agent。页面上可一键清理残留（直接删除，不进废纸篓）。" % (
        total, sum(1 for a in DATA.get("agents", []) if a.get("installed"))))
    print("用完按 Ctrl+C 停止服务（服务关掉后按钮即失效）")
    if tab_already_open(url):
        print("检测到浏览器已打开该 URL，复用现有标签页，不重复开。")
    else:
        webbrowser.open(url)

    # 锁文件清理：直接挂在 signal handler 内 + atexit 兜底。
    # 注意：ThreadingHTTPServer.serve_forever() 在 select() 阻塞时，Python 主线程
    # 的 signal handler 不会立即触发，所以单靠 srv.shutdown() 经常不能让它退出。
    # 最稳的清理路径是 signal handler 内先 unlink 再 os._exit(0)。
    def _cleanup_lock():
        try:
            os.unlink(SINGLETON_LOCK_PATH)
        except FileNotFoundError:
            pass
    atexit.register(_cleanup_lock)

    def _term(_signo, _frame):
        _cleanup_lock()
        try:
            srv.server_close()
        except Exception:
            pass
        os._exit(0)
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务。")
    _cleanup_lock()


if __name__ == "__main__":
    main()
