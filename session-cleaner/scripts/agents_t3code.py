#!/usr/bin/env python3
"""T3 Code（~/.t3/userdata）会话扫描与残留清理。

数据布局（2026-11 实测）：
- 权威库：~/.t3/userdata/statev2.sqlite（WAL 模式）。
  - orchestration_v2_projection_threads：deleted_at IS NULL 为存活会话；删除会话后
    T3 会通过 thread-content.purge 清空正文和 FTS 索引，但仍保留软删除墓碑行、
    provider_session_runtime / projection_provider_threads / orchestration_events /
    command_receipts / effect_outbox 的历史记录。
- 内置隔离 Provider：~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp/
  下的 conversations/<uuid>.db(+wal/shm) 与 brain/<uuid>/，由
  orchestration_v2_projection_provider_threads 的 nativeThreadRef.nativeId 或旧版
  native-thread:<uuid> 关联存活集合。
- 逐会话日志与附件：~/.t3/userdata/logs/provider/events.<norm_tid>.log、
  ~/.t3/userdata/attachments/<norm_tid>-*（thread_id 中的 ':' 会替换为 '-'）。
- 全局轮转日志：~/.t3/userdata/logs/*.ndjson.<数字>（只清已轮转的旧文件，不动当前日志）。
- 记忆与配置：settings.json / keybindings.json / secrets/ / providers/*/config/ /
  providers/*/AGENTS.md —— 删除链路永不进入。

运行门禁：T3 Code 运行时持有 statev2.sqlite WAL 和内置 Provider 进程，清理前必须退出。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import agent_common as c
import agent_registry
import residue

KEY = "t3code"
ROOT = c.HOME / ".t3" / "userdata"

# statev2.sqlite 中需要清理已删会话墓碑/孤儿行的白名单表：
# (表名, 关联 thread_id 的列名, 附加过滤条件或 None)
DB_TABLES: tuple[tuple[str, str, str | None], ...] = (
    # 先删正文和 turn_items，让 SQLite 触发器维护 FTS 和计数，再清剩余计数及墓碑。
    ("orchestration_v2_projection_messages", "thread_id", None),
    ("orchestration_v2_projection_turn_items", "thread_id", None),
    ("orchestration_v2_projection_runs", "thread_id", None),
    ("orchestration_v2_projection_turn_item_counts", "thread_id", None),
    ("orchestration_v2_projection_thread_item_counts", "thread_id", None),
    ("orchestration_v2_turn_item_positions", "thread_id", None),
    ("orchestration_v2_projection_checkpoints", "thread_id", None),
    ("orchestration_v2_projection_checkpoint_scopes", "thread_id", None),
    ("orchestration_v2_projection_context_handoffs", "thread_id", None),
    ("orchestration_v2_projection_nodes", "thread_id", None),
    ("orchestration_v2_projection_plans", "thread_id", None),
    ("orchestration_v2_projection_provider_session_bindings", "thread_id", None),
    ("orchestration_v2_projection_provider_sessions", "thread_id", None),
    ("orchestration_v2_projection_provider_turns", "thread_id", None),
    ("orchestration_v2_projection_run_attempts", "thread_id", None),
    ("orchestration_v2_projection_runtime_requests", "thread_id", None),
    ("orchestration_v2_projection_subagents", "thread_id", None),
    ("provider_session_runtime", "thread_id", None),
    ("orchestration_v2_projection_provider_threads", "thread_id", None),
    ("orchestration_events", "stream_id", "aggregate_kind = 'thread'"),
    ("orchestration_command_receipts", "aggregate_id", "aggregate_kind = 'thread'"),
    ("orchestration_v2_effect_outbox", "thread_id", None),
    ("orchestration_v2_projection_threads", "thread_id",
     "deleted_at IS NOT NULL OR is_orphan_subagent(thread_id)"),
)

_NATIVE_AG_RE = re.compile(
    r"native-thread:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.I,
)
_PROVIDER_LOG_RE = re.compile(r"^events\.(.+)\.log$")
_ROTATED_TRACE_RE = re.compile(r"^.+\.ndjson\.\d+$")
_AG_DB_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.db(?:-(?:wal|shm|journal))?$",
    re.I,
)
_AG_SIDE_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\..+)?$",
    re.I,
)

# 同进程 collect -> clean 的存活快照校验，拒绝清理前并发变化
_snapshots: dict[str, set[str]] = {}


def _safe_path(path: Path, root: Path) -> bool:
    """不沿 Agent 数据目录中的符号链接读写外部内容。"""
    try:
        rel = path.relative_to(root)
        cur = root
        if cur.is_symlink():
            return False
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        return True
    except ValueError:
        return False


def _parse_iso_ts(val: str | None) -> int:
    if not val or not isinstance(val, str):
        return 0
    try:
        return int(datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _norm_tid(tid: str) -> str:
    return tid.replace(":", "-")


def _table_columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in con.execute(f'PRAGMA table_info("{table}")')]


def _live_antigravity_ids(con: sqlite3.Connection, live_threads: dict) -> set[str] | None:
    table = "orchestration_v2_projection_provider_threads"
    columns = _table_columns(con, table)
    if not {"thread_id", "provider", "provider_thread_id"} <= set(columns):
        return None
    has_payload = "payload_json" in columns
    payload_col = "payload_json" if has_payload else "NULL"
    ids = set()
    for tid, ptid, raw in con.execute(
        f"SELECT thread_id, provider_thread_id, {payload_col} FROM {table} "
        "WHERE provider = 'antigravity'"
    ):
        if tid not in live_threads:
            continue
        legacy = _NATIVE_AG_RE.search(ptid) if isinstance(ptid, str) else None
        native_id = ptid if isinstance(ptid, str) and c.UUID_RE.fullmatch(ptid) else None
        payload_id = None
        if has_payload:
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                return None
            if not isinstance(payload, dict):
                return None
            ref = payload.get("nativeThreadRef")
            if isinstance(ref, dict):
                value = ref.get("nativeId")
                if isinstance(value, str) and c.UUID_RE.fullmatch(value):
                    payload_id = value
        if payload_id:
            ids.add(payload_id.lower())
        if native_id:
            ids.add(native_id.lower())
        if legacy:
            ids.add(legacy[1].lower())
        if not payload_id and not native_id and not legacy:
            # 占位 ID 无法归属时，不能证明任何 ACP 文件是孤儿。
            return None
    return ids


def _orphan_subagents(con: sqlite3.Connection, live_threads: dict[str, dict]) -> set[str]:
    table = "orchestration_v2_projection_subagents"
    children = {tid for tid in live_threads if tid.startswith("thread:subagent:")}
    if not children:
        return set()
    if not {"thread_id", "child_thread_id"} <= set(_table_columns(con, table)):
        # 未知旧版结构不足以确认孤儿。
        return set()
    by_parent: dict[str, set[str]] = {}
    for parent, child in con.execute(f"SELECT thread_id, child_thread_id FROM {table}"):
        if child in children:
            by_parent.setdefault(parent, set()).add(child)
    pending = list(live_threads.keys() - children)
    while pending:
        descendants = by_parent.get(pending.pop(), set()) & children
        children.difference_update(descendants)
        pending.extend(descendants)
    return children


def _read_state(root: Path) -> dict | None:
    """只读 statev2.sqlite，返回存活/已删会话与内置 Antigravity 存活 UUID 集合。

    返回 None 表示数据库不可读或核心表结构缺失（触发 read_ok=False）。
    """
    db = root / "statev2.sqlite"
    if not _safe_path(db, root) or not db.is_file():
        return None
    try:
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN")
        if not c.table_exists(con, "orchestration_v2_projection_threads"):
            return None
        tcols = set(_table_columns(con, "orchestration_v2_projection_threads"))
        if not {"thread_id", "deleted_at"} <= tcols:
            return None

        sel_cols = [col for col in (
            "thread_id", "project_id", "title", "deleted_at",
            "archived_at", "created_at", "updated_at",
        ) if col in tcols]
        rows = [dict(r) for r in con.execute(
            f"SELECT {', '.join(sel_cols)} FROM orchestration_v2_projection_threads"
        )]

        live_threads: dict[str, dict] = {}
        deleted_threads: set[str] = set()
        for r in rows:
            tid = r.get("thread_id")
            if not isinstance(tid, str) or not tid:
                continue
            if r.get("deleted_at") is not None:
                deleted_threads.add(tid)
            else:
                live_threads[tid] = r

        orphans = {tid: live_threads.pop(tid) for tid in _orphan_subagents(con, live_threads)}

        projects: dict[str, dict] = {}
        if c.table_exists(con, "projection_projects"):
            pcols = set(_table_columns(con, "projection_projects"))
            if {"project_id", "workspace_root"} <= pcols:
                psel = [col for col in ("project_id", "title", "workspace_root", "deleted_at")
                        if col in pcols]
                for r in con.execute(f"SELECT {', '.join(psel)} FROM projection_projects"):
                    d = dict(r)
                    projects[d["project_id"]] = d

        return {
            "db": db,
            "live_threads": live_threads,
            "deleted_threads": deleted_threads,
            "orphans": orphans,
            "projects": projects,
            "live_ag_ids": _live_antigravity_ids(con, live_threads),
        }
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _db_residue_rows(db: Path, live_ids: set[str], orphans: dict) -> list[tuple[str, str, str, int]]:
    """返回 [(table, id_col, session_id, est_bytes), ...]。"""
    con = c.ro_connect(db)
    if con is None:
        return []
    found: list[tuple[str, str, str, int]] = []
    try:
        con.create_function("is_orphan_subagent", 1, orphans.__contains__)
        for table, id_col, extra_where in DB_TABLES:
            if not c.table_exists(con, table):
                continue
            cols = _table_columns(con, table)
            if id_col not in cols:
                continue
            if extra_where and "deleted_at" in extra_where and "deleted_at" not in cols:
                continue
            if extra_where and "aggregate_kind" in extra_where and "aggregate_kind" not in cols:
                continue
            sizes = residue.sqlite_row_size(cols)
            where = (f'"{id_col}" NOT IN (SELECT thread_id FROM orchestration_v2_projection_threads '
                     "WHERE deleted_at IS NULL AND thread_id IS NOT NULL AND NOT is_orphan_subagent(thread_id))")
            if extra_where:
                where = f"{where} AND ({extra_where})"
            where += _live_reference_filter(con, table, cols)
            q = f'SELECT "{id_col}", sum({sizes}) FROM "{table}" WHERE {where} GROUP BY "{id_col}"'
            for tid, sz in con.execute(q):
                if isinstance(tid, str) and tid and tid not in live_ids:
                    found.append((table, id_col, tid, int(sz or 0)))
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return found


def _live_reference_filter(con: sqlite3.Connection, table: str, columns: list[str]) -> str:
    if table == "orchestration_v2_projection_runs" and "run_id" in columns:
        items = "orchestration_v2_projection_turn_items"
        if {"run_id", "thread_id"} <= set(_table_columns(con, items)):
            # runs 的删除触发器会按 run_id 更新 turn_items 所属线程的计数。
            return (
                f" AND NOT EXISTS (SELECT 1 FROM {items} i "
                "JOIN orchestration_v2_projection_threads live ON live.thread_id = i.thread_id "
                f'WHERE live.deleted_at IS NULL AND NOT is_orphan_subagent(live.thread_id) AND i.run_id = "{table}".run_id)'
            )
    if table == "orchestration_v2_projection_subagents" and "child_thread_id" in columns:
        return (
            " AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_threads live "
            f'WHERE live.deleted_at IS NULL AND NOT is_orphan_subagent(live.thread_id) AND live.thread_id = "{table}".child_thread_id)'
        )
    return ""


def _antigravity_acp_roots(root: Path) -> list[Path]:
    base = root / "providers" / "antigravity"
    if not _safe_path(base, root) or not base.is_dir():
        return []
    out = []
    try:
        for entry in sorted(base.iterdir()):
            acp = entry / "antigravity-acp"
            if not entry.is_symlink() and _safe_path(acp, root) and acp.is_dir():
                out.append(acp)
    except OSError:
        return []
    return out


def _scan_ag_acp_residues(root: Path, live_ag_ids: set[str], home: Path) -> list[dict]:
    """扫描 T3 内置隔离 Antigravity 目录下的孤儿会话文件。"""
    items: list[dict] = []
    for acp in _antigravity_acp_roots(root):
        rel_acp = acp.relative_to(root).as_posix()

        # conversations/<uuid>.db (+ -wal / -shm / -journal)
        conv_dir = acp / "conversations"
        if _safe_path(conv_dir, root) and conv_dir.is_dir():
            for f in sorted(conv_dir.iterdir()):
                if f.is_symlink() or not f.is_file():
                    continue
                m = _AG_DB_RE.match(f.name)
                if not m:
                    continue
                uid = m.group(1).lower()
                if uid not in live_ag_ids:
                    items.append(residue.make(
                        KEY, uid, "satellite", f"{rel_acp}/conversations/{f.name}",
                        c.dir_size(f), True,
                        {"kind": "path", "path": str(f), "home": str(home)},
                    ))

        # brain/<uuid>/
        brain_dir = acp / "brain"
        if _safe_path(brain_dir, root) and brain_dir.is_dir():
            for d in sorted(brain_dir.iterdir()):
                if d.is_symlink() or not d.is_dir():
                    continue
                if c.UUID_RE.match(d.name) and d.name.lower() not in live_ag_ids:
                    items.append(residue.make(
                        KEY, d.name.lower(), "satellite", f"{rel_acp}/brain/{d.name}",
                        c.dir_size(d), True,
                        {"kind": "path", "path": str(d), "home": str(home)},
                    ))

        # annotations/<uuid>* 与 implicit/<uuid>*
        for sub in ("annotations", "implicit"):
            sub_dir = acp / sub
            if not (_safe_path(sub_dir, root) and sub_dir.is_dir()):
                continue
            for p in sorted(sub_dir.iterdir()):
                if p.is_symlink():
                    continue
                m = _AG_SIDE_RE.match(p.name)
                if m and m.group(1).lower() not in live_ag_ids:
                    items.append(residue.make(
                        KEY, m.group(1).lower(), "satellite", f"{rel_acp}/{sub}/{p.name}",
                        c.dir_size(p), True,
                        {"kind": "path", "path": str(p), "home": str(home)},
                    ))
    return items


def _scan_file_residues(root: Path, live_ids: set[str], deleted_ids: set[str],
                        home: Path) -> list[dict]:
    items: list[dict] = []
    live_norms = {_norm_tid(t) for t in live_ids}
    deleted_norms = {_norm_tid(t): t for t in deleted_ids}

    # 1. logs/provider/events.<norm_tid>.log
    prov_logs = root / "logs" / "provider"
    if _safe_path(prov_logs, root) and prov_logs.is_dir():
        for f in sorted(prov_logs.iterdir()):
            if f.is_symlink() or not f.is_file():
                continue
            m = _PROVIDER_LOG_RE.match(f.name)
            if not m:
                continue
            norm = m.group(1)
            if norm not in live_norms:
                sid = deleted_norms.get(norm, norm)
                items.append(residue.make(
                    KEY, sid, "log", f"logs/provider/{f.name}",
                    c.dir_size(f), True,
                    {"kind": "path", "path": str(f), "home": str(home)},
                ))

    # 2. attachments/<norm_tid>-*（只清明确属于已删会话的附件，避免误伤其他格式文件）
    att_dir = root / "attachments"
    if _safe_path(att_dir, root) and att_dir.is_dir():
        for f in sorted(att_dir.iterdir()):
            if f.is_symlink() or not f.is_file():
                continue
            if any(f.name.startswith(norm + "-") for norm in live_norms):
                continue
            matched_sid = None
            for norm, orig in deleted_norms.items():
                if f.name.startswith(norm + "-"):
                    matched_sid = orig
                    break
            if matched_sid:
                items.append(residue.make(
                    KEY, matched_sid, "satellite", f"attachments/{f.name}",
                    c.dir_size(f), True,
                    {"kind": "path", "path": str(f), "home": str(home)},
                ))

    # 3. 已轮转的全局 trace 日志（*.ndjson.<数字>，不动当前活跃的 .ndjson）
    logs_dir = root / "logs"
    if _safe_path(logs_dir, root) and logs_dir.is_dir():
        for f in sorted(logs_dir.iterdir()):
            if f.is_symlink() or not f.is_file():
                continue
            if _ROTATED_TRACE_RE.match(f.name):
                items.append(residue.make(
                    KEY, None, "log", f"logs/{f.name}",
                    c.dir_size(f), True,
                    {"kind": "path", "path": str(f), "home": str(home)},
                ))

    return items


def _live_size(root: Path, live_ids: set[str], live_ag_ids: set[str] | None) -> int:
    total = 0
    for name in ("statev2.sqlite", "statev2.sqlite-wal", "statev2.sqlite-shm"):
        p = root / name
        if p.is_file():
            total += c.dir_size(p)
    live_norms = {_norm_tid(t) for t in live_ids}
    for sub in ("logs/provider", "attachments"):
        d = root / sub
        if not d.is_dir():
            continue
        for f in d.iterdir():
            if not f.is_file() or f.is_symlink():
                continue
            if sub == "logs/provider":
                m = _PROVIDER_LOG_RE.match(f.name)
                if m and m.group(1) in live_norms:
                    total += c.dir_size(f)
            else:
                if any(f.name.startswith(n + "-") for n in live_norms):
                    total += c.dir_size(f)
    if live_ag_ids:
        for acp in _antigravity_acp_roots(root):
            conv = acp / "conversations"
            if conv.is_dir():
                for f in conv.iterdir():
                    m = _AG_DB_RE.match(f.name)
                    if m and m.group(1).lower() in live_ag_ids:
                        total += c.dir_size(f)
            brain = acp / "brain"
            if brain.is_dir():
                for uid in live_ag_ids:
                    d = brain / uid
                    if d.is_dir() and not d.is_symlink():
                        total += c.dir_size(d)
    return total


def _live_breakdown(live_threads: dict[str, dict]) -> list[dict]:
    counts = dict.fromkeys(("原生会话", "存活子代理", "导入会话", "已归档"), 0)
    for tid, row in live_threads.items():
        if row.get("archived_at"):
            counts["已归档"] += 1
        elif tid.startswith("thread:subagent:"):
            counts["存活子代理"] += 1
        elif tid.startswith("import:"):
            counts["导入会话"] += 1
        else:
            counts["原生会话"] += 1
    return [{"label": k, "count": v} for k, v in counts.items() if v > 0]


def collect(home: Path = c.HOME) -> dict:
    """v2 残留 collector：只读扫描本机 T3 Code 数据库墓碑、孤儿子代理、卫星文件、日志与附件。"""
    root = home / ".t3" / "userdata"
    if not root.exists():
        return residue.empty_collect()
    state = _read_state(root)
    if state is None:
        return residue.empty_collect(read_ok=False)

    live_threads = state["live_threads"]
    live_ids = set(live_threads)
    orphans = state["orphans"]
    deleted_ids = state["deleted_threads"] | orphans.keys()
    live_ag_ids = state["live_ag_ids"]
    _snapshots[str(home)] = set(live_ids)

    items: list[dict] = []
    db = state["db"]
    for table, id_col, tid, sz in _db_residue_rows(db, live_ids, orphans):
        items.append(residue.make(
            KEY, tid, "db_row", f"statev2.sqlite › {table}", sz, False,
            {"kind": "t3_db", "path": str(db), "table": table, "id_col": id_col, "home": str(home)},
        ))
    if live_ag_ids is not None:
        items.extend(_scan_ag_acp_residues(root, live_ag_ids, home))
    items.extend(_scan_file_residues(root, live_ids, deleted_ids, home))
    for item in items:
        if item["session_id"] in orphans:
            item["title"] = orphans[item["session_id"]].get("title")

    return {
        "read_ok": True,
        "live_count": len(live_ids),
        "live_size": _live_size(root, live_ids, live_ag_ids),
        "live_breakdown": _live_breakdown(live_threads),
        "residues": items,
        "cli_sessions": [],
    }


def _check_live_unchanged(root: Path, expected: set[str]) -> dict:
    state = _read_state(root)
    if state is None:
        raise ValueError("T3 Code 存活集合不可读")
    if set(state["live_threads"]) != expected:
        raise ValueError("T3 Code 会话列表在扫描后已变化，请重新扫描后再清理")
    return state


def _clean_db(db: Path, items: list[dict], root: Path, live: set[str], result: dict) -> None:
    allowed = {t: (col, where) for t, col, where in DB_TABLES}
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        con.execute("BEGIN IMMEDIATE")
        state = _check_live_unchanged(root, live)
        con.create_function("is_orphan_subagent", 1, state["orphans"].__contains__)
        counts = []
        freed = 0
        order = {table: n for n, table in enumerate(allowed)}
        for item in sorted(items, key=lambda r: order.get(r["target"]["table"], -1)):
            table = item["target"]["table"]
            if table not in allowed:
                raise ValueError(f"未知 T3 Code 表：{table}")
            if item["session_id"] in live:
                continue
            id_col, extra_where = allowed[table]
            if not c.table_exists(con, table):
                counts.append(0)
                continue
            where = f'"{id_col}" = ?'
            if extra_where:
                where = f"{where} AND ({extra_where})"
            cols = _table_columns(con, table) if table in (
                "orchestration_v2_projection_runs", "orchestration_v2_projection_subagents"
            ) else []
            where += _live_reference_filter(con, table, cols)
            n, size = residue.delete_sqlite_rows(con, table, where, (item["session_id"],))
            counts.append(n)
            freed += size
        _check_live_unchanged(root, live)
        con.commit()
        result["cleaned"] += sum(n > 0 for n in counts)
        result["hard_deleted"] += sum(counts)
        result["freed"] += freed
    except BaseException:
        con.rollback()
        raise
    finally:
        # 回收膨胀的 WAL 文件（非关键步骤，失败不影响已提交的清理）
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        con.close()


def clean(residues: list[dict], mode: str = "rm") -> dict:
    """清理 T3 Code 残留。必须先退出 T3 Code；强制校验扫描后存活集合未变。"""
    agent_registry.require_closed(KEY)
    if mode not in ("trash", "rm"):
        raise ValueError("未知清理模式")
    result = residue.make_result()
    todo = [r for r in residues if not r.get("report_only")]
    if not todo:
        return result

    homes = {Path(r["target"]["home"]) for r in todo}
    states = {}
    for home in homes:
        live = _snapshots.get(str(home))
        if live is None:
            raise ValueError("请先重新扫描 T3 Code 残留")
        states[home] = _check_live_unchanged(home / ".t3" / "userdata", live)

    for home in sorted(homes):
        root = home / ".t3" / "userdata"
        live = _snapshots[str(home)]
        selected = []
        for r in todo:
            if Path(r["target"]["home"]) != home:
                continue
            path = Path(r["target"]["path"])
            if not _safe_path(path, root):
                raise ValueError("T3 Code 路径越界或包含符号链接")
            parts = path.relative_to(root).parts
            if parts[:2] == ("providers", "antigravity"):
                ids = states[home]["live_ag_ids"]
                if ids is None or r["session_id"] in ids:
                    continue
            if r["session_id"] is None or r["session_id"] not in live:
                selected.append(r)

        rest = residue.clean_path_residues(selected, mode, result)
        db_groups: dict[str, list[dict]] = {}
        for r in rest:
            t = r.get("target") or {}
            if t.get("kind") != "t3_db" or Path(t["path"]) != root / "statev2.sqlite":
                raise ValueError("未知 T3 Code 残留类型")
            db_groups.setdefault(t["path"], []).append(r)

        for db_path, items in db_groups.items():
            try:
                _clean_db(Path(db_path), items, root, live, result)
            except ValueError:
                raise
            except (OSError, sqlite3.Error) as err:
                result["failed"].extend(
                    {"rid": it["rid"], "error": type(err).__name__} for it in items
                )
    return result


def scan(root: Path = ROOT) -> dict:
    """扫描 T3 Code 存活会话（按项目分组）。"""
    note = (
        "T3 Code 自带会话删除会清空正文与搜索索引，但会在 statev2.sqlite 留下墓碑/运行时行，"
        "并在 logs/ 与 providers/antigravity/ 下留存日志或孤儿会话；清理残留前须退出 T3 Code。"
    )
    agent = c.new_agent(KEY, root, note=note)
    if not root.exists():
        agent["installed"] = False
        return c.finalize(agent)

    state = _read_state(root)
    if state is None:
        agent["note"] = "未能读取 statev2.sqlite（库被锁或结构不认识）"
        return c.finalize(agent)

    projects_map = state["projects"]
    by_proj: dict[str, list[dict]] = {}
    for tid, row in state["live_threads"].items():
        pid = row.get("project_id") or "(no-project)"
        mtime = _parse_iso_ts(row.get("updated_at") or row.get("created_at"))
        by_proj.setdefault(pid, []).append(
            c.session(tid, row.get("title") or tid, mtime, 0,
                      archived=bool(row.get("archived_at")))
        )

    for pid, sess_list in by_proj.items():
        pinfo = projects_map.get(pid) or {}
        real_path = pinfo.get("workspace_root") or ""
        label = pinfo.get("title") or (os.path.basename(real_path) if real_path else pid)
        orphan = bool(real_path) and not Path(real_path).exists()
        agent["projects"].append(c.project(pid, label, real_path, orphan, sess_list))

    return c.finalize(agent)
