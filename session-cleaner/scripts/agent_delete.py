#!/usr/bin/env python3
"""Per-agent deletion handlers for session-analyzer.

Each handler reproduces the *removal set* of the original tool so the new skill
stays behaviorally equivalent to:
  - codex-archived-thread-cleaner/scripts/clean_codex_archived_threads.py
  - tools/antigravity-gc.sh
  - tools/claude-session-cleanup.sh

Filesystem artifacts are hard-removed by default (mode="rm"): moving many files to
Trash through Finder plays the trash sound once per file. mode="trash" remains
available but nothing in the skill uses it. SQLite rows and jsonl index lines are
always hard-removed — callers surface this in the UI.

All handlers are driven by explicit ids supplied by the server, which only
accepts ids present in the read-only scan. Handlers never touch anything outside
the agent's own data dir.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agyhub_summaries  # noqa: E402  (sibling module, needs path bootstrap above)
import codex_ui_state  # noqa: E402
import residue  # noqa: E402

HOME = Path.home()


# ─────────────────────────── trash / hard delete ───────────────────────────

def move_to_trash(path: Path) -> None:
    if sys.platform == "darwin":
        script = 'tell application "Finder" to delete (POSIX file %s as alias)' % json.dumps(str(path))
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        if r.returncode == 0:
            return
        dest = HOME / ".Trash" / (path.name + "." + time.strftime("%H%M%S"))
        shutil.move(str(path), str(dest))
    elif sys.platform.startswith("win"):
        _trash_windows(path)
    else:
        raise OSError("移到废纸篓仅支持 macOS / Windows")


def _trash_windows(path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    op = SHFILEOPSTRUCTW()
    op.wFunc = 3  # FO_DELETE
    op.pFrom = str(path.resolve()) + "\x00\x00"
    op.fFlags = 0x0040 | 0x0010 | 0x0004  # ALLOWUNDO | NOCONFIRMATION | SILENT
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0:
        raise OSError("SHFileOperation failed (code %d)" % rc)


def hard_delete(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def remove_path(path: Path, mode: str, removed: list) -> int:
    """删除单个路径，返回删除前的大小。"""
    from agent_common import dir_size

    if not path.exists() and not path.is_symlink():
        return 0
    size = dir_size(path)
    if mode == "trash":
        move_to_trash(path)
    else:
        hard_delete(path)
    removed.append(str(path))
    return size


def _rewrite_jsonl(path: Path, drop_ids: set, id_keys: tuple) -> tuple[int, int]:
    """Drop lines whose any id_key value is in drop_ids. Returns removed count."""
    if not path.exists() or not drop_ids:
        return 0, 0
    before = path.stat().st_size
    kept, removed = [], 0
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                kept.append(line)
                continue
            if any(obj.get(k) in drop_ids for k in id_keys):
                removed += 1
            else:
                kept.append(line)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.writelines(kept)
    os.replace(tmp, path)
    return removed, max(0, before - path.stat().st_size) if removed else 0


# ─────────────────────── empty-dir / orphan pruning ───────────────────────
# 删会话只删「会话本体那一份」，但 Claude 逐会话删不收空了的 projects/<dir>、
# Codex 删 rollout 后留空日期目录、各 Agent 历史删除也遗留过空壳/孤儿——这里统一收。

# 判空时忽略的系统垃圾文件：否则只剩 .DS_Store 的目录会被当成非空，"扫了还删不干净"。
_JUNK_NAMES = {".DS_Store", "Thumbs.db", ".localized"}
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_PID_RE = re.compile(r"^\d+$")


def prune_roots() -> dict:
    """各 Agent「会残留空子目录」的清理根。清理只在这些子树内自底向上进行，绝不删
    根本身，也绝不越界——空目录有时是程序占位，范围必须收死。"""
    cl, ag, cx = HOME / ".claude", HOME / ".gemini" / "antigravity", HOME / ".codex"
    zc = HOME / ".zcode" / "cli"
    wb = HOME / ".workbuddy"
    return {
        "claude": [cl / "projects", cl / "session-env", cl / "file-history", cl / "tasks"],
        "antigravity": [ag / "brain", ag / "conversations", ag / "annotations"],
        "codex": [cx / "sessions", cx / "generated_images", HOME / "Documents" / "Codex"],
        # rollout 下的 model-io-no-session.jsonl 等非会话文件不属于清理范围，空目录
        # 清理只收空目录、不碰文件；exec/bash-startup 等有内容的目录天然不受影响。
        "zcode": [zc / "artifacts", zc / "exec", zc / "image-cache", zc / "agents", zc / "rollout"],
        # 新增 Agent：只收会话数据子树里的空目录
        "workbuddy": [wb / "projects", wb / "file-history", wb / "workspace" / "sessions"],
        "cursor": [HOME / ".cursor" / "chats", HOME / ".cursor" / "acp-sessions"],
        "doubao": [HOME / ".doubao" / "chats"],
    }


def _dir_empty(d: Path) -> bool:
    try:
        return all(c.name in _JUNK_NAMES for c in d.iterdir())
    except OSError:
        return False


def prune_empty_dirs(roots, mode: str, removed: list, keep_names=None, keep_paths=None) -> int:
    """自底向上清掉 roots 下的空目录（含只剩 .DS_Store 的），删到 root 为止，不删 root。
    keep_names 里的目录名即使为空也保留——护住活跃会话的卫星目录（session-env/
    file-history/tasks 下以活跃 sid 命名的目录）。否则空目录清理会无差别地把活跃会话恰好为空
    的卫星目录一并收掉，绕过 _claude_live_sids() 保护。
    keep_paths 是按「绝对路径」精确保护的目录（即使为空也保留）——用于护住「仍有会话的项目」
    里的 memory 持久目录；已无会话的项目壳里的孤立 memory 不在此列，可随空目录一并回收，
    否则空 memory 会把整个项目壳永久焊在磁盘上。"""
    keep = keep_names or set()
    keep_p = {str(Path(p)) for p in (keep_paths or ())}
    freed = 0
    for root in roots:
        if not root.is_dir():
            continue
        for cur, _d, _f in os.walk(root, topdown=False):  # 先到最深层，删完叶子父目录可能也空
            p = Path(cur)
            if p != root and p.name not in keep and str(p) not in keep_p and _dir_empty(p):
                try:
                    freed += remove_path(p, mode, removed)
                except Exception:
                    pass
    return freed


def _claude_live_sids() -> set:
    """projects 下现存会话的 sid 全集（.jsonl 文件名 + 子目录名），作为孤儿判定基准。"""
    proj = HOME / ".claude" / "projects"
    live = set()
    if proj.is_dir():
        for pdir in proj.iterdir():
            if not pdir.is_dir():
                continue
            for f in pdir.glob("*.jsonl"):
                live.add(f.stem)
            for f in pdir.iterdir():
                # 只认 uuid 形态的会话卫星子目录；像 memory/ 这类非会话目录不算 live sid，
                # 否则它会被当成「活跃会话」混进 keep，反过来把已无会话的项目壳永久护住。
                if f.is_dir() and _UUID_RE.match(f.name):
                    live.add(f.name)
    return live


def _claude_live_memory_dirs() -> set:
    """projects 下「仍有会话(≥1 jsonl)」的项目目录里的 memory 子目录——这些是活跃会话的
    持久 memory，即使为空也按路径精确保护。已无会话的项目壳里的孤立 memory 不在此列：
    它们会随空目录回收一并清掉，连带把空了的项目壳也收走。返回绝对路径字符串集合。"""
    proj = HOME / ".claude" / "projects"
    keep = set()
    if proj.is_dir():
        for pdir in proj.iterdir():
            if pdir.is_dir() and any(pdir.glob("*.jsonl")):
                keep.add(str(pdir / "memory"))
    return keep


def prune_claude_satellites(mode: str, removed: list) -> list:
    """清掉 session-env / file-history / tasks 里「对应会话已不在 projects」的卫星孤儿。
    只动 uuid 形态的名字，按 mode 删除；返回被清掉的 sid。"""
    root = HOME / ".claude"
    if not (root / "projects").is_dir():
        return []
    live = _claude_live_sids()
    orphans = []
    for sub in ("session-env", "file-history", "tasks"):
        d = root / sub
        if not d.is_dir():
            continue
        for item in d.iterdir():
            if not _UUID_RE.match(item.name) or item.name in live:
                continue
            try:
                remove_path(item, mode, removed)
                orphans.append(item.name)
            except Exception:
                pass
    return orphans


def _proc_name(pid: int) -> str | None:
    """pid 对应进程名；进程不存在返回 ""；无法查询（如非类 Unix、ps 不可用）返回 None。"""
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip()  # 空串 = 进程不存在；ps 缺失时上面已返回 None


def prune_claude_session_state(mode: str, removed: list) -> list:
    """清掉 ~/.claude/sessions/<pid>.json 里「pid 进程已不存在、或 pid 被非 Claude 进程
    复用」的陈旧运行时状态文件——某个 Claude CLI 异常退出没清掉自己的状态文件时留下的残渣。
    活着的 claude 进程对应文件一律保留（含当前正在跑的会话自身）。无法查询进程名（非类
    Unix 环境）时保守保留、绝不误删。按 mode 删除；返回被清掉的 <pid>.json 文件名。"""
    d = HOME / ".claude" / "sessions"
    if not d.is_dir():
        return []
    stale = []
    for item in d.iterdir():
        if not (item.is_file() and item.suffix == ".json" and _PID_RE.match(item.stem)):
            continue
        name = _proc_name(int(item.stem))
        if name is None:                        # 查不了进程名 → 保守保留
            continue
        if name and "claude" in name.lower():   # 活着的 claude 进程 → 保留
            continue
        try:                                    # 进程不存在(name=="")或被复用 → 孤儿
            remove_path(item, mode, removed)
            stale.append(item.name)
        except Exception:
            pass
    return stale


# ─────────────────────────── Claude Code ───────────────────────────

def _claude_session_paths(root: Path, project_dirname: str, sid: str) -> list:
    pdir = root / "projects" / project_dirname
    return [
        pdir / f"{sid}.jsonl",
        pdir / sid,
        root / "file-history" / sid,
        root / "session-env" / sid,
        root / "tasks" / sid,
    ]


def delete_claude_sessions(project_dirname: str, sids: list, mode: str) -> dict:
    root = HOME / ".claude"
    removed, errors = [], []
    file_bytes = 0
    for sid in sids:
        for p in _claude_session_paths(root, project_dirname, sid):
            try:
                file_bytes += remove_path(p, mode, removed)
            except Exception as e:
                errors.append(f"{p}: {e}")
    history_rows, history_bytes = _rewrite_jsonl(root / "history.jsonl", set(sids), ("sessionId",))
    # 收尾：删完后 projects/<dir>（及 session-env 等）里空了的目录一并收掉——逐会话删
    # 到最后一个时目录就空了，这正是空目录残留的根因，不再依赖调用方传 remove_empty_dir。
    file_bytes += prune_empty_dirs(prune_roots()["claude"], mode, removed,
                                  _claude_live_sids(), _claude_live_memory_dirs())
    return {"removed": removed, "history_rows": history_rows, "errors": errors,
            "freed": file_bytes + history_bytes, "trashed_bytes": file_bytes if mode == "trash" else 0}


def delete_claude_orphan_dir(project_dirname: str, mode: str) -> dict:
    root = HOME / ".claude"
    removed, errors = [], []
    try:
        remove_path(root / "projects" / project_dirname, mode, removed)
    except Exception as e:
        errors.append(str(e))
    return {"removed": removed, "errors": errors}


# ─────────────────────────── Antigravity ───────────────────────────

def _antigravity_live_uuids(root: Path, exclude: set | None = None) -> set:
    """Antigravity 仍存活的会话 uuid 全集（索引 + 对话文件 + brain 目录取并集）。
    用于空目录清理的 keep_names 白名单：保护仍有会话的顶层目录不被钻进去误删空子目录。
    exclude 里的 uuid 不计入（刚删的，它们的目录应该被清掉）。"""
    exclude = exclude or set()
    live: set[str] = set()
    # 1. 侧栏索引里的
    index_pb = root / "agyhub_summaries_proto.pb"
    if index_pb.exists():
        try:
            for e in agyhub_summaries.list_entries(index_pb):
                if e["id"] not in exclude:
                    live.add(e["id"])
        except Exception:
            pass
    # 2. conversations/ 下的对话文件（.pb + .db）
    conv = root / "conversations"
    if conv.is_dir():
        for f in conv.iterdir():
            if f.suffix in (".pb", ".db") and _UUID_RE.match(f.stem) and f.stem not in exclude:
                live.add(f.stem)
    # 3. brain/ 下的目录（兜底：即使索引和对话都没了，brain 还在也算存活）
    brain = root / "brain"
    if brain.is_dir():
        for d in brain.iterdir():
            if d.is_dir() and _UUID_RE.match(d.name) and d.name not in exclude:
                live.add(d.name)
    return live


def delete_antigravity_sessions(uuids: list, mode: str) -> dict:
    root = HOME / ".gemini" / "antigravity"
    removed, errors = [], []
    for uuid in uuids:
        for p in (
            root / "conversations" / f"{uuid}.pb",
            root / "conversations" / f"{uuid}.db",
            root / "annotations" / f"{uuid}.pbtxt",
            root / "brain" / uuid,
        ):
            try:
                remove_path(p, mode, removed)
            except Exception as e:
                errors.append(f"{p}: {e}")
    # 新版侧栏列表存在共享索引 agyhub_summaries_proto.pb 里，删卫星文件不会让条目消失，
    # 必须就地从索引剔除对应记录（单文件多会话共享，只能硬改、不能整文件入废纸篓）。
    index_pb = root / "agyhub_summaries_proto.pb"
    try:
        idx_removed = agyhub_summaries.remove_from_index(index_pb, set(uuids))
    except Exception as e:
        errors.append(f"{index_pb}: {e}")
        idx_removed = []
    # 收尾：清删空了的卫星目录。用索引 + conversations 下现存的 uuid 做白名单，
    # 避免空目录清理钻入保留会话的 brain 子目录（如 .user_uploaded 等空子目录）
    # 误删——那些即使为空也属于活跃会话，不应被碰。
    live_uuids = _antigravity_live_uuids(root, set(uuids))
    prune_empty_dirs(prune_roots()["antigravity"], mode, removed, keep_names=live_uuids)
    return {"removed": removed, "errors": errors, "index_removed": idx_removed}


# ─────────────────────────── Codex ───────────────────────────

# (db filename, [(table, column), ...]) — ported from clean_codex_archived_threads.py
_CODEX_DB_TARGETS = [
    ("state_5.sqlite", [
        ("thread_spawn_edges", "parent_thread_id"),
        ("thread_spawn_edges", "child_thread_id"),
        ("agent_job_items", "assigned_thread_id"),
        ("threads", "id"),
    ]),
    ("logs_2.sqlite", [("logs", "thread_id")]),
    ("goals_1.sqlite", [("thread_goals", "thread_id")]),
    # memories_1.sqlite（stage1_outputs）是从会话提取的记忆，按「记忆永远保留」不删。
    ("sqlite/codex-dev.db", [
        ("automation_runs", "thread_id"), ("inbox_items", "thread_id"),
        ("local_thread_catalog", "thread_id"), ("local_thread_catalog_scan_entries", "thread_id"),
        ("thread_timeline_ledger", "thread_id"),
    ]),
    ("sqlite/codex-thread-summaries-dev.db", [("thread_turn_summaries", "thread_id")]),
    ("thread_history_1.sqlite", [
        ("thread_items", "thread_id"), ("thread_realtime_items", "thread_id"),
        ("thread_history_projection_state", "thread_id"), ("thread_turns", "thread_id"),
    ]),
]

# 孤儿行清扫：thread_id 不在 threads 表即残渣。带 where 的表只清本机行，绝不碰账号云端 host
# （local_thread_catalog 里有 chatgpt:<account> host 的行，那是云端目录缓存）。
_CODEX_ORPHAN_SWEEPS = [
    ("sqlite/codex-dev.db", "local_thread_catalog", "thread_id", "host_id = 'local'"),
    ("sqlite/codex-dev.db", "local_thread_catalog_scan_entries", "thread_id", "host_id = 'local'"),
    ("sqlite/codex-dev.db", "thread_timeline_ledger", "thread_id", "host_id = 'local'"),
    ("sqlite/codex-dev.db", "inbox_items", "thread_id", "thread_id IS NOT NULL"),
    ("sqlite/codex-dev.db", "automation_runs", "thread_id", "1=1"),
    ("sqlite/codex-thread-summaries-dev.db", "thread_turn_summaries", "thread_id", "host_key LIKE 'local%'"),
    ("thread_history_1.sqlite", "thread_items", "thread_id", "1=1"),
    ("thread_history_1.sqlite", "thread_realtime_items", "thread_id", "1=1"),
    ("thread_history_1.sqlite", "thread_history_projection_state", "thread_id", "1=1"),
    ("thread_history_1.sqlite", "thread_turns", "thread_id", "1=1"),
]


def cleanup_codex_db_orphans() -> dict:
    """清扫 Codex 各 SQLite 里 thread_id 已不在 threads 表的孤儿行（硬删，不可逆）。

    门禁同 cleanup_codex_ui_ghosts：App 必须已退出、threads 表必须能 mode=ro 读到（读不到 =
    有进程持锁 → fail closed，绝不据旧快照判孤儿）。活集合为空时拒绝（防止库异常时清空全部）。
    幂等：第二次零命中。"""
    if codex_ui_state.app_running() is not False:
        raise ValueError("ChatGPT/Codex App 仍在运行（或无法确认已退出），已拒绝清理；请先完全退出。")
    root = HOME / ".codex"
    try:
        live = codex_ui_state.live_thread_ids(root / "state_5.sqlite")
    except sqlite3.Error as e:
        raise ValueError(f"Codex 状态数据库暂不可读，已保守拒绝：{e}") from e
    if not live:
        raise ValueError("threads 表为空，无法可靠判定孤儿，已拒绝")
    rows: dict = {}
    for db_name, table, col, where in _CODEX_ORPHAN_SWEEPS:
        db_path = root / db_name
        if not db_path.exists():
            continue
        c = sqlite3.connect(db_path)
        try:
            if not _table_exists(c, table):
                continue
            ids = [r[0] for r in c.execute(f"SELECT DISTINCT {col} FROM {table} WHERE {where}")
                   if r[0] and r[0] not in live]
            n = 0
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                q = ",".join("?" * len(chunk))
                n += c.execute(f"DELETE FROM {table} WHERE {col} IN ({q}) AND ({where})", chunk).rowcount
            c.commit()
            if n:
                rows[f"{db_name}:{table}"] = n
        except sqlite3.Error as e:
            rows[f"{db_name}:{table}"] = f"error:{e}"
        finally:
            c.close()
    return {"ok": True, "rows": rows, "removed_total": sum(v for v in rows.values() if isinstance(v, int))}


def delete_codex_threads(ids: list, mode: str = "rm") -> dict:
    """Delete given Codex threads + related files + DB rows + jsonl index lines.

    Codex is hard-deleted in full (the `mode` arg is accepted for interface
    symmetry but ignored): a thread is defined by its state_5 DB row, so once the
    row + jsonl index are hard-removed the session can never be restored — moving
    the satellite files to Trash would only leave orphan files that recover
    nothing. This also matches the original clean_codex_archived_threads.py,
    which always rm'd. projectless ~/Documents/Codex workspaces are removed only
    when not shared by a non-target thread (same guard as the original).
    """
    file_mode = "rm"  # 见 docstring：Codex 文件级软删无意义，统一硬删
    root = HOME / ".codex"
    state_db = root / "state_5.sqlite"
    removed, errors, db_rows = [], [], {}
    ids = list(dict.fromkeys(ids))
    if not ids or not state_db.exists():
        return {"removed": removed, "errors": ["no codex state db" if not state_db.exists() else "no ids"], "db_rows": db_rows}

    con = sqlite3.connect(state_db)
    con.row_factory = sqlite3.Row
    try:
        qmarks = ",".join("?" * len(ids))
        targets = con.execute(
            f"SELECT id, cwd, rollout_path FROM threads WHERE id IN ({qmarks})", ids
        ).fetchall()
        target_ids = {t["id"] for t in targets}
        non_target_cwds = {
            os.path.realpath(os.path.expanduser(r["cwd"]))
            for r in con.execute("SELECT id, cwd FROM threads")
            if r["id"] not in target_ids and r["cwd"]
        }
    finally:
        con.close()

    # 1) file artifacts (hard, see docstring)
    docs_codex = (HOME / "Documents" / "Codex").resolve()
    planned_workspaces = set()
    for t in targets:
        tid = t["id"]
        if t["rollout_path"]:
            _safe_remove(Path(t["rollout_path"]).expanduser(), file_mode, removed, errors)
        _safe_remove(root / "generated_images" / tid, file_mode, removed, errors)
        _safe_remove(root / "browser" / "sessions" / f"{tid}.toml", file_mode, removed, errors)
        snaps = root / "shell_snapshots"
        if snaps.exists():
            for p in snaps.glob(f"{tid}.*.sh"):
                _safe_remove(p, file_mode, removed, errors)
        # sessions/YYYY/MM/DD/rollout-*-<tid>.jsonl — session log copies
        sess_dir = root / "sessions"
        if sess_dir.exists():
            for p in sess_dir.rglob(f"rollout-*-{tid}.jsonl"):
                _safe_remove(p, file_mode, removed, errors)
        ws = _projectless_workspace(t["cwd"], docs_codex, non_target_cwds)
        if ws and str(ws) not in planned_workspaces:
            planned_workspaces.add(str(ws))
            _safe_remove(ws, file_mode, removed, errors)

    # 2) jsonl index lines (hard)
    jl1, _ = _rewrite_jsonl(root / "session_index.jsonl", target_ids, ("id",))
    jl2, _ = _rewrite_jsonl(root / "history.jsonl", target_ids, ("session_id", "id"))
    db_rows["session_index.jsonl"] = jl1
    db_rows["history.jsonl"] = jl2

    # 3) SQLite rows (hard)
    for db_name, table_cols in _CODEX_DB_TARGETS:
        db_path = root / db_name
        if not db_path.exists():
            continue
        c = sqlite3.connect(db_path)
        try:
            if db_name == "state_5.sqlite":
                c.execute("PRAGMA foreign_keys = ON")
            for table, col in table_cols:
                if not _table_exists(c, table):
                    continue
                qmarks = ",".join("?" * len(ids))
                cur = c.execute(f"DELETE FROM {table} WHERE {col} IN ({qmarks})", ids)
                db_rows[f"{db_name}:{table}.{col}"] = cur.rowcount
            c.commit()
        except Exception as e:
            errors.append(f"{db_name}: {e}")
        finally:
            c.close()
    # 收尾：删 rollout 后 sessions/YYYY/MM/DD 可能空，generated_images/<tid> 也已整删——
    # 自底向上收掉空日期目录（codex 文件级软删无意义，空目录同样硬删，与上文一致）。
    prune_empty_dirs(prune_roots()["codex"], file_mode, removed)
    # Clean stale project entries from config.toml (paths that no longer exist)
    # TODO: re-enable once the broken regex/body in _clean_codex_stale_config is finished.
    # _clean_codex_stale_config(root, removed, errors)
    # 4) Electron 侧栏状态收尾：把已删 thread id 剪出 .codex-global-state.json 的白名单
    #    命名空间。剪除范围 = 确证删除的 id ∪ 当前全部幽灵（实时重算）——任何一次 Codex
    #    删除动作结束时侧栏都不留余鬼。门禁不过（App 在运行/文件非规范格式/并发改动）
    #    只跳过并记录原因，不回滚也不阻断主删除——残留条目由流程默认清扫补收。
    result = {"removed": removed, "errors": errors, "db_rows": db_rows}
    result["ui_state"] = _prune_codex_ui_state(target_ids, root)
    return result


def _prune_codex_ui_state(drop_ids: set[str], root: Path) -> dict:
    """delete_codex_threads 的收尾步骤。只在全部门禁通过时写文件；任何拒绝都降级为
    {"skipped": category} 记录在删除结果里。drop_ids 必须是本次确认删除的 thread id；
    幽灵部分由 live threads + 状态文件实时重算（此时 DB 行已删完，重算天然排除它们），
    重算失败只影响「顺带清扫」，不影响确证删除 id 的剪除。"""
    ghost_ids: set[str] = set()
    spath = codex_ui_state.state_path(HOME)
    try:
        live = codex_ui_state.live_thread_ids(root / "state_5.sqlite")
        raw, _ = codex_ui_state.load_state_raw(spath)
        data = codex_ui_state.parse_state(raw)
        ghost_ids = {g["id"] for g in codex_ui_state.ghost_entries(data, live)}
    except (sqlite3.Error, codex_ui_state.CleanupRejected, OSError):
        ghost_ids = set()
    all_ids = set(drop_ids) | ghost_ids
    if not all_ids:
        return {"skipped": "no_ids"}
    try:
        return codex_ui_state.prune_ui_state_file(spath, all_ids)
    except codex_ui_state.CleanupRejected as e:
        return {"skipped": e.category}
    except OSError as e:
        return {"skipped": f"os_error:{e.errno}"}


def cleanup_codex_ui_ghosts() -> dict:
    """一键清理 Codex 侧栏幽灵条目：UI 白名单命名空间里有、但 threads 表已无的 id。

    安全语义：
    - ghost 集合在执行时从 threads 表 + UI 状态文件**实时计算**，绝不信任扫描快照
      （快照可能滞后：扫描后新开的会话在快照里不存在，宽信快照会误删存活会话的侧栏条目）。
    - threads 表用普通 mode=ro 读（App 已退出时拿到含 WAL 的一致视图）；打不开说明仍有
      进程持有写锁 → fail closed，绝不回退 immutable=1（那可能读到旧快照，把存活会话
      误判成幽灵）。
    - 客户端不传任何 id（server.py 的 ghost_ui scope 只带 token），不存在注入面。
    - 幂等：重复执行第二次剪不到东西，no-op、不写文件。
    """
    running = codex_ui_state.app_running()
    if running is not False:
        raise ValueError(
            "ChatGPT/Codex App 仍在运行（或无法确认已退出），已拒绝清理侧栏状态；"
            "请先完全退出 ChatGPT App 再试。")
    root = HOME / ".codex"
    state_db = root / "state_5.sqlite"
    if not state_db.exists():
        raise ValueError("未找到 Codex 状态数据库，无需清理")
    try:
        live_ids = codex_ui_state.live_thread_ids(state_db)
    except sqlite3.Error as e:
        raise ValueError(f"Codex 状态数据库暂不可读（可能有进程持有），已保守拒绝：{e}") from e

    spath = codex_ui_state.state_path(HOME)
    try:
        raw, _ = codex_ui_state.load_state_raw(spath)
        data = codex_ui_state.parse_state(raw)
    except FileNotFoundError:
        raise ValueError("未找到 Codex 侧栏状态文件，无需清理") from None
    except codex_ui_state.CleanupRejected as e:
        raise ValueError(f"Codex 侧栏状态文件不可解析（{e.category}），已保守拒绝") from None

    ghosts = codex_ui_state.ghost_entries(data, live_ids)
    if not ghosts:
        return {"ok": True, "ghosts_found": 0, "removed_total": 0,
                "pruned": {}, "backup_created": False}
    drop_ids = {g["id"] for g in ghosts}
    try:
        result = codex_ui_state.prune_ui_state_file(spath, drop_ids)
    except codex_ui_state.CleanupRejected as e:
        raise ValueError(f"清理被安全门禁拒绝（{e.category}），状态文件未修改") from None
    result.update({"ok": True, "ghosts_found": len(ghosts)})
    return result


def _clean_codex_stale_config(root: Path, removed: list, errors: list) -> None:
    """Remove [projects."..."] sections from config.toml whose paths no longer exist.

    Only removes the section header and its immediate key=value lines.
    Preserves all other config content (model, mcp_servers, plugins, etc).
    """
    # TODO: implement — current body is incomplete (unterminated regex literal).
    return


def _projectless_workspace(cwd: str, docs_codex: Path, non_target_cwds: set) -> Path | None:
    if not cwd:
        return None
    p = Path(cwd).expanduser()
    try:
        resolved = p.resolve()
        rel = resolved.relative_to(docs_codex)
    except (ValueError, OSError):
        return None
    if str(resolved) in non_target_cwds:
        return None
    if not rel.parts or not p.is_dir():
        return None
    return p


def _table_exists(con: sqlite3.Connection, table: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _safe_remove(path: Path, mode: str, removed: list, errors: list) -> int:
    try:
        return remove_path(path, mode, removed)
    except Exception as e:
        errors.append(f"{path}: {e}")
        return 0


# ─────────────────────────── ZCode ───────────────────────────

# 与 scan.py 的 ZCODE_LIVE_WINDOW_MS 保持一致：最近 10 分钟仍有更新的会话拒绝删除
ZCODE_LIVE_WINDOW_MS = 10 * 60 * 1000
ZCODE_SESS_RE = re.compile(r"^sess_[0-9a-f-]{8,}$")


def _zcode_root(home: Path | None = None) -> Path:
    return (home or HOME) / ".zcode" / "cli"


def _zcode_live_sids(home: Path | None = None) -> set:
    """ZCode 数据库中现存会话的 sess id 全集（空目录清理的 keep 白名单：
    活跃会话恰好为空的 exec/ 目录不应被收掉）。读不了库时返回空集（保守）。"""
    db = _zcode_root(home) / "db" / "db.sqlite"
    if not db.exists():
        return set()
    live: set[str] = set()
    con = None
    for uri in (f"file:{db}?mode=ro", f"file:{db}?mode=ro&immutable=1"):
        try:
            con = sqlite3.connect(uri, uri=True)
            con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            break
        except sqlite3.Error:
            con = None
    if con is None:
        return live
    try:
        live = {r[0] for r in con.execute("SELECT id FROM session")}
    except sqlite3.Error:
        live = set()
    finally:
        con.close()
    return live


def _zcode_satellite_paths(sid: str, home: Path | None = None) -> list:
    root = _zcode_root(home)
    return [
        root / "artifacts" / sid,
        root / "exec" / sid,
        root / "image-cache" / sid,
        root / "agents" / sid,
        root / "rollout" / f"model-io-{sid}.jsonl",
    ]


def delete_zcode_sessions(ids: list, mode: str = "rm", now_ms: int | None = None,
                          *, home: Path | None = None) -> dict:
    """Delete ZCode sessions + satellites + DB rows + task-index rows.

    ids 里两类条目（与 scan 的呈现一致）：
    - sess_<uuid>：正常会话 / 孤儿卫星残留（后者只清文件与任务索引行）
    - "task:<workspace>|<task_id>"：纯任务索引残留（只删 tasks 行）

    删除语义：
    - 文件（卫星目录 + rollout 日志）按 mode 删除（默认硬删）；
    - 数据库行（session 级联 message/part/session_entry/todo/usage 等、
      input_history、v2 tasks 索引行）天生硬删，不可逆——UI 已红色警示。
    - 子代理会话的 transcript 在父会话 agents/<父id>/ 下：删父会话时把
      子代理会话行一并删除（children 展开），目录随父会话整体删除。
    - 最近 10 分钟内仍有更新的会话视为「正在运行」，直接拒绝删除。
    """
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    base = home or HOME
    root = _zcode_root(base)
    state_db = root / "db" / "db.sqlite"
    tasks_db = base / ".zcode" / "v2" / "tasks-index.sqlite"
    removed, errors = [], []
    db_rows: dict = {}
    file_bytes = db_bytes = 0

    sess_ids: set[str] = set()
    task_orphans: list[str] = []
    for i in ids:
        if isinstance(i, str) and i.startswith("task:") and "|" in i:
            task_orphans.append(i[len("task:"):].split("|", 1)[1])
        elif ZCODE_SESS_RE.match(i or ""):
            sess_ids.add(i)
        else:
            errors.append(f"unrecognized zcode id: {i}")

    # 1) 数据库：展开子代理、live 复核、级联删除
    if state_db.exists():
        try:
            con = sqlite3.connect(state_db)
            con.row_factory = sqlite3.Row
            try:
                con.execute("PRAGMA foreign_keys = ON")
                con.execute("BEGIN IMMEDIATE")
                # 子代理会话随父会话一起删（transcript 本就在父会话目录里）
                expanding = set(sess_ids)
                while expanding:
                    qmarks = ",".join("?" * len(expanding))
                    children = {r[0] for r in con.execute(
                        f"SELECT id FROM session WHERE parent_id IN ({qmarks})", list(expanding))}
                    new = children - sess_ids
                    sess_ids |= new
                    expanding = new
                if sess_ids:
                    qmarks = ",".join("?" * len(sess_ids))
                    live = [r["id"] for r in con.execute(
                        f"SELECT id FROM session WHERE id IN ({qmarks}) "
                        "AND ? - time_updated < ?", list(sess_ids) + [now_ms, ZCODE_LIVE_WINDOW_MS])]
                    if live:
                        raise ValueError(
                            "会话 %s 最近 10 分钟内仍有活动（可能正在运行），已拒绝删除；"
                            "请先结束该会话再试。" % live[0])
                    freed = 0
                    if _table_exists(con, "input_history"):
                        n, freed = residue.delete_sqlite_rows(
                            con, "input_history", f"session_id IN ({qmarks})", list(sess_ids))
                        db_rows["db.sqlite:input_history"] = n
                    # 级联子表由 SQLite 删除，按事务前后的记录大小差额统计。
                    cascade_sizes = []
                    for table in ("message", "part", "session_entry", "todo", "usage"):
                        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
                        if "session_id" in cols:
                            sql = (f'SELECT coalesce(sum({residue.sqlite_row_size(cols)}), 0) '
                                   f'FROM "{table}" WHERE session_id IN ({qmarks})')
                            cascade_sizes.append((sql, con.execute(sql, list(sess_ids)).fetchone()[0]))
                    n, size = residue.delete_sqlite_rows(con, "session", f"id IN ({qmarks})", list(sess_ids))
                    db_rows["db.sqlite:session(cascade)"] = n
                    freed += size + sum(before - con.execute(sql, list(sess_ids)).fetchone()[0]
                                        for sql, before in cascade_sizes)
                    con.commit()
                    db_bytes += freed
            finally:
                con.close()
        except ValueError:
            raise
        except sqlite3.Error as e:
            errors.append(f"{state_db}: {e}")

    # 2) 卫星文件（含数据库里不存在的孤儿残留目录/文件）
    for sid in sorted(sess_ids):
        for p in _zcode_satellite_paths(sid, base):
            file_bytes += _safe_remove(p, mode, removed, errors)

    # 3) v2 任务索引行（会话删除后索引行必须同步消失，否则任务列表留死条目）
    if tasks_db.exists():
        tids = list(sess_ids) + task_orphans
        try:
            con = sqlite3.connect(tasks_db)
            try:
                if tids and _table_exists(con, "tasks"):
                    qmarks = ",".join("?" * len(tids))
                    con.execute("BEGIN IMMEDIATE")
                    n, size = residue.delete_sqlite_rows(con, "tasks", f"task_id IN ({qmarks})", tids)
                    db_rows["tasks-index.sqlite:tasks"] = n
                    con.commit()
                    db_bytes += size
            finally:
                con.close()
        except sqlite3.Error as e:
            errors.append(f"{tasks_db}: {e}")

    # 4) 收尾：清空目录（护住仍存活会话的卫星目录，即使它暂时是空的）
    try:
        zcode_prune = [root / sub for sub in ("artifacts", "exec", "image-cache", "agents", "rollout")]
        file_bytes += prune_empty_dirs(zcode_prune, mode, removed,
                                       keep_names=_zcode_live_sids(base))
    except Exception as e:
        errors.append(f"prune: {e}")
    return {"removed": removed, "errors": errors, "db_rows": db_rows, "freed": file_bytes + db_bytes,
            "trashed_bytes": file_bytes if mode == "trash" else 0}


# ─────────────────────────── CLI：流程默认清扫 ───────────────────────────

def main() -> int:
    """bash scripts/run.sh agent_delete.py --codex-ghosts
    清理 Codex 侧栏幽灵条目（SKILL.md Step 3 的固定步骤；需 ChatGPT/Codex App 已退出）。"""
    import argparse

    ap = argparse.ArgumentParser(
        description="Codex 侧栏幽灵条目清理（需 ChatGPT/Codex App 已完全退出）")
    ap.add_argument("--codex-ghosts", action="store_true",
                    help="从 ~/.codex/.codex-global-state.json 剪除全部幽灵条目")
    args = ap.parse_args()
    if not args.codex_ghosts:
        ap.print_help()
        return 1
    try:
        r = cleanup_codex_ui_ghosts()
    except ValueError as e:
        print(f"[codex-ui] 已拒绝：{e}", file=sys.stderr)
        return 1
    if r.get("ghosts_found"):
        print(
            f"[codex-ui] 已剪除 {r['removed_total']} 条幽灵条目"
            f"（{r['ghosts_found']} 个 id）backup={'created' if r['backup_created'] else 'none'}",
            file=sys.stderr)
    else:
        print("[codex-ui] 无幽灵条目，no-op", file=sys.stderr)
    try:
        o = cleanup_codex_db_orphans()
    except ValueError as e:
        print(f"[codex-db] 已拒绝：{e}", file=sys.stderr)
        return 1
    if o["removed_total"]:
        print(f"[codex-db] 已清扫孤儿行 {o['removed_total']} 条：{o['rows']}", file=sys.stderr)
    else:
        print("[codex-db] 无孤儿行，no-op", file=sys.stderr)
    print("✓ DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
