#!/usr/bin/env python3
"""session-cleaner 无界面自动「先收上下文再清理」引擎。

执行顺序（fail-closed）：
1. 通过 agent-autoloop 同步触发「共享上下文·收集」并等待完成（确保 raw 快照落盘、推进水位线 _since，
   并由中台在后台异步触发 agy 整理入库）。收集失败则立刻中止，绝不盲删。
2. 扫描各 Agent 并执行 Claude 全局项目配置安全清理（cleanup_claude_config.py）。
3. 清理全部已安装 Agent 的「界面已删后的残留」（运行中的 App 与当前宿主自动跳过，不强杀）。
4. 仅清理「界面没有删除能力」的会话（agy CLI / ZCode / Cursor 已归档与 CLI / Claude 命令行与已归档 btw /
   Codex 命令行与侧栏不可见），严格跳过 10 分钟内活跃会话，绝不自动删除任何界面可删 Agent 的存活会话。
5. 输出简洁的 Markdown 或 JSON 清理报告。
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
from contextlib import closing
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_registry  # noqa: E402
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
# 界面有删除能力的 Agent（Antigravity App、WorkBuddy、T3 Code、豆包、Grok、Claude 桌面、Codex 侧栏）
# 绝不自动删存活会话，只清界面删除后的残留。
AUTO_DELETE_SESSION_AGENTS = {"antigravity_cli", "zcode", "cursor", "claude", "codex"}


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


def _session_touches_app(key: str, session: dict) -> bool:
    if key == "antigravity":
        return True
    if key == "codex":
        return session.get("project_id") == "app:hidden"
    return key == "cursor" and str(session.get("project_id", "")).startswith("ide:")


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


def _clean_agent_entry(key: str, entry: dict, running, cli_block, dry_run: bool, mode: str,
                       now: float, skip_sync: bool, watermark: float | None) -> None:
    collected = residue.collect_agent(key)
    checked = guard.check(key, collected["live_count"], collected["read_ok"])
    notes = entry["skipped_reasons"]
    todo = [r for r in collected["residues"] if not r.get("report_only")]
    update_baseline = False

    if todo:
        if running is None:
            notes.append("无法读取 App 运行状态（跳过残留）")
        elif running:
            notes.append(f"需先退出 {', '.join(running)}（{len(todo)} 条残留）")
        elif cli_block:
            notes.append(f"{cli_block}（{len(todo)} 条残留）")
        elif not checked["ok"]:
            notes.append(f"guard 拦截：{checked['reason']}")
        elif dry_run:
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

    sessions = collected.get("cli_sessions") or []
    deleted_any = False
    if sessions and key in AUTO_DELETE_SESSION_AGENTS and key in residue.CLI_DELETABLE:
        if cli_block:
            notes.append(f"{cli_block}（{len(sessions)} 个无界面会话）")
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
                if now - mtime <= CLI_ACTIVE_SECONDS:
                    active += 1
                    continue
                if _session_touches_app(key, session) and running != []:
                    need_close += 1
                    continue
                if dry_run:
                    entry["sessions_deleted"] += 1
                    entry["bytes_freed"] += int(session.get("size") or 0)
                    continue
                try:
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
                    entry["sessions_deleted"] += 1
                    deleted_any = True
            if delete_errors:
                notes.append(f"无界面会话删除失败（{', '.join(sorted(delete_errors))}）")
            if active:
                notes.append(f"{active} 个 10 分钟内活跃会话已保护")
            if need_close:
                app_names = ", ".join(running or [agent_registry.BY_KEY[key].name])
                notes.append(f"{need_close} 个需退出 {app_names} 后清理")
            if uncollected:
                notes.append(f"{uncollected} 个会话水位线之后有改动或时间不明，未收集，已保护")

    if deleted_any:
        after = residue.collect_agent(key)
        if after["read_ok"]:
            guard.record(key, after["live_count"])
    elif update_baseline:
        guard.record(key, collected["live_count"])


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
    report["host"] = agent_registry.host_info(agent_registry.ancestor_commands(table=table))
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
        }

        running = agent_registry.running_apps(key, table)
        cli_block = _cli_process_block(key, table)
        organize_block = report["sync"].get("organize_skip_reason") if key == "antigravity_cli" else None
        if organize_block:
            cli_block = organize_block
        try:
            _clean_agent_entry(key, entry, running, cli_block, dry_run, mode, now, skip_sync, watermark)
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
        if entry["skipped_reasons"]:
            report["totals"]["skipped_agents"].append(f"{spec.name}（{'；'.join(entry['skipped_reasons'])}）")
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
    lines.extend([
        f"- **前置上下文同步**：{sync.get('summary', '未知')}（水位线：`{sync.get('watermark', '未知')}`"
        + (f"，耗时 `{sync['elapsed_sec']}s`" if "elapsed_sec" in sync else "")
        + "）",
        f"- **探测到本机已安装 Agent**：**{t.get('installed_agents', len(report.get('agents', [])))}** 个（未安装自动跳过）",
        f"- **本次清理总计**：残留 **{t['residues_cleaned']}** 条 · 无界面会话 **{t['sessions_deleted']}** 个 · 释放 **{fmt_bytes(t['bytes_freed'])}**"
        + (
            f" · Claude 全局配置清理 **{report['claude_config']['removed']}** 条"
            if report.get("claude_config") and report["claude_config"].get("status") == "done"
            else ""
        ),
        "",
        "| Agent | 清理残留 | 清理无界面会话 | 释放空间 | 备注 / 跳过原因 |",
        "|---|---:|---:|---:|---|",
    ])
    header_rows = len(lines)
    for a in report["agents"]:
        if a["residues_cleaned"] == 0 and a["sessions_deleted"] == 0 and not a["skipped_reasons"] and a["failed"] == 0:
            continue
        notes = "；".join(a["skipped_reasons"]) if a["skipped_reasons"] else "✅ 已清净"
        if a["failed"]:
            notes = f"⚠️ 失败 {a['failed']} 项；" + notes
        lines.append(
            f"| {a['name']} | {a['residues_cleaned']} | {a['sessions_deleted']} | {fmt_bytes(a['bytes_freed'])} | {notes} |"
        )
    if len(lines) == header_rows:
        lines.append("| 全部已安装 Agent | 0 | 0 | 0 B | ✅ 全部干净，无需清理 |")

    if t["skipped_agents"]:
        lines.extend(["", "**待退出 App 或受保护跳过**："])
        for item in t["skipped_agents"]:
            lines.append(f"- {item}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="session-cleaner 无界面先收再清引擎")
    parser.add_argument("--dry-run", action="store_true", help="仅预演，不触发收集、不删除文件")
    parser.add_argument("--skip-sync", action="store_true", help="跳过前置上下文收集（不推荐）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    args = parser.parse_args()

    try:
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
