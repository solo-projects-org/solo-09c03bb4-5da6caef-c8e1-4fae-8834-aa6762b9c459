"""SQLite 台账访问层。

核心台账表（一部电梯连续日期的日停运分钟数、检修完工日）加版本表，
以及维保商外报归属域的三张表：

- ``outage_records``：(elevator_id, date) 唯一，minutes 为 NULL 表示缺报留空；
  ``origin`` 标记来源：``direct``（原接口按电梯登记，同梯同日优先）或
  ``external``（维保商外报按归属区间入账，带 ext_vendor/ext_report_no 溯源）
- ``maintenance``：检修完工日（upsert）
- ``ledger_version``：每次成功的台账变更后版本号 +1，供试算缓存判断台账是否变化
- ``vendor_reports``：维保商外报源账，(vendor_id, report_no, report_date) 唯一；
  没有归属区间覆盖的日报只留在这里
- ``report_attributions``：报表编号归属表，半开区间 [start_date, end_date)，
  同一 (vendor_id, report_no) 区间不重叠
- ``external_landings``：每份外报按日报日期解析出的落梯结果；
  UNIQUE(elevator_id, report_date) 从库层保证不会有两条外报落到同梯同日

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

# 进程内写锁：SQLite 单写，配合事务保证批量操作的原子性
write_lock = threading.Lock()
_write_lock = write_lock  # 向后兼容旧引用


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


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """跨表写入共用的原子事务：进程写锁 + ``BEGIN IMMEDIATE``。

    正常退出提交；抛出任何异常都回滚。归属替换/外报批量的「源账 + 归属 +
    落账 + 版本」必须在同一个事务里完成，冲突退回时全部照旧。
    """
    with write_lock, get_conn() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _as_date(value: object) -> date:
    if isinstance(value, str):  # 兜底：个别驱动以字符串返回 DATE
        return date.fromisoformat(value)
    return value  # type: ignore[return-value]


def init_db() -> None:
    """建表、补列并初始化版本号（幂等；兼容旧版数据库）。"""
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

            CREATE TABLE IF NOT EXISTS vendor_reports (
                vendor_id   TEXT NOT NULL,      -- 维保商
                report_no   TEXT NOT NULL,      -- 报表编号（维保商可能复用）
                report_date DATE NOT NULL,      -- 日报日期：外报按此日期入账
                minutes     INTEGER,            -- NULL = 外报缺报
                PRIMARY KEY (vendor_id, report_no, report_date)
            );

            CREATE TABLE IF NOT EXISTS report_attributions (
                vendor_id   TEXT NOT NULL,
                report_no   TEXT NOT NULL,
                elevator_id TEXT NOT NULL,      -- 该区间内报表归到这部电梯
                start_date  DATE NOT NULL,      -- 含起日
                end_date    DATE NOT NULL,      -- 不含止日
                PRIMARY KEY (vendor_id, report_no, start_date, elevator_id)
            );

            CREATE TABLE IF NOT EXISTS external_landings (
                vendor_id   TEXT NOT NULL,
                report_no   TEXT NOT NULL,
                report_date DATE NOT NULL,
                elevator_id TEXT NOT NULL,      -- 解析归属后的落梯；无归属不入本表
                PRIMARY KEY (vendor_id, report_no, report_date),
                UNIQUE (elevator_id, report_date)
            );

            CREATE INDEX IF NOT EXISTS idx_attribution_key
                ON report_attributions(vendor_id, report_no);
            CREATE INDEX IF NOT EXISTS idx_landings_key
                ON external_landings(vendor_id, report_no);
            """
        )

        # 旧库平滑升级：outage_records 增加来源溯源列，旧数据一律视为原接口直登
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(outage_records)")}
        if "origin" not in columns:
            conn.execute(
                "ALTER TABLE outage_records ADD COLUMN origin TEXT NOT NULL DEFAULT 'direct'"
            )
        if "ext_vendor" not in columns:
            conn.execute("ALTER TABLE outage_records ADD COLUMN ext_vendor TEXT")
        if "ext_report_no" not in columns:
            conn.execute("ALTER TABLE outage_records ADD COLUMN ext_report_no TEXT")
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
# 原接口：按电梯批量更正（upsert）。整批在一个事务里执行，异常则回滚。
# 原接口登记的日报永远是 direct 来源，同梯同日优先于外报。
# ---------------------------------------------------------------------------

_DIRECT_OUTAGE_UPSERT = """
    INSERT INTO outage_records(elevator_id, date, minutes, origin, ext_vendor, ext_report_no)
    VALUES (?, ?, ?, 'direct', NULL, NULL)
    ON CONFLICT(elevator_id, date) DO UPDATE SET
        minutes = excluded.minutes,
        origin = 'direct',
        ext_vendor = NULL,
        ext_report_no = NULL
"""


def replace_outage_batch(
    elevator_id: str, rows: list[tuple[str, Optional[int]]]
) -> int:
    """批量更正/补报停运记录，返回新的台账版本号。

    rows: [(ISO 日期, 分钟数或 None)]；minutes 为 None 即把该日置为缺报留空。
    若该日原本是外报落账行，本次直登会把它认领为 direct（外报逻辑归属仍在
    源/归属表中，只是有效台账改用直登值；direct 传 null 仍算缺报）。
    """
    with write_tx() as conn:
        conn.executemany(
            _DIRECT_OUTAGE_UPSERT,
            [(elevator_id, day, minutes) for day, minutes in rows],
        )
        bump_version(conn, elevator_id)
    return get_version(elevator_id)


def replace_maintenance_batch(
    elevator_id: str, completed_dates: list[str]
) -> int:
    """批量更正检修完工日，返回新的台账版本号。"""
    with write_tx() as conn:
        conn.executemany(
            """
            INSERT INTO maintenance(elevator_id, completed_date)
            VALUES (?, ?)
            ON CONFLICT(elevator_id, completed_date) DO NOTHING
            """,
            [(elevator_id, day) for day in completed_dates],
        )
        bump_version(conn, elevator_id)
    return get_version(elevator_id)


# ---------------------------------------------------------------------------
# 台账读取（试算与展示用，只读已提交数据）
# ---------------------------------------------------------------------------


def _ledger_from_rows(
    outage_rows: list[sqlite3.Row], maint_rows: list[sqlite3.Row]
) -> dict:
    dates: list[date] = []
    minutes: list[Optional[int]] = []
    for row in outage_rows:
        dates.append(_as_date(row["date"]))
        minutes.append(None if row["minutes"] is None else int(row["minutes"]))

    completed = [_as_date(row["completed_date"]) for row in maint_rows]
    return {"dates": dates, "minutes": minutes, "completed_dates": completed}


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
    return _ledger_from_rows(outage_rows, maint_rows)


def load_versioned_ledger(elevator_id: str) -> tuple[int, dict]:
    """在单个只读快照事务里同时读出版本号与整份台账。

    摘要/分段试算每次都只使用这一份已提交台账：版本与逐日明细来自同一个
    SQLite 快照，不会出现版本是新的、明细却是旧的（或反过来）的拼接。
    """
    with get_conn() as conn:
        conn.execute("BEGIN")
        try:
            vrow = conn.execute(
                "SELECT version FROM ledger_version WHERE elevator_id = ?",
                (elevator_id,),
            ).fetchone()
            version = int(vrow["version"]) if vrow else 0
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
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return version, _ledger_from_rows(outage_rows, maint_rows)
