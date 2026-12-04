"""SQLite 台账访问层。

两张台账表（一部电梯连续日期的日停运分钟数、检修完工日）加一张版本表：

- ``outage_records``：(elevator_id, date) 唯一，minutes 为 NULL 表示缺报留空
- ``maintenance``：检修完工日（upsert）
- ``ledger_version``：每次成功的批量更正后版本号 +1，供试算缓存判断台账是否变化

所有写操作在单个事务内完成，任一行失败即回滚，不改变原台账。
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Optional

from .config import get_db_path

# 进程内写锁：SQLite 单写，配合事务保证批量更正的原子性
_write_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        get_db_path(),
        detect_types=sqlite3.PARSE_DECLTYPES,
        timeout=30.0,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL 让试算读与更正写互不阻塞
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """建表并初始化版本号（幂等）。"""
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS outage_records (
                elevator_id TEXT NOT NULL,
                date        DATE NOT NULL,
                minutes     INTEGER,            -- NULL = 缺报留空
                PRIMARY KEY (elevator_id, date)
            );

            CREATE TABLE IF NOT EXISTS maintenance (
                elevator_id    TEXT NOT NULL,
                completed_date DATE NOT NULL,
                PRIMARY KEY (elevator_id, completed_date)
            );

            CREATE TABLE IF NOT EXISTS ledger_version (
                elevator_id TEXT PRIMARY KEY,
                version     INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.commit()


def bump_version(conn: sqlite3.Connection, elevator_id: str) -> None:
    """在同一事务内把台账版本号 +1（无记录则从 0 变 1）。"""
    conn.execute(
        """
        INSERT INTO ledger_version(elevator_id, version)
        VALUES (?, 1)
        ON CONFLICT(elevator_id) DO UPDATE SET version = version + 1
        """,
        (elevator_id,),
    )


def get_version(elevator_id: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT version FROM ledger_version WHERE elevator_id = ?",
            (elevator_id,),
        ).fetchone()
        return int(row["version"]) if row else 0


# ---------------------------------------------------------------------------
# 批量更正（upsert）。整批在一个事务里执行，异常则回滚，原台账不变。
# ---------------------------------------------------------------------------


def replace_outage_batch(
    elevator_id: str, rows: list[tuple[str, Optional[int]]]
) -> int:
    """批量更正/补报停运记录，返回新的台账版本号。

    rows: [(ISO 日期, 分钟数或 None)]；minutes 为 None 即把该日置为缺报留空。
    """
    with _write_lock, get_conn() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                """
                INSERT INTO outage_records(elevator_id, date, minutes)
                VALUES (?, ?, ?)
                ON CONFLICT(elevator_id, date) DO UPDATE SET minutes = excluded.minutes
                """,
                [(elevator_id, day, minutes) for day, minutes in rows],
            )
            bump_version(conn, elevator_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return get_version(elevator_id)


def replace_maintenance_batch(
    elevator_id: str, completed_dates: list[str]
) -> int:
    """批量更正检修完工日，返回新的台账版本号。"""
    with _write_lock, get_conn() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                """
                INSERT INTO maintenance(elevator_id, completed_date)
                VALUES (?, ?)
                ON CONFLICT(elevator_id, completed_date) DO NOTHING
                """,
                [(elevator_id, day) for day in completed_dates],
            )
            bump_version(conn, elevator_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return get_version(elevator_id)


# ---------------------------------------------------------------------------
# 台账读取（试算与展示用，只读已提交数据）
# ---------------------------------------------------------------------------


def load_ledger(elevator_id: str) -> dict:
    """读取一部电梯完整台账：连续日期的分钟数（缺报 None）与完工日列表。"""
    with get_conn() as conn:
        outage_rows = conn.execute(
            """
            SELECT date, minutes
            FROM outage_records
            WHERE elevator_id = ?
            ORDER BY date
            """,
            (elevator_id,),
        ).fetchall()
        maint_rows = conn.execute(
            """
            SELECT completed_date
            FROM maintenance
            WHERE elevator_id = ?
            ORDER BY completed_date
            """,
            (elevator_id,),
        ).fetchall()

    dates: list[date] = []
    minutes: list[Optional[int]] = []
    for row in outage_rows:
        value = row["date"]
        if isinstance(value, str):  # 兜底：个别驱动以字符串返回 DATE
            value = date.fromisoformat(value)
        dates.append(value)
        minutes.append(None if row["minutes"] is None else int(row["minutes"]))

    completed: list[date] = []
    for row in maint_rows:
        value = row["completed_date"]
        if isinstance(value, str):
            value = date.fromisoformat(value)
        completed.append(value)

    return {"dates": dates, "minutes": minutes, "completed_dates": completed}
