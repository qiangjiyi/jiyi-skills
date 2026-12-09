#!/usr/bin/env python3
"""session-cleaner 无界面自动「先收上下文再清理」引擎。

执行顺序（fail-closed）：
1. 通过 agent-autoloop 同步触发「共享上下文·收集」并等待完成，随后同步等待关联的
   「共享上下文·整理」完成（_wait_for_organize）；收集失败则立刻中止，整理失败或超时则保守跳过两处 Antigravity 清理。
2. 扫描各 Agent 并执行 Claude 全局项目配置安全清理（cleanup_claude_config.py）。
3. 清理全部已安装 Agent 的「界面已删后的残留」：当前宿主绝不退出；非宿主桌面 App 探测无活跃会话/任务时
   自动优雅退出后再清理（--dry-run 仅标注不退出），有活跃任务或退出失败则保守跳过。
4. 仅清理「界面没有删除能力」的会话（Antigravity 无头 CLI / agy CLI / ZCode / Cursor 已归档与 CLI/ACP/SDK / Claude 命令行与已归档 btw /
   Codex 命令行与侧栏不可见），严格跳过 10 分钟内活跃会话与运行中任务；agy 进程运行中且前置整理正常时，
   放行清理超过 10 分钟未更新的旧无界面会话；绝不自动删除任何界面可删 Agent 的存活会话。
5. 输出全景 Markdown 或 JSON 清理报告。
"""
import argparse
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_common  # noqa: E402
import agent_registry  # noqa: E402
import agents_cursor  # noqa: E402
import close_agents  # noqa: E402
import guard  # noqa: E402
import residue  # noqa: E402

HOME = Path.home()
AUTOLOOP_BIN = Path(
    os.environ.get("AGENT_AUTOLOOP_BIN")
    or shutil.which("agent-autoloop")
    or str(HOME / ".local/bin/agent-autoloop")
)
HUB_DB = Path(os.environ.get("AGENT_AUTOLOOP_HOME", str(HOME / ".agent-autoloop"))) / "hub.db"


def _context_state_path(home: Path) -> Path:
    configured = os.environ.get("CONTEXT_STATE_FILE")
    if configured:
        return Path(configured).expanduser()
    candidates = [home / rel for rel in (
        "Projects/active/jiyi-autoloop/var/context_state.json",
        "tools/work-autoloop/var/context_state.json",
    )]
    return next((p for p in candidates if p.is_file()), candidates[0])


CONTEXT_STATE = _context_state_path(HOME)
COLLECT_RULE = os.environ.get("CONTEXT_COLLECT_RULE", "共享上下文·收集")
ORGANIZE_RULE = os.environ.get("CONTEXT_ORGANIZE_RULE", "共享上下文·整理")
CLI_ACTIVE_SECONDS = 600

# 仅允许对「界面没有删除能力」的会话执行自动清理；
# 各 collector 只将无法通过界面删除的会话放入 cli_sessions。
AUTO_DELETE_SESSION_AGENTS = {"antigravity", "antigravity_cli", "zcode", "cursor", "claude", "codex"}


def fmt_bytes(n: int) -> str:
    n = max(0, int(n or 0))
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


def _watermark_timestamp() -> float | None:
    try:
        ts = float(json.loads(CONTEXT_STATE.read_text(encoding="utf-8"))["_since"])
        if math.isfinite(ts) and ts > 0:
            return ts
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def _format_watermark(timestamp: float | None) -> str:
    try:
        if timestamp is not None:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
    except (ValueError, OSError, OverflowError):
        pass
    return "未知"


def read_watermark() -> str:
    return _format_watermark(_watermark_timestamp())


def _hub_query(sql: str, args: tuple) -> list[tuple]:
    with closing(sqlite3.connect(HUB_DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
        return con.execute(sql, args).fetchall()


def _wait_for_organize(collect_finished_at: str, timeout_sec: float, grace_sec: float = 15) -> str | None:
    """等待本次整理和仍在排队或执行的旧整理。"""
    if not collect_finished_at:
        return f"「{ORGANIZE_RULE}」关联状态不明（收集缺少完成时间）"
    started = time.monotonic()
    deadline = started + timeout_sec
    grace = min(started + grace_sec, deadline)
    pending_states = ("queued", "claimed", "pending", "running")
    seen_current = False
    pending_ids: set[int] = set()
    while True:
        try:
            # 收集回执和派生事件使用同一时间戳。run_events 也记录合并进已有队列的事件。
            tracked = tuple(sorted(pending_ids))
            placeholders = ", ".join("?" for _ in tracked)
            rows = _hub_query(
                "WITH organize AS ("
                " SELECT CAST(r.id AS INTEGER) AS run_id, r.state, r.error, EXISTS ("
                "  SELECT 1 FROM run_events re JOIN events e ON e.id = re.event_id"
                "  WHERE CAST(re.run_id AS INTEGER) = CAST(r.id AS INTEGER)"
                "    AND e.type = 'context.collected' AND e.received_at = ?"
                " ) AS is_current FROM runs r WHERE r.rule = ?"
                ") SELECT run_id, state, error, is_current FROM organize"
                " WHERE is_current OR state IN (?, ?, ?, ?)"
                + (f" OR run_id IN ({placeholders})" if tracked else ""),
                (collect_finished_at, ORGANIZE_RULE, *pending_states, *tracked),
            )
        except sqlite3.Error:
            return f"「{ORGANIZE_RULE}」状态不明（中台数据库不可读）"
        if pending_ids - {run_id for run_id, _, _, _ in rows}:
            return f"「{ORGANIZE_RULE}」状态不明（整理记录消失）"
        pending_ids.clear()
        for run_id, state, error, is_current in rows:
            seen_current |= bool(is_current)
            if state in ("failed", "error", "cancelled") or error:
                return f"中台整理失败（run={run_id}）"
            if state in pending_states:
                pending_ids.add(run_id)
            elif state not in ("done", "nothing"):
                return f"「{ORGANIZE_RULE}」状态不明（run={run_id}）"
        now = time.monotonic()
        if not seen_current and now >= grace:
            return f"上一轮「{ORGANIZE_RULE}」仍在排队或执行" if pending_ids else None
        if not pending_ids and seen_current:
            return None
        if now >= deadline:
            return f"等待中台整理超时（{timeout_sec:g}s）"
        next_check = deadline if seen_current else grace
        time.sleep(min(2, next_check - now))


def check_organize_health() -> dict | None:
    """巡检中台最近一次「共享上下文·整理」是否失败；没有中台或全部正常时返回 None。"""
    if not HUB_DB.exists():
        return None
    try:
        rows = _hub_query(
            "SELECT CAST(id AS INTEGER), state, error, created_at, summary "
            "FROM runs WHERE rule = ? ORDER BY CAST(id AS INTEGER) DESC LIMIT 1",
            (ORGANIZE_RULE,),
        )
        row = rows[0] if rows else None
        if not row:
            return None
        run_id, state, error, created_at, summary = row
        if state in ("failed", "error", "cancelled") or error:
            return {
                "run_id": int(run_id or 0),
                "state": state,
                "error": error or summary or "未知错误",
                "created_at": created_at,
            }
        return None
    except sqlite3.Error:
        return None


def trigger_context_sync(timeout_sec: int = 90) -> dict:
    """触发 agent-autoloop「共享上下文·收集」并同步等待其完成。失败抛出 RuntimeError。"""
    if not AUTOLOOP_BIN.exists():
        raise RuntimeError(f"找不到 {AUTOLOOP_BIN}，无法执行前置上下文收集。")
    if not HUB_DB.exists():
        raise RuntimeError(f"找不到中台数据库 {HUB_DB}，请先确认 agent-autoloop 正在运行。")

    t0 = time.monotonic()
    proc = subprocess.run(
        [str(AUTOLOOP_BIN), "run", COLLECT_RULE, "--reason", "session-cleaner 清理前同步"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"触发「{COLLECT_RULE}」失败：{err or proc.returncode}")

    receipt = re.search(r"第\s+(\d+)\s+轮", proc.stdout)
    if not receipt:
        raise RuntimeError(f"无法识别「{COLLECT_RULE}」的 run ID，已中止清理。")
    run_id = int(receipt[1])
    deadline = t0 + timeout_sec
    while time.monotonic() < deadline:
        try:
            rows = _hub_query(
                "SELECT state, summary, error, finished_at FROM runs "
                "WHERE rule = ? AND CAST(id AS INTEGER) = ?",
                (COLLECT_RULE, run_id),
            )
        except sqlite3.Error:
            rows = []
        if rows:
            state, summary, error, finished_at = rows[0]
            if state in ("done", "nothing") and not error:
                report = {
                    "ok": True,
                    "run_id": run_id,
                    "elapsed_sec": round(time.monotonic() - t0, 1),
                    "summary": summary or "收集完成",
                    "watermark": read_watermark(),
                }
                try:
                    organize_timeout = float(os.environ.get("CONTEXT_ORGANIZE_WAIT_SEC", "900"))
                    organize_grace = float(os.environ.get("CONTEXT_ORGANIZE_GRACE_SEC", "15"))
                    if (not math.isfinite(organize_timeout) or organize_timeout <= 0
                            or not math.isfinite(organize_grace) or organize_grace < 0):
                        raise ValueError
                except ValueError:
                    report["organize_skip_reason"] = "中台整理等待参数无效"
                else:
                    reason = _wait_for_organize(finished_at, organize_timeout, organize_grace)
                    if reason:
                        report["organize_skip_reason"] = reason
                return report
            if state in ("failed", "error", "cancelled") or error:
                raise RuntimeError(f"「{COLLECT_RULE}」执行失败（run={run_id}, state={state}）：{error or summary}")
        time.sleep(0.5)

    raise RuntimeError(f"等待「{COLLECT_RULE}」超过 {timeout_sec}s 未完成，已中止清理。")


_ACTIVE_STATES = {"running", "queued", "starting", "preparing", "pending", "waiting", "active", "in_progress", "streaming"}


def _session_touches_app(key: str, session: dict) -> bool:
    if key in {"antigravity", "codex"}:
        return True
    return key == "cursor" and str(session.get("project_id", "")).startswith("ide:")


def _is_host_agent(key: str, host_key: str | None, ancestor_chain: list[str]) -> bool:
    if key == host_key:
        return True
    spec = agent_registry.BY_KEY[key]
    for app in spec.apps:
        markers = (app.bundle_marker, *app.alternate_bundle_markers)
        if any(m in cmd for m in markers for cmd in ancestor_chain):
            return True
    return False


def _file_or_wal_recent(path: Path, cutoff: float) -> bool:
    for candidate in (path, Path(str(path) + "-wal")):
        if not candidate.exists() and not candidate.is_symlink():
            continue
        if candidate.is_symlink():
            return True
        try:
            if candidate.stat().st_mtime >= cutoff:
                return True
        except OSError:
            return True
    return False


def _dir_has_recent_write(root: Path, cutoff: float, max_depth: int = 4) -> bool:
    if not root.exists() and not root.is_symlink():
        return False
    if root.is_symlink():
        return True
    try:
        if root.is_file():
            return root.stat().st_mtime >= cutoff
    except OSError:
        return True
    stack = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if entry.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                stack.append((Path(entry.path), depth + 1))
                        elif st.st_mtime >= cutoff:
                            return True
                    except OSError:
                        return True
        except OSError:
            return True
    return False


def _t3code_has_active_runs(home: Path, cutoff: float) -> bool:
    db = home / ".t3" / "userdata" / "statev2.sqlite"
    if not db.is_file():
        return False
    if _file_or_wal_recent(db, cutoff):
        return True
    con = agent_common.ro_connect(db)
    if con is None:
        return True
    try:
        for table in ("orchestration_v2_projection_runs", "orchestration_v2_projection_threads"):
            if not agent_common.table_exists(con, table):
                continue
            cols = {row[1] for row in con.execute(f'PRAGMA table_info("{table}")')}
            for col in ("state", "status"):
                if col in cols:
                    for (val,) in con.execute(f'SELECT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL'):
                        if str(val).strip().lower() in _ACTIVE_STATES:
                            return True
            if "active_run_id" in cols:
                row = con.execute(
                    f'SELECT 1 FROM "{table}" WHERE active_run_id IS NOT NULL AND TRIM(active_run_id) != "" LIMIT 1'
                ).fetchone()
                if row:
                    return True
    except sqlite3.Error:
        return True
    finally:
        con.close()
    return False


def _detect_agent_activity(key: str, now: float, collected: dict, home: Path | None = None) -> str | None:
    """探测运行中的桌面 App 是否有活跃任务/会话；有活跃返回原因，无活跃返回 None。"""
    base = home or HOME
    cutoff = now - CLI_ACTIVE_SECONDS
    support = base / "Library" / "Application Support"

    for session in collected.get("cli_sessions") or []:
        mtime = session.get("mtime") or 0
        if session.get("active") or (mtime and now - mtime <= CLI_ACTIVE_SECONDS):
            return "最近 10 分钟内存在活跃会话"

    if key == "t3code":
        if _t3code_has_active_runs(base, cutoff):
            return "T3 Code 存在运行中任务或近期写入"
        prov = base / ".t3" / "userdata" / "providers" / "antigravity"
        if _dir_has_recent_write(prov, cutoff, max_depth=4):
            return "T3 Code 内置 Provider 近期有写入"
        return None

    if key == "cursor":
        dot = base / ".cursor"
        if agents_cursor.sdk_has_active_tasks(dot, now):
            return "Cursor SDK 存在运行中任务或近期写入"
        gs = support / "Cursor" / "User" / "globalStorage"
        if _file_or_wal_recent(gs / "state.vscdb", cutoff) or _file_or_wal_recent(gs / "conversation-search.db", cutoff):
            return "Cursor IDE 会话库近期有写入"
        for d in (dot / "chats", dot / "acp-sessions"):
            if _dir_has_recent_write(d, cutoff, max_depth=3):
                return "Cursor CLI/ACP 会话近期有写入"
        projects = dot / "projects"
        if projects.is_dir():
            for td in projects.glob("*/agent-transcripts"):
                if _dir_has_recent_write(td, cutoff, max_depth=3):
                    return "Cursor 会话记录近期有写入"
        return None

    if key == "codex":
        cx = base / ".codex"
        for db in (cx / "sqlite" / "codex.db", cx / "thread_history_1.sqlite"):
            if _file_or_wal_recent(db, cutoff):
                return "Codex 数据库近期有写入"
        if cx.is_dir():
            for state_db in cx.glob("state_*.sqlite"):
                if _file_or_wal_recent(state_db, cutoff):
                    return "Codex 状态库近期有写入"
        if _dir_has_recent_write(cx / "sessions", cutoff, max_depth=4):
            return "Codex 会话目录近期有写入"
        return None

    if key == "antigravity":
        ag = base / ".gemini" / "antigravity"
        if _file_or_wal_recent(ag / "conversation_summaries.db", cutoff):
            return "Antigravity 会话索引近期有写入"
        for d in (ag / "conversations", ag / "brain", ag / "presence"):
            if _dir_has_recent_write(d, cutoff, max_depth=3):
                return "Antigravity 会话文件近期有写入"
        return None

    if key == "workbuddy":
        wb = base / ".workbuddy"
        if _file_or_wal_recent(wb / "workbuddy.db", cutoff):
            return "WorkBuddy 数据库近期有写入"
        for d in (wb / "projects", wb / "workspace" / "sessions"):
            if _dir_has_recent_write(d, cutoff, max_depth=3):
                return "WorkBuddy 会话目录近期有写入"
        return None

    if key == "doubao":
        for d in (base / ".doubao" / "chats", support / "Doubao" / "sdk_storage"):
            if _dir_has_recent_write(d, cutoff, max_depth=4):
                return "豆包本地数据近期有写入"
        return None

    if key == "grok":
        for d in (base / ".grokbot" / "attachment-staging", support / "Grok Bot"):
            if _dir_has_recent_write(d, cutoff, max_depth=3):
                return "Grok Bot 本地数据近期有写入"
        return None

    return None


def _auto_quit_agent_apps(key: str, running: list[str]) -> tuple[bool, list[str]]:
    """优雅退出指定 Agent 正在运行的桌面 App，返回 (是否全部已退出, 退出失败的 App 列表)。"""
    spec = agent_registry.BY_KEY[key]
    failed: list[str] = []
    for app in spec.apps:
        if app.display not in running:
            continue
        outcome = close_agents.graceful_quit_app(app, timeout=5.0, quiet=True)
        if outcome == "failed":
            failed.append(app.display)
    if failed:
        return False, failed
    remaining = agent_registry.running_apps(key)
    if remaining is None:
        return False, list(running)
    if remaining:
        return False, remaining
    return True, []


def _cli_process_block(key: str, table):
    spec = agent_registry.BY_KEY[key]
    if not spec.process_markers:
        return None
    running = agent_registry.cli_processes_running(key, table)
    if running is None:
        return "无法读取进程状态"
    if running:
        return f"{spec.name} 命令行进程运行中"
    return None


def _run_claude_config_cleanup(scan_path: str, dry_run: bool) -> dict:
    if dry_run:
        return {"status": "dry_run", "removed": 0}
    here = Path(__file__).resolve().parent
    proc = subprocess.run(
        [sys.executable, str(here / "cleanup_claude_config.py"), scan_path],
        capture_output=True,
        text=True,
        timeout=30,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"Claude 全局配置清理失败（exit={proc.returncode}），已中止清理。")
    removed = 0
    for token in (out + " " + err).split():
        if token.startswith("removed="):
            try:
                removed = int(token.split("=", 1)[1].rstrip(",.;"))
            except ValueError:
                pass
    return {"status": "done", "removed": removed}


def _legacy_residue_bytes(result: dict, candidates: list[dict]) -> int:
    failed = {item.get("rid") for item in result.get("failed", [])}
    eligible = {item["rid"]: item for item in candidates if item["rid"] not in failed}
    removed = set(result.get("removed", []))
    complete = len(eligible) == result.get("cleaned", 0)
    sizes = {}
    for rid, item in eligible.items():
        target = item.get("target", {})
        path = target.get("path") if target.get("kind") == "path" else None
        if complete or path in removed:
            sizes[path or rid] = int(item.get("size") or 0)
    return sum(sizes.values())


def _prepare_claude(dry_run: bool, installed: bool) -> dict:
    if not installed:
        return {"status": "skipped", "removed": 0}
    if dry_run:
        return {"status": "dry_run", "removed": 0}

    # 只有 Claude 配置清理需要项目快照；其他 Agent 直接走一次 residue collector。
    import scan

    with tempfile.TemporaryDirectory(prefix="session_cleaner_") as directory:
        snapshot = Path(directory) / "scan.json"
        scan._write_json_out(snapshot, json.dumps({"home": str(HOME), "agents": [scan.scan_claude()]}))
        return _run_claude_config_cleanup(str(snapshot), dry_run)


def _has_deletable_app_sessions(key: str, sessions: list[dict], collected: dict, cli_block,
                                now: float, skip_sync: bool, watermark: float | None) -> bool:
    if not (sessions and key in AUTO_DELETE_SESSION_AGENTS and key in residue.CLI_DELETABLE):
        return False
    if cli_block or not collected["read_ok"] or (skip_sync and watermark is None):
        return False
    for session in sessions:
        if not _session_touches_app(key, session):
            continue
        mtime = session.get("mtime") or 0
        if skip_sync and (mtime <= 0 or mtime >= watermark):
            continue
        if session.get("active") or now - mtime <= CLI_ACTIVE_SECONDS:
            continue
        return True
    return False


def _live_summary(collected: dict) -> dict:
    return {field: collected.get(field) for field in
            ("read_ok", "live_count", "live_size", "live_breakdown")}


def _record_residue_details(entry: dict, items: list[dict]) -> None:
    entry["residue_details"] = dict(Counter(residue.CATEGORIES[r["category"]] for r in items))


def _record_session_detail(entry: dict, session: dict) -> None:
    titles = entry["session_titles"]
    if len(titles) < 5:
        title = " ".join(str(session.get("title") or "(无标题会话)").split())
        titles.append(title[:80] + ("…" if len(title) > 80 else ""))


def _clean_agent_entry(key: str, entry: dict, running, cli_block, dry_run: bool, mode: str,
                       now: float, skip_sync: bool, watermark: float | None,
                       *, is_host: bool = False, allow_running_cli_sessions: bool = False) -> None:
    collected = residue.collect_agent(key)
    checked = guard.check(key, collected["live_count"], collected["read_ok"])
    notes = entry["skipped_reasons"]
    entry["live"] = _live_summary(collected)
    if collected.get("note"):
        notes.append(collected["note"])
    if not collected["read_ok"]:
        notes.append("存活集合不可读")
    elif any(r.get("report_only") for r in collected["residues"]):
        notes.append("未确认归属的残留已保护")
    todo = [r for r in collected["residues"] if not r.get("report_only")]
    sessions = collected.get("cli_sessions") or []
    update_baseline = False

    session_cli_block = None if allow_running_cli_sessions else cli_block
    effective_running = running
    app_skip_note: str | None = None
    needs_app_exit = bool(todo and checked["ok"] and not cli_block) or _has_deletable_app_sessions(
        key, sessions, collected, session_cli_block, now, skip_sync, watermark
    )

    if isinstance(running, list) and running and needs_app_exit:
        app_names = ", ".join(running)
        if is_host:
            app_skip_note = f"当前宿主 {app_names} 运行中，已保护跳过"
        else:
            activity = _detect_agent_activity(key, now, collected, HOME)
            if activity:
                app_skip_note = f"检测到活跃会话/任务，已跳过（{app_names}）"
            elif dry_run:
                notes.append(f"无活跃任务，正式执行时将自动退出 {app_names} 并清理")
                effective_running = []
            else:
                quit_ok, failed_apps = _auto_quit_agent_apps(key, running)
                if quit_ok:
                    notes.append(f"无活跃任务，已自动退出 {app_names} 并清理")
                    effective_running = []
                else:
                    fail_names = ", ".join(failed_apps or running)
                    app_skip_note = f"无活跃任务，自动退出 {fail_names} 失败，已跳过"

    if todo:
        if effective_running is None:
            notes.append("无法读取 App 运行状态（跳过残留）")
        elif effective_running:
            if app_skip_note:
                if app_skip_note not in notes:
                    notes.append(app_skip_note)
            else:
                notes.append(f"需先退出 {', '.join(effective_running)}（{len(todo)} 条残留）")
        elif cli_block:
            notes.append(f"{cli_block}（{len(todo)} 条残留）")
        elif not checked["ok"]:
            notes.append(f"guard 拦截：{checked['reason']}")
        elif dry_run:
            _record_residue_details(entry, todo)
            entry["residues_cleaned"] = len(todo)
            entry["bytes_freed"] += sum(int(r.get("size") or 0) for r in todo)
        else:
            try:
                res = residue.clean_agent(key, todo, mode=mode)
            except Exception as exc:
                entry["failed"] += 1
                notes.append(f"残留清理失败（{type(exc).__name__}）")
            else:
                entry["residues_cleaned"] += int(res.get("cleaned", 0))
                freed = res.get("freed")
                entry["bytes_freed"] += _legacy_residue_bytes(res, todo) if freed is None else int(freed)
                entry["failed"] += len(res.get("failed", []))
                update_baseline = not res.get("failed")
                failed_ids = {item.get("rid") for item in res.get("failed", [])}
                eligible = [r for r in todo if r["rid"] not in failed_ids]
                removed_paths = set(res.get("removed", []))
                confirmed = eligible if len(eligible) == res.get("cleaned") else [
                    r for r in eligible if r["target"].get("kind") == "path"
                    and r["target"].get("path") in removed_paths]
                _record_residue_details(entry, confirmed)

    deleted_any = False
    if sessions and key in AUTO_DELETE_SESSION_AGENTS and key in residue.CLI_DELETABLE:
        if session_cli_block:
            notes.append(f"{session_cli_block}（{len(sessions)} 个无界面会话）")
        elif not collected["read_ok"]:
            notes.append("读不到存活集合（跳过无界面会话）")
        elif skip_sync and watermark is None:
            notes.append("上下文水位线不可读（跳过无界面会话）")
        else:
            active, need_close, uncollected = 0, 0, 0
            delete_errors = set()
            for session in sessions:
                mtime = session.get("mtime") or 0
                if skip_sync and (mtime <= 0 or mtime >= watermark):
                    uncollected += 1
                    continue
                if session.get("active") or now - mtime <= CLI_ACTIVE_SECONDS:
                    active += 1
                    continue
                if _session_touches_app(key, session) and effective_running != []:
                    need_close += 1
                    continue
                if dry_run:
                    _record_session_detail(entry, session)
                    entry["sessions_deleted"] += session.get("session_count", 1)
                    entry["bytes_freed"] += int(session.get("size") or 0)
                    continue
                try:
                    if allow_running_cli_sessions:
                        res = residue.delete_cli_session(key, session["id"], mode=mode, allow_running=True)
                    else:
                        res = residue.delete_cli_session(key, session["id"], mode=mode)
                except Exception as exc:
                    entry["failed"] += 1
                    delete_errors.add(type(exc).__name__)
                    continue
                failures = res.get("failed", [])
                freed = res.get("freed")
                if freed is not None:
                    entry["bytes_freed"] += int(freed)
                elif not failures and res.get("cleaned", 1):
                    entry["bytes_freed"] += int(session.get("size") or 0)
                if failures:
                    entry["failed"] += len(failures)
                elif res.get("cleaned", 1):
                    _record_session_detail(entry, session)
                    entry["sessions_deleted"] += session.get("session_count", 1)
                    deleted_any = True
            if delete_errors:
                notes.append(f"无界面会话删除失败（{', '.join(sorted(delete_errors))}）")
            if active:
                notes.append(f"{active} 个 10 分钟内活跃会话已保护")
            if need_close:
                if app_skip_note:
                    if app_skip_note not in notes:
                        notes.append(app_skip_note)
                else:
                    app_names = ", ".join(effective_running or [agent_registry.BY_KEY[key].name])
                    notes.append(f"{need_close} 个需退出 {app_names} 后清理")
            if uncollected:
                notes.append(f"{uncollected} 个会话水位线之后有改动或时间不明，未收集，已保护")

    if not dry_run and (entry["residues_cleaned"] or deleted_any or entry["failed"]):
        entry["live"] = _live_summary(residue.collect_agent(key))
        if not entry["live"]["read_ok"]:
            notes.append("清理后存活集合不可读")
    if (deleted_any or update_baseline) and entry["live"]["read_ok"]:
        guard.record(key, entry["live"]["live_count"])


def run_clean(dry_run: bool = False, skip_sync: bool = False, *, mode: str = "rm") -> dict:
    report = {
        "dry_run": dry_run,
        "sync": None,
        "organize_alert": check_organize_health(),
        "claude_config": None,
        "host": None,
        "agents": [],
        "totals": {
            "installed_agents": 0,
            "residues_cleaned": 0,
            "sessions_deleted": 0,
            "bytes_freed": 0,
            "skipped_agents": [],
        },
    }

    # 默认先收集，失败时在任何删除前中止。
    watermark = _watermark_timestamp() if dry_run or skip_sync else None
    if dry_run or skip_sync:
        report["sync"] = {
            "ok": True,
            "skipped": True,
            "summary": ("dry-run 预演模式，未触发中台收集" if dry_run
                        else "已按 --skip-sync 跳过上下文收集"),
            "watermark": _format_watermark(watermark),
        }
    else:
        report["sync"] = trigger_context_sync()

    installed = [spec for spec in agent_registry.AGENTS if agent_registry.is_installed(spec)]
    report["totals"]["installed_agents"] = len(installed)
    report["claude_config"] = _prepare_claude(dry_run, any(spec.key == "claude" for spec in installed))

    # 报告门禁共用一次快照，各删除器保留执行前的实时校验。
    table = agent_registry._ps_table()
    chain = agent_registry.ancestor_commands(table=table)
    report["host"] = agent_registry.host_info(chain)
    host_key = report["host"].get("key")
    now = time.time()
    for spec in installed:
        key = spec.key
        entry = {
            "key": key,
            "name": spec.name,
            "residues_cleaned": 0,
            "sessions_deleted": 0,
            "bytes_freed": 0,
            "skipped_reasons": [],
            "failed": 0,
            "residue_details": {},
            "session_titles": [],
        }

        running = agent_registry.running_apps(key, table)
        is_host = _is_host_agent(key, host_key, chain)
        cli_running = agent_registry.cli_processes_running(key, table) if spec.process_markers else False
        cli_block = _cli_process_block(key, table)
        organize_block = report["sync"].get("organize_skip_reason") if key in {"antigravity", "antigravity_cli"} else None
        if organize_block:
            cli_block = organize_block
        # agy 进程运行中且前置中台整理未报错/未超时时，放行超过 10 分钟未更新的旧无界面会话
        allow_running_cli_sessions = (
            key == "antigravity_cli" and cli_running is True and not organize_block
        )
        try:
            _clean_agent_entry(
                key, entry, running, cli_block, dry_run, mode, now, skip_sync, watermark,
                is_host=is_host, allow_running_cli_sessions=allow_running_cli_sessions,
            )
        except Exception as exc:
            entry["failed"] += 1
            entry["skipped_reasons"].append(f"会话状态读取或更新失败（{type(exc).__name__}）")

        if organize_block and not any(
            organize_block in reason for reason in entry["skipped_reasons"]
        ):
            entry["skipped_reasons"].append(organize_block)

        report["totals"]["residues_cleaned"] += entry["residues_cleaned"]
        report["totals"]["sessions_deleted"] += entry["sessions_deleted"]
        report["totals"]["bytes_freed"] += entry["bytes_freed"]
        skipped_only = [r for r in entry["skipped_reasons"] if "已自动退出" not in r]
        if skipped_only:
            report["totals"]["skipped_agents"].append(f"{spec.name}（{'；'.join(skipped_only)}）")
        report["agents"].append(entry)

    return report


def render_markdown(report: dict) -> str:
    prefix = "[预演 DRY-RUN] " if report["dry_run"] else ""
    t = report["totals"]
    sync = report["sync"] or {}
    lines = [
        f"## {prefix}Session Cleaner 清理报告",
        "",
    ]
    alert = report.get("organize_alert")
    if alert:
        lines.extend([
            f"⚠️ **注意：上一轮后台「{ORGANIZE_RULE}」失败**（run=`{alert['run_id']}`，state=`{alert['state']}`，原因：{alert['error']}）。原件仍在 `context/raw/` 中，本轮收集已自动并入补发重整。",
            "",
        ])
    config = report.get("claude_config") or {}
    elapsed = f"{sync['elapsed_sec']}s" if "elapsed_sec" in sync else "—"
    live_heading = "当前存活会话（含分类明细）" if report["dry_run"] else "清理后存活会话（含分类明细）"
    lines.extend([
        f"- **前置上下文同步**　{sync.get('summary', '未知')}（水位线 `{sync.get('watermark', '未知')}` · 耗时 {elapsed}）",
        f"- **本机已安装 Agent**　{t.get('installed_agents', len(report['agents']))} 个",
        f"- **本次清理总计**　残留 **{t['residues_cleaned']}** 条 · 无界面/无头会话 **{t['sessions_deleted']}** 个"
        f" · 释放 **{fmt_bytes(t['bytes_freed'])}** · Claude 全局配置 **{config.get('removed', 0)}** 条",
        "",
        f"| Agent | {live_heading} | 存活占用 | 本次清理残留 | 本次清理无界面/无头会话 | 释放空间 | 状态 / 跳过原因 |",
        "|---|---|---:|---:|---:|---:|---|",
    ])
    details = []
    for a in report["agents"]:
        live = a.get("live") or {}
        count = size = "—"
        if live.get("read_ok"):
            count = str(live["live_count"])
            size = fmt_bytes(live["live_size"])
            breakdown = "、".join(f"{item['label']} {item['count']}" for item in live.get("live_breakdown") or [])
            if breakdown:
                count += f"（{breakdown}）"
        notes = list(a["skipped_reasons"])
        if a["failed"]:
            notes.insert(0, f"⚠️ 失败 {a['failed']} 项")
        if not notes:
            notes.append("已扫描" if report["dry_run"] else "已处理")
        status = " · ".join(notes).replace("|", r"\|").replace("\n", " ")
        lines.append(
            f"| {a['name']} | {count} | {size} | {a['residues_cleaned']} | {a['sessions_deleted']} "
            f"| {fmt_bytes(a['bytes_freed'])} | {status} |"
        )
        if a["residues_cleaned"] or a["sessions_deleted"]:
            parts = [f"{label} {n} 条" for label, n in (a.get("residue_details") or {}).items()]
            unknown = a["residues_cleaned"] - sum((a.get("residue_details") or {}).values())
            if unknown > 0:
                parts.append(f"其他已处理残留 {unknown} 条")
            titles = [re.sub(r"([\\`*_{}\[\]<>])", r"\\\1", title)
                      for title in a.get("session_titles", [])]
            if titles:
                parts.append("会话 " + "、".join(titles))
            if a["sessions_deleted"] > len(titles):
                parts.append(f"会话共 {a['sessions_deleted']} 个")
            details.append(f"- **{a['name']}**　" + " · ".join(parts))
    lines.extend(["", "### 本次清理明细", "", *(details or ["本轮无清理项目。"])])
    if t["skipped_agents"]:
        lines.extend(["", "### 跳过或受保护项", ""])
        lines.extend(f"- {item}" for item in t["skipped_agents"])
    if any(a["key"] == "t3code" for a in report["agents"]):
        lines.extend(["", "T3 Code 的扫描与清理范围仅限本机 `statev2.sqlite` 及其关联文件。"])
    lines.extend(["", "SQLite 释放空间按移除的记录内容计量，空闲页可由数据库复用。"])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="session-cleaner 无界面先收再清引擎")
    parser.add_argument("--dry-run", action="store_true", help="仅预演，不触发收集、不删除文件")
    parser.add_argument("--skip-sync", action="store_true", help="跳过前置上下文收集（不推荐）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    parser.add_argument("--sync-only", action="store_true", help="仅完成上下文同步，供网页报告使用")
    args = parser.parse_args()
    if args.sync_only and (args.dry_run or args.skip_sync):
        parser.error("--sync-only 不能和 --dry-run 或 --skip-sync 同用")

    try:
        if args.sync_only:
            sync = trigger_context_sync()
            if sync.get("organize_skip_reason"):
                raise RuntimeError(sync["organize_skip_reason"])
            print(json.dumps(sync, ensure_ascii=False))
            return
        report = run_clean(dry_run=args.dry_run, skip_sync=args.skip_sync)
    except Exception as exc:
        print(f"❌ 清理已中止：{exc}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report))


if __name__ == "__main__":
    main()
