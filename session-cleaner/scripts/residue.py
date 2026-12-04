#!/usr/bin/env python3
"""残留（residue）数据模型与分派入口 —— v2 的核心契约。

概念（见 docs/requirements.md 第 5 节）：
- 存活集合：某 Agent 里「这个会话还在」的权威记录。
- 残留：以会话 id 为键、但该 id 已不在存活集合中的数据。

每个 Agent 一个 collector 模块（见 COLLECTORS），统一接口：

    collect(home: Path) -> dict
        只读。返回 {"read_ok": bool, "live_count": int, "live_size": int,
                   "live_breakdown": [{"label": str, "count": int}...],
                   "residues": [residue...], "cli_sessions": [cli_session...]}
        live_breakdown 可为空列表；非空时按展示顺序排列、只含 count>0 的项，count 之和 == live_count。
        read_ok=False 表示存活集合读不到（库被锁 / 结构不认识），guard 会拦截清理。

    clean(residues: list[dict], mode: str) -> dict
        执行清理。residues 一定来自同一进程里刚刚调用的 collect()（server 不信任快照）。
        返回 make_result() 的结构。report_only 的条目调用方已过滤，模块内仍须再次跳过。

    delete_cli_session(session_id: str, mode: str) -> dict      # 仅 CLI_DELETABLE 里的 Agent
        F7：删除自带功能删不了的单个命令行会话。session_id 必须在刚刚 collect() 的
        cli_sessions 里，否则 raise ValueError。

residue 条目（make() 构造，字段固定）：
    rid          稳定 id："<agent>:<category>:<location>:<session_id>"，用于展示与去重
    agent        agent key
    session_id   残留所属会话 id（日志 / 遗留文件等不归属单会话的条目可为 None）
    title        能恢复的标题，否则 None
    category     见 CATEGORIES
    location     给人看的位置描述（路径，或「库名 › 表名」）
    size         字节数（行级残留给估算值，未知给 0）
    reversible   True=文件 / 目录；False=数据库行、索引条目。默认两者都直接删除、不可恢复
    report_only  True=结构未确证，只报告不清理
    target       模块内部的执行描述。通用形态 {"kind": "path", "path": "<绝对路径>"}，
                 其余 kind 由各模块自定义；前端不读、不回传。

cli_session 条目（F7）：
    {"id", "title", "cwd", "mtime", "size", "project_id"}
    可选展示字段：steps（步数）、source（创建来源）、created（创建时间）。前端只在字段存在时展示。
"""
from __future__ import annotations

import importlib
from pathlib import Path

HOME = Path.home()

CATEGORIES = {
    "db_row": "数据库行",
    "log": "日志",
    "ui_state": "侧栏 / 界面状态",
    "index": "索引条目",
    "satellite": "会话卫星文件",
    "output_dir": "输出目录",
    "legacy_file": "遗留文件",
    "local_cache": "本地缓存",
}

# agent key -> collector 模块名。扫描顺序 = 报告展示顺序（与 scan.SCANNERS 一致）。
# residue_misc 一个模块服务多个 Agent，用 (模块名, 适配 key) 表示。
COLLECTORS: dict[str, tuple[str, str | None]] = {
    "codex": ("residue_codex", None),
    "antigravity": ("residue_antigravity", None),
    "antigravity_cli": ("agents_agy_cli", None),
    "claude": ("residue_claude", None),
    "zcode": ("residue_misc", "zcode"),
    "workbuddy": ("residue_misc", "workbuddy"),
    "cursor": ("residue_misc", "cursor"),
    "doubao": ("residue_misc", "doubao"),
    "grok": ("residue_misc", "grok"),
    "t3code": ("agents_t3code", None),
}

# F7：只有这几类会话允许在网页上删除（codex 只开放 codex exec 命令行任务）
CLI_DELETABLE = ("claude", "antigravity_cli", "codex", "cursor", "antigravity", "zcode")


def make(agent: str, session_id: str | None, category: str, location: str, size: int,
         reversible: bool, target: dict, *, title: str | None = None,
         report_only: bool = False) -> dict:
    if category not in CATEGORIES:
        raise ValueError(f"未知残留类别：{category}")
    return {
        "rid": f"{agent}:{category}:{location}:{session_id or ''}",
        "agent": agent,
        "session_id": session_id,
        "title": title,
        "category": category,
        "location": location,
        "size": int(size or 0),
        "reversible": bool(reversible),
        "report_only": bool(report_only),
        "target": target,
    }


def path_target(path: Path | str) -> dict:
    return {"kind": "path", "path": str(path)}


def empty_collect(read_ok: bool = True) -> dict:
    return {"read_ok": read_ok, "live_count": 0, "live_size": 0, "live_breakdown": [],
            "residues": [], "cli_sessions": []}


def make_result() -> dict:
    """clean() / delete_cli_session() 的返回结构。"""
    return {
        "cleaned": 0,          # 成功处理的残留条目数
        "freed": 0,            # 移除的文件/记录字节数，SQLite 页可由数据库复用
        "trashed_bytes": 0,    # 进废纸篓的字节数（仅 mode="trash"；默认硬删时为 0）
        "hard_deleted": 0,     # 硬删的行 / 条目数
        "removed": [],         # 被移走 / 删除的路径
        "failed": [],          # [{"rid": ..., "error": "<通用原因，不含敏感内容>"}]
    }


def clean_path_residues(residues: list[dict], mode: str, result: dict) -> list[dict]:
    """处理 target.kind == "path" 的条目；返回其余未处理的条目，交给模块自己处理。"""
    from agent_delete import remove_path  # 延迟导入，避免循环依赖

    rest = []
    for r in residues:
        if r.get("report_only"):
            continue
        t = r.get("target") or {}
        if t.get("kind") != "path":
            rest.append(r)
            continue
        try:
            count = len(result["removed"])
            size = remove_path(Path(t["path"]), mode, result["removed"])
            if len(result["removed"]) == count:
                continue
            result["cleaned"] += 1
            result["freed"] += size
            if mode == "trash":
                result["trashed_bytes"] += size
        except Exception as e:  # 单条失败不中断
            result["failed"].append({"rid": r["rid"], "error": e.__class__.__name__})
    return rest


def sqlite_row_size(columns: list[str]) -> str:
    quoted = ['"' + col.replace('"', '""') + '"' for col in columns]
    return " + ".join(f"coalesce(length(CAST({col} AS BLOB)), 0)" for col in quoted)


def delete_sqlite_rows(con, table: str, where: str, args: tuple | list) -> tuple[int, int]:
    """返回直接删除的行数和内容大小。调用方只在事务提交后累计。"""
    columns = [row[1] for row in con.execute(f'PRAGMA table_info("{table}")')]
    deleted = con.execute(f'DELETE FROM "{table}" WHERE {where} RETURNING {sqlite_row_size(columns)}',
                          args)
    size = sum(row[0] for row in deleted)
    return deleted.rowcount, size


def _module(key: str):
    if key not in COLLECTORS:
        raise ValueError(f"未知 Agent：{key}")
    name, sub = COLLECTORS[key]
    return importlib.import_module(name), sub


def collect_agent(key: str, home: Path | None = None) -> dict:
    mod, sub = _module(key)
    h = home or HOME
    return mod.collect(sub, h) if sub else mod.collect(h)


def clean_agent(key: str, residues: list[dict], mode: str = "rm") -> dict:
    mod, sub = _module(key)
    todo = [r for r in residues if not r.get("report_only")]
    return mod.clean(sub, todo, mode) if sub else mod.clean(todo, mode)


def delete_cli_session(key: str, session_id: str, mode: str = "rm", **kwargs) -> dict:
    if key not in CLI_DELETABLE:
        raise ValueError("该 Agent 不支持在网页上删除会话")
    mod, sub = _module(key)
    # 多 Agent 共用的 collector 模块（residue_misc）要带上子 key
    if sub:
        return mod.delete_cli_session(sub, session_id, mode, **kwargs)
    return mod.delete_cli_session(session_id, mode, **kwargs)
