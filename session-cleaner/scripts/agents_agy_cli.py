#!/usr/bin/env python3
"""Antigravity CLI（agy）：只读扫描、残留清理和 F7 单会话删除。"""
from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import agent_common as c
import agent_registry
import agyhub_summaries
import residue
import residue_antigravity as ag

KEY = "antigravity_cli"
ROOT = c.HOME / ".gemini" / "antigravity-cli"


def _workspace(row: dict) -> str | None:
    try:
        uris = json.loads(row.get("workspace_uris") or "[]")
        if not isinstance(uris, list) or not uris or not isinstance(uris[0], str):
            return None
        uri = urlparse(uris[0])
        if uri.scheme == "file" and uri.netloc in ("", "localhost"):
            path = unquote(uri.path)
        elif not uri.scheme:
            path = uris[0]
        else:
            return None
        return path if Path(path).is_absolute() else None
    except (TypeError, ValueError):
        return None


def _timestamp(value) -> int:
    if value is None:
        return 0
    try:
        number = float(value)
        while number > 100_000_000_000:
            number /= 1000
        return int(number)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return int(parsed.timestamp())
        except (TypeError, ValueError, OverflowError):
            return 0


def _path_latest_mtime(path: Path, root: Path) -> float:
    """获取文件或目录内所有后代文件的最新 mtime；不安全或读不到时返回当前时间保守保护。"""
    if not path.exists() and not path.is_symlink():
        return 0.0
    if not ag._plain_path(path, root):
        return time.time()
    try:
        if not path.is_dir():
            return path.stat().st_mtime
        latest = 0.0
        for cur, dirs, files in os.walk(path, followlinks=False):
            for name in dirs:
                if (Path(cur) / name).is_symlink():
                    return time.time()
            for name in files:
                child = Path(cur) / name
                if child.is_symlink():
                    return time.time()
                latest = max(latest, child.stat().st_mtime)
        return latest
    except OSError:
        return time.time()


def _session(row: dict, paths: list[Path], root: Path | None = None) -> dict:
    cwd = _workspace(row)
    title = (row.get("title") or "").strip() or row.get("preview") or "(无标题会话)"
    mtimes = [_timestamp(row.get("last_modified_time"))]
    for path in paths:
        mtimes.append(int(_path_latest_mtime(path, root)) if root is not None else c.mtime_of(path))
    return {"id": row["conversation_id"], "title": title, "cwd": cwd,
            "mtime": max(mtimes),
            "size": sum(c.dir_size(path) for path in paths),
            "project_id": cwd or "(no-workspace)"}


def scan(root: Path = ROOT) -> dict:
    root = Path(root)
    agent = c.new_agent(KEY, root)
    agent["installed"] = root.is_dir()
    if not agent["installed"]:
        return c.finalize(agent)
    try:
        rows = ag._summary_rows(root)
        files = ag._satellites(root)
    except (OSError, ValueError, sqlite3.Error):
        agent["note"] = "无法读取会话存活索引"
        return c.finalize(agent)
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        item = _session(row, files.get(row["conversation_id"], []))
        grouped.setdefault(item["project_id"], []).append(c.session(
            item["id"], item["title"], item["mtime"], item["size"],
            snippet=c.snippet_from_text(row.get("preview") or "")))
    for cwd, sessions in grouped.items():
        real = "" if cwd == "(no-workspace)" else cwd
        agent["projects"].append(c.project(
            cwd, real or "(无工作目录)", real,
            bool(real) and not Path(real).exists(), sessions))
    return c.finalize(agent)


def collect(home: Path = residue.HOME) -> dict:
    root = Path(home) / ".gemini" / "antigravity-cli"
    if not root.exists():
        return residue.empty_collect()
    try:
        rows = ag._summary_rows(root)
        files = ag._satellites(root)
        peer = ag.peer_live_ids(Path(home), "antigravity")
    except (OSError, ValueError, sqlite3.Error):
        return residue.empty_collect(read_ok=False)
    live = {row["conversation_id"] for row in rows}
    result = residue.empty_collect()
    result["cli_sessions"] = [_session(row, files.get(row["conversation_id"], []), root) for row in rows]
    result["live_count"] = len(live)
    result["live_size"] = sum(item["size"] for item in result["cli_sessions"])
    for sid, paths in files.items():
        if sid not in live and sid not in peer and not _is_recent(root, sid):
            result["residues"].extend(ag._path_residue(KEY, sid, p, root) for p in paths)
    logs = root / "log"
    if logs.is_dir() and ag._plain_path(logs, root):
        cutoff = time.time() - 30 * 24 * 60 * 60
        for path in sorted(logs.glob("*.log")):
            try:
                if (path.is_file() and ag._plain_path(path, root)
                        and path.stat().st_mtime < cutoff):
                    result["residues"].append(ag._path_residue(KEY, None, path, root, "log"))
            except OSError:
                continue
    return result


def _require_stopped(mode: str) -> None:
    if agent_registry.cli_processes_running(KEY) is not False:
        raise ValueError("agy 仍在运行或无法读取进程表，请退出后重试")
    if mode not in ("trash", "rm"):
        raise ValueError("未知清理模式")


def _session_activity_paths(root: Path, sid: str) -> list[Path]:
    paths = [root / "conversations" / f"{sid}{suffix}" for suffix in ag.CONVERSATION_SUFFIXES]
    paths.append(root / "presence" / f"{sid}.lock")
    paths.append(root / "annotations" / f"{sid}.pbtxt")
    paths.append(root / "brain" / sid)
    return paths


def _is_recent(root: Path, sid: str) -> bool:
    """10 分钟内有写入的会话文件或会话目录视为可能仍在活跃，跳过残留列表、避免清理时误报失败。"""
    cutoff = time.time() - c.LIVE_WINDOW_MS / 1000
    for path in _session_activity_paths(root, sid):
        if not path.exists() and not path.is_symlink():
            continue
        if not ag._plain_path(path, root):
            return True
        if _path_latest_mtime(path, root) >= cutoff:
            return True
    return False


def _require_inactive(root: Path, sid: str) -> None:
    # 单独检查 -wal/-shm、锁文件与 brain/<sid> 会话目录，避免正在写入的会话被误删。
    cutoff = time.time() - c.LIVE_WINDOW_MS / 1000
    for path in _session_activity_paths(root, sid):
        if not path.exists() and not path.is_symlink():
            continue
        if not ag._plain_path(path, root):
            raise ValueError("会话路径不可安全访问")
        if _path_latest_mtime(path, root) >= cutoff:
            raise ValueError("会话在 10 分钟内有更新，请稍后重试")


def clean(residues: list[dict], mode: str = "rm") -> dict:
    _require_stopped(mode)
    result = residue.make_result()
    todo = [item for item in residues if not item.get("report_only")]
    sessions = {(Path(item["target"]["root"]), item["session_id"])
                for item in todo if item.get("session_id")}
    for root, sid in sessions:
        _require_inactive(root, sid)
    residue.clean_path_residues(todo, mode, result)
    for root in {Path(item["target"]["root"]) for item in todo}:
        ag._prune(KEY, root, mode, result)
    return result


def _database_plan(con) -> tuple[list[str], bool]:
    """读取 schema 后只操作确证的关系列和 FTS 虚拟表，绝不写影子表。"""
    parents = []
    if c.table_exists(con, "conversation_parents"):
        columns = {row[1] for row in con.execute("PRAGMA table_info(conversation_parents)")}
        parents = [col for col in ("conversation_id", "parent_conversation_id", "child_conversation_id")
                   if col in columns]
        if not parents:
            raise ValueError("未知会话父子关系结构")
    fts = con.execute("SELECT sql FROM sqlite_master WHERE name='conversations_fts' AND type='table'").fetchone()
    if fts is None:
        return parents, False
    sql = fts[0] or ""
    if not re.search(r"\bUSING\s+fts5\s*\(", sql, re.I):
        raise ValueError("未知全文索引结构")
    columns = {row[1] for row in con.execute("PRAGMA table_info(conversations_fts)")}
    if "conversation_id" not in columns:
        raise ValueError("全文索引缺少会话主键")
    # contentless 表无法按 conversation_id 定位，拒绝猜 rowid 或碰影子表。
    content = re.search(r"\bcontent\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^,\s)]+))", sql, re.I)
    if content:
        name = next(value for value in content.groups() if value is not None)
        if name != "conversation_summaries":
            raise ValueError("未知全文索引 content 方式")
    return parents, True


def _delete_rows(db: Path, sid: str, result: dict, *, expected_source: str | None = None) -> None:
    con = sqlite3.connect(f"file:{db}?mode=rw", uri=True)
    try:
        con.execute("BEGIN IMMEDIATE")
        if expected_source is not None and con.execute(
            "SELECT source FROM conversation_summaries WHERE conversation_id=?", (sid,)
        ).fetchone() != (expected_source,):
            raise ValueError("会话来源已变化，请重新扫描")
        parents, has_fts = _database_plan(con)
        count = freed = 0
        if has_fts:
            # external-content 的正文必须仍在，否则 SQLite 无法移除对应倒排词条。
            count += con.execute("DELETE FROM conversations_fts WHERE conversation_id=?", (sid,)).rowcount
        if parents:
            where = " OR ".join(f'"{col}"=?' for col in parents)
            n, freed = residue.delete_sqlite_rows(con, "conversation_parents", where, [sid] * len(parents))
            count += n
        n, size = residue.delete_sqlite_rows(con, "conversation_summaries", "conversation_id=?", (sid,))
        count += n
        freed += size
        con.commit()
        result["hard_deleted"] += count
        result["cleaned"] += count
        result["freed"] += freed
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def delete_cli_session(session_id: str, mode: str = "rm", *, home: Path | None = None,
                       allow_running: bool = False) -> dict:
    """重新读取索引验证主键；home 仅用于夹具注入，网页仍调用原来的两个参数。"""
    if allow_running:
        if mode not in ("trash", "rm"):
            raise ValueError("未知清理模式")
    else:
        _require_stopped(mode)
    root = Path(home) / ".gemini/antigravity-cli" if home is not None else ROOT
    state = collect(root.parent.parent)
    if not state["read_ok"] or session_id not in {item["id"] for item in state["cli_sessions"]}:
        raise ValueError("会话不在当前可删除集合中")
    _require_inactive(root, session_id)
    result = residue.make_result()
    db = root / "conversation_summaries.db"
    con = c.ro_connect(db)
    if con is None:
        raise ValueError("无法读取会话索引")
    try:
        _database_plan(con)
    finally:
        con.close()

    cache = root / "cache/last_conversations.json"
    cache_original = None
    cache_obj = None
    if cache.exists() or cache.is_symlink():
        if not ag._plain_path(cache, root):
            raise ValueError("缓存路径不可安全访问")
        cache_original = cache.read_text(encoding="utf-8")
        cache_obj = json.loads(cache_original)
        if not isinstance(cache_obj, dict) or any(not isinstance(value, str) for value in cache_obj.values()):
            raise ValueError("未知最近会话缓存结构")

    proto = root / "jetbox_summaries_proto.pb"
    proto_original = None
    proto_updated = None
    proto_removed = []
    if proto.exists() or proto.is_symlink():
        try:
            if not ag._plain_path(proto, root):
                raise ValueError("索引路径不可安全访问")
            proto_original = proto.read_bytes()
            proto_updated, proto_removed = agyhub_summaries.validated_remove_entries(proto_original, {session_id})
        except (OSError, ValueError, IndexError):
            result["failed"].append({"rid": str(proto), "error": "proto 结构未确证，已保留原文件"})

    files = ag._satellites(root).get(session_id, [])
    # brain 软链等不能静默漏删后宣称成功。
    if not ag._plain_path(root / "brain" / session_id, root):
        raise ValueError("会话路径不可安全访问")
    if not ag._plain_path(root / "annotations" / f"{session_id}.pbtxt", root):
        raise ValueError("会话路径不可安全访问")
    items = [ag._path_residue(KEY, session_id, path, root) for path in files]
    failures = len(result["failed"])
    residue.clean_path_residues(items, mode, result)
    if len(result["failed"]) > failures:
        return result  # 文件未删完时保留存活索引，允许修复后重试。
    try:
        _delete_rows(db, session_id, result)
    except (OSError, ValueError, sqlite3.Error) as exc:
        result["failed"].append({"rid": str(db), "error": type(exc).__name__})
        return result

    if cache_obj is not None:
        keys = [key for key, value in cache_obj.items() if value == session_id]
        if keys:
            try:
                if cache.read_text(encoding="utf-8") != cache_original:
                    raise ValueError("最近会话缓存已变化")
                for key in keys:
                    del cache_obj[key]
                size = c.write_json_atomic(cache, cache_obj, like_text=cache_original)
                result["freed"] += max(0, len(cache_original.encode("utf-8")) - size)
                result["hard_deleted"] += len(keys)
                result["cleaned"] += len(keys)
            except (OSError, ValueError) as exc:
                result["failed"].append({"rid": str(cache), "error": type(exc).__name__})
    if proto_removed:
        try:
            if proto.read_bytes() != proto_original:
                raise ValueError("会话索引已变化")
            ag._write_bytes_atomic(proto, proto_updated)
            result["freed"] += len(proto_original) - len(proto_updated)
            result["hard_deleted"] += len(proto_removed)
            result["cleaned"] += len(proto_removed)
        except (OSError, ValueError) as exc:
            result["failed"].append({"rid": str(proto), "error": type(exc).__name__})
    ag._prune(KEY, root, mode, result)
    return result
