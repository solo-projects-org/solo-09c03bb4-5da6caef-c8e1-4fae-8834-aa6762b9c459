"""算法与 API 的 pytest 复核用例。

覆盖：
1. 手造数据的最优分段与均值/SSE 正确性
2. 缺报日不参与实报计数与均值
3. 每段至少 7 天实报的硬约束（含无可行分段的说明）
4. 只能从完工次日切段
5. 批量更正失败回滚，原台账不变
6. 同版本只换段数时缓存命中、不重读逐日明细
"""

from __future__ import annotations

import os
import tempfile
from datetime import date, timedelta

import pytest

# 每个测试用独立临时数据库
_tmp_dir = tempfile.mkdtemp(prefix="elevator_test_")
os.environ["ELEVATOR_DB"] = os.path.join(_tmp_dir, "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from app import database, ledger_cache  # noqa: E402
from app.main import app  # noqa: E402
from app.segmentation import find_best_segmentation  # noqa: E402


def _date_range(start: date, n: int) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def test_known_two_segment_minimizes_sse() -> None:
    """21 天：前 10 天恒为 100，后 11 天恒为 50；完工次日为下标 10。

    两段各自 SSE=0，是总平方差最小的唯一切法；整段 SSE 必然 > 0。
    """
    dates = _date_range(date(2026, 1, 1), 21)
    minutes = [100] * 10 + [50] * 11
    completed = [dates[9]]  # 完工日 1/10，次日 1/11 = 下标 10

    result = find_best_segmentation(dates, minutes, completed, k=2, min_reported=7)
    assert result.feasible
    assert result.total_sse == 0.0
    assert len(result.segments) == 2
    s1, s2 = result.segments
    assert (s1.start_date, s1.end_date) == (dates[0], dates[9])
    assert (s2.start_date, s2.end_date) == (dates[10], dates[20])
    assert s1.mean_minutes == 100.0 and s2.mean_minutes == 50.0
    assert s1.reported_days == 10 and s2.reported_days == 11
    assert s1.cut_after_completed_date is None
    assert s2.cut_after_completed_date == completed[0]

    whole = find_best_segmentation(dates, minutes, completed, k=1, min_reported=7)
    assert whole.feasible and whole.total_sse and whole.total_sse > 0


def test_missing_days_excluded_from_mean_and_count() -> None:
    """20 天中 3 天缺报，实报 17 天，缺报天数正确且均值只按实报算。"""
    dates = _date_range(date(2026, 1, 1), 20)
    minutes: list[int | None] = [60] * 20
    for idx in (2, 9, 17):
        minutes[idx] = None
    result = find_best_segmentation(dates, minutes, [], k=1, min_reported=7)
    assert result.feasible
    seg = result.segments[0]
    assert seg.days == 20
    assert seg.reported_days == 17
    assert seg.missing_days == 3
    assert seg.mean_minutes == 60.0
    assert seg.sse == 0.0


def test_min_reported_constraint_and_infeasible_message() -> None:
    """完工次日把数据切成 10+10，但要求每段 11 天实报 → 2 段不可行，给出说明。"""
    dates = _date_range(date(2026, 1, 1), 20)
    minutes = [10] * 20
    completed = [dates[9]]
    result = find_best_segmentation(dates, minutes, completed, k=2, min_reported=11)
    assert not result.feasible
    assert result.max_feasible_segments == 1
    assert "最多只能切出 1 段" in result.reason

    # k 超过候选边界数+1 同样不可行
    too_many = find_best_segmentation(dates, minutes, completed, k=5, min_reported=7)
    assert not too_many.feasible and too_many.max_feasible_segments == 2


def test_cuts_only_on_day_after_completion() -> None:
    """完工日落在台账最后一天（次日无数据）不产生边界；无边界时 k=2 不可行。"""
    dates = _date_range(date(2026, 1, 1), 20)
    minutes = [10] * 20
    completed = [dates[-1]]  # 次日不在台账内
    result = find_best_segmentation(dates, minutes, completed, k=2, min_reported=7)
    assert not result.feasible
    assert result.candidate_cuts == 0

    # 完工日当天本身不允许切段，必须是次日
    completed2 = [dates[10]]  # 次日下标 11
    ok = find_best_segmentation(dates, minutes, completed2, k=2, min_reported=7)
    assert ok.feasible
    assert ok.segments[1].start_date == dates[11]


def test_dp_picks_minimum_sse_among_multiple_cuts() -> None:
    """两个候选边界，验证 DP 选 SSE 更小的切法。"""
    dates = _date_range(date(2026, 1, 1), 28)
    # 真实断点在下标 14（前后两段各自恒定）
    minutes = [30] * 14 + [90] * 14
    completed = [dates[9], dates[13]]  # 候选切段下标 10 和 14
    result = find_best_segmentation(dates, minutes, completed, k=2, min_reported=7)
    assert result.feasible and result.total_sse == 0.0
    assert result.segments[1].start_date == dates[14]
    assert result.segments[1].cut_after_completed_date == dates[13]


def test_max_feasible_segments_independent_of_requested_k() -> None:
    """最大可行段数是台账客观属性，不应随请求的 k 变小而被少算。"""
    dates = _date_range(date(2026, 3, 1), 30)
    minutes = [10] * 30
    completed = [dates[9], dates[19]]  # 候选切段下标 10、20，最多 3 段
    small_k = find_best_segmentation(dates, minutes, completed, k=1, min_reported=7)
    large_k = find_best_segmentation(dates, minutes, completed, k=3, min_reported=7)
    assert small_k.max_feasible_segments == large_k.max_feasible_segments == 3


client = TestClient(app)
# TestClient 不进入 lifespan 时不会触发表初始化，测试中显式建表
database.init_db()


def test_api_full_flow_rollback_and_cache() -> None:
    eid = "EL-TEST-01"
    dates = _date_range(date(2026, 1, 1), 21)
    records = [
        {"date": d.isoformat(), "minutes": None if i in (3, 17) else (100 if i < 10 else 50)}
        for i, d in enumerate(dates)
    ]
    r = client.put(f"/api/elevators/{eid}/outage", json={"elevator_id": eid, "records": records})
    assert r.status_code == 200 and r.json()["committed_rows"] == 21

    r = client.put(
        f"/api/elevators/{eid}/maintenance",
        json={"elevator_id": eid, "completed_dates": [dates[9].isoformat()]},
    )
    assert r.status_code == 200

    # 首次试算：缓存未命中
    r = client.post("/api/segments/try", json={"elevator_id": eid, "k": 2})
    body = r.json()
    assert r.status_code == 200 and body["feasible"]
    assert body["cache_hit"] is False
    assert body["segments"][1]["mean_delta_vs_previous"] == -50.0

    # 只换段数再查：同版本，缓存命中，不重读逐日明细
    r = client.post("/api/segments/try", json={"elevator_id": eid, "k": 1})
    assert r.json()["cache_hit"] is True

    # 非法报文（重复日期、分钟越界）被拒，台账不变
    bad = client.put(
        f"/api/elevators/{eid}/outage",
        json={
            "elevator_id": eid,
            "records": [
                {"date": dates[0].isoformat(), "minutes": 1},
                {"date": dates[0].isoformat(), "minutes": 2},
            ],
        },
    )
    assert bad.status_code == 422
    bad2 = client.put(
        f"/api/elevators/{eid}/outage",
        json={"elevator_id": eid, "records": [{"date": dates[0].isoformat(), "minutes": 9999}]},
    )
    assert bad2.status_code == 422

    summary = client.get(f"/api/elevators/{eid}/ledger").json()
    assert summary["reported_days"] == 19 and summary["missing_days"] == 2

    # 补报一个缺报日 → 版本 +1，再查缓存不命中且实报天数变为 20
    version_before = summary["ledger_version"]
    client.put(
        f"/api/elevators/{eid}/outage",
        json={"elevator_id": eid, "records": [{"date": dates[3].isoformat(), "minutes": 99}]},
    )
    r = client.post("/api/segments/try", json={"elevator_id": eid, "k": 1})
    body = r.json()
    assert body["cache_hit"] is False
    assert body["ledger_version"] == version_before + 1
    assert body["segments"][0]["reported_days"] == 20


def test_api_infeasible_segmentation_explained() -> None:
    eid = "EL-TEST-02"
    dates = _date_range(date(2026, 2, 1), 10)  # 只有 10 天，任何 7+7 切法都不可行
    records = [{"date": d.isoformat(), "minutes": 30} for d in dates]
    client.put(f"/api/elevators/{eid}/outage", json={"elevator_id": eid, "records": records})
    client.put(
        f"/api/elevators/{eid}/maintenance",
        json={"elevator_id": eid, "completed_dates": [dates[4].isoformat()]},
    )
    r = client.post("/api/segments/try", json={"elevator_id": eid, "k": 2})
    body = r.json()
    assert r.status_code == 200 and body["feasible"] is False
    assert body["reason"] and body["segments"] == []
