"""运行配置：数据库路径等均可由环境变量覆盖。"""

from __future__ import annotations

import os
from pathlib import Path

# 每段至少需要的实报天数（需求硬性约束）
MIN_REPORTED_DAYS_PER_SEGMENT = 7


def get_db_path() -> Path:
    """返回 SQLite 数据库文件路径，调用时读取环境变量，便于测试切换。"""
    raw = os.environ.get("ELEVATOR_DB", "data/elevator.db")
    path = Path(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
