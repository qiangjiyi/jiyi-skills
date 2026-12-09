#!/usr/bin/env python3
"""Antigravity App 残留；共享的白名单文件枚举也供 agy CLI 使用。"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

import agent_common as c
import agent_delete
import agent_registry
import agyhub_summaries
import residue

KEY = "antigravity"
CLI_SOURCE = "CORTEX_TRAJECTORY_SOURCE_CLI"
LAYOUT_PREFIX = "antigravity-multi-conversation-layout-v3-"
CONVERSATION_SUFFIXES = (".pb", ".db", ".db-wal", ".db-shm", ".pb-wal", ".pb-shm")


def _plain_path(path: Path, root: Path) -> bool:
    """不沿软链读写 Agent 数据；未知路径不进入清理集合。"""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    current = root
    if current.is_symlink():
        return False
    for part in parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def _summary_rows(root: Path) -> list[dict]:
    db = root / "conversation_summaries.db"
    if not _plain_path(db, root):
        raise ValueError("索引路径不可读")
    con = c.ro_connect(db)
    if con is None:
        raise ValueError("无法读取会话索引")
    try:
        rows = [dict(row) for row in con.execute("SELECT * FROM conversation_summaries")]
        # 空表也要检查 schema，不能把未知结构当成所有会话已删除。
        columns = {row[1] for row in con.execute("PRAGMA table_info(conversation_summaries)")}
        if "conversation_id" not in columns:
            raise ValueError("未知会话索引结构")
        if any(not isinstance(row["conversation_id"], str)
               or not c.UUID_RE.fullmatch(row["conversation_id"]) for row in rows):
            raise ValueError("未知会话主键格式")
        return rows
    finally:
        con.close()


def _satellites(root: Path) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    for folder, suffixes in (("conversations", CONVERSATION_SUFFIXES),
                             ("annotations", (".pbtxt",)),
                             ("presence", (".lock",)), ("brain", ("",))):
        parent = root / folder
        if not _plain_path(parent, root) or not parent.is_dir():
            continue
        for path in sorted(parent.iterdir()):
            if not _plain_path(path, root):
                continue
            if folder == "brain":
                sid = path.name
                matches = path.is_dir()
            else:
                suffix = next((s for s in suffixes if path.name.endswith(s)), None)
                sid = path.name[:-len(suffix)] if suffix else ""
                matches = path.is_file()
            if matches and c.UUID_RE.fullmatch(sid):
                found.setdefault(sid, []).append(path)
    return found


def _path_residue(key: str, sid: str | None, path: Path, root: Path,
                  category: str = "satellite", report_only: bool = False) -> dict:
    target = residue.path_target(path)
    target["root"] = str(root)
    return residue.make(key, sid, category, str(path), c.dir_size(path), True,
                        target, report_only=report_only)


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _prune(key: str, root: Path, mode: str, result: dict) -> None:
    # 只收当前注入 root 中的目录，绝不能因测试 home 不同而访问真实 HOME。
    roots = [p for p in agent_delete.prune_roots().get(key, [])
             if c.path_within(p, root) and _plain_path(p, root)]
    # 未选择删除的会话（含空子目录）、非白名单目录都保持原样。
    keep_paths = []
    for parent in roots:
        if parent.is_dir():
            for cur, dirs, _ in os.walk(parent, followlinks=False):
                keep_paths.extend(Path(cur) / name for name in dirs)
    size = agent_delete.prune_empty_dirs(roots, mode, result["removed"], keep_paths=keep_paths)
    result["freed"] += size
    if mode == "trash":
        result["trashed_bytes"] += size


def _live_sources(root: Path) -> tuple[list[tuple[str, bytes]], list[dict]]:
    records = []
    rows = []
    sources = 0
    pb = root / "agyhub_summaries_proto.pb"
    if pb.exists() or pb.is_symlink():
        sources += 1
        if not _plain_path(pb, root):
            raise ValueError("索引路径不可读")
        records = agyhub_summaries.strict_records(pb.read_bytes())
    db = root / "conversation_summaries.db"
    if db.exists() or db.is_symlink():
        sources += 1
        rows = _summary_rows(root)
    if not sources and root.exists():
        raise ValueError("缺少会话存活索引")
    return records, rows


def _live_ids(root: Path) -> set[str]:
    records, rows = _live_sources(root)
    return {sid for sid, _ in records} | {row["conversation_id"] for row in rows}


def _epoch(value) -> int:
    """数据库时间列可能是 ISO 字符串或秒 / 毫秒数值，统一成秒；零值与纪元前一律当 0。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        try:
            number = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            return 0
    while number > 100_000_000_000:
        number /= 1000
    return int(number) if number > 0 else 0


def _created(raw: bytes) -> int:
    """侧栏索引条目的创建时间在 1.2.7.1；最后修改时间 1.2.3.1 对从未发过消息的会话不存在。"""
    def sub(buf, fn):
        return agyhub_summaries._sub(buf, fn) if isinstance(buf, (bytes, bytearray)) else None
    seconds = sub(sub(sub(sub(raw, 1), 2), 7), 1)
    return seconds if isinstance(seconds, int) and seconds > 0 else 0


def _row_workspace(row: dict | None) -> str:
    try:
        uris = json.loads((row or {}).get("workspace_uris") or "[]")
    except (TypeError, ValueError):
        return ""
    if not isinstance(uris, list) or not uris or not isinstance(uris[0], str):
        return ""
    return agyhub_summaries._decode_workspace(uris[0]) or ""


def _live_sessions(records: list, rows: list[dict], files: dict[str, list[Path]],
                   own: set[str], root: Path) -> list[dict]:
    """提取存活会话元数据，供统计与无头会话清理使用。"""
    from agents_agy_cli import _path_latest_mtime

    by_id = {row["conversation_id"]: row for row in rows}
    raws = dict(records)
    out = []
    for sid in own:
        row, raw = by_id.get(sid), raws.get(sid)
        meta = (agyhub_summaries._entry_meta(agyhub_summaries._sub(raw, 1) or b"")
                if raw is not None else {"title": None, "mtime": None, "workspace": None})
        parent = (row or {}).get("parent_conversation_id")
        steps = (row or {}).get("step_count")
        created = _created(raw) if raw is not None else 0
        title = (meta["title"] or (row or {}).get("title")
                 or c.snippet_from_text((row or {}).get("preview") or "") or "(无标题会话)")
        if parent:
            prefix = "子 Agent · "
        elif raw is None:
            prefix = "仅数据库 · "
        elif steps == 0:
            prefix = "空会话 · "
        else:
            prefix = ""
        ws = meta["workspace"] or _row_workspace(row)
        out.append({
            "id": sid,
            "title": prefix + title,
            "cwd": ws,
            "mtime": max(meta["mtime"] or 0, _epoch((row or {}).get("last_modified_time")),
                         created, *(int(_path_latest_mtime(p, root)) for p in files.get(sid, []))),
            "size": (sum(c.dir_size(p) for p in files.get(sid, []))
                     + (len(raw) if raw is not None else 0)
                     + len((row or {}).get("raw_summary") or b"")),
            "project_id": ws or "(no-workspace)",
            "steps": steps,
            "source": ("CLI/ACP" if row.get("source") == CLI_SOURCE else "App") if row else "索引",
            "created": created,
        })
    # 最近更新的在前；没有时间信息的（空会话）垫底
    out.sort(key=lambda s: (s["mtime"] <= 0, -s["mtime"], s["title"]))
    return out


def _orphan_ids(rows: list[dict], live: set[str]) -> set[str]:
    parents = {}
    for row in rows:
        parent = row.get("parent_conversation_id")
        if parent is None or parent == "":
            continue
        if not isinstance(parent, str) or not c.UUID_RE.fullmatch(parent):
            raise ValueError("未知父会话主键格式")
        parents[row["conversation_id"]] = parent
    orphans = set()
    while True:
        available = live - orphans
        missing = {sid for sid, parent in parents.items() if parent not in available}
        if missing == orphans:
            return orphans
        orphans = missing


def peer_live_ids(home: Path, peer: str) -> set[str]:
    """App 与 CLI 会互相引用对方的会话（App 侧栏会显示 agy 建的会话），判残留时两端的
    存活集合都要算上。peer 数据目录不存在返回空集；存在但读不了抛错（调用方按读不到处理）。"""
    root = Path(home) / ".gemini" / peer
    if peer == "antigravity":
        # CLI 保守保留 App 原始引用，避免 App 的父子关系变化误删 CLI 卫星文件。
        return _live_ids(root) if root.exists() else set()
    db = root / "conversation_summaries.db"
    return {row["conversation_id"] for row in _summary_rows(root)} if db.exists() else set()


def collect(home: Path = residue.HOME) -> dict:
    home = Path(home)
    root = home / ".gemini" / "antigravity"
    result = residue.empty_collect()
    try:
        records, rows = _live_sources(root)
        own = {sid for sid, _ in records} | {row["conversation_id"] for row in rows}
        files = _satellites(root)
        peer = peer_live_ids(home, "antigravity-cli")
        live = own | peer
        orphans = _orphan_ids(rows, live)
        own -= orphans
        live -= orphans
        sessions = _live_sessions(records, rows, files, own, root)
    except (OSError, ValueError, sqlite3.Error):
        return residue.empty_collect(read_ok=False)
    result["live_count"] = len(own)
    result["live_size"] = sum(c.dir_size(p) for sid in own for p in files.get(sid, []))
    parents = {row["conversation_id"]: row["parent_conversation_id"] for row in rows
               if row["conversation_id"] in own and row.get("parent_conversation_id")}
    headless = {row["conversation_id"] for row in rows if row.get("source") == CLI_SOURCE} & own
    counts = (("App 主会话", len(own - headless - parents.keys())),
              ("子 Agent", len(parents.keys() - headless)), ("无头 CLI", len(headless)))
    result["live_breakdown"] = [{"label": label, "count": count} for label, count in counts if count]
    # CLI 可以在独立目录和 App 目录各有副本。保留非 CLI 会话及其父会话。
    protected = own - headless
    pending = list(protected)
    while pending:
        parent = parents.get(pending.pop())
        if parent and parent not in protected:
            protected.add(parent)
            pending.append(parent)

    by_id = {session["id"]: session for session in sessions}
    if headless & peer:
        peer_root = root.with_name("antigravity-cli")
        try:
            peer_rows = [row for row in _summary_rows(peer_root) if row["conversation_id"] in headless]
            peer_sessions = _live_sessions([], peer_rows, _satellites(peer_root), headless & peer, peer_root)
        except (OSError, ValueError, sqlite3.Error):
            return residue.empty_collect(read_ok=False)
        for session in peer_sessions:
            own_session = by_id[session["id"]]
            own_session["mtime"] = max(own_session["mtime"], session["mtime"])
    eligible = headless - protected
    # 后代随可删除的父会话一起处理。任意后代近期写入都会推迟整棵树。
    for sid in eligible:
        parent = parents.get(sid)
        seen = {sid}
        while parent in eligible and parent not in seen:
            seen.add(parent)
            parent = parents.get(parent)
        if parent in seen or len(seen) == 1:
            continue
        root_sid = next(ancestor for ancestor in seen if parents.get(ancestor) not in eligible)
        root_session = by_id[root_sid]
        root_session["mtime"] = max(root_session["mtime"], by_id[sid]["mtime"])
        root_session["size"] += by_id[sid]["size"]
        root_session["session_count"] = root_session.get("session_count", 1) + 1
    result["cli_sessions"] = [session for session in sessions if session["id"] in eligible
                              and parents.get(session["id"]) not in eligible]
    sizes = {}
    for sid, raw in records:
        sizes[sid] = sizes.get(sid, 0) + len(raw)
    pb = root / "agyhub_summaries_proto.pb"
    db = root / "conversation_summaries.db"
    for sid in sorted(orphans):
        if sid in sizes:
            result["residues"].append(residue.make(
                KEY, sid, "index", f"{pb} › {sid}", sizes[sid], False,
                {"kind": "orphan_index", "path": str(pb), "root": str(root)}))
        result["residues"].append(residue.make(
            KEY, sid, "db_row", f"{db} › conversation_summaries", 0, False,
            {"kind": "orphan_summary", "path": str(db), "root": str(root)}))
    for sid, paths in files.items():
        if sid not in live:
            result["residues"].extend(_path_residue(KEY, sid, p, root) for p in paths)

    storage = home / "Library/Application Support/Antigravity/app_storage.json"
    deleted = set(files) - live
    if storage.is_file() and _plain_path(storage, home):
        try:
            obj = json.loads(storage.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                for key, value in obj.items():
                    sid = key.removeprefix(LAYOUT_PREFIX)
                    if key.startswith(LAYOUT_PREFIX) and c.UUID_RE.fullmatch(sid) and sid not in live:
                        deleted.add(sid)
                        result["residues"].append(residue.make(
                            KEY, sid, "ui_state", f"{storage} › {key}",
                            len(json.dumps({key: value}, ensure_ascii=False).encode("utf-8")),
                            False, {"kind": "layout_key", "path": str(storage),
                                    "key": key, "root": str(root)}))
        except (OSError, ValueError):
            pass

    events = root / "sidecar_data/swarm/swarm_board/events"
    if events.is_dir() and _plain_path(events, root):
        for path in sorted(events.glob("*.json")):
            if not path.is_file() or not _plain_path(path, root):
                continue
            try:
                text = path.read_text(encoding="utf-8")
                obj = json.loads(text)
            except (OSError, ValueError):
                continue
            if not isinstance(obj, dict) or "payload" not in obj:
                continue
            # 只把在孤儿文件 / 布局键中确认已删的 id 当证据，不猜事件中的任意 UUID。
            matched = sorted(sid for sid in deleted if sid in text)
            if matched and not any(sid in text for sid in live):
                result["residues"].append(_path_residue(
                    KEY, matched[0], path, root, "log", report_only=True))
    return result


def _recheck_residues(items: list[dict], result: dict) -> list[dict]:
    roots = {Path(item["target"]["root"]) for item in items if not item.get("report_only")}
    states = {root: collect(root.parent.parent) for root in roots}
    current = {root: {item["rid"] for item in state["residues"] if not item.get("report_only")}
               for root, state in states.items()}
    kept = []
    for item in items:
        if item.get("report_only"):
            continue
        root = Path(item["target"]["root"])
        if not states[root]["read_ok"]:
            result["failed"].append({"rid": item["rid"], "error": "无法复核存活会话"})
        elif item["rid"] in current[root]:
            kept.append(item)
    return kept


def _clean_orphans(items: list[dict], result: dict) -> None:
    from agents_agy_cli import _delete_rows

    grouped: dict[Path, list[dict]] = {}
    for item in items:
        if item["target"].get("kind") in ("orphan_index", "orphan_summary"):
            grouped.setdefault(Path(item["target"]["path"]), []).append(item)
    for path, entries in grouped.items():
        try:
            if not _plain_path(path, Path(entries[0]["target"]["root"])):
                raise ValueError("索引路径不可安全访问")
            if entries[0]["target"]["kind"] == "orphan_index":
                original = path.read_bytes()
                updated, removed = agyhub_summaries.validated_remove_entries(
                    original, {item["session_id"] for item in entries})
                if removed:
                    if path.read_bytes() != original:
                        raise ValueError("会话索引已变化")
                    _write_bytes_atomic(path, updated)
                    result["freed"] += len(original) - len(updated)
                    result["cleaned"] += len(removed)
                    result["hard_deleted"] += len(removed)
            else:
                for item in entries:
                    try:
                        _delete_rows(path, item["session_id"], result)
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        result["failed"].append({"rid": item["rid"], "error": type(exc).__name__})
        except (OSError, ValueError, sqlite3.Error) as exc:
            result["failed"].extend({"rid": item["rid"], "error": type(exc).__name__} for item in entries)


def clean(residues: list[dict], mode: str = "rm") -> dict:
    agent_registry.require_closed(KEY)
    if mode not in ("trash", "rm"):
        raise ValueError("未知清理模式")
    result = residue.make_result()
    residues = _recheck_residues(residues, result)
    rest = residue.clean_path_residues(residues, mode, result)
    _clean_orphans(rest, result)
    grouped: dict[Path, list[dict]] = {}
    for item in rest:
        if item["target"].get("kind") == "layout_key":
            grouped.setdefault(Path(item["target"]["path"]), []).append(item)
    for path, items in grouped.items():
        try:
            original = path.read_text(encoding="utf-8")
            obj = json.loads(original)
            if not isinstance(obj, dict):
                raise ValueError("未知布局缓存结构")
            keys = {item["target"]["key"] for item in items} & obj.keys()
            if keys:
                for key in keys:
                    del obj[key]
                size = c.write_json_atomic(path, obj, like_text=original)
                result["freed"] += max(0, len(original.encode("utf-8")) - size)
                result["cleaned"] += len(keys)
                result["hard_deleted"] += len(keys)
        except (OSError, ValueError) as exc:
            result["failed"].extend({"rid": item["rid"], "error": type(exc).__name__}
                                    for item in items)
    roots = {Path(item["target"]["root"]) for item in residues if not item.get("report_only")}
    for root in roots:
        _prune(KEY, root, mode, result)
    return result


def delete_cli_session(session_id: str, mode: str = "rm", *, home: Path | None = None) -> dict:
    """删除无头 CLI 会话及同样明确标记为 CLI 的后代，先复核索引和活跃时间。"""
    agent_registry.require_closed(KEY)
    if mode not in ("trash", "rm"):
        raise ValueError("未知清理模式")
    base = Path(home) if home is not None else residue.HOME
    root = base / ".gemini" / "antigravity"
    state = collect(base)
    session = next((s for s in state["cli_sessions"] if s["id"] == session_id), None)
    if not state["read_ok"] or session is None:
        raise ValueError("会话不在当前可删除集合中")
    if time.time() - session["mtime"] <= c.LIVE_WINDOW_MS / 1000:
        raise ValueError("会话在 10 分钟内有更新，请稍后重试")
    targets, todo, order = {session_id}, [session_id], []
    rows = _summary_rows(root)
    cli_ids = {row["conversation_id"] for row in rows if row.get("source") == CLI_SOURCE}
    if session_id not in cli_ids:
        raise ValueError("会话来源已变化，请重新扫描")
    while todo:
        parent = todo.pop()
        order.append(parent)
        children = {row["conversation_id"] for row in rows
                    if row.get("parent_conversation_id") == parent} - targets
        if not children <= cli_ids:
            raise ValueError("发现受保护的子会话，请重新扫描")
        targets |= children
        todo.extend(sorted(children))
    from agents_agy_cli import _database_plan, _delete_rows, _require_inactive

    for sid in targets:
        _require_inactive(root, sid)
    db = root / "conversation_summaries.db"
    con = c.ro_connect(db)
    if con is None:
        raise ValueError("无法读取会话索引")
    try:
        _database_plan(con)
    finally:
        con.close()

    result = residue.make_result()
    files = _satellites(root)
    items = [_path_residue(KEY, sid, p, root) for sid in sorted(targets) for p in files.get(sid, [])]
    failures = len(result["failed"])
    residue.clean_path_residues(items, mode, result)
    if len(result["failed"]) > failures:
        return result  # 文件未删完时保留存活索引，允许修复后重试

    pb = root / "agyhub_summaries_proto.pb"
    try:
        if pb.exists() or pb.is_symlink():
            if not _plain_path(pb, root):
                raise ValueError("索引路径不可读")
            original = pb.read_bytes()
            updated, removed = agyhub_summaries.validated_remove_entries(original, targets)
            if removed:
                if pb.read_bytes() != original:
                    raise ValueError("会话索引已变化")
                _write_bytes_atomic(pb, updated)
                result["freed"] += len(original) - len(updated)
                result["hard_deleted"] += len(removed)
                result["cleaned"] += len(removed)
    except (OSError, ValueError, IndexError) as exc:
        result["failed"].append({"rid": str(pb), "error": type(exc).__name__})
        return result

    try:
        for sid in reversed(order):
            _delete_rows(db, sid, result, expected_source=CLI_SOURCE)
    except (OSError, ValueError, sqlite3.Error) as exc:
        result["failed"].append({"rid": str(db), "error": type(exc).__name__})
        return result

    storage = base / "Library/Application Support/Antigravity/app_storage.json"
    if storage.is_file() and _plain_path(storage, base):
        try:
            original = storage.read_text(encoding="utf-8")
            obj = json.loads(original)
            if isinstance(obj, dict):
                keys = {LAYOUT_PREFIX + sid for sid in targets} & obj.keys()
                if keys:
                    for key in keys:
                        del obj[key]
                    size = c.write_json_atomic(storage, obj, like_text=original)
                    result["freed"] += max(0, len(original.encode("utf-8")) - size)
                    result["hard_deleted"] += len(keys)
                    result["cleaned"] += len(keys)
        except (OSError, ValueError) as exc:
            result["failed"].append({"rid": str(storage), "error": type(exc).__name__})
    _prune(KEY, root, mode, result)
    return result
