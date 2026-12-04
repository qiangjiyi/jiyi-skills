#!/usr/bin/env python3
"""Codex 2026-11 残留 collector；仅扫描已确证位置，threads 为唯一存活来源。"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

import agent_common
import agent_delete
import agent_registry
import codex_state_db
import residue

KEY = "codex"
DB_TABLES = {
    "sqlite/codex.db": (
        "local_thread_catalog", "local_thread_catalog_scan_entries",
        "thread_timeline_ledger", "inbox_items", "automation_runs",
    ),
    "thread_history_1.sqlite": (
        "thread_turns", "thread_items", "thread_realtime_items",
        "thread_history_projection_state",
    ),
    "logs_2.sqlite": ("logs",),
    "sqlite/codex-thread-summaries-dev.db": ("thread_turn_summaries",),
}
_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_ROLLOUT = re.compile(r"^rollout-.+-(" + _UUID + r")\.jsonl$")
_SHELL = re.compile(r"^(" + _UUID + r")\.\d+\.sh$")
_LOCK = re.compile(r"^(" + _UUID + r")\.lock$")
# clean 的输入必须来自同进程 collect；保留基准，拒绝扫描后已变化的存活集合。
_snapshots: dict[str, set[str]] = {}
# cli_sessions 里侧栏看不到的 App 会话用这个 project_id 标记，服务端和页面据此要求先退出 App。
APP_HIDDEN = "app:hidden"


def _safe_path(path: Path, root: Path) -> bool:
    """不沿 Agent 数据目录中的符号链接读写外部内容。"""
    try:
        relative = path.relative_to(root)
        current = root
        if current.is_symlink():
            return False
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return False
        return True
    except ValueError:
        return False


def _index_rows(path: Path):
    if not path.is_file():
        return
    with path.open("rb") as stream:
        for line in stream:
            try:
                obj = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(obj, dict) and codex_state_db.is_thread_id(obj.get("id")):
                yield obj, len(line)


def _table_filter(con, table: str) -> tuple[list[str], str] | None:
    columns = [row[1] for row in con.execute(f'PRAGMA table_info("{table}")')]
    if "thread_id" not in columns:
        return None
    filters = ["thread_id IS NOT NULL"]
    if table == "local_thread_catalog" and "host_id" not in columns:
        return None
    if "host_id" in columns:
        filters.append("host_id = 'local'")
    if table == "thread_turn_summaries":
        if "host_key" not in columns:
            return None
        filters.append("host_key LIKE 'local%'")
    return columns, " AND ".join(filters)


def _db_rows(root: Path, live: set[str], titles: dict):
    for name, tables in DB_TABLES.items():
        path = root / name
        if not _safe_path(path, root) or not path.is_file():
            continue
        con = agent_common.ro_connect(path)
        if con is None:
            continue
        try:
            for table in tables:
                schema = _table_filter(con, table)
                if schema is None:
                    continue
                columns, where = schema
                if table == "local_thread_catalog" and "display_title" in columns:
                    for tid, title in con.execute(
                            f"SELECT thread_id, display_title FROM {table} WHERE {where}"):
                        if isinstance(title, str) and title:
                            titles.setdefault(tid, title)
                # SQL length(BLOB) 按字节估算每行载荷，不把日志正文读回 Python。
                quoted = ['"' + col.replace('"', '""') + '"' for col in columns]
                sizes = " + ".join(f"coalesce(length(CAST({col} AS BLOB)), 0)"
                                   for col in quoted)
                rows = con.execute(
                    f"SELECT thread_id, sum({sizes}) FROM {table} "
                    f"WHERE {where} GROUP BY thread_id")
                for tid, size in rows:
                    if codex_state_db.is_thread_id(tid) and tid not in live:
                        yield name, table, tid, size
        except sqlite3.Error:
            # 可选库版本不同或读失败时少报，不推断未知列。
            continue
        finally:
            con.close()


def _thread_rows(con, session_id: str | None = None) -> list[dict]:
    columns = {row[1] for row in con.execute('PRAGMA table_info("threads")')}
    if not {"id", "source", "archived"} <= columns:
        return []
    fields = ("id", "source", "archived", "name", "title", "cwd", "rollout_path",
              "updated_at_ms", "updated_at", "thread_source", "project_id")
    selected = [f'"{field}"' if field in columns else "NULL" for field in fields]
    query = "SELECT " + ", ".join(selected) + " FROM threads"
    args = ()
    if session_id is not None:
        query += " WHERE id = ?"
        args = (session_id,)
    return [dict(zip(fields, row)) for row in con.execute(query, args)]


def _thread_mtime(row: dict) -> float:
    if row["updated_at_ms"] is not None:
        return row["updated_at_ms"] / 1000
    return row["updated_at"] or 0


def _hidden_app(row: dict, sidebar: set[str] | None) -> bool:
    """App 会话但侧栏列不出来：没分到项目、不在无项目列表、也没置顶。"""
    return (sidebar is not None and row["source"] == "vscode" and row["archived"] == 0
            and not row["project_id"] and row["id"] not in sidebar)


def _live_details(root: Path, live: set[str]) -> tuple[list[dict], list[dict]]:
    con = agent_common.ro_connect(root / "state_5.sqlite")
    if con is None:
        return [], []
    try:
        rows = _thread_rows(con)
    except sqlite3.Error:
        return [], []
    finally:
        con.close()
    # 两次读取间发生变化时不拼接不同版本的存活统计。
    if {row["id"] for row in rows} != live:
        return [], []
    sidebar = codex_state_db.sidebar_thread_ids(root / codex_state_db.STATE_NAME)
    counts = dict.fromkeys(("App 侧栏", "外部客户端", "侧栏不可见", "终端", "命令行任务",
                            "其他", "已归档"), 0)
    sessions = []
    for row in rows:
        label = "已归档" if row["archived"] == 1 else {
            "exec": "命令行任务", "vscode": "App 侧栏", "cli": "终端",
        }.get(row["source"], "其他")
        hidden = label == "App 侧栏" and _hidden_app(row, sidebar)
        if hidden:
            # thread_source 为空的是 Paseo 等 ACP 客户端经 app-server 建的会话。
            label = "侧栏不可见" if row["thread_source"] else "外部客户端"
        counts[label] += 1
        if not hidden and (row["source"] != "exec" or row["archived"] != 0):
            continue
        title = row["name"] or row["title"] or ""
        title = title.splitlines()[0][:80] if title else ""
        if hidden:
            title = f"{label} · {title}"
        size = 0
        if row["rollout_path"]:
            path = Path(os.path.abspath(root / row["rollout_path"]))
            try:
                if _safe_path(path, root) and path.is_file():
                    size = path.stat().st_size
            except OSError:
                pass
        sessions.append({"id": row["id"], "title": title,
                         "cwd": row["cwd"], "mtime": _thread_mtime(row), "size": size,
                         "project_id": APP_HIDDEN if hidden else None})
    sessions.sort(key=lambda item: item["mtime"], reverse=True)
    return [{"label": label, "count": count} for label, count in counts.items() if count], sessions


def collect(home: Path = residue.HOME) -> dict:
    home = Path(home).absolute()
    root = home / ".codex"
    _snapshots.pop(str(home), None)
    result = residue.empty_collect(False)
    if not _safe_path(root / "state_5.sqlite", root):
        return result
    try:
        live = codex_state_db.live_thread_ids(root)
    except (OSError, ValueError, sqlite3.Error):
        return result
    _snapshots[str(home)] = live
    result.update(read_ok=True, live_count=len(live))
    result["live_breakdown"], result["cli_sessions"] = _live_details(root, live)
    titles = {}
    entries = result["residues"]

    def add(tid, category, location, size, target, report_only=False):
        target["home"] = str(home)
        entries.append(residue.make(KEY, tid, category, location, size,
                                    target["kind"] == "path", target,
                                    report_only=report_only))

    index = root / "session_index.jsonl"
    if _safe_path(index, root):
        counts = {}
        try:
            for obj, size in _index_rows(index):
                tid = obj["id"]
                title = obj.get("thread_name")
                if isinstance(title, str) and title:
                    titles.setdefault(tid, title)
                if tid not in live:
                    counts[tid] = counts.get(tid, 0) + size
        except OSError:
            counts = {}
        for tid, size in sorted(counts.items()):
            add(tid, "index", str(index), size, {"kind": "index", "path": str(index)})

    state = root / codex_state_db.STATE_NAME
    if _safe_path(state, root) and state.is_file():
        try:
            refs = codex_state_db.read_references(state)
        except (OSError, ValueError, sqlite3.Error):
            refs = []
        sizes = {}
        for ref in refs:
            for tid, title in ref["titles"].items():
                titles.setdefault(tid, title)
            for tid in ref["ids"] - live:
                pair = (ref["key"], tid)
                sizes[pair] = sizes.get(pair, 0) + ref["sizes"][tid]
        for (key, tid), size in sorted(sizes.items()):
            add(tid, "ui_state", f"{state} › settings › {key}", size,
                {"kind": "state", "path": str(state), "key": key})

    for name, table, tid, size in _db_rows(root, live, titles):
        path = root / name
        add(tid, "log" if table == "logs" else "db_row", f"{path} › {table}", size,
            {"kind": "db_row", "path": str(path), "table": table})

    patterns = (
        ("sessions", "rollout-*.jsonl", _ROLLOUT, "satellite"),
        ("archived_sessions", "rollout-*.jsonl", _ROLLOUT, "satellite"),
        ("shell_snapshots", "*.sh", _SHELL, "satellite"),
        ("thread-writer-locks", "*.lock", _LOCK, "satellite"),
    )
    for directory, pattern, regex, category in patterns:
        base = root / directory
        if not _safe_path(base, root):
            continue
        for path in sorted(base.rglob(pattern)):
            match = regex.fullmatch(path.name)
            if not match or not _safe_path(path, root) or not path.is_file():
                continue
            tid = match[1]
            size = agent_common.dir_size(path)
            if tid in live:
                if regex is _ROLLOUT:
                    result["live_size"] += size
            else:
                add(tid, category, str(path), size, residue.path_target(path))
    visualizations = root / "visualizations"
    if _safe_path(visualizations, root):
        for path in sorted(visualizations.glob("*/*/*/*")):
            if (codex_state_db.is_thread_id(path.name) and path.name not in live
                    and _safe_path(path, root) and path.is_dir()):
                add(path.name, "output_dir", str(path), agent_common.dir_size(path),
                    residue.path_target(path))

    if _safe_path(state, root) and state.is_file():
        for name in (".codex-global-state.json", "sqlite/codex-dev.db"):
            path = root / name
            if (_safe_path(path, root) and path.is_file()
                    and state.stat().st_mtime - path.stat().st_mtime > 24 * 60 * 60):
                add(None, "legacy_file", str(path), agent_common.dir_size(path),
                    residue.path_target(path))
    for entry in entries:
        entry["title"] = titles.get(entry["session_id"])
    return result


def delete_cli_session(session_id: str, mode: str = "rm", *, home: Path | None = None) -> dict:
    agent_registry.require_closed(KEY)
    if mode not in ("trash", "rm"):
        raise ValueError("未知清理模式")
    home = Path(home if home is not None else residue.HOME).absolute()
    current = collect(home)
    sessions = [item for item in current["cli_sessions"] if item["id"] == session_id]
    if not current["read_ok"] or len(sessions) != 1:
        raise ValueError("会话不在当前可删除集合中")
    if sessions[0]["mtime"] >= time.time() - 10 * 60:
        raise ValueError("会话 10 分钟内仍有活动")
    root = home / ".codex"
    path = root / "state_5.sqlite"
    if not _safe_path(path, root):
        raise ValueError("Codex 路径已变化")
    result = residue.make_result()
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)
        try:
            con.execute("BEGIN IMMEDIATE")
            rows = _thread_rows(con, session_id)
            if sessions[0]["project_id"] == APP_HIDDEN:
                sidebar = codex_state_db.sidebar_thread_ids(root / codex_state_db.STATE_NAME)
                allowed = len(rows) == 1 and _hidden_app(rows[0], sidebar)
            else:
                allowed = len(rows) == 1 and rows[0]["source"] == "exec" and rows[0]["archived"] == 0
            if not allowed:
                raise ValueError("会话不在当前可删除集合中")
            # 会话可能在扫描后恢复活动，持有写锁后再核对一次。
            if _thread_mtime(rows[0]) >= time.time() - 10 * 60:
                raise ValueError("会话 10 分钟内仍有活动")
            count = freed = 0
            for table in ("thread_dynamic_tools", "thread_attachments", "guardian_review_feedback",
                          "thread_read_receipts", "thread_spawn_edges"):
                if not agent_common.table_exists(con, table):
                    continue
                if table == "thread_spawn_edges":
                    where = "parent_thread_id = ? OR child_thread_id = ?"
                    args = (session_id, session_id)
                else:
                    where = "thread_id = ?"
                    args = (session_id,)
                n, size = residue.delete_sqlite_rows(con, table, where, args)
                count += n
                freed += size
            n, size = residue.delete_sqlite_rows(con, "threads", "id = ?", (session_id,))
            count += n
            freed += size
            con.commit()
            result["hard_deleted"] += count
            result["cleaned"] += count
            result["freed"] += freed
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
    except (OSError, sqlite3.Error) as error:
        result["failed"].append({"rid": str(path), "error": type(error).__name__})
        return result
    current = collect(home)
    if not current["read_ok"]:
        result["failed"].append({"rid": str(path), "error": "Codex 存活集合不可读"})
        return result
    entries = [item for item in current["residues"] if item["session_id"] == session_id]
    try:
        outcome = clean(entries, mode)
    except (OSError, ValueError, sqlite3.Error) as error:
        result["failed"].append({"rid": str(path), "error": type(error).__name__})
        return result
    for key in ("removed", "trashed_bytes", "hard_deleted", "cleaned", "failed", "freed"):
        result[key] += outcome[key]
    return result


def _clean_db(path: Path, items: list[dict], root: Path, live: set[str], result: dict):
    name = path.relative_to(root).as_posix()
    allowed = DB_TABLES.get(name, ())
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        con.execute("BEGIN IMMEDIATE")
        codex_state_db.check_live(root, live)
        counts = []
        freed = 0
        for item in items:
            table = item["target"]["table"]
            if table not in allowed:
                raise ValueError("未知 Codex 表")
            schema = _table_filter(con, table)
            if schema is None:
                raise ValueError("Codex 表结构变化")
            _, where = schema
            n, size = residue.delete_sqlite_rows(con, table, f"thread_id = ? AND ({where})",
                                                 (item["session_id"],))
            counts.append(n)
            freed += size
        codex_state_db.check_live(root, live)
        con.commit()
        result["cleaned"] += sum(n > 0 for n in counts)
        result["hard_deleted"] += sum(counts)
        result["freed"] += freed
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


def _clean_index(path: Path, items: list[dict], root: Path, live: set[str], result: dict):
    drop = {item["session_id"] for item in items}
    raw = path.read_bytes()
    kept = []
    removed = []
    freed = 0
    for line in raw.splitlines(keepends=True):
        try:
            obj = json.loads(line)
        except (ValueError, UnicodeError):
            obj = None
        tid = obj.get("id") if isinstance(obj, dict) else None
        if isinstance(tid, str) and tid in drop:
            removed.append(tid)
            freed += len(line)
        else:
            kept.append(line)
    if not removed:
        return
    fd, name = tempfile.mkstemp(prefix=".session-index.", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"".join(kept))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, path.stat().st_mode & 0o777)
        codex_state_db.check_live(root, live)
        if path.read_bytes() != raw:
            raise ValueError("Codex 索引发生变化")
        os.replace(tmp, path)
        result["cleaned"] += len(set(removed))
        result["hard_deleted"] += len(removed)
        result["freed"] += freed
    finally:
        tmp.unlink(missing_ok=True)


def clean(residues: list[dict], mode: str = "rm") -> dict:
    agent_registry.require_closed(KEY)
    if mode not in ("trash", "rm"):
        raise ValueError("未知清理模式")
    result = residue.make_result()
    todo = [item for item in residues if not item.get("report_only")]
    homes = {Path(item["target"]["home"]) for item in todo}
    for home in homes:
        live = _snapshots.get(str(home))
        if live is None:
            raise ValueError("请先重新扫描 Codex 残留")
        codex_state_db.check_live(home / ".codex", live)
    for home in sorted(homes):
        root = home / ".codex"
        live = _snapshots[str(home)]
        selected = []
        for item in todo:
            if Path(item["target"]["home"]) != home:
                continue
            path = Path(item["target"]["path"])
            if not _safe_path(path, root):
                raise ValueError("Codex 路径已变化")
            if item["session_id"] not in live:
                selected.append(item)
        rest = residue.clean_path_residues(selected, mode, result)
        groups = {}
        for item in rest:
            target = item["target"]
            groups.setdefault((target["kind"], target["path"]), []).append(item)
        for (kind, name), items in groups.items():
            path = Path(name)
            codex_state_db.check_live(root, live)
            try:
                if kind == "state":
                    outcome = codex_state_db.prune(path, {r["session_id"] for r in items})
                    result["hard_deleted"] += outcome["removed_total"]
                    result["cleaned"] += len(outcome["pruned"])
                    result["freed"] += outcome["freed"]
                    for failure in outcome["failed"]:
                        for item in items:
                            if item["target"]["key"] == failure["key"]:
                                result["failed"].append({"rid": item["rid"],
                                                         "error": failure["error"]})
                elif kind == "db_row":
                    _clean_db(path, items, root, live, result)
                elif kind == "index":
                    _clean_index(path, items, root, live, result)
                else:
                    raise ValueError("未知 Codex 残留类型")
            except ValueError:
                # 并发变化不得变成普通单项失败，当前数据库已回滚。
                raise
            except (OSError, sqlite3.Error) as error:
                result["failed"].extend({"rid": item["rid"], "error": type(error).__name__}
                                        for item in items)
        codex_state_db.check_live(root, live)
        # prune_roots 尚使用模块级 HOME；重定位到注入 home，绝不访问真实用户目录。
        roots = [home / path.relative_to(agent_delete.HOME)
                 for path in agent_delete.prune_roots().get(KEY, [])]
        roots = [path for path in roots if _safe_path(path, home)]
        size = agent_delete.prune_empty_dirs(roots, mode, result["removed"], keep_names=live)
        result["freed"] += size
        if mode == "trash":
            result["trashed_bytes"] += size
    return result
