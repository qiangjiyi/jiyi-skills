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
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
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
CONTEXT_STATE = Path(
    os.environ.get("CONTEXT_STATE_FILE", str(HOME / "Projects/active/jiyi-autoloop/var/context_state.json"))
)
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


def read_watermark() -> str:
    try:
        data = json.loads(CONTEXT_STATE.read_text(encoding="utf-8"))
        ts = data.get("_since")
        if ts:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        pass
    return "未知"


def _latest_collect_run_id() -> int:
    if not HUB_DB.exists():
        return 0
    try:
        con = sqlite3.connect(f"file:{HUB_DB}?mode=ro", uri=True, timeout=3)
        row = con.execute(
            "SELECT MAX(CAST(id AS INTEGER)) FROM runs WHERE rule = ?",
            (COLLECT_RULE,),
        ).fetchone()
        con.close()
        return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return 0


def _query_run_after(prev_id: int):
    if not HUB_DB.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{HUB_DB}?mode=ro", uri=True, timeout=3)
        row = con.execute(
            "SELECT CAST(id AS INTEGER), state, summary, error, finished_at "
            "FROM runs WHERE rule = ? AND CAST(id AS INTEGER) > ? "
            "ORDER BY CAST(id AS INTEGER) DESC LIMIT 1",
            (COLLECT_RULE, prev_id),
        ).fetchone()
        con.close()
        return row
    except sqlite3.Error:
        return None


def check_organize_health() -> dict | None:
    """巡检中台最近一次「共享上下文·整理」是否失败；没有中台或全部正常时返回 None。"""
    if not HUB_DB.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{HUB_DB}?mode=ro", uri=True, timeout=3)
        row = con.execute(
            "SELECT CAST(id AS INTEGER), state, error, created_at, summary "
            "FROM runs WHERE rule = ? ORDER BY CAST(id AS INTEGER) DESC LIMIT 1",
            (ORGANIZE_RULE,),
        ).fetchone()
        con.close()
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

    prev_id = _latest_collect_run_id()
    t0 = time.time()
    proc = subprocess.run(
        [str(AUTOLOOP_BIN), "run", COLLECT_RULE, "--reason", "session-cleaner 清理前同步"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"触发「{COLLECT_RULE}」失败：{err or proc.returncode}")

    deadline = t0 + timeout_sec
    while time.time() < deadline:
        row = _query_run_after(prev_id)
        if row:
            run_id, state, summary, error, _finished = row
            if state == "done" and not error:
                elapsed = round(time.time() - t0, 1)
                return {
                    "ok": True,
                    "run_id": run_id,
                    "elapsed_sec": elapsed,
                    "summary": summary or "收集完成",
                    "watermark": read_watermark(),
                }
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


def _cli_process_block(key: str):
    spec = agent_registry.BY_KEY[key]
    if not spec.process_markers:
        return None
    running = agent_registry.cli_processes_running(key)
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


def run_clean(dry_run: bool = False, skip_sync: bool = False) -> dict:
    report = {
        "dry_run": dry_run,
        "sync": None,
        "organize_alert": check_organize_health(),
        "claude_config": None,
        "host": agent_registry.host_info(),
        "agents": [],
        "totals": {
            "installed_agents": 0,
            "residues_cleaned": 0,
            "sessions_deleted": 0,
            "bytes_freed": 0,
            "skipped_agents": [],
        },
    }

    # Step 1: 前置上下文收集（默认强制，fail-closed）
    if dry_run:
        report["sync"] = {
            "ok": True,
            "skipped": True,
            "summary": "dry-run 预演模式，未触发中台收集",
            "watermark": read_watermark(),
        }
    elif skip_sync:
        report["sync"] = {
            "ok": True,
            "skipped": True,
            "summary": "已按 --skip-sync 跳过上下文收集",
            "watermark": read_watermark(),
        }
    else:
        report["sync"] = trigger_context_sync()

    # Step 2: 扫描 + Claude 全局项目配置清理
    here = Path(__file__).resolve().parent
    with tempfile.NamedTemporaryFile(prefix="session_cleaner_", suffix=".json", delete=False) as tf:
        scan_path = tf.name
    try:
        scan_proc = subprocess.run(
            [sys.executable, str(here / "scan.py"), "--json-out", scan_path],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if scan_proc.returncode != 0:
            raise RuntimeError("扫描脚本 scan.py 执行失败。")
        scan_data = json.loads(Path(scan_path).read_text(encoding="utf-8"))
        installed_list = [a for a in scan_data.get("agents", []) if a.get("installed")]
        report["totals"]["installed_agents"] = len(installed_list)
        claude_installed = any(a.get("key") == "claude" for a in installed_list)
        if claude_installed:
            report["claude_config"] = _run_claude_config_cleanup(scan_path, dry_run)
        else:
            report["claude_config"] = {"status": "skipped", "removed": 0}
    finally:
        try:
            os.unlink(scan_path)
        except OSError:
            pass

    # Step 3 & 4: 逐 Agent 清理残留 + 界面删不到的无界面会话
    now = time.time()
    for a in scan_data.get("agents", []):
        if not a.get("installed"):
            continue
        key = a["key"]
        spec = agent_registry.BY_KEY[key]
        entry = {
            "key": key,
            "name": spec.name,
            "residues_cleaned": 0,
            "sessions_deleted": 0,
            "bytes_freed": 0,
            "skipped_reasons": [],
            "failed": 0,
        }

        running = agent_registry.running_apps(key)
        cli_block = _cli_process_block(key)

        collected = residue.collect_agent(key)
        checked = guard.check(key, collected["live_count"], collected["read_ok"])

        # 3a. 清理残留
        todo_residues = [r for r in collected["residues"] if not r.get("report_only")]
        if todo_residues:
            if running is None:
                entry["skipped_reasons"].append("无法读取 App 运行状态（跳过残留）")
            elif running:
                entry["skipped_reasons"].append(f"需先退出 {', '.join(running)}（{len(todo_residues)} 条残留）")
            elif cli_block:
                entry["skipped_reasons"].append(f"{cli_block}（{len(todo_residues)} 条残留）")
            elif not checked["ok"]:
                entry["skipped_reasons"].append(f"guard 拦截：{checked['reason']}")
            else:
                if dry_run:
                    entry["residues_cleaned"] = len(todo_residues)
                    entry["bytes_freed"] += sum(int(r.get("size") or 0) for r in todo_residues)
                else:
                    res = residue.clean_agent(key, todo_residues)
                    entry["residues_cleaned"] = len(res.get("deleted", []))
                    entry["bytes_freed"] += int(res.get("freed", 0))
                    entry["failed"] += len(res.get("failed", []))
                    if not res.get("failed"):
                        guard.record(key, collected["live_count"])

        # 3b. 清理「界面删不到」的存活会话（严格白名单 AUTO_DELETE_SESSION_AGENTS）
        if key in AUTO_DELETE_SESSION_AGENTS and key in residue.CLI_DELETABLE:
            cli_sessions = collected.get("cli_sessions") or []
            if cli_sessions:
                if cli_block:
                    entry["skipped_reasons"].append(f"{cli_block}（{len(cli_sessions)} 个无界面会话）")
                elif not collected["read_ok"]:
                    entry["skipped_reasons"].append("读不到存活集合（跳过无界面会话）")
                else:
                    active_skipped = 0
                    need_close_skipped = 0
                    deleted_any = False
                    for s in cli_sessions:
                        if now - (s.get("mtime") or 0) < CLI_ACTIVE_SECONDS:
                            active_skipped += 1
                            continue
                        if _session_touches_app(key, s) and running != []:
                            need_close_skipped += 1
                            continue
                        if dry_run:
                            entry["sessions_deleted"] += 1
                            entry["bytes_freed"] += int(s.get("size") or 0)
                        else:
                            res = residue.delete_cli_session(key, s["id"])
                            if res.get("failed"):
                                entry["failed"] += len(res["failed"])
                            else:
                                entry["sessions_deleted"] += 1
                                entry["bytes_freed"] += int(res.get("freed", 0))
                                deleted_any = True
                    if active_skipped:
                        entry["skipped_reasons"].append(f"{active_skipped} 个 10 分钟内活跃会话已保护")
                    if need_close_skipped:
                        app_names = ", ".join(running or [spec.name])
                        entry["skipped_reasons"].append(f"{need_close_skipped} 个需退出 {app_names} 后清理")
                    if deleted_any and not dry_run:
                        after = residue.collect_agent(key)
                        if after["read_ok"]:
                            guard.record(key, after["live_count"])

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
