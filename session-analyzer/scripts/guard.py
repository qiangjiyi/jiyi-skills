#!/usr/bin/env python3
"""存活集合异常即停（需求 F4）。

记录每个 Agent 上一次「通过检查」时的存活会话数，存到
~/.cache/session-analyzer/live_counts.json（0600）。不通过时不更新基线，
直到用户在网页上确认（ack）这些会话确实是自己删的。

规则：
- read_ok=False                          → 拦截：存活集合读不到
- 上次 > 0 且本次 == 0                    → 拦截：存活会话归零
- 下降超过 50% 且下降绝对值超过 10        → 拦截：存活会话骤降
- 首次运行（无基线）                      → 通过
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

DEFAULT_STORE = Path.home() / ".cache" / "session-analyzer" / "live_counts.json"
DROP_RATIO = 0.5
DROP_ABS = 10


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
    elif isinstance(prev, int) and prev > 0 and count == 0:
        result.update(ok=False, reason=f"存活会话从 {prev} 个变成 0 个，可能是 App 升级导致读不到数据，已停止清理")
    elif isinstance(prev, int) and prev - count > DROP_ABS and count < prev * (1 - DROP_RATIO):
        result.update(ok=False, reason=f"存活会话从 {prev} 个骤降到 {count} 个，已停止清理；如确实是你删的，请点「我确认」")
    return result


def record(key: str, count: int, store: Path = DEFAULT_STORE) -> None:
    """检查通过后（或用户确认后）更新基线。"""
    data = _load(store)
    data[key] = int(count)
    _save(store, data)
