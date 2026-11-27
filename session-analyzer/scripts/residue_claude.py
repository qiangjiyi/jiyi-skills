#!/usr/bin/env python3
"""Claude 桌面删除残留、孤儿卫星与 F7 命令行会话删除。"""
from __future__ import annotations

import json
import time
from pathlib import Path

import agent_delete
import residue
from agent_common import dir_size, mtime_of

KEY = "claude"
ACTIVE_SECONDS = 600

# live_breakdown 展示顺序；只输出 count>0 的项。
_BREAKDOWN_ORDER = ("桌面", "btw 旁支", "命令行", "已归档")


class _DesktopLive(set):
    """桌面索引存活 sid；附带归档/旁支标记，二元组解包的调用方不受影响。"""

    def __init__(self) -> None:
        super().__init__()
        # 任一引用索引未归档（含字段缺失）即进入；全不在此集合 → 已归档。
        self.not_archived: set[str] = set()
        # 任一引用索引带非空 forkedFromSessionId。
        self.btw: set[str] = set()
        # 所有引用索引都是「已归档 btw 旁支」的 sid → 这些索引文件。桌面版归档列表不显示旁支，
        # App 里看不到也删不掉，交给页面单独删除。
        self.archived_btw: dict[str, list[Path]] = {}
        # archived_btw 中父会话索引全都不在了的 sid：哪里都看不到，按残留处理。
        self.orphan_btw: set[str] = set()


def _children(path: Path) -> list[Path]:
    """缺失目录可为空；权限错误不能被 glob 静默吞掉。"""
    if path.is_symlink():
        raise ValueError("不支持符号链接目录")
    try:
        return sorted(path.iterdir())
    except FileNotFoundError:
        return []


def desktop_session_ids(home: Path) -> tuple[set[str], set[str]]:
    """共享桌面索引读取：缺失表示未安装，读取失败由调用方保守处理。

    live 为 _DesktopLive，多带 not_archived / btw；仍可当 set 解包使用。
    """
    root = home / "Library" / "Application Support" / "Claude" / "claude-code-sessions"
    live, deleted = _DesktopLive(), set()
    local_ids: set[str] = set()
    # sid → [(索引路径, 是否已归档 btw, 父会话 local id)]
    refs: dict[str, list[tuple[Path, bool, str]]] = {}
    for account in _children(root):
        if not account.is_dir():
            continue
        for organization in _children(account):
            if not organization.is_dir():
                continue
            for path in _children(organization):
                if path.name.startswith("deleted_"):
                    sid = path.name[len("deleted_"):]
                    if agent_delete._UUID_RE.fullmatch(sid) and path.is_file():
                        deleted.add(sid)
                elif path.name.startswith("local_") and path.suffix == ".json":
                    if path.is_symlink():
                        raise ValueError("不支持符号链接索引")
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("桌面索引结构异常")
                    local_ids.add(path.stem)
                    # 字段缺失按非归档 / 非旁支，避免分类拖垮 collect。
                    unarchived = data.get("isArchived") is not True
                    forked = data.get("forkedFromSessionId")
                    is_btw = isinstance(forked, str) and forked != ""
                    for key in ("cliSessionId", "lastAssistantCliSessionId"):
                        sid = data.get(key)
                        if sid is None or sid == "":
                            continue
                        if not isinstance(sid, str):
                            raise ValueError("桌面索引结构异常")
                        live.add(sid)
                        refs.setdefault(sid, []).append(
                            (path, not unarchived and is_btw, forked if is_btw else ""))
                        if unarchived:
                            live.not_archived.add(sid)
                        if is_btw:
                            live.btw.add(sid)
    for sid, entries in refs.items():
        if not all(archived_btw for _, archived_btw, _ in entries):
            continue
        live.archived_btw[sid] = sorted({entry[0] for entry in entries})
        if all(parent not in local_ids for _, _, parent in entries):
            live.orphan_btw.add(sid)
    return live, deleted


def session_kind(sid: str, desktop_live: set[str], desktop_deleted: set[str]) -> str:
    """现存索引优先于删除标记，归档与续聊引用同样算存活。"""
    if sid in desktop_live:
        return "desktop"
    if sid in desktop_deleted:
        return "desktop_deleted"
    return "cli"


def _breakdown_label(sid: str, desktop_live: set[str]) -> str:
    """每个存活 sid 只归一类：已归档 > btw 旁支 > 桌面 > 命令行。"""
    if sid not in desktop_live:
        return "命令行"
    not_archived = getattr(desktop_live, "not_archived", None)
    # 任一索引未归档就不算已归档；读不到标记时当非归档。
    if isinstance(not_archived, set) and sid not in not_archived:
        return "已归档"
    btw = getattr(desktop_live, "btw", None)
    if isinstance(btw, set) and sid in btw:
        return "btw 旁支"
    return "桌面"


def _todos(root: Path, sid: str) -> list[Path]:
    return [path for path in _children(root / "todos")
            if path.name.startswith(sid + "-") and path.suffix == ".json" and path.is_file()]


def _path_residue(path: Path, sid: str | None, title: str | None = None) -> dict:
    return residue.make(
        KEY, sid, "satellite", str(path), dir_size(path), True,
        residue.path_target(path), title=title,
    )


def collect(home: Path = residue.HOME) -> dict:
    # 延迟导入以复用摘要 / cwd 逻辑，scan_claude 也会反向调用桌面索引读取。
    import scan

    root = home / ".claude"
    result = residue.empty_collect()
    try:
        desktop_live, desktop_deleted = desktop_session_ids(home)
        jsonls = []
        for project in _children(root / "projects"):
            if project.is_dir():
                for path in _children(project):
                    if path.suffix == ".jsonl" and path.is_file():
                        if path.is_symlink():
                            raise ValueError("不支持符号链接会话")
                        jsonls.append(path)
        existing = {path.stem for path in jsonls}
        history = scan._claude_history_projects(root / "history.jsonl")
        seen = set()
        breakdown_counts = {label: 0 for label in _BREAKDOWN_ORDER}

        def add(path: Path, sid: str | None, title: str | None = None) -> None:
            if path not in seen and (path.exists() or path.is_symlink()):
                seen.add(path)
                result["residues"].append(_path_residue(path, sid, title))

        for path in jsonls:
            sid = path.stem
            kind = session_kind(sid, desktop_live, desktop_deleted)
            size = dir_size(path) + dir_size(path.parent / sid)
            archived_btw = getattr(desktop_live, "archived_btw", {})
            if sid in getattr(desktop_live, "orphan_btw", set()):
                title = scan._claude_snippet(path, user_only=True) or None
                for satellite in agent_delete._claude_session_paths(root, path.parent.name, sid):
                    add(satellite, sid, title)
                for todo in _todos(root, sid):
                    add(todo, sid, title)
                for index in archived_btw[sid]:
                    if index not in seen:
                        seen.add(index)
                        result["residues"].append(residue.make(
                            KEY, sid, "index", str(index), dir_size(index), True,
                            residue.path_target(index), title=title,
                        ))
                continue
            if kind == "desktop_deleted":
                title = scan._claude_snippet(path, user_only=True) or None
                for satellite in agent_delete._claude_session_paths(root, path.parent.name, sid):
                    add(satellite, sid, title)
                for todo in _todos(root, sid):
                    add(todo, sid, title)
                continue
            result["live_count"] += 1
            result["live_size"] += size
            breakdown_counts[_breakdown_label(sid, desktop_live)] += 1
            if kind == "cli" or sid in archived_btw:
                cwd = (scan._claude_jsonl_cwd(path) or history.get(sid, "")
                       or scan._resolve_claude_path(path.parent.name))
                result["cli_sessions"].append({
                    "id": sid,
                    "title": ("已归档旁支 · " if kind != "cli" else "")
                             + (scan._claude_snippet(path) or "(无摘要)"),
                    "cwd": cwd,
                    "mtime": mtime_of(path),
                    "size": size,
                    "project_id": path.parent.name,
                })

        # 只认 UUID 卫星；没有 projects 根时沿用 v1 的保守策略。
        if (root / "projects").is_dir():
            for sub in ("session-env", "file-history", "tasks"):
                for path in _children(root / sub):
                    if agent_delete._UUID_RE.fullmatch(path.name) and path.name not in existing:
                        add(path, path.name)
        for path in _children(root / "sessions"):
            if not (path.is_file() and path.suffix == ".json"
                    and agent_delete._PID_RE.fullmatch(path.stem)):
                continue
            name = agent_delete._proc_name(int(path.stem))
            if name is not None and "claude" not in name.lower():
                add(path, None)
    except (OSError, ValueError):
        # 部分索引也不可信，避免给桌面会话开放 F7 或产生误删集合。
        return residue.empty_collect(read_ok=False)
    result["live_breakdown"] = [
        {"label": label, "count": breakdown_counts[label]}
        for label in _BREAKDOWN_ORDER if breakdown_counts[label] > 0
    ]
    result["cli_sessions"].sort(key=lambda session: session["mtime"], reverse=True)
    return result


def clean(residues: list[dict], mode: str = "trash") -> dict:
    result = residue.make_result()
    residue.clean_path_residues(residues, mode, result)
    agent_delete.prune_empty_dirs(
        agent_delete.prune_roots()[KEY], mode, result["removed"],
        agent_delete._claude_live_sids(), agent_delete._claude_live_memory_dirs(),
    )
    return result


def delete_cli_session(session_id: str, mode: str = "trash") -> dict:
    home = agent_delete.HOME
    current = collect(home)
    sessions = [session for session in current["cli_sessions"] if session["id"] == session_id]
    if not current["read_ok"] or len(sessions) != 1:
        raise ValueError("该会话不是可删除的命令行会话")
    session = sessions[0]
    # 近期有写入的可能正是当前在跑的会话（包括调用本 skill 的这个），删了会把它弄坏
    if time.time() - session["mtime"] < ACTIVE_SECONDS:
        raise ValueError("会话 10 分钟内仍有活动")
    root = home / ".claude"
    result = residue.make_result()
    paths = agent_delete._claude_session_paths(root, session["project_id"], session_id)
    sizes = {str(path): dir_size(path) for path in paths}
    todos = [_path_residue(path, session_id) for path in _todos(root, session_id)]
    # 已归档旁支还要删桌面索引，否则桌面版仍把它当存活会话；重读一次，不信任 collect 之前的状态。
    desktop_live, _ = desktop_session_ids(home)
    todos += [_path_residue(path, session_id)
              for path in getattr(desktop_live, "archived_btw", {}).get(session_id, [])]

    history = root / "history.jsonl"
    try:
        if history.is_symlink():
            raise ValueError("不支持符号链接历史文件")
        deleted = agent_delete.delete_claude_sessions(session["project_id"], [session_id], mode)
    except Exception as exc:
        result["failed"].append({"rid": f"{KEY}:session:{session_id}", "error": type(exc).__name__})
        return result
    result["removed"].extend(deleted["removed"])
    result["hard_deleted"] = deleted.get("history_rows", 0)
    result["cleaned"] = len(deleted["removed"]) + result["hard_deleted"]
    if mode == "trash":
        result["trashed_bytes"] = sum(sizes.get(path, 0) for path in deleted["removed"])
    for _ in deleted.get("errors", []):
        result["failed"].append({"rid": f"{KEY}:session:{session_id}", "error": "会话文件删除失败"})
    residue.clean_path_residues(todos, mode, result)
    return result
