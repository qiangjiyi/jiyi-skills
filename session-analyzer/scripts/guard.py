#!/usr/bin/env python3
"""存活集合读不出即停（需求 F4；存活数下降不再拦截）。

记录每个 Agent 上一次「通过检查」时的存活会话数，存到
~/.cache/session-analyzer/live_counts.json（0600）。

规则：
- read_ok=False                          → 拦截：存活集合读不到
- 存活数下降或归零                        → 通过：默认是用户自己在 App 里删的，不需要手动确认
- 首次运行（无基线）                      → 通过

只有「读不到」才拦：这种情况分不清「会话被删」和「数据搬了地方」，放行会把该 Agent
全部会话文件都当成残留。
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

DEFAULT_STORE = Path.home() / ".cache" / "session-analyzer" / "live_counts.json"


def _load(store: Path) -> dict:
    try:
        data = json.loads(store.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(store: Path, data: dict) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".live_counts.", dir=store.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(name, store)
    finally:
        Path(name).unlink(missing_ok=True)


def check(key: str, count: int, read_ok: bool, store: Path = DEFAULT_STORE) -> dict:
    prev = _load(store).get(key)
    result = {"ok": True, "reason": None, "previous_count": prev}
    if not read_ok:
        result.update(ok=False, reason="读不到存活会话记录（数据库被锁或结构不认识），已停止清理")
    return result


def record(key: str, count: int, store: Path = DEFAULT_STORE) -> None:
    """清理通过或网页删除会话后更新基线。"""
    data = _load(store)
    data[key] = int(count)
    _save(store, data)
