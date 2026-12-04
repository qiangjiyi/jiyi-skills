#!/usr/bin/env python3
"""2026-11 Codex settings 库的白名单解析与剪除。

read_references() 只读，返回 scope/key/ids/sizes/titles 等结构信息，不返回提示词。
prune() 自己执行 require_closed 门禁；调用方无需替它保证 App 已退出。
只修改确证结构，非规范 JSON 逐 key 拒绝，BEGIN IMMEDIATE 内修改、复核后提交，不留备份。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import agent_common
import agent_registry
import residue

STATE_NAME = ".codex-global-state.sqlite"
ROW_PREFIXES = {
    "thread-reference-capability:": bool,
    "thread-tab-routes-v1:": dict,
    "thread-client-id-v1:local%3A": str,
}
LIST_KEYS = {"projectless-thread-ids", "pinned-thread-ids"}
# 不处理的 key（2026-11-27 实测）：electron-thread-read-state-v1 只存哈希身份，映射不回会话 id；
# draft-thread-identities-v1 是未发送新会话的草稿 id，本来就不在 threads 里，不算残留。


def is_thread_id(value: object) -> bool:
    return isinstance(value, str) and agent_common.UUID_RE.fullmatch(value) is not None


def _key_tid(key: str, value: object) -> str | None:
    return key if is_thread_id(key) else None


def _local_pair_tid(key: str, value: object) -> str | None:
    """thread-user-activity-times-v1 的键是 JSON 串 ["local","<thread id>"]。"""
    try:
        pair = json.loads(key)
    except (ValueError, TypeError):
        return None
    if isinstance(pair, list) and len(pair) == 2 and pair[0] == "local" and is_thread_id(pair[1]):
        return pair[1]
    return None


def _binding_tid(key: str, value: object) -> str | None:
    """client-thread-bindings-v1：client-new-thread:<客户端 id> → 会话 id。"""
    if key.startswith("client-new-thread:") and is_thread_id(value):
        return value
    return None


# dict 结构的 key → 从 (键, 值) 取会话 id 的规则；取不到的条目原样保留。
DICT_KEYS = {
    "thread-descriptions-v1": _key_tid,
    "heartbeat-thread-permissions-by-id": _key_tid,
    "thread-project-assignments": _key_tid,
    "thread-project-membership-host-ids": _key_tid,
    "prompt-history": _key_tid,
    "thread-user-activity-times-v1": _local_pair_tid,
    "client-thread-bindings-v1": _binding_tid,
}
DICT_PREFIXES = (
    "electron-owner-value:thread-projectless-output-directories:",
    "electron-owner-value:thread-workspace-root-hints:",
    "electron-owner-value:thread-writable-roots:",
)


def dumps(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def live_thread_ids(root: Path) -> set[str]:
    """权威集合读失败即抛错，绝不以空集合代替；空表本身是合法状态。"""
    con = agent_common.ro_connect(root / "state_5.sqlite")
    if con is None:
        raise ValueError("Codex 存活集合不可读")
    try:
        rows = con.execute("SELECT id FROM threads").fetchall()
        if any(not isinstance(row[0], str) or not row[0] for row in rows):
            raise ValueError("Codex 存活集合结构未知")
        return {row[0] for row in rows}
    finally:
        con.close()


SIDEBAR_KEYS = ("thread-project-assignments", "projectless-thread-ids", "pinned-thread-ids")


def sidebar_thread_ids(db_path: Path) -> set[str] | None:
    """App 侧栏能列出的会话（分到项目、无项目列表、置顶）。

    读不出、结构不认识或三个键都不在时返回 None，调用方按「全部可见」处理，宁可少列不误删。"""
    con = agent_common.ro_connect(db_path)
    if con is None:
        return None
    try:
        ids, seen = set(), False
        for _, key, raw in _settings(con):
            if key not in SIDEBAR_KEYS:
                continue
            seen = True
            value = json.loads(raw)
            # 结构和已确证的不一致就整体放弃，避免把侧栏会话误判成不可见。
            if not isinstance(value, dict if key == "thread-project-assignments" else list):
                return None
            ids |= {tid for tid in value if is_thread_id(tid)}
        return ids if seen else None
    except (sqlite3.Error, ValueError):
        return None
    finally:
        con.close()


def check_live(root: Path, expected: set[str]) -> None:
    try:
        current = live_thread_ids(root)
    except (OSError, sqlite3.Error):
        raise ValueError("Codex 存活集合不可读") from None
    if current != expected:
        raise ValueError("Codex 存活集合发生变化，已拒绝清理")


def _size(obj: object) -> int:
    # 只估体积：放行 NaN 等非规范值，是否可改由 prune 的规范性检查决定。
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _references(key: str, raw: str) -> tuple[str, object, dict[str, int], object] | None:
    """未知结构直接跳过。返回 (kind, value, {会话 id: 该会话占的字节}, dict 取 id 规则)。"""
    if not isinstance(key, str) or not isinstance(raw, str):
        return None
    prefix = next((p for p in ROW_PREFIXES if key.startswith(p)), None)
    rule = DICT_KEYS.get(key) or (_key_tid if any(
        key.startswith(p) and len(key) > len(p) for p in DICT_PREFIXES) else None)
    if not (prefix or rule or key in LIST_KEYS):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if prefix:
        tid = key[len(prefix):]
        if is_thread_id(tid) and type(value) is ROW_PREFIXES[prefix]:
            return "row", value, {tid: len(raw.encode("utf-8"))}, None
    elif rule and isinstance(value, dict):
        sizes = {}
        for k, v in value.items():
            tid = rule(k, v)
            if tid:
                sizes[tid] = sizes.get(tid, 0) + _size({k: v})
        return "dict", value, sizes, rule
    elif key in LIST_KEYS and isinstance(value, list):
        sizes = {}
        for item in value:
            if is_thread_id(item):
                sizes[item] = sizes.get(item, 0) + _size(item)
        return "list", value, sizes, None
    return None


def _settings(con: sqlite3.Connection) -> list:
    columns = {row[1] for row in con.execute("PRAGMA table_info(settings)")}
    if columns != {"scope", "key", "value"}:
        raise ValueError("Codex settings 结构未知")
    return con.execute("SELECT scope, key, value FROM settings").fetchall()


def read_references(db_path: Path) -> list[dict]:
    con = agent_common.ro_connect(db_path)
    if con is None:
        raise ValueError("Codex settings 不可读")
    try:
        found = []
        for scope, key, raw in _settings(con):
            parsed = _references(key, raw)
            if parsed is None:
                continue
            kind, value, sizes, _ = parsed
            titles = {}
            if key == "thread-descriptions-v1":
                titles = {tid: value[tid] for tid in sizes if isinstance(value[tid], str)}
            found.append({"scope": scope, "key": key, "ids": set(sizes),
                          "sizes": sizes, "titles": titles})
        return found
    finally:
        con.close()


def prune(db_path: Path, drop_ids: set[str]) -> dict:
    """返回 pruned（key/tid 去重对）、removed_total、failed（key/error）。

    传入的存活 id 自动排除。事务失败或 threads 变化抛错并回滚整库；格式不兼容
    只跳过该 key。删除标记永远不进入修改集合。
    """
    agent_registry.require_closed("codex")
    db_path = Path(db_path)
    root = db_path.parent
    live = live_thread_ids(root)
    drop_ids = {tid for tid in drop_ids if is_thread_id(tid)} - live
    result = {"pruned": [], "removed_total": 0, "failed": [], "freed": 0}
    if not drop_ids:
        return result
    con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        con.execute("BEGIN IMMEDIATE")
        changes = []
        for scope, key, raw in _settings(con):
            parsed = _references(key, raw)
            if parsed is None:
                continue
            kind, value, sizes, rule = parsed
            hits = set(sizes) & drop_ids
            if not hits:
                continue
            # 整行删除无需重序列化；dict/list 必须保证其余内容逐字节保留。
            if kind != "row":
                try:
                    canonical = dumps(value) == raw
                except (ValueError, TypeError):
                    canonical = False
                if not canonical:
                    result["failed"].append({"key": key, "error": "non_canonical_json"})
                    continue
                if kind == "dict":
                    kept = {k: v for k, v in value.items() if rule(k, v) not in hits}
                else:
                    kept = [item for item in value
                            if not (isinstance(item, str) and item in hits)]
                count = len(value) - len(kept)
                replacement = dumps(kept)
            else:
                count = 1
                replacement = None
            changes.append((scope, key, raw, replacement, hits, count))
        if changes:
            check_live(root, live)
        for scope, key, raw, replacement, hits, count in changes:
            where = "scope IS ? AND key = ? AND value = ?"
            args = (scope, key, raw)
            if replacement is None:
                changed, size = residue.delete_sqlite_rows(con, "settings", where, args)
            else:
                changed = con.execute(f"UPDATE settings SET value = ? WHERE {where}",
                                      (replacement,) + args).rowcount
                size = len(raw.encode("utf-8")) - len(replacement.encode("utf-8"))
            if changed:
                result["pruned"].extend((key, tid) for tid in sorted(hits))
                result["removed_total"] += changed * count
                result["freed"] += max(0, size)
        check_live(root, live)
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()
    result["pruned"] = sorted(set(result["pruned"]))
    return result
