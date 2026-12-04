"""灌入一部演示电梯的连续日期台账（幂等：重复执行只是 upsert 同样的数据）。

演示电梯 EL-DEMO-01，60 天连续日期（2026-09-01 ~ 2026-10-30）：
- 3 次检修完工日，完工次日起停运分钟数整体下移一档（120 → 80 → 45）
- 每段内含随机波动；另有 4 天缺报留空（minutes = NULL）
"""

from __future__ import annotations

import random
from datetime import date, timedelta

from app import database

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


def main() -> None:
    database.init_db()
    outage_version = database.replace_outage_batch(ELEVATOR_ID, build_rows())
    maint_version = database.replace_maintenance_batch(
        ELEVATOR_ID, [d.isoformat() for d in COMPLETED_DATES]
    )
    print(f"seed done: {ELEVATOR_ID}, outage version={outage_version}, "
          f"maintenance version={maint_version}")
    ledger = database.load_ledger(ELEVATOR_ID)
    reported = [m for m in ledger["minutes"] if m is not None]
    print(
        f"dates={len(ledger['dates'])} reported={len(reported)} "
        f"missing={len(ledger['minutes']) - len(reported)} "
        f"maintenance={[d.isoformat() for d in ledger['completed_dates']]}"
    )


if __name__ == "__main__":
    main()
