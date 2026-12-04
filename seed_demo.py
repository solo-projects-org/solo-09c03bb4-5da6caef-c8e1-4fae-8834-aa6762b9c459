"""灌入演示数据（幂等：重复执行只是 upsert/整份替换同样的数据）。

两套数据：

1. 原接口口径的演示电梯 EL-DEMO-01：60 天连续日期（2026-09-01 ~ 2026-10-30），
   3 个检修完工日、4 天缺报；由原接口同款批量函数写入，来源为 direct。
2. 维保商归属口径的演示：维保商 VENDOR-A 复用报表编号 RPT-REUSE-01，
   2026-09-01 ~ 2026-09-30 共 30 份日报（2 天缺报），初始归属为两段首尾相接的
   半开区间，分别归 EL-ATT-01（9/1~9/15）与 EL-ATT-02（9/16~9/30）。
   ``scripts/try_attribution.sh`` 会把归属改成 20+10 并制造冲突退回。
"""

from __future__ import annotations

import random
from datetime import date, timedelta

from app import database, reporting

ELEVATOR_ID = "EL-DEMO-01"
START = date(2026, 9, 1)
DAYS = 60
# 完工日：次日下标分别为 15 / 32 / 47
COMPLETED_DATES = [
    START + timedelta(days=14),  # 2026-09-15
    START + timedelta(days=31),  # 2026-10-02
    START + timedelta(days=46),  # 2026-10-17
]
# 缺报日（下标）：分散在三段中
MISSING_INDEX = {6, 20, 38, 52}

# 维保商归属演示
VENDOR_ID = "VENDOR-A"
REPORT_NO = "RPT-REUSE-01"
ATT_ELEVATOR_1 = "EL-ATT-01"
ATT_ELEVATOR_2 = "EL-ATT-02"
ATT_START = date(2026, 9, 1)
ATT_DAYS = 30
ATT_MISSING_INDEX = {4, 24}  # 2026-09-05（EL-ATT-01 段）、2026-09-25（EL-ATT-02 段）


def build_rows() -> list[tuple[str, int | None]]:
    rng = random.Random(20260901)
    rows: list[tuple[str, int | None]] = []
    for i in range(DAYS):
        day = START + timedelta(days=i)
        if i < 15:
            base = 120
        elif i < 32:
            base = 80
        elif i < 47:
            base = 45
        else:
            base = 45
        if i in MISSING_INDEX:
            minutes: int | None = None  # 缺报留空
        else:
            minutes = max(0, int(rng.gauss(base, 8)))
        rows.append((day.isoformat(), minutes))
    return rows


def build_vendor_rows() -> list[tuple[str, int | None]]:
    """RPT-REUSE-01 的 30 份日报：前 15 天基准 100，后 15 天基准 60。"""
    rng = random.Random(20260901 + 1)
    rows: list[tuple[str, int | None]] = []
    for i in range(ATT_DAYS):
        day = ATT_START + timedelta(days=i)
        base = 100 if i < 15 else 60
        if i in ATT_MISSING_INDEX:
            minutes: int | None = None
        else:
            minutes = max(0, int(rng.gauss(base, 6)))
        rows.append((day.isoformat(), minutes))
    return rows


def seed_demo_elevator() -> None:
    outage_version = database.replace_outage_batch(ELEVATOR_ID, build_rows())
    maint_version = database.replace_maintenance_batch(
        ELEVATOR_ID, [d.isoformat() for d in COMPLETED_DATES]
    )
    ledger = database.load_ledger(ELEVATOR_ID)
    reported = [m for m in ledger["minutes"] if m is not None]
    print(
        f"seed direct demo: {ELEVATOR_ID}, outage version={outage_version}, "
        f"maintenance version={maint_version}, dates={len(ledger['dates'])} "
        f"reported={len(reported)} missing={len(ledger['minutes']) - len(reported)} "
        f"maintenance={[d.isoformat() for d in ledger['completed_dates']]}"
    )


def seed_vendor_attribution() -> None:
    # 先报源账（此时无归属，全部留在源账），再整份替换初始归属并对账落梯
    batch = reporting.submit_report_batch(VENDOR_ID, REPORT_NO, build_vendor_rows())
    intervals = [
        (ATT_ELEVATOR_1, date(2026, 9, 1).isoformat(), date(2026, 9, 16).isoformat()),
        (ATT_ELEVATOR_2, date(2026, 9, 16).isoformat(), date(2026, 10, 1).isoformat()),
    ]
    committed = reporting.replace_attribution(VENDOR_ID, REPORT_NO, intervals)
    print(
        f"seed vendor demo: {VENDOR_ID}/{REPORT_NO}, source={batch['source_records']} "
        f"intervals={committed['replaced_intervals']} "
        f"effective={committed['effective_records']} "
        f"unattributed={committed['unattributed_records']} "
        f"affected={committed['affected_elevators']} versions={committed['ledger_versions']}"
    )
    for eid in (ATT_ELEVATOR_1, ATT_ELEVATOR_2):
        ledger = database.load_ledger(eid)
        reported = [m for m in ledger["minutes"] if m is not None]
        print(
            f"  ledger {eid}: days={len(ledger['dates'])} reported={len(reported)} "
            f"missing={len(ledger['minutes']) - len(reported)} "
            f"range={ledger['dates'][0].isoformat()}..{ledger['dates'][-1].isoformat()}"
        )


def main() -> None:
    database.init_db()
    seed_demo_elevator()
    seed_vendor_attribution()
    print("seed done.")


if __name__ == "__main__":
    main()
