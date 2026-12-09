#!/usr/bin/env python3
"""ZCode / WorkBuddy / Cursor / 云端缓存的只读残留检测与定点清理。

不调用 v1 的会话删除入口：它们会展开子会话、删除存活集合，超出残留清理范围。
clean 只接受本进程 collect 的条目，并重新检测；SQLite / JSON 硬删前备份整文件。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

import agent_common as c
import agent_delete
import agent_registry
import agents_cloud
import agents_cursor
import agents_workbuddy as wb
import residue

KEYS = ("zcode", "workbuddy", "cursor", "doubao", "grok")
ZCODE_DIRS = ("artifacts", "exec", "image-cache", "agents")
ZCODE_TABLES = ("part", "message", "session_entry")
# clean 没有 home 参数；保存最近一次只读扫描的来源和条目白名单。
_SCANS: dict[str, tuple[Path, dict]] = {}


def _safe_path(path: Path, home: Path) -> bool:
    """白名单路径也不能经符号链接跳出数据树。"""
    try:
        relative = path.relative_to(home)
    except ValueError:
        return False
    current = home
    for name in relative.parts:
        current = current / name
        if current.is_symlink():
            return False
    return True


def _rows(db: Path, table: str, home: Path, *, required: bool = False) -> list[dict]:
    if not _safe_path(db, home):
        raise ValueError("数据库路径不安全")
    if not db.exists():
        if required:
            raise ValueError("存活集合不存在")
        return []
    con = c.ro_connect(db)
    if con is None:
        raise ValueError("数据库不可读")
    try:
        if not c.table_exists(con, table):
            if required:
                raise ValueError("存活集合结构未知")
            return []
        return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
    finally:
        con.close()


def _add_path(out: dict, key: str, sid: str | None, category: str,
              path: Path, home: Path) -> None:
    if _safe_path(path, home) and path.exists():
        out["residues"].append(residue.make(
            key, sid, category, str(path), c.dir_size(path), True,
            residue.path_target(path)))


def _add_rows(out: dict, key: str, db: Path, table: str, column: str,
              value: str, sid: str, rows: list[dict], **extra) -> None:
    target = {"kind": "sqlite", "path": str(db), "table": table,
              "column": column, "value": value, **extra}
    size = sum(len(str(r.get("data") or r.get("value") or "").encode()) for r in rows)
    location = f"{db} › {table}"
    if column == "key":
        location += f" › {value}"
    out["residues"].append(residue.make(
        key, sid, "index" if table == "tasks" else "db_row",
        location, size, False, target))


def _recent_path(path: Path, cutoff: float) -> bool:
    """目录本身与后代文件都检查，不能只看父目录 mtime。读不到则保护。"""
    try:
        if path.stat().st_mtime >= cutoff:
            return True
        if path.is_dir():
            for root, dirs, files in os.walk(path, followlinks=False, onerror=_raise_oserror):
                for name in dirs + files:
                    child = Path(root) / name
                    if child.is_symlink() or child.stat().st_mtime >= cutoff:
                        return True
    except OSError:
        return True
    return False


def _raise_oserror(error):
    raise error


def _recent_row(row: dict, db: Path, cutoff: float) -> bool:
    # 已知时间均为 Unix 毫秒；无可用逐行时间时按库文件时间保守保护。
    stamps = [row[k] for k in ("time_updated", "time_created", "updated_at", "created_at")
              if isinstance(row.get(k), (int, float)) and row[k] > 0]
    if stamps:
        return max(stamps) / 1000 >= cutoff
    return any(p.exists() and p.stat().st_mtime >= cutoff
               for p in (db, Path(str(db) + "-wal")))


def _collect_zcode(home: Path) -> dict:
    out = residue.empty_collect()
    root = home / ".zcode" / "cli"
    db = root / "db" / "db.sqlite"
    tasks_db = home / ".zcode" / "v2" / "tasks-index.sqlite"
    if not root.exists() and not tasks_db.exists():
        return out
    sessions = _rows(db, "session", home, required=True)
    live = {r["id"] for r in sessions}
    out["live_count"] = len(live)
    cutoff = time.time() - c.LIVE_WINDOW_MS / 1000
    active = set(live)
    paths = []
    for sub in ZCODE_DIRS:
        base = root / sub
        if _safe_path(base, home) and base.is_dir():
            paths.extend((p.name, "satellite", p) for p in base.iterdir()
                         if agent_delete.ZCODE_SESS_RE.fullmatch(p.name))
    base = root / "rollout"
    if _safe_path(base, home) and base.is_dir():
        for p in base.glob("model-io-sess_*.jsonl"):
            sid = p.name[len("model-io-"):-len(".jsonl")]
            if agent_delete.ZCODE_SESS_RE.fullmatch(sid):
                paths.append((sid, "log", p))
    for sid, _, p in paths:
        if not _safe_path(p, home) or _recent_path(p, cutoff):
            active.add(sid)
        if sid in live:
            out["live_size"] += c.dir_size(p)

    tables = []
    for table in ZCODE_TABLES:
        rows = _rows(db, table, home)
        tables.append((db, table, "session_id", rows))
    tasks = _rows(tasks_db, "tasks", home)
    # deleted 是 v1 的删除标记，不把标记本身作为孤儿清掉。
    tables.append((tasks_db, "tasks", "task_id", [r for r in tasks if r["deleted"] == 0]))
    sess_sizes: dict[str, int] = defaultdict(int)
    sess_mtimes: dict[str, int] = defaultdict(int)
    for sid, _, p in paths:
        if sid in live:
            sess_sizes[sid] += c.dir_size(p)
            sess_mtimes[sid] = max(sess_mtimes[sid], c.mtime_of(p))
    for path, table, column, rows in tables:
        for row in rows:
            sid = row[column]
            if _recent_row(row, path, cutoff):
                active.add(sid)
            if sid in live and table != "tasks":
                nbytes = len(str(row.get("data") or "").encode())
                out["live_size"] += nbytes
                sess_sizes[sid] += nbytes

    # ZCode 本身不提供删除会话能力，存活会话交给网页删除；子 Agent 随父会话级联删除，不单独列出。
    # 先把子 Agent 的字节数和最新活跃时间并回所属顶层父会话，避免删除全部时误判活跃状态。
    parent_of = {r["id"]: r.get("parent_id") for r in sessions}
    def _top_parent(sid: str) -> str:
        cur, seen = sid, {sid}
        while parent_of.get(cur) in live and parent_of[cur] not in seen:
            cur = parent_of[cur]
            seen.add(cur)
        return cur

    top_sizes: dict[str, int] = defaultdict(int)
    top_mtimes: dict[str, int] = defaultdict(int)
    subagent_count = 0
    for r in sessions:
        sid = r["id"]
        top = _top_parent(sid)
        if top != sid:
            subagent_count += 1
        top_sizes[top] += sess_sizes[sid]
        updated = r.get("time_updated") or r.get("time_created") or 0
        row_mtime = int(updated // 1000) if isinstance(updated, (int, float)) else 0
        top_mtimes[top] = max(top_mtimes[top], row_mtime, sess_mtimes[sid])

    cli_sessions = []
    for r in sessions:
        sid = r["id"]
        if parent_of.get(sid) in live:
            continue
        cwd = (r.get("path") or "").strip() if isinstance(r.get("path"), str) else ""
        title = (r.get("title") or "").strip() if isinstance(r.get("title"), str) else ""
        item = {
            "id": sid,
            "title": title or "(无标题)",
            "cwd": cwd,
            "mtime": top_mtimes[sid],
            "size": top_sizes[sid],
            "project_id": cwd or "(projectless)",
        }
        created = r.get("time_created")
        if isinstance(created, (int, float)) and created > 0:
            item["created"] = int(created // 1000)
        cli_sessions.append(item)
    cli_sessions.sort(key=lambda s: s["mtime"], reverse=True)
    out["cli_sessions"] = cli_sessions
    if subagent_count:
        main_count = out["live_count"] - subagent_count
        out["live_breakdown"] = [
            {"label": label, "count": count}
            for label, count in (("主会话", main_count), ("子 Agent", subagent_count))
            if count
        ]

    # 子代理 transcript 在父 agents/<id>/ 下；父行缺失时也保住仍存活的子代理。
    active.update(r.get("parent_id") for r in sessions if r.get("parent_id"))
    for sid, category, path in paths:
        if sid not in active:
            _add_path(out, "zcode", sid, category, path, home)
    for path, table, column, rows in tables:
        groups = defaultdict(list)
        for row in rows:
            sid = row[column]
            if isinstance(sid, str) and sid.startswith("sess_") and sid not in active:
                groups[sid].append(row)
        for sid, group in groups.items():
            _add_rows(out, "zcode", path, table, column, sid, sid, group)
    return out


def _json_indexes(root: Path):
    for path in root.glob("*/sidebar-list-snapshot.json"):
        yield path, "items", "id"
    path = root / "app" / "sessions.json"
    if path.exists():
        yield path, "sessions", "conversationId"
    for path in (root / "storage").rglob("conversationContextUsage.json"):
        yield path, None, None


def _collect_workbuddy(home: Path) -> dict:
    out = residue.empty_collect()
    root = home / ".workbuddy"
    db = root / "workbuddy.db"
    rows = _rows(db, "sessions", home, required=db.exists())
    live = {r["id"] for r in rows}
    # 云端 sessions 行也计入存活集合，不能按 v1 的展示规则忽略它们。
    jsonl = wb._jsonl_index(root)
    live.update(jsonl)
    out["live_count"] = len(live)
    for sid in live:
        if isinstance(sid, str) and c.UUID_RE.fullmatch(sid):
            out["live_size"] += sum(c.dir_size(p) for p in wb._session_paths(root, sid)
                                    if _safe_path(p, home))
    for sub in wb.SATELLITE_DIRS:
        base = root / sub
        if _safe_path(base, home) and base.is_dir():
            for path in base.iterdir():
                if c.UUID_RE.fullmatch(path.name) and path.name not in live:
                    _add_path(out, "workbuddy", path.name, "satellite", path, home)
    for pattern in wb.SATELLITE_FILES:
        base = root / Path(pattern).parent
        if _safe_path(base, home):
            for path in base.glob("*.json"):
                if c.UUID_RE.fullmatch(path.stem) and path.stem not in live:
                    _add_path(out, "workbuddy", path.stem, "index", path, home)
    for path, list_key, id_key in _json_indexes(root):
        if not _safe_path(path, home):
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # 无法确证的 JSON 结构不碰
        if not isinstance(obj, dict):
            continue
        if list_key:
            items = obj.get(list_key)
            if not isinstance(items, list):
                continue
            ids = {i[id_key] for i in items if isinstance(i, dict)
                   and isinstance(i.get(id_key), str)}
        else:
            ids = set(obj)
        for sid in sorted(ids - live):
            if c.UUID_RE.fullmatch(sid):
                out["residues"].append(residue.make(
                    "workbuddy", sid, "index", str(path), 0, False,
                    {"kind": "json_index", "path": str(path),
                     "list_key": list_key, "id_key": id_key}))

    used = {r.get("cwd") for r in rows} | {cwd for _, cwd in jsonl.values()}
    # 有会话而工作目录未知时，不能证明临时目录无人使用。
    if live and (not used or None in used or "" in used):
        return out
    parent = home / "WorkBuddy"
    if _safe_path(parent, home) and parent.is_dir():
        for wd in parent.iterdir():
            if (not wb.TEMP_WORKDIR_RE.fullmatch(wd.name) or not wd.is_dir()
                    or not _safe_path(wd, home)):
                continue
            if any(wd == Path(cwd) or wd in Path(cwd).parents for cwd in used if cwd):
                continue
            memory = wd / ".workbuddy" / "memory"
            if memory.is_symlink() or wb._memory_has_content(memory):
                for child in wd.iterdir():
                    if child.name == ".workbuddy":
                        for sub in child.iterdir():
                            if sub.name != "memory":
                                _add_path(out, "workbuddy", None, "output_dir", sub, home)
                    else:
                        _add_path(out, "workbuddy", None, "output_dir", child, home)
            else:
                _add_path(out, "workbuddy", None, "output_dir", wd, home)
    return out


def _collect_cursor(home: Path) -> dict:
    out = residue.empty_collect()
    dot = home / ".cursor"
    user = home / "Library" / "Application Support" / "Cursor" / "User"
    paths = agents_cursor._paths(dot, user)
    db = paths["state"]
    if not all(_safe_path(p, home) for p in (db, paths["molten_search"])):
        raise ValueError("数据库路径不安全")
    molten = agents_cursor._read_molten_sessions(paths["molten_search"])
    headers = []
    has_legacy_sessions = False
    unknown_ide_refs = False
    if db.exists():
        con = c.ro_connect(db)
        if con is None:
            raise ValueError("数据库不可读")
        try:
            has_headers = c.table_exists(con, "composerHeaders")
            if has_headers:
                headers = [dict(r) for r in con.execute("SELECT * FROM composerHeaders")]
            has_legacy_sessions = any(isinstance(cid, str) and c.UUID_RE.fullmatch(cid)
                                      for cid in (r["composerId"] for r in headers))
            if not has_legacy_sessions and not molten:
                unknown_ide_refs = agents_cursor._has_unindexed_content(con)
                if not has_headers and not unknown_ide_refs:
                    raise ValueError("存活集合结构未知")
        finally:
            con.close()
    if unknown_ide_refs:
        out["note"] = agents_cursor.UNRESOLVED_IDE_NOTE
        out["live_size"] += c.dir_size(db)
    elif molten and not has_legacy_sessions:
        out["note"] = agents_cursor.MOLTEN_IDE_NOTE
    live = {r["composerId"] for r in headers} | molten.keys()
    # 计数只算真会话：空白窗口的草稿占位（composerId 如 empty-state-draft）不是会话，但仍在 live 里受保护
    counts = {"IDE": len(molten), "子 Agent": 0, "已归档": 0, "已归档草稿": 0,
              "命令行": 0, "ACP": 0, "SDK": 0}
    counted = set(molten)
    folders = agents_cursor._workspace_folders(paths["ws"])
    for r in headers:
        cid = r["composerId"]
        if not (isinstance(cid, str) and c.UUID_RE.fullmatch(cid)) or cid in counted:
            continue
        counted.add(cid)
        draft = bool(_header_value(r).get("isDraft"))
        if r.get("isArchived"):
            label = "已归档草稿" if draft else "已归档"
        else:
            label = "子 Agent" if r.get("isSubagent") else "IDE"
        counts[label] += 1
        # 可见 IDE 主会话只进统计。仅开放已归档的主会话和草稿。
        ide = _cursor_ide_session(r, paths["projects"], folders)
        if ide is not None:
            out["cli_sessions"].append(ide)
    chats, acps, sdk_orphans, transcripts = [], [], [], []
    cutoff = time.time() - c.LIVE_WINDOW_MS / 1000
    protected = set()
    for chat in paths["chats"].glob("*/*"):
        if not _safe_path(chat, home) or not chat.is_dir() or not c.UUID_RE.fullmatch(chat.name):
            continue
        chats.append(chat)
        if (chat / "meta.json").exists():
            if chat.name not in counted:
                counted.add(chat.name)
                counts["命令行"] += 1
                out["cli_sessions"].append(_cursor_cli_session(chat, paths["projects"]))
            live.add(chat.name)
            out["live_size"] += c.dir_size(chat)
        if _recent_path(chat, cutoff):
            protected.add(chat.name)
    if _safe_path(paths["acp"], home) and paths["acp"].is_dir():
        for acp_dir in paths["acp"].iterdir():
            if not _safe_path(acp_dir, home) or not acp_dir.is_dir() or not c.UUID_RE.fullmatch(acp_dir.name):
                continue
            acps.append(acp_dir)
            if (acp_dir / "meta.json").exists():
                if acp_dir.name not in counted:
                    counted.add(acp_dir.name)
                    counts["ACP"] += 1
                    out["cli_sessions"].append(_cursor_acp_session(acp_dir, paths["projects"]))
                live.add(acp_dir.name)
                out["live_size"] += c.dir_size(acp_dir)
            if _recent_path(acp_dir, cutoff):
                protected.add(acp_dir.name)
    if _safe_path(paths["projects"], home) and paths["projects"].is_dir():
        for store_dir in sorted(paths["projects"].glob("*/sdk-agent-store/*")):
            if not _safe_path(store_dir, home) or not store_dir.is_dir():
                continue
            db_path = store_dir / "index.db"
            agents_dir = store_dir / "agents"
            if not db_path.is_file() or not _safe_path(db_path, home):
                continue
            con = c.ro_connect(db_path)
            if con is None:
                # index.db 不可读时保守保护全部目录，避免误判孤儿
                if _safe_path(agents_dir, home) and agents_dir.is_dir():
                    for ad in agents_dir.iterdir():
                        protected.add(ad.name)
                continue
            try:
                if not c.table_exists(con, "agents"):
                    continue
                running_agents = agents_cursor._sdk_running_agent_ids(con)
                sdk_rows = [dict(r) for r in con.execute("SELECT * FROM agents")]
            except sqlite3.Error:
                if _safe_path(agents_dir, home) and agents_dir.is_dir():
                    for ad in agents_dir.iterdir():
                        protected.add(ad.name)
                continue
            finally:
                con.close()
            encoded_cwd = store_dir.parent.parent.name
            ws_hash = store_dir.name
            store_live: set[str] = set()
            for row in sdk_rows:
                aid = row.get("agent_id")
                if not agents_cursor._is_safe_id(aid):
                    continue
                store_live.add(aid)
                live.add(aid)
                agent_dir = agents_dir / aid
                has_dir = _safe_path(agent_dir, home) and agent_dir.is_dir()
                if has_dir:
                    out["live_size"] += c.dir_size(agent_dir)
                is_active = agents_cursor._sdk_row_active(
                    row, agent_dir if has_dir else None, cutoff, running_agents)
                if is_active:
                    protected.add(aid)
                if aid not in counted:
                    counted.add(aid)
                    counts["SDK"] += 1
                    out["cli_sessions"].append(_cursor_sdk_session(
                        row, agent_dir if has_dir else None, paths["projects"],
                        encoded_cwd, ws_hash, is_active))
            if _safe_path(agents_dir, home) and agents_dir.is_dir():
                for ad in agents_dir.iterdir():
                    if not _safe_path(ad, home) or not ad.is_dir() or not agents_cursor._is_safe_id(ad.name):
                        continue
                    if ad.name not in store_live:
                        if _recent_path(ad, cutoff):
                            protected.add(ad.name)
                        else:
                            sdk_orphans.append(ad)
    for path in paths["projects"].glob("*/agent-transcripts/*"):
        if _safe_path(path, home) and path.is_dir() and c.UUID_RE.fullmatch(path.name):
            transcripts.append(path)
            if _recent_path(path, cutoff):
                protected.add(path.name)
    out["live_count"] = len(counted)
    out["live_breakdown"] = [{"label": k, "count": v} for k, v in counts.items() if v]
    protected.update(live)
    for row in ([] if unknown_ide_refs else _rows(db, "cursorDiskKV", home)):
        parts = (row["key"] or "").split(":")
        if len(parts) < 2 or parts[0] not in agents_cursor.KV_PREFIXES:
            continue
        sid = parts[1]
        if sid in live:
            out["live_size"] += len(row.get("value") or b"") + len(row["key"])
        if c.UUID_RE.fullmatch(sid) and sid not in protected:
            _add_rows(out, "cursor", db, "cursorDiskKV", "key", row["key"], sid, [row])
    search = paths["search"]
    for table in (() if unknown_ide_refs else ("conversations", "conversation_search_candidates")):
        groups = defaultdict(list)
        for row in _rows(search, table, home):
            sid = row["id"]
            if isinstance(sid, str) and c.UUID_RE.fullmatch(sid) and sid not in protected:
                groups[sid].append(row)
        for sid, rows in groups.items():
            _add_rows(out, "cursor", search, table, "id", sid, sid, rows)
    for chat in chats:
        if chat.name not in protected:
            _add_path(out, "cursor", chat.name, "satellite", chat, home)
    for acp_dir in acps:
        if acp_dir.name not in protected:
            _add_path(out, "cursor", acp_dir.name, "satellite", acp_dir, home)
    for ad in sdk_orphans:
        if ad.name not in protected:
            _add_path(out, "cursor", ad.name, "satellite", ad, home)
    for path in transcripts:
        if path.name in live:
            out["live_size"] += c.dir_size(path)
        if path.name not in protected and not unknown_ide_refs:
            _add_path(out, "cursor", path.name, "satellite", path, home)
    return out


def _header_value(row: dict) -> dict:
    try:
        value = json.loads(row.get("value") or "{}")
    except (json.JSONDecodeError, TypeError):
        value = {}
    return value if isinstance(value, dict) else {}


def _cursor_ide_session(row: dict, projects: Path, folders: dict | None = None) -> dict | None:
    value = _header_value(row)
    archived, draft = bool(row.get("isArchived")), bool(value.get("isDraft"))
    if row.get("isSubagent") or not archived:
        return None
    cid = row["composerId"]
    tdirs = agents_cursor._transcript_dirs(projects, cid)
    name = value.get("name") if isinstance(value.get("name"), str) else ""
    title = name or (agents_cursor._first_user_text(tdirs[0]) if tdirs else "") or ("(草稿)" if draft else "(无标题)")
    updated = row.get("lastUpdatedAt") or row.get("createdAt") or 0
    wsid = row.get("workspaceId") or "empty-window"
    if wsid == "empty-window":
        cwd = "(无工作区窗口)"
    else:
        cwd = (folders or {}).get(wsid) or f"工作区 {wsid}"
    prefix = "已归档草稿 · " if draft else "已归档 · " if archived else "界面 · "
    return {
        "id": cid,
        "title": prefix + title,
        "cwd": cwd,
        "mtime": int(updated // 1000) if isinstance(updated, (int, float)) else 0,
        "size": sum(c.dir_size(d) for d in tdirs),
        "project_id": f"ide:{wsid}",
    }


def _cursor_cli_session(chat: Path, projects: Path) -> dict:
    """cursor-agent 会话：IDE 侧栏不显示，Cursor 自己也删不掉，交给页面单独删除。"""
    try:
        meta = json.loads((chat / "meta.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    tdirs = agents_cursor._transcript_dirs(projects, chat.name)
    updated = meta.get("updatedAtMs") or meta.get("createdAtMs")
    cwd = meta.get("cwd") if isinstance(meta.get("cwd"), str) else ""
    return {
        "id": chat.name,
        "title": "命令行 · " + ((agents_cursor._first_user_text(tdirs[0]) if tdirs else "") or "(无摘要)"),
        "cwd": cwd,
        # 活跃判断取 meta 时间与目录 mtime 的较新者，宁可多跳过也不误删
        "mtime": max(int(updated // 1000) if isinstance(updated, (int, float)) else 0,
                     int(agents_cursor._dir_latest_mtime(chat))),
        "size": c.dir_size(chat) + sum(c.dir_size(d) for d in tdirs),
        "project_id": f"cli:{cwd}",
    }


def _cursor_acp_session(acp_dir: Path, projects: Path) -> dict:
    """Cursor 无界面 ACP 会话（~/.cursor/acp-sessions/<uuid>/）。"""
    try:
        meta = json.loads((acp_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    tdirs = agents_cursor._transcript_dirs(projects, acp_dir.name)
    updated = agents_cursor._parse_ts(
        meta.get("updatedAtMs") or meta.get("updatedAt") or meta.get("createdAtMs") or meta.get("createdAt")
    )
    cwd = meta.get("cwd") if isinstance(meta.get("cwd"), str) else ""
    return {
        "id": acp_dir.name,
        "title": "ACP · " + ((agents_cursor._first_user_text(tdirs[0]) if tdirs else "") or "(无摘要)"),
        "cwd": cwd,
        "mtime": max(updated, int(agents_cursor._dir_latest_mtime(acp_dir))),
        "size": c.dir_size(acp_dir) + sum(c.dir_size(d) for d in tdirs),
        "project_id": f"acp:{cwd}",
    }


def _cursor_sdk_session(row: dict, agent_dir: Path | None, projects: Path,
                        encoded_cwd: str, ws_hash: str, is_active: bool) -> dict:
    """Cursor 无界面 SDK 会话（~/.cursor/projects/<encoded-cwd>/sdk-agent-store/<ws-hash>/）。"""
    aid = row["agent_id"]
    tdirs = agents_cursor._transcript_dirs(projects, aid) if c.UUID_RE.match(aid) else []
    name = (row.get("name") or "").strip() if isinstance(row.get("name"), str) else ""
    snippet = agents_cursor._first_user_text(tdirs[0]) if tdirs else ""
    row_ts = max(agents_cursor._parse_ts(row.get("updated_at")), agents_cursor._parse_ts(row.get("created_at")))
    dir_ts = int(agents_cursor._dir_latest_mtime(agent_dir)) if agent_dir is not None and agent_dir.exists() else 0
    cwd = agents_cursor._workspace_ref_to_cwd(row.get("workspace_ref"), encoded_cwd)
    item = {
        "id": aid,
        "title": "SDK · " + (name or snippet or "(无标题)"),
        "cwd": cwd,
        "mtime": max(row_ts, dir_ts),
        "size": (c.dir_size(agent_dir) if agent_dir is not None and agent_dir.exists() else 0)
                + sum(c.dir_size(d) for d in tdirs),
        "project_id": f"sdk:{encoded_cwd}/{ws_hash}",
    }
    if is_active:
        item["active"] = True
    return item


def delete_cli_session(key: str, session_id: str, mode: str = "rm", home: Path | None = None) -> dict:
    if key not in ("cursor", "zcode"):
        raise ValueError("该 Agent 不支持在网页上删除会话")
    home = Path(home or residue.HOME).absolute()
    current = _collect(key, home)
    sessions = [s for s in current["cli_sessions"] if s["id"] == session_id]
    if not current["read_ok"] or len(sessions) != 1:
        raise ValueError("该会话不是可删除的会话")
    session = sessions[0]
    if session.get("active") or time.time() - session["mtime"] < c.LIVE_WINDOW_MS / 1000:
        raise ValueError("会话正在运行或 10 分钟内仍有活动")
    result = residue.make_result()
    if key == "zcode":
        deleted = agent_delete.delete_zcode_sessions([session_id], mode, home=home)
    else:
        dot = home / ".cursor"
        user = home / "Library" / "Application Support" / "Cursor" / "User"
        # 界面会话要改 state.vscdb：Cursor 运行中会回写，_delete_ide 的门禁要求先退出
        deleted = agents_cursor.delete(session["project_id"], [session_id], mode, dot=dot, user=user)
    rows = sum(deleted.get("db_rows", {}).values())
    result["removed"].extend(deleted["removed"])
    result["hard_deleted"] = rows
    result["cleaned"] = len(deleted["removed"]) + rows
    result["freed"] = deleted["freed"]
    result["trashed_bytes"] = deleted["trashed_bytes"]
    for _ in deleted["errors"]:
        result["failed"].append({"rid": f"{key}:session:{session_id}", "error": "会话文件删除失败"})
    return result


def _collect_cloud(key: str, home: Path) -> dict:
    out = residue.empty_collect()
    # 与 scan 共用其唯一目标来源；跳过 scan 的模块级安装检测，避免读取真实 HOME。
    for target in agents_cloud._targets(key, home):
        path = target["path"]
        if not _safe_path(path, home):
            continue
        size = c.dir_size(path)
        if target["empty_only"] and size == 0:
            continue
        out["residues"].append(residue.make(
            key, None, "local_cache", str(path), size, True,
            {"kind": "cloud", "id": target["id"], "path": str(path)},
            title=target["title"]))
    return out


def _collect(key: str, home: Path) -> dict:
    try:
        if key == "zcode":
            return _collect_zcode(home)
        if key == "workbuddy":
            return _collect_workbuddy(home)
        if key == "cursor":
            return _collect_cursor(home)
        return _collect_cloud(key, home)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return residue.empty_collect(read_ok=False)


def collect(key: str, home: Path = residue.HOME) -> dict:
    if key not in KEYS:
        raise ValueError(f"未知 Agent：{key}")
    home = Path(home).absolute()
    out = _collect(key, home)
    _SCANS[key] = (home, {r["rid"]: r for r in out["residues"]})
    return out


def _clean_sqlite(path: Path, items: list[dict], key: str, home: Path, result: dict) -> None:
    con = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=3)
    try:
        con.execute("BEGIN IMMEDIATE")
        # 加写锁后再复核，防止 ZCode 在扫描之后恢复会话或更新孤儿行。
        fresh = _collect(key, home)
        if not fresh["read_ok"]:
            raise ValueError("存活集合不可读")
        allowed = {r["rid"] for r in fresh["residues"]}
        cleaned = deleted = freed = 0
        for item in items:
            if item["rid"] not in allowed:
                continue
            t = item["target"]
            table, column, value = t["table"], t["column"], t["value"]
            if table == "conversations" and c.table_exists(con, "conversation_fts"):
                # 只删能通过 conversations 映射到该孤儿的 FTS 行，不动内部 shadow 表。
                deleted += con.execute(
                    "DELETE FROM conversation_fts WHERE rowid IN "
                    "(SELECT fts_rowid FROM conversations WHERE id=?) "
                    "AND rowid NOT IN (SELECT fts_rowid FROM conversations "
                    "WHERE id!=? AND fts_rowid IS NOT NULL)", (value, value)).rowcount
            where = f'"{column}"=?'
            if table == "tasks":
                where += " AND deleted=0"
            n, size = residue.delete_sqlite_rows(con, table, where, (value,))
            freed += size
            deleted += n
            cleaned += int(n > 0)
        con.commit()
        result["cleaned"] += cleaned
        result["hard_deleted"] += deleted
        result["freed"] += freed
    finally:
        con.close()


def _clean_json(path: Path, items: list[dict], result: dict) -> None:
    text = path.read_text(encoding="utf-8")
    obj = json.loads(text)
    t = items[0]["target"]
    sids = {r["session_id"] for r in items}
    found = set()
    if t["list_key"]:
        entries = obj[t["list_key"]]
        kept = []
        count = 0
        for entry in entries:
            sid = entry.get(t["id_key"]) if isinstance(entry, dict) else None
            if isinstance(sid, str) and sid in sids:
                found.add(sid)
                count += 1
            else:
                kept.append(entry)
        obj[t["list_key"]] = kept
    else:
        found = set(obj) & sids
        count = len(found)
        for sid in found:
            del obj[sid]
    if count:
        size = c.write_json_atomic(path, obj, text)
        result["freed"] += max(0, len(text.encode("utf-8")) - size)
        result["cleaned"] += len(found)
        result["hard_deleted"] += count


def _prune(key: str, home: Path, mode: str, result: dict) -> None:
    # prune_roots 目前使用模块级 HOME；仅重定位返回的路径，不改共享模块全局状态。
    roots = [home / p.relative_to(agent_delete.HOME)
             for p in agent_delete.prune_roots().get(key, [])]
    roots = [p for p in roots if _safe_path(p, home)]
    removed = [Path(p) for p in result["removed"]]
    keep = set()
    for root in roots:
        for current, dirs, _ in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(current) / d).is_symlink()]
            path = Path(current)
            # 仅收本次删除变空的祖先；存活、活跃、未知和 report_only 的空目录都保留。
            if not any(path in p.parents for p in removed):
                keep.add(str(path))
    size = agent_delete.prune_empty_dirs(roots, mode, result["removed"],
                                         keep_names={"memory"}, keep_paths=keep)
    result["freed"] += size
    if mode == "trash":
        result["trashed_bytes"] += size


def clean(key: str, residues: list[dict], mode: str = "rm") -> dict:
    if key not in KEYS:
        raise ValueError(f"未知 Agent：{key}")
    if mode not in ("trash", "rm"):
        raise ValueError("未知清理模式")
    if key == "workbuddy":
        agent_registry.require_closed(key)
    if key == "cursor" and any(not r.get("report_only")
                               and r.get("target", {}).get("kind") == "sqlite" for r in residues):
        agent_registry.require_closed(key)
    result = residue.make_result()
    if key not in _SCANS:
        if residues:
            raise ValueError("请先扫描残留")
        return result
    home, scanned = _SCANS[key]
    fresh = _collect(key, home)
    if not fresh["read_ok"]:
        raise ValueError("存活集合不可读，拒绝清理")
    requested = {r["rid"] for r in residues if not r.get("report_only")
                 and r.get("rid") in scanned}
    todo = [r for r in fresh["residues"] if r["rid"] in requested and not r["report_only"]]
    rest = residue.clean_path_residues(todo, mode, result)
    groups = defaultdict(list)
    for item in rest:
        t = item["target"]
        groups[(t["kind"], t["path"])].append(item)
    for (kind, path), items in groups.items():
        try:
            if kind == "sqlite":
                _clean_sqlite(Path(path), items, key, home, result)
            elif kind == "json_index":
                _clean_json(Path(path), items, result)
            elif kind == "cloud":
                outcome = agents_cloud.delete(key, [r["target"]["id"] for r in items], mode, home)
                result["removed"].extend(outcome["removed"])
                result["freed"] += outcome["freed"]
                if mode == "trash":
                    result["trashed_bytes"] += outcome["freed"]
                if outcome["errors"]:
                    raise OSError("缓存清理失败")
                if outcome["removed"]:
                    result["cleaned"] += len(items)
        except Exception as error:
            result["failed"].extend({"rid": r["rid"], "error": error.__class__.__name__}
                                    for r in items)
    _prune(key, home, mode, result)
    return result
