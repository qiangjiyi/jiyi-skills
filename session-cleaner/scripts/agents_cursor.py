#!/usr/bin/env python3
"""Cursor 会话扫描与删除（IDE Agent/Composer + cursor-agent CLI / ACP / SDK）。

数据布局（2026-12 实测）：
IDE（~/Library/Application Support/Cursor/User/globalStorage/）：
- state.vscdb：composerHeaders 表（侧栏列表：composerId/workspaceId/isArchived/isSubagent/value），
  cursorDiskKV 里按会话 id 命名的键：composerData:<cid>、bubbleId:<cid>:<bid>、
  checkpointId:<cid>:*、composerConvHeaders:<cid>:*、composerTranscriptHeightTail:<cid>、
  composerRootWriterDiagnostic:<cid>、ofsContent:<cid>:*、composerDraft:<cid>。
  agentKv:blob:<sha> 是跨会话共享的内容寻址块，引用关系不透明，不碰。
- conversation-search.db：会话搜索索引（conversations + conversation_fts + candidates）。
- workspaceStorage/<workspaceId>/workspace.json：工作区 → 文件夹映射。
新版 IDE 使用 Cursor/molten/molten-search-index.sqlite，只读统计其中的本地会话。
CLI（~/.cursor/chats/<md5(cwd)>/<chatId>/{store.db,meta.json}）。
ACP（~/.cursor/acp-sessions/<uuid>/meta.json）。
SDK（~/.cursor/projects/<编码 cwd>/sdk-agent-store/<ws-hash>/{index.db,agents/<agent_id>/store.db*}）。
对话记录：~/.cursor/projects/<编码 cwd>/agent-transcripts/<id>/。
记忆/配置（rules、skills-cursor、mcp.json、projects/*/mcp-auth.json）永不触碰。

运行门禁：IDE 运行时缓存会话并回写 state.vscdb → 删 IDE 会话前必须退出 Cursor；
CLI / ACP / SDK 会话最近 10 分钟有更新或存在运行中任务（active_run_id/running）的拒绝删除。
"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import time
from glob import escape
from pathlib import Path
from urllib.parse import unquote, urlparse

import agent_common as c
import agent_registry
import residue

KEY = "cursor"
DOT = c.HOME / ".cursor"
USER = agent_registry.APP_SUPPORT / "Cursor" / "User"
KV_PREFIXES = ("composerData", "bubbleId", "checkpointId", "composerConvHeaders",
               "composerTranscriptHeightTail", "composerRootWriterDiagnostic",
               "ofsContent", "composerDraft")
SDK_ACTIVE_STATUSES = {
    "running", "active", "in_progress", "pending", "queued", "streaming", "starting", "waiting",
}


def _paths(dot: Path, user: Path) -> dict:
    gs = user / "globalStorage"
    return {
        "state": gs / "state.vscdb",
        "search": gs / "conversation-search.db",
        "molten_search": user.parent / "molten" / "molten-search-index.sqlite",
        "ws": user / "workspaceStorage",
        "chats": dot / "chats",
        "acp": dot / "acp-sessions",
        "projects": dot / "projects",
    }


def _is_safe_id(val: object) -> bool:
    return (
        isinstance(val, str)
        and bool(val)
        and "/" not in val
        and "\\" not in val
        and "\x00" not in val
        and val not in (".", "..")
    )


def _parse_ts(val: object) -> int:
    if val is None or val == "":
        return 0
    try:
        num = float(val)
        while num > 100_000_000_000:
            num /= 1000.0
        return int(num) if num > 0 else 0
    except (TypeError, ValueError, OverflowError):
        try:
            dt = datetime.datetime.fromisoformat(str(val).replace("Z", "+00:00"))
            return int(dt.timestamp())
        except (TypeError, ValueError, OverflowError):
            return 0


def _dir_latest_mtime(path: Path) -> float:
    """递归获取路径及所有后代文件（含 -wal/-shm）的最新 mtime；读不到时返回当前时间保守保护。"""
    if not path.exists() and not path.is_symlink():
        return 0.0
    try:
        if path.is_symlink():
            return time.time()
        latest = path.stat().st_mtime
        if path.is_dir():
            for root, dirs, files in os.walk(path, followlinks=False):
                for name in dirs + files:
                    child = Path(root) / name
                    if child.is_symlink():
                        return time.time()
                    latest = max(latest, child.stat().st_mtime)
        return latest
    except OSError:
        return time.time()


def _workspace_ref_to_cwd(workspace_ref: object, fallback: str = "") -> str:
    if not isinstance(workspace_ref, str) or not workspace_ref.strip():
        return fallback
    ref = workspace_ref.strip()
    if ref.startswith("file://"):
        return unquote(urlparse(ref).path) or fallback
    return ref


def _sdk_running_agent_ids(con: sqlite3.Connection) -> set[str]:
    active: set[str] = set()
    if not c.table_exists(con, "runs"):
        return active
    cols = {row[1] for row in con.execute('PRAGMA table_info("runs")')}
    if not {"agent_id", "status"} <= cols:
        return active
    for agent_id, status in con.execute("SELECT agent_id, status FROM runs"):
        if isinstance(agent_id, str) and str(status or "").strip().lower() in SDK_ACTIVE_STATUSES:
            active.add(agent_id)
    return active


def _sdk_row_active(row: dict, agent_dir: Path | None, cutoff: float,
                    running_agents: set[str] | None = None) -> bool:
    if str(row.get("active_run_id") or "").strip():
        return True
    if str(row.get("status") or "").strip().lower() in SDK_ACTIVE_STATUSES:
        return True
    if running_agents and row.get("agent_id") in running_agents:
        return True
    ts = max(_parse_ts(row.get("updated_at")), _parse_ts(row.get("created_at")))
    if ts >= cutoff:
        return True
    if agent_dir is not None and agent_dir.exists() and _dir_latest_mtime(agent_dir) >= cutoff:
        return True
    return False


def sdk_has_active_tasks(dot: Path = DOT, now: float | None = None) -> bool:
    """探测 Cursor sdk-agent-store 是否存在运行中或最近 10 分钟活跃的 SDK 任务。"""
    projects = dot / "projects"
    if not projects.is_dir():
        return False
    cutoff = (time.time() if now is None else now) - c.LIVE_WINDOW_MS / 1000
    for store_dir in projects.glob("*/sdk-agent-store/*"):
        if not store_dir.is_dir() or store_dir.is_symlink():
            continue
        db = store_dir / "index.db"
        if not db.is_file():
            continue
        for candidate in (db, Path(str(db) + "-wal")):
            try:
                if candidate.exists() and candidate.stat().st_mtime >= cutoff:
                    return True
            except OSError:
                return True
        con = c.ro_connect(db)
        if con is None:
            return True
        try:
            if not c.table_exists(con, "agents"):
                continue
            running_agents = _sdk_running_agent_ids(con)
            if running_agents:
                return True
            for r in con.execute("SELECT * FROM agents"):
                row = dict(r)
                aid = row.get("agent_id")
                agent_dir = (store_dir / "agents" / aid) if _is_safe_id(aid) else None
                if _sdk_row_active(row, agent_dir, cutoff, running_agents):
                    return True
        except sqlite3.Error:
            return True
        finally:
            con.close()
    return False


def _transcript_dirs(projects: Path, sid: str) -> list[Path]:
    if not projects.is_dir():
        return []
    return [d for d in projects.glob(f"*/agent-transcripts/{escape(sid)}") if d.is_dir()]


def _first_user_text(tdir: Path) -> str:
    f = tdir / f"{tdir.name}.jsonl"
    try:
        with f.open(encoding="utf-8", errors="replace") as fh:
            for _ in range(20):
                line = fh.readline()
                if not line:
                    break
                d = json.loads(line)
                if d.get("role") != "user":
                    continue
                for part in (d.get("message") or {}).get("content") or []:
                    if part.get("type") == "text":
                        t = part.get("text", "")
                        if "<user_query>" in t:
                            t = t.split("<user_query>", 1)[1].split("</user_query>", 1)[0]
                        return c.snippet_from_text(t)
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return ""


def _workspace_folders(ws: Path) -> dict[str, str]:
    out = {}
    if not ws.is_dir():
        return out
    for d in ws.iterdir():
        try:
            folder = json.loads((d / "workspace.json").read_text()).get("folder") or ""
        except (OSError, json.JSONDecodeError):
            continue
        if folder.startswith("file://"):
            out[d.name] = unquote(urlparse(folder).path)
    return out


def _kv_sizes(con) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for key, n in con.execute("SELECT key, length(value) FROM cursorDiskKV"):
        parts = (key or "").split(":")
        if len(parts) >= 2 and parts[0] in KV_PREFIXES:
            sizes[parts[1]] = sizes.get(parts[1], 0) + (n or 0) + len(key)
    return sizes


UNRESOLVED_IDE_NOTE = (
    "Cursor 缺少有效 composerHeaders，但检测到内容块。引用关系未确认，"
    "已保留 IDE 内容块、搜索记录与未归属的 transcript。"
)
MOLTEN_IDE_NOTE = "已通过 Cursor 新版 molten 索引识别本地 IDE 会话；共享内容块保守保留"


def _read_molten_sessions(db: Path) -> dict[str, sqlite3.Row]:
    if not db.exists():
        return {}
    # immutable 模式可能忽略 WAL，漏掉尚未写回主库的存活会话。
    con = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        if not c.table_exists(con, "sessions"):
            return {}
        rows = con.execute(
            "SELECT session_id, title, updated_at, workspace FROM sessions "
            "WHERE host = 'local' ORDER BY updated_at DESC"
        )
        sessions = {}
        for row in rows:
            sid = row["session_id"]
            if _is_safe_id(sid) and sid.strip():
                sessions.setdefault(sid, row)
        return sessions
    finally:
        con.close()


def _has_unindexed_content(con: sqlite3.Connection) -> bool:
    return c.table_exists(con, "cursorDiskKV") and con.execute(
        "SELECT 1 FROM cursorDiskKV WHERE key GLOB 'agentKv:blob:*' "
        "OR key GLOB 'composer.content.*' LIMIT 1"
    ).fetchone() is not None


def _scan_legacy_ide(p: dict, molten_ids: set[str]) -> tuple[list, str]:
    if not p["state"].exists():
        return [], ""
    con = c.ro_connect(p["state"])
    if con is None:
        return [], "IDE 数据库被锁，IDE 会话未扫描"
    folders = _workspace_folders(p["ws"])
    by_ws: dict[str, list] = {}
    try:
        if not c.table_exists(con, "composerHeaders"):
            if not molten_ids and _has_unindexed_content(con):
                return [], UNRESOLVED_IDE_NOTE
            return [], "未找到 composerHeaders 表（Cursor 版本不兼容），IDE 会话未扫描"
        sizes = _kv_sizes(con) if c.table_exists(con, "cursorDiskKV") else {}
        for r in con.execute("SELECT composerId, workspaceId, isArchived, isSubagent, "
                             "lastUpdatedAt, createdAt, value FROM composerHeaders"):
            cid = r["composerId"]
            if not isinstance(cid, str) or not c.UUID_RE.fullmatch(cid) or r["isSubagent"]:
                continue  # empty-state-draft 等占位；子代理随父会话删除
            if cid in molten_ids:
                continue
            try:
                v = json.loads(r["value"] or "{}")
            except json.JSONDecodeError:
                v = {}
            tdirs = _transcript_dirs(p["projects"], cid)
            size = sizes.get(cid, 0) + sum(c.dir_size(d) for d in tdirs)
            snippet = _first_user_text(tdirs[0]) if tdirs else ""
            title = v.get("name") or snippet or ("(草稿)" if v.get("isDraft") else "(无标题)")
            ts = (r["lastUpdatedAt"] or r["createdAt"] or 0) // 1000
            by_ws.setdefault(r["workspaceId"] or "empty-window", []).append(
                c.session(cid, title, ts, size, snippet, source="IDE",
                          archived=bool(r["isArchived"]), draft=bool(v.get("isDraft"))))
        if not by_ws and not molten_ids and _has_unindexed_content(con):
            return [], UNRESOLVED_IDE_NOTE
    except sqlite3.Error as e:
        return [], f"读取 IDE 数据库失败：{e.__class__.__name__}"
    finally:
        con.close()
    projects = []
    for wsid, sess in by_ws.items():
        folder = folders.get(wsid)
        if wsid == "empty-window":
            label, orphan = "(无工作区窗口)", False
        elif folder:
            label, orphan = folder, not Path(folder).exists()
        else:
            label, orphan = f"工作区 {wsid}", False
        projects.append(c.project(f"ide:{wsid}", f"IDE · {label}", folder, orphan, sess))
    return projects, ""


def _scan_ide(p: dict) -> tuple[list, str]:
    try:
        molten = _read_molten_sessions(p["molten_search"])
    except sqlite3.Error:
        legacy, note = _scan_legacy_ide(p, set())
        return legacy, "；".join(filter(None, ("Cursor molten 索引不可读", note)))
    legacy, note = _scan_legacy_ide(p, set(molten))
    by_workspace: dict[str, list] = {}
    for sid, row in molten.items():
        cwd = _workspace_ref_to_cwd(row["workspace"])
        tdirs = _transcript_dirs(p["projects"], sid)
        snippet = _first_user_text(tdirs[0]) if tdirs else ""
        title = row["title"] if isinstance(row["title"], str) else ""
        by_workspace.setdefault(cwd, []).append(c.session(
            sid, title or snippet, _parse_ts(row["updated_at"]),
            sum(c.dir_size(d) for d in tdirs), snippet, source="IDE",
        ))
    projects = [
        c.project(f"molten:{cwd}", f"IDE · {cwd or '(无工作区窗口)'}", cwd,
                  bool(cwd) and not Path(cwd).exists(), sessions)
        for cwd, sessions in by_workspace.items()
    ]
    return legacy + projects, MOLTEN_IDE_NOTE if molten and not legacy else note


def _scan_cli(p: dict) -> list:
    chats = p["chats"]
    if not chats.is_dir():
        return []
    now_ms = int(time.time() * 1000)
    by_cwd: dict[str, list] = {}
    for meta in chats.glob("*/*/meta.json"):
        sid = meta.parent.name
        if not c.UUID_RE.match(sid):
            continue
        try:
            m = json.loads(meta.read_text())
        except (OSError, json.JSONDecodeError):
            m = {}
        tdirs = _transcript_dirs(p["projects"], sid)
        size = c.dir_size(meta.parent) + sum(c.dir_size(d) for d in tdirs)
        snippet = _first_user_text(tdirs[0]) if tdirs else ""
        upd = m.get("updatedAtMs") or m.get("createdAtMs") or 0
        extra = {"source": "CLI"}
        if upd and now_ms - upd < c.LIVE_WINDOW_MS:
            extra["live"] = True
        cwd = m.get("cwd") or ""
        by_cwd.setdefault(cwd, []).append(
            c.session(sid, snippet or "(CLI 会话)", upd // 1000, size, snippet, **extra))
    return [c.project(f"cli:{cwd}", f"CLI · {cwd or '(未知目录)'}", cwd,
                      bool(cwd) and not Path(cwd).exists(), sess)
            for cwd, sess in by_cwd.items()]


def _scan_acp(p: dict) -> list:
    acp = p["acp"]
    if not acp.is_dir():
        return []
    now = time.time()
    cutoff = now - c.LIVE_WINDOW_MS / 1000
    by_cwd: dict[str, list] = {}
    for meta in acp.glob("*/meta.json"):
        sdir = meta.parent
        sid = sdir.name
        if sdir.is_symlink() or not c.UUID_RE.match(sid):
            continue
        try:
            m = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            m = {}
        if not isinstance(m, dict):
            m = {}
        tdirs = _transcript_dirs(p["projects"], sid)
        size = c.dir_size(sdir) + sum(c.dir_size(d) for d in tdirs)
        snippet = _first_user_text(tdirs[0]) if tdirs else ""
        mtime = max(_parse_ts(m.get("updatedAtMs") or m.get("updatedAt") or m.get("createdAtMs") or m.get("createdAt")),
                    int(_dir_latest_mtime(sdir)))
        extra = {"source": "ACP"}
        if mtime >= cutoff:
            extra["live"] = True
        cwd = m.get("cwd") if isinstance(m.get("cwd"), str) else ""
        by_cwd.setdefault(cwd, []).append(
            c.session(sid, snippet or "(ACP 会话)", mtime, size, snippet, **extra))
    return [c.project(f"acp:{cwd}", f"ACP · {cwd or '(未知目录)'}", cwd,
                      bool(cwd) and not Path(cwd).exists(), sess)
            for cwd, sess in by_cwd.items()]


def _scan_sdk(p: dict) -> list:
    projects = p["projects"]
    if not projects.is_dir():
        return []
    now = time.time()
    cutoff = now - c.LIVE_WINDOW_MS / 1000
    out = []
    for store_dir in sorted(projects.glob("*/sdk-agent-store/*")):
        if not store_dir.is_dir() or store_dir.is_symlink():
            continue
        db = store_dir / "index.db"
        if not db.is_file():
            continue
        con = c.ro_connect(db)
        if con is None:
            continue
        try:
            if not c.table_exists(con, "agents"):
                continue
            running_agents = _sdk_running_agent_ids(con)
            rows = [dict(r) for r in con.execute("SELECT * FROM agents")]
        except sqlite3.Error:
            continue
        finally:
            con.close()

        encoded_cwd = store_dir.parent.parent.name
        ws_hash = store_dir.name
        sessions = []
        ws_cwd = ""
        for row in rows:
            aid = row.get("agent_id")
            if not _is_safe_id(aid):
                continue
            agent_dir = store_dir / "agents" / aid
            tdirs = _transcript_dirs(projects, aid) if c.UUID_RE.match(aid) else []
            size = (c.dir_size(agent_dir) if agent_dir.exists() else 0) + sum(c.dir_size(d) for d in tdirs)
            snippet = _first_user_text(tdirs[0]) if tdirs else ""
            title = (row.get("name") or "").strip() if isinstance(row.get("name"), str) else ""
            row_ts = max(_parse_ts(row.get("updated_at")), _parse_ts(row.get("created_at")))
            dir_ts = int(_dir_latest_mtime(agent_dir)) if agent_dir.exists() else 0
            mtime = max(row_ts, dir_ts)
            extra = {"source": "SDK"}
            if _sdk_row_active(row, agent_dir if agent_dir.exists() else None, cutoff, running_agents):
                extra["live"] = True
            cwd = _workspace_ref_to_cwd(row.get("workspace_ref"), "")
            if cwd and not ws_cwd:
                ws_cwd = cwd
            sessions.append(c.session(aid, title or snippet or "(SDK 会话)", mtime, size, snippet, **extra))
        if sessions:
            label_target = ws_cwd or f"{encoded_cwd}/{ws_hash}"
            out.append(c.project(
                f"sdk:{encoded_cwd}/{ws_hash}",
                f"SDK · {label_target}",
                ws_cwd,
                bool(ws_cwd) and not Path(ws_cwd).exists(),
                sessions,
            ))
    return out


def scan(dot: Path = DOT, user: Path = USER) -> dict:
    agent = c.new_agent(KEY, dot)
    p = _paths(dot, user)
    if not (dot.exists() or p["state"].exists() or p["molten_search"].exists()):
        agent["installed"] = False
        return c.finalize(agent)
    agent["installed"] = True
    ide, warn = _scan_ide(p)
    agent["projects"] = ide + _scan_cli(p) + _scan_acp(p) + _scan_sdk(p)
    notes = ["删除旧版已归档 IDE 会话前必须退出 Cursor", "旧版 IDE / SDK 会话删除为数据库硬删、不可逆"]
    if warn:
        notes.insert(0, warn)
    agent["note"] = "；".join(notes)
    return c.finalize(agent)


# ─────────────────────────── 删除 ───────────────────────────

def _expand_subagents(con, cids: set) -> set:
    out, todo = set(cids), list(cids)
    while todo:
        cid = todo.pop()
        row = con.execute("SELECT value FROM cursorDiskKV WHERE key=?", (f"composerData:{cid}",)).fetchone()
        if not row or not row[0]:
            continue
        try:
            d = json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            continue
        for k in ("subComposerIds", "subagentComposerIds"):
            for sub in d.get(k) or []:
                if isinstance(sub, str) and c.UUID_RE.match(sub) and sub not in out:
                    out.add(sub)
                    todo.append(sub)
    return out


def _delete_ide(cids: set, mode: str, p: dict, removed: list, errors: list,
                db_rows: dict, gate: bool, molten_ids: set[str]):
    if gate:
        agent_registry.require_closed(KEY)
    file_bytes = db_bytes = 0
    con = sqlite3.connect(p["state"], timeout=3)
    try:
        con.execute("BEGIN IMMEDIATE")
        q = ",".join("?" * len(cids))
        archived = {r[0] for r in con.execute(
            f"SELECT composerId FROM composerHeaders WHERE isArchived=1 "
            f"AND coalesce(isSubagent, 0)=0 AND composerId IN ({q})", list(cids))}
        if archived != cids:
            raise ValueError("Cursor 只允许删除已归档的 IDE 会话")
        cids = _expand_subagents(con, archived)
        if cids & molten_ids:
            raise ValueError("Cursor 归档会话仍引用受保护的 molten 本地会话")
        q = ",".join("?" * len(cids))
        if con.execute(
            f"SELECT 1 FROM composerHeaders WHERE coalesce(isSubagent, 0)=0 "
            f"AND coalesce(isArchived, 0)=0 AND composerId IN ({q}) LIMIT 1", list(cids)
        ).fetchone():
            raise ValueError("Cursor 归档会话仍引用受保护的 IDE 会话")
        kv = 0
        for cid in cids:
            for pre in KV_PREFIXES:
                n, size = residue.delete_sqlite_rows(con, "cursorDiskKV", "key=? OR key LIKE ?",
                                                     (f"{pre}:{cid}", f"{pre}:{cid}:%"))
                kv += n
                db_bytes += size
        q = ",".join("?" * len(cids))
        hdr, size = residue.delete_sqlite_rows(con, "composerHeaders", f"composerId IN ({q})", list(cids))
        db_bytes += size
        con.commit()
        db_rows["state.vscdb:cursorDiskKV"] = kv
        db_rows["state.vscdb:composerHeaders"] = hdr
    finally:
        con.close()
    if p["search"].exists():
        try:
            s = sqlite3.connect(p["search"], timeout=3)
            try:
                s.execute("BEGIN IMMEDIATE")
                search_bytes = 0
                q = ",".join("?" * len(cids))
                if c.table_exists(s, "conversations"):
                    rowids = [r[0] for r in s.execute(
                        f"SELECT fts_rowid FROM conversations WHERE id IN ({q})", list(cids))]
                    if rowids:
                        s.execute(f"DELETE FROM conversation_fts WHERE rowid IN ({','.join('?' * len(rowids))})", rowids)
                    n, search_bytes = residue.delete_sqlite_rows(s, "conversations", f"id IN ({q})", list(cids))
                    db_rows["conversation-search.db:conversations"] = n
                if c.table_exists(s, "conversation_search_candidates"):
                    _, size = residue.delete_sqlite_rows(s, "conversation_search_candidates",
                                                         f"id IN ({q})", list(cids))
                    search_bytes += size
                s.commit()
                db_bytes += search_bytes
            finally:
                s.close()
        except sqlite3.Error as e:
            errors.append(f"conversation-search.db: {e}")
    for cid in cids:
        for d in _transcript_dirs(p["projects"], cid):
            file_bytes += c.safe_remove(d, mode, removed, errors)
    return file_bytes, db_bytes


def _delete_cli(sids: set, mode: str, p: dict, removed: list, errors: list):
    now_ms = int(time.time() * 1000)
    targets = []
    file_bytes = 0
    for sid in sids:
        for chat in p["chats"].glob(f"*/{sid}"):
            try:
                upd = json.loads((chat / "meta.json").read_text()).get("updatedAtMs") or 0
            except (OSError, json.JSONDecodeError):
                upd = 0
            if upd and now_ms - upd < c.LIVE_WINDOW_MS:
                raise ValueError(f"CLI 会话 {sid} 最近 10 分钟内仍有活动（可能正在运行），已拒绝删除")
            targets.append(chat)
    for chat in targets:
        file_bytes += c.safe_remove(chat, mode, removed, errors)
        parent = chat.parent
        if parent.is_dir() and not any(x for x in parent.iterdir() if x.name not in c.JUNK_NAMES):
            file_bytes += c.safe_remove(parent, mode, removed, errors)
    for sid in sids:
        for d in _transcript_dirs(p["projects"], sid):
            file_bytes += c.safe_remove(d, mode, removed, errors)

    return file_bytes


def _delete_acp(sids: set, mode: str, p: dict, removed: list, errors: list) -> int:
    cutoff = time.time() - c.LIVE_WINDOW_MS / 1000
    targets = []
    file_bytes = 0
    for sid in sids:
        sdir = p["acp"] / sid
        if not sdir.exists() and not sdir.is_symlink():
            continue
        if sdir.is_symlink() or not c.path_within(sdir, p["acp"]):
            raise ValueError(f"ACP 会话 {sid} 路径不安全，已拒绝删除")
        if _dir_latest_mtime(sdir) >= cutoff:
            raise ValueError(f"ACP 会话 {sid} 最近 10 分钟内仍有活动（可能正在运行），已拒绝删除")
        targets.append(sdir)
    for sdir in targets:
        file_bytes += c.safe_remove(sdir, mode, removed, errors)
    for sid in sids:
        for d in _transcript_dirs(p["projects"], sid):
            file_bytes += c.safe_remove(d, mode, removed, errors)
    return file_bytes


def _resolve_sdk_store(project_id: str, projects: Path) -> Path:
    rel = project_id[len("sdk:"):]
    parts = rel.split("/")
    if len(parts) != 2 or not all(_is_safe_id(part) for part in parts):
        raise ValueError("未知的 Cursor SDK 存储路径")
    store_dir = projects / parts[0] / "sdk-agent-store" / parts[1]
    if not c.path_within(store_dir, projects) or store_dir.is_symlink():
        raise ValueError("Cursor SDK 存储路径不安全")
    return store_dir


def _delete_sdk(project_id: str, aids: set, mode: str, p: dict, removed: list, errors: list,
                db_rows: dict) -> tuple[int, int]:
    store_dir = _resolve_sdk_store(project_id, p["projects"])
    db = store_dir / "index.db"
    if not db.is_file() or db.is_symlink():
        raise ValueError("找不到 SDK 会话索引数据库 index.db")

    cutoff = time.time() - c.LIVE_WINDOW_MS / 1000
    file_bytes = db_bytes = 0
    ready_to_remove: list[str] = []

    for aid in sorted(aids):
        agent_dir = store_dir / "agents" / aid
        if agent_dir.is_symlink() or (agent_dir.exists() and not c.path_within(agent_dir, store_dir)):
            raise ValueError(f"SDK 会话 {aid} 目录路径不安全")
        if agent_dir.exists() and _dir_latest_mtime(agent_dir) >= cutoff:
            raise ValueError(f"SDK 会话 {aid} 最近 10 分钟内仍有活动，已拒绝删除")
        ready_to_remove.append(aid)

    committed: list[str] = []
    con = sqlite3.connect(db, timeout=3)
    con.row_factory = sqlite3.Row
    try:
        try:
            con.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            # 锁冲突时直接跳过报错，不破坏库也不删目录
            errors.append(f"sdk index.db 锁冲突: {e}")
            return 0, 0
        if not c.table_exists(con, "agents"):
            con.rollback()
            raise ValueError("SDK index.db 缺少 agents 表")
        running_agents = _sdk_running_agent_ids(con)
        for aid in ready_to_remove:
            row = con.execute("SELECT * FROM agents WHERE agent_id=?", (aid,)).fetchone()
            if row is None:
                continue
            agent_dir = store_dir / "agents" / aid
            if _sdk_row_active(dict(row), agent_dir if agent_dir.exists() else None, cutoff, running_agents):
                con.rollback()
                raise ValueError(f"SDK 会话 {aid} 存在运行中任务或最近 10 分钟有活动，已拒绝删除")

        ev_count = run_count = ag_count = 0
        has_runs = c.table_exists(con, "runs")
        has_events = c.table_exists(con, "run_events")
        for aid in ready_to_remove:
            if has_events and has_runs:
                n, sz = residue.delete_sqlite_rows(
                    con, "run_events", "run_id IN (SELECT run_id FROM runs WHERE agent_id=?)", (aid,))
                ev_count += n
                db_bytes += sz
            if has_runs:
                n, sz = residue.delete_sqlite_rows(con, "runs", "agent_id=?", (aid,))
                run_count += n
                db_bytes += sz
            n, sz = residue.delete_sqlite_rows(con, "agents", "agent_id=?", (aid,))
            ag_count += n
            db_bytes += sz
            committed.append(aid)
        con.commit()
        if ev_count:
            db_rows["sdk-agent-store:run_events"] = ev_count
        if run_count:
            db_rows["sdk-agent-store:runs"] = run_count
        if ag_count:
            db_rows["sdk-agent-store:agents"] = ag_count
    except sqlite3.OperationalError as e:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        errors.append(f"sdk index.db 写入冲突: {e}")
        return 0, 0
    except Exception:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        con.close()

    for aid in committed:
        agent_dir = store_dir / "agents" / aid
        if agent_dir.exists():
            file_bytes += c.safe_remove(agent_dir, mode, removed, errors)
        if c.UUID_RE.match(aid):
            for d in _transcript_dirs(p["projects"], aid):
                file_bytes += c.safe_remove(d, mode, removed, errors)
    return file_bytes, db_bytes


def delete(project_id: str, ids: list, mode: str, dot: Path = DOT, user: Path = USER,
           gate: bool = True) -> dict:
    p = _paths(dot, user)
    if project_id.startswith("sdk:"):
        sids = {s for s in ids if _is_safe_id(s)}
    else:
        sids = {s for s in ids if isinstance(s, str) and c.UUID_RE.match(s)}
    removed, errors, db_rows = [], [], {}
    file_bytes = db_bytes = 0
    if sids:
        molten_ids = set(_read_molten_sessions(p["molten_search"]))
        if sids & molten_ids:
            raise ValueError("Cursor molten 本地会话受保护")
        if project_id.startswith("ide:"):
            file_bytes, db_bytes = _delete_ide(sids, mode, p, removed, errors, db_rows, gate, molten_ids)
        elif project_id.startswith("cli:"):
            file_bytes = _delete_cli(sids, mode, p, removed, errors)
        elif project_id.startswith("acp:"):
            file_bytes = _delete_acp(sids, mode, p, removed, errors)
        elif project_id.startswith("sdk:"):
            file_bytes, db_bytes = _delete_sdk(project_id, sids, mode, p, removed, errors, db_rows)
        else:
            raise ValueError("未知的 Cursor 项目类型")
        # 收掉清空了的 agent-transcripts / 项目壳（只收空目录，mcp-auth.json 等文件天然保留）
        if p["projects"].is_dir():
            for at in p["projects"].glob("*/agent-transcripts"):
                if at.is_dir() and not any(x for x in at.iterdir() if x.name not in c.JUNK_NAMES):
                    file_bytes += c.safe_remove(at, mode, removed, errors)
    return {"removed": removed, "errors": errors, "db_rows": db_rows, "freed": file_bytes + db_bytes,
            "trashed_bytes": file_bytes if mode == "trash" else 0}
