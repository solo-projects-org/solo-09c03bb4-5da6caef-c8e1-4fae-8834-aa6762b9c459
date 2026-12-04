"""维保商报表编号归属服务。

业务口径（对应需求）
--------------------
1. 维保商按「维保商 + 报表编号」成批提交每日停运分钟（外报源账
   ``vendor_reports``），可补报、可更正；日报按 ``report_date`` 入账。
2. 每个编号有一份归属表 ``report_attributions``：每行把一个半开区间
   ``[start_date, end_date)``（含起日、不含止日）归给一部电梯；同一维保商
   的同一编号区间不得重叠（首尾相接允许）。归属表支持整份替换。
3. 对账（:func:`reconcile_report`）在**同一个写事务**内把该编号的全部外报
   按日报日期解析落梯，并把结果同步进有效台账 ``outage_records``：
   - 区间覆盖不到的日报没有归属，只留在源账；
   - 解析到电梯的外报写入/更新为 ``origin='external'`` 的台账行；
   - 归属变化后，旧的该编号外报台账行先按溯源删除再重落，已报日报随之
     迁入新电梯或迁出（删除）；
   - 原接口直登的 ``origin='direct'`` 行同梯同日优先，外报不覆盖它；
     直登为 NULL 仍按缺报计。
4. 若两条外报解析到同一 (电梯, 日期)，收集电梯与日期并抛
   :class:`LandingConflict`；整个事务回滚，源账、归属、台账、版本都照旧。
   冲突检测只按本编号的候选落点做索引查询，不扫描无关电梯的日报。
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date
from typing import Optional

from . import database


@dataclass(frozen=True)
class ConflictReport:
    vendor_id: str
    report_no: str


class LandingConflict(Exception):
    """两条外报会落到同梯同日；``conflicts`` 指明电梯、日期与涉及报表。"""

    def __init__(self, conflicts: list[dict]):
        self.conflicts = conflicts
        detail = "；".join(
            f"{c['elevator_id']} {c['report_date']}（"
            + ", ".join(f"{r['vendor_id']}/{r['report_no']}" for r in c["reports"])
            + "）"
            for c in conflicts
        )
        super().__init__(f"外报落账冲突：{detail}")


# ---------------------------------------------------------------------------
# 归属区间校验
# ---------------------------------------------------------------------------


def normalize_intervals(
    intervals: list[tuple[str, str | date, str | date]],
) -> list[tuple[str, date, date]]:
    """校验并归一化归属区间；返回按起日排序的 ``(elevator_id, start, end)``。

    - 止日必须严格晚于起日（半开区间，至少覆盖一天）；
    - 同一 (vendor, report_no) 下区间不得重叠；``[a,b)`` 与 ``[b,c)`` 首尾
      相接合法（因为含起日、不含止日）。
    """
    normalized: list[tuple[str, date, date]] = []
    for elevator_id, start, end in intervals:
        if not elevator_id or not str(elevator_id).strip():
            raise ValueError("归属区间的电梯编号不能为空")
        start_day = start if isinstance(start, date) else date.fromisoformat(str(start))
        end_day = end if isinstance(end, date) else date.fromisoformat(str(end))
        if end_day <= start_day:
            raise ValueError(
                f"归属区间无效：电梯 {elevator_id} [{start_day.isoformat()}, "
                f"{end_day.isoformat()})，必须满足止日晚于起日（含起日、不含止日）"
            )
        normalized.append((str(elevator_id).strip(), start_day, end_day))

    ordered = sorted(normalized, key=lambda item: (item[1], item[2], item[0]))
    for prev, cur in zip(ordered, ordered[1:]):
        prev_eid, prev_start, prev_end = prev
        cur_eid, cur_start, _cur_end = cur
        if cur_start < prev_end:
            raise ValueError(
                "同一维保商同一报表编号的归属区间不能重叠："
                f"电梯 {prev_eid} [{prev_start.isoformat()}, {prev_end.isoformat()}) "
                f"与电梯 {cur_eid} [{cur_start.isoformat()}, {cur[2].isoformat()})；"
                "半开区间首尾相接（前区间止日 = 后区间起日）允许。"
            )
    return ordered


def _resolve_elevator(
    day: date, intervals: list[tuple[str, date, date]]
) -> Optional[str]:
    """在不重叠的半开区间中找覆盖 ``day`` 的电梯；用二分避免逐区间扫描。"""
    starts = [item[1] for item in intervals]
    idx = bisect_right(starts, day) - 1
    if idx >= 0 and day < intervals[idx][2]:
        return intervals[idx][0]
    return None


# ---------------------------------------------------------------------------
# 事务内对账
# ---------------------------------------------------------------------------


def _reconcile_report(conn, vendor_id: str, report_no: str) -> dict:
    """按当前归属把该编号的全部外报重新落账（调用方持有事务）。

    返回计数与受影响电梯/版本，供提交后失效缓存与构造响应。
    """
    key = (vendor_id, report_no)

    interval_rows = conn.execute(
        """
        SELECT elevator_id, start_date, end_date
        FROM report_attributions
        WHERE vendor_id = ? AND report_no = ?
        ORDER BY start_date, elevator_id
        """,
        key,
    ).fetchall()
    intervals = [
        (row["elevator_id"], database._as_date(row["start_date"]), database._as_date(row["end_date"]))
        for row in interval_rows
    ]

    report_rows = conn.execute(
        """
        SELECT report_date, minutes
        FROM vendor_reports
        WHERE vendor_id = ? AND report_no = ?
        ORDER BY report_date
        """,
        key,
    ).fetchall()

    # 1) 解析每份日报的落梯结果（逻辑归属，无论是否被直登行遮蔽）
    new_landings: list[tuple[str, Optional[int], str]] = []  # (date_iso, minutes, eid)
    seen_landing_keys: set[tuple[str, str]] = set()
    for row in report_rows:
        day = database._as_date(row["report_date"])
        elevator_id = _resolve_elevator(day, intervals)
        if elevator_id is None:
            continue  # 没有归属：留在源账
        day_iso = day.isoformat()
        landing_key = (elevator_id, day_iso)
        if landing_key in seen_landing_keys:
            # 理论不可达：同编号日报日期主键唯一 + 区间不重叠。防御性按冲突退回。
            raise LandingConflict(
                [
                    {
                        "elevator_id": elevator_id,
                        "report_date": day_iso,
                        "reports": [
                            {"vendor_id": vendor_id, "report_no": report_no},
                            {"vendor_id": vendor_id, "report_no": report_no},
                        ],
                    }
                ]
            )
        seen_landing_keys.add(landing_key)
        minutes = None if row["minutes"] is None else int(row["minutes"])
        new_landings.append((day_iso, minutes, elevator_id))

    # 2) 重建本编号的落点表。先删旧落点，再对每个候选 (梯, 日) 做精确冲突查询：
    #    命中的必然是其他报表编号的外报（同编号旧落点已删除）。
    conn.execute(
        "DELETE FROM external_landings WHERE vendor_id = ? AND report_no = ?",
        key,
    )
    conflicts: list[dict] = []
    for day_iso, _minutes, elevator_id in new_landings:
        others = conn.execute(
            """
            SELECT vendor_id, report_no
            FROM external_landings
            WHERE elevator_id = ? AND report_date = ?
            ORDER BY vendor_id, report_no
            """,
            (elevator_id, day_iso),
        ).fetchall()
        if others:
            conflicts.append(
                {
                    "elevator_id": elevator_id,
                    "report_date": day_iso,
                    "reports": [
                        {"vendor_id": r["vendor_id"], "report_no": r["report_no"]}
                        for r in others
                    ]
                    + [{"vendor_id": vendor_id, "report_no": report_no}],
                }
            )
    if conflicts:
        raise LandingConflict(conflicts)

    conn.executemany(
        """
        INSERT INTO external_landings(vendor_id, report_no, report_date, elevator_id)
        VALUES (?, ?, ?, ?)
        """,
        [(vendor_id, report_no, day_iso, eid) for day_iso, _m, eid in new_landings],
    )

    # 3) 同步有效台账：只动带本编号溯源的 external 行，绝不碰直登行或其他编号。
    old_eids = {
        row["elevator_id"]
        for row in conn.execute(
            """
            SELECT DISTINCT elevator_id
            FROM outage_records
            WHERE origin = 'external' AND ext_vendor = ? AND ext_report_no = ?
            """,
            key,
        ).fetchall()
    }
    affected: set[str] = set(old_eids)

    conn.execute(
        """
        DELETE FROM outage_records
        WHERE origin = 'external' AND ext_vendor = ? AND ext_report_no = ?
        """,
        key,
    )

    effective = 0
    direct_priority = 0
    for day_iso, minutes, elevator_id in new_landings:
        direct_row = conn.execute(
            """
            SELECT 1 FROM outage_records
            WHERE elevator_id = ? AND date = ? AND origin = 'direct'
            LIMIT 1
            """,
            (elevator_id, day_iso),
        ).fetchone()
        if direct_row is not None:
            # 原接口登记的日报同梯同日优先：外报保留逻辑归属但不进有效台账
            direct_priority += 1
            affected.add(elevator_id)
            continue
        conn.execute(
            """
            INSERT INTO outage_records(
                elevator_id, date, minutes, origin, ext_vendor, ext_report_no
            )
            VALUES (?, ?, ?, 'external', ?, ?)
            ON CONFLICT(elevator_id, date) DO UPDATE SET
                minutes = excluded.minutes,
                origin = 'external',
                ext_vendor = excluded.ext_vendor,
                ext_report_no = excluded.ext_report_no
            """,
            (elevator_id, day_iso, minutes, vendor_id, report_no),
        )
        effective += 1
        affected.add(elevator_id)

    # 4) 所有受影响电梯（旧落点 + 新落点）版本 +1，使试算缓存按版本重载
    versions: dict[str, int] = {}
    for elevator_id in sorted(affected):
        database.bump_version(conn, elevator_id)
        row = conn.execute(
            "SELECT version FROM ledger_version WHERE elevator_id = ?",
            (elevator_id,),
        ).fetchone()
        versions[elevator_id] = int(row["version"])

    source_records = len(report_rows)
    landed = len(new_landings)
    return {
        "source_records": source_records,
        "landed_records": landed,
        "effective_records": effective,
        "direct_priority_records": direct_priority,
        "unattributed_records": source_records - landed,
        "affected_elevators": sorted(affected),
        "ledger_versions": versions,
    }


# ---------------------------------------------------------------------------
# 对外写操作（各自一个原子事务）
# ---------------------------------------------------------------------------


def submit_report_batch(
    vendor_id: str,
    report_no: str,
    rows: list[tuple[str, Optional[int]]],
) -> dict:
    """按维保商 + 报表编号成批补报/更正每日停运分钟（整批原子）。

    rows: [(ISO 日报日期, 分钟数或 None)]。先 upsert 外报源账，再按当前归属
    对账落账；任何冲突/失败整体回滚，源账与台账照旧。
    """
    with database.write_tx() as conn:
        conn.executemany(
            """
            INSERT INTO vendor_reports(vendor_id, report_no, report_date, minutes)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(vendor_id, report_no, report_date)
            DO UPDATE SET minutes = excluded.minutes
            """,
            [(vendor_id, report_no, day, minutes) for day, minutes in rows],
        )
        stats = _reconcile_report(conn, vendor_id, report_no)
    stats["vendor_id"] = vendor_id
    stats["report_no"] = report_no
    stats["committed_rows"] = len(rows)
    return stats


def replace_attribution(
    vendor_id: str,
    report_no: str,
    intervals: list[tuple[str, str | date, str | date]],
) -> dict:
    """整份替换该编号的归属表并重新对账（整批原子，冲突则旧归属/台账照旧）。

    intervals 为空列表表示清空归属：该编号已报日报全部迁出有效台账、留在源账。
    """
    normalized = normalize_intervals(intervals)
    with database.write_tx() as conn:
        conn.execute(
            "DELETE FROM report_attributions WHERE vendor_id = ? AND report_no = ?",
            (vendor_id, report_no),
        )
        conn.executemany(
            """
            INSERT INTO report_attributions(
                vendor_id, report_no, elevator_id, start_date, end_date
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (vendor_id, report_no, eid, start.isoformat(), end.isoformat())
                for eid, start, end in normalized
            ],
        )
        stats = _reconcile_report(conn, vendor_id, report_no)
    stats["vendor_id"] = vendor_id
    stats["report_no"] = report_no
    stats["replaced_intervals"] = len(normalized)
    return stats


# ---------------------------------------------------------------------------
# 只读视图
# ---------------------------------------------------------------------------


def get_attribution(vendor_id: str, report_no: str) -> list[dict]:
    """返回该编号当前归属区间（按起日排序）。"""
    with database.get_conn() as conn:
        rows = conn.execute(
            """
            SELECT elevator_id, start_date, end_date
            FROM report_attributions
            WHERE vendor_id = ? AND report_no = ?
            ORDER BY start_date, elevator_id
            """,
            (vendor_id, report_no),
        ).fetchall()
    return [
        {
            "elevator_id": row["elevator_id"],
            "start_date": database._as_date(row["start_date"]),
            "end_date": database._as_date(row["end_date"]),
        }
        for row in rows
    ]


def list_report_records(vendor_id: str, report_no: str) -> dict:
    """列出该编号全部外报源账行及其解析/落账状态。

    landing_state:
    - ``unattributed``：无区间覆盖，只留在源账；
    - ``effective``：已作为 external 行进入该梯有效台账；
    - ``direct_priority``：解析到梯同日存在原接口直登行，有效台账用直登值。
    """
    with database.get_conn() as conn:
        report_rows = conn.execute(
            """
            SELECT report_date, minutes
            FROM vendor_reports
            WHERE vendor_id = ? AND report_no = ?
            ORDER BY report_date
            """,
            (vendor_id, report_no),
        ).fetchall()
        landing_rows = conn.execute(
            """
            SELECT report_date, elevator_id
            FROM external_landings
            WHERE vendor_id = ? AND report_no = ?
            """,
            (vendor_id, report_no),
        ).fetchall()
        landing_map = {
            database._as_date(row["report_date"]).isoformat(): row["elevator_id"]
            for row in landing_rows
        }

        items: list[dict] = []
        counts = {"unattributed": 0, "effective": 0, "direct_priority": 0}
        for row in report_rows:
            day = database._as_date(row["report_date"])
            day_iso = day.isoformat()
            elevator_id = landing_map.get(day_iso)
            state = "unattributed"
            if elevator_id is not None:
                direct = conn.execute(
                    """
                    SELECT 1 FROM outage_records
                    WHERE elevator_id = ? AND date = ? AND origin = 'direct'
                    LIMIT 1
                    """,
                    (elevator_id, day_iso),
                ).fetchone()
                state = "direct_priority" if direct is not None else "effective"
                counts[state] += 1
            else:
                counts["unattributed"] += 1
            items.append(
                {
                    "date": day,
                    "minutes": None if row["minutes"] is None else int(row["minutes"]),
                    "elevator_id": elevator_id,
                    "landing_state": state,
                }
            )

    return {
        "vendor_id": vendor_id,
        "report_no": report_no,
        "total_records": len(items),
        "unattributed_records": counts["unattributed"],
        "landed_records": counts["effective"] + counts["direct_priority"],
        "effective_records": counts["effective"],
        "direct_priority_records": counts["direct_priority"],
        "records": items,
    }


def list_vendor_reports(vendor_id: str) -> list[dict]:
    """列出某维保商下出现过的报表编号及外报/归属规模。"""
    with database.get_conn() as conn:
        rows = conn.execute(
            """
            SELECT r.report_no AS report_no,
                   COUNT(*) AS record_count,
                   SUM(CASE WHEN l.elevator_id IS NOT NULL THEN 1 ELSE 0 END) AS landed_count
            FROM vendor_reports r
            LEFT JOIN external_landings l
              ON l.vendor_id = r.vendor_id
             AND l.report_no = r.report_no
             AND l.report_date = r.report_date
            WHERE r.vendor_id = ?
            GROUP BY r.report_no
            ORDER BY r.report_no
            """,
            (vendor_id,),
        ).fetchall()
        interval_rows = conn.execute(
            """
            SELECT report_no, COUNT(*) AS interval_count
            FROM report_attributions
            WHERE vendor_id = ?
            GROUP BY report_no
            """,
            (vendor_id,),
        ).fetchall()
    interval_map = {row["report_no"]: int(row["interval_count"]) for row in interval_rows}
    return [
        {
            "report_no": row["report_no"],
            "record_count": int(row["record_count"]),
            "landed_count": int(row["landed_count"] or 0),
            "attribution_intervals": interval_map.get(row["report_no"], 0),
        }
        for row in rows
    ]
