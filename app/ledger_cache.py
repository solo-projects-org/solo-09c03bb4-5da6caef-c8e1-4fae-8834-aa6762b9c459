"""已提交台账的进程内缓存。

需求：「只换段数再查，不重读逐日明细」。试算请求按电梯缓存整份已提交台账
（连续日期 + 分钟数 + 完工日）及其版本号；同一版本下更换段数 k 直接复用，
不再访问 SQLite 逐日明细。批量更正成功提交后使对应缓存失效，保证试算永远
基于同一份已提交台账。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Optional

from . import database


@dataclass(frozen=True)
class CachedLedger:
    version: int
    dates: list
    minutes: list
    completed_dates: list


_lock = threading.Lock()
_cache: dict[str, CachedLedger] = {}


def get_ledger(elevator_id: str) -> CachedLedger:
    """取台账：版本未变则命中缓存（不重读逐日明细）；版本变化（或首次）才读库。

    版本检查只查 ``ledger_version`` 单行；确需读明细时，版本号与逐日明细在
    同一个只读快照事务中读出（``load_versioned_ledger``），保证缓存条目本身
    就是一份完整、已提交、内部一致的台账。
    """
    current_version = database.get_version(elevator_id)
    with _lock:
        cached = _cache.get(elevator_id)
        if cached is not None and cached.version == current_version:
            return cached
    # 读库放在锁外，避免阻塞其他电梯的查询
    version, raw = database.load_versioned_ledger(elevator_id)
    entry = CachedLedger(
        version=version,
        dates=raw["dates"],
        minutes=raw["minutes"],
        completed_dates=raw["completed_dates"],
    )
    with _lock:
        # 双检：等待读库期间若已被其他线程刷新，保留较新条目
        cached = _cache.get(elevator_id)
        if cached is None or cached.version <= entry.version:
            _cache[elevator_id] = entry
        return _cache[elevator_id]


def invalidate(elevator_id: Optional[str] = None) -> None:
    """更正提交后调用：清指定电梯，或清空全部缓存。"""
    with _lock:
        if elevator_id is None:
            _cache.clear()
        else:
            _cache.pop(elevator_id, None)


def cache_snapshot() -> dict[str, int]:
    """供运维/测试查看缓存中的电梯与版本。"""
    with _lock:
        return {eid: entry.version for eid, entry in _cache.items()}
