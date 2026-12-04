"""维保商报表编号归属 / 外报迁移 / 冲突退回的 API 与事务用例。

每个用例通过 monkeypatch 把 ELEVATOR_DB 指到独立临时库，避免与
test_segmentation.py 的模块级临时库互相干扰。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import database, ledger_cache, reporting
from app.main import app

client = TestClient(app)

V = "VENDOR-A"
R1 = "RPT-REUSE-01"
R2 = "RPT-CONFLICT-02"
A1 = "EL-ATT-01"
A2 = "EL-ATT-02"


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("ELEVATOR_DB", str(tmp_path / "attribution_test.db"))
    ledger_cache.invalidate()
    database.init_db()
    yield
    ledger_cache.invalidate()


def day(base: date, i: int) -> str:
    return (base + timedelta(days=i)).isoformat()


def put_records(vendor: str, report_no: str, records: list[dict], expected: int = 200):
    resp = client.put(
        f"/api/vendors/{vendor}/reports/{report_no}/records",
        json={"vendor_id": vendor, "report_no": report_no, "records": records},
    )
    assert resp.status_code == expected, resp.text
    return resp


def put_attribution(
    vendor: str, report_no: str, intervals: list[dict], expected: int = 200
):
    resp = client.put(
        f"/api/vendors/{vendor}/reports/{report_no}/attribution",
        json={"vendor_id": vendor, "report_no": report_no, "attributions": intervals},
    )
    assert resp.status_code == expected, resp.text
    return resp


def iv(eid: str, start: str, end: str) -> dict:
    return {"elevator_id": eid, "start_date": start, "end_date": end}


def ledger_summary(eid: str) -> dict:
    return client.get(f"/api/elevators/{eid}/ledger").json()


def trial(eid: str, k: int = 1) -> dict:
    resp = client.post("/api/segments/try", json={"elevator_id": eid, "k": k})
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# 归属区间校验
# ---------------------------------------------------------------------------


def test_interval_rules_half_open_no_overlap_and_path_mismatch() -> None:
    # 止日 <= 起日 -> 422
    bad_range = put_attribution(V, "R-BAD-RANGE", [iv(A1, "2026-09-10", "2026-09-10")], 422)
    assert "end_date" in bad_range.text or "止日" in bad_range.text

    # 重叠 -> 422，报文说明重叠
    overlap = put_attribution(
        V,
        "R-OVERLAP",
        [iv(A1, "2026-09-01", "2026-09-20"), iv(A2, "2026-09-10", "2026-09-30")],
        422,
    )
    assert "重叠" in overlap.text

    # 首尾相接（前止 == 后起）合法：半开区间 [9/1,9/16) + [9/16,10/1)
    ok = put_attribution(
        V, R1, [iv(A1, "2026-09-01", "2026-09-16"), iv(A2, "2026-09-16", "2026-10-01")]
    )
    assert ok.status_code == 200 and ok.json()["replaced_intervals"] == 2

    # 路径与报文 vendor/report 不一致 -> 400
    mismatch = client.put(
        f"/api/vendors/{V}/reports/{R1}/attribution",
        json={"vendor_id": "VENDOR-B", "report_no": R1, "attributions": []},
    )
    assert mismatch.status_code == 400

    # 同批外报重复日期 / 分钟越界 -> 422
    dup = put_records(V, "R-DUP", [{"date": "2026-09-01", "minutes": 1},
                                  {"date": "2026-09-01", "minutes": 2}], 422)
    assert dup.status_code == 422
    put_records(V, "R-BAD-MIN", [{"date": "2026-09-01", "minutes": 9999}], 422)


def test_normalize_intervals_unit() -> None:
    # 相邻合法
    norm = reporting.normalize_intervals(
        [(A1, date(2026, 9, 16), date(2026, 10, 1)), (A1, date(2026, 9, 1), date(2026, 9, 16))]
    )
    assert [n[1] for n in norm] == [date(2026, 9, 1), date(2026, 9, 16)]
    with pytest.raises(ValueError, match="重叠"):
        reporting.normalize_intervals(
            [(A1, "2026-09-01", "2026-09-20"), (A2, "2026-09-19", "2026-09-21")]
        )
    with pytest.raises(ValueError, match="止日晚于起日"):
        reporting.normalize_intervals([(A1, "2026-09-01", "2026-09-01")])


# ---------------------------------------------------------------------------
# 无归属留源账；半开区间按日报日期落梯
# ---------------------------------------------------------------------------


def test_report_without_attribution_stays_in_source() -> None:
    resp = put_records(
        V, R1,
        [{"date": "2026-09-01", "minutes": 100}, {"date": "2026-09-02", "minutes": None}],
    )
    body = resp.json()
    assert body["source_records"] == 2
    assert body["unattributed_records"] == 2
    assert body["landed_records"] == 0
    assert body["affected_elevators"] == []
    assert body["ledger_versions"] == {}

    view = client.get(f"/api/vendors/{V}/reports/{R1}/records").json()
    assert view["total_records"] == 2
    assert all(r["landing_state"] == "unattributed" and r["elevator_id"] is None for r in view["records"])

    # 源账有行，任何电梯的有效台账都没有这些日期
    with database.get_conn() as conn:
        src = conn.execute("SELECT COUNT(*) c FROM vendor_reports").fetchone()["c"]
        led = conn.execute("SELECT COUNT(*) c FROM outage_records").fetchone()["c"]
    assert src == 2 and led == 0


def test_half_open_intervals_attribute_by_report_date() -> None:
    base = date(2026, 9, 1)
    records = [{"date": day(base, i), "minutes": 100 + i} for i in range(10)]  # 9/1..9/10
    put_records(V, R1, records)
    put_attribution(
        V, R1, [iv(A1, "2026-09-01", "2026-09-06"), iv(A2, "2026-09-06", "2026-09-11")]
    )

    s1 = ledger_summary(A1)
    s2 = ledger_summary(A2)
    # [9/1,9/6) 含 9/1..9/5 共 5 天；边界日 9/6 属于第二段（JSON 中日期为 ISO 字符串）
    assert (s1["date_from"], s1["date_to"], s1["total_days"]) == (
        "2026-09-01", "2026-09-05", 5
    )
    assert (s2["date_from"], s2["date_to"], s2["total_days"]) == (
        "2026-09-06", "2026-09-10", 5
    )
    # 外报分钟按日报日期入账
    led1 = database.load_ledger(A1)
    assert led1["minutes"] == [100, 101, 102, 103, 104]
    led2 = database.load_ledger(A2)
    assert led2["minutes"] == [105, 106, 107, 108, 109]


# ---------------------------------------------------------------------------
# 归属变化 -> 已报日报迁入/迁出，两边摘要与分段都按新归属
# ---------------------------------------------------------------------------


def test_attribution_change_migrates_reports_and_versions() -> None:
    base = date(2026, 9, 1)
    records = [{"date": day(base, i), "minutes": 100 if i < 15 else 60} for i in range(30)]
    records[4]["minutes"] = None  # 9/5 缺报
    records[24]["minutes"] = None  # 9/25 缺报
    put_records(V, R1, records)
    put_attribution(
        V, R1, [iv(A1, "2026-09-01", "2026-09-16"), iv(A2, "2026-09-16", "2026-10-01")]
    )
    assert ledger_summary(A1)["total_days"] == 15
    assert ledger_summary(A2)["total_days"] == 15
    v1_before = ledger_summary(A1)["ledger_version"]
    v2_before = ledger_summary(A2)["ledger_version"]

    # 整份替换为 20+10
    put_attribution(
        V, R1, [iv(A1, "2026-09-01", "2026-09-21"), iv(A2, "2026-09-21", "2026-10-01")]
    )

    # 归属提交已使 A1/A2 缓存失效：改后首次试算缓存未命中且按新台账出数；
    # 同版本再查命中缓存（换不换 k 都不重读明细）
    t1 = trial(A1, 1)
    assert t1["feasible"] and t1["cache_hit"] is False
    assert t1["segments"][0]["reported_days"] == 19
    t1_again = trial(A1, 1)
    assert t1_again["cache_hit"] is True
    t2 = trial(A2, 1)
    assert t2["segments"][0]["reported_days"] == 9

    s1 = ledger_summary(A1)
    s2 = ledger_summary(A2)
    assert (s1["total_days"], s1["reported_days"], s1["missing_days"]) == (20, 19, 1)
    assert (s2["total_days"], s2["reported_days"], s2["missing_days"]) == (10, 9, 1)
    assert s1["ledger_version"] > v1_before and s2["ledger_version"] > v2_before

    # 旧电梯 A2 的 9/16..9/20 已迁出：A2 日期范围只剩 9/21..9/30
    assert (s2["date_from"], s2["date_to"]) == ("2026-09-21", "2026-09-30")
    # A1 拿到 9/16..9/20
    led1 = database.load_ledger(A1)
    assert led1["dates"][-1] == date(2026, 9, 20)
    assert date(2026, 9, 16) in led1["dates"]


def test_clear_attribution_moves_all_external_out_but_keeps_source() -> None:
    put_records(V, R1, [{"date": f"2026-09-0{i+1}", "minutes": 10} for i in range(5)])
    put_attribution(V, R1, [iv(A1, "2026-09-01", "2026-09-06")])
    assert ledger_summary(A1)["total_days"] == 5

    resp = put_attribution(V, R1, [])
    body = resp.json()
    assert body["replaced_intervals"] == 0
    assert body["landed_records"] == 0 and body["unattributed_records"] == 5
    assert body["affected_elevators"] == [A1]

    assert client.get(f"/api/vendors/{V}/reports/{R1}/attribution").json()["attributions"] == []
    view = client.get(f"/api/vendors/{V}/reports/{R1}/records").json()
    assert view["unattributed_records"] == 5 and view["effective_records"] == 0
    assert ledger_summary(A1)["total_days"] == 0
    with database.get_conn() as conn:
        n_ext = conn.execute(
            "SELECT COUNT(*) c FROM outage_records WHERE origin='external' AND ext_report_no=?",
            (R1,),
        ).fetchone()["c"]
        n_src = conn.execute("SELECT COUNT(*) c FROM vendor_reports").fetchone()["c"]
    assert n_ext == 0 and n_src == 5


# ---------------------------------------------------------------------------
# 冲突退回：归属替换与改报两条路径，源账/归属/台账/版本全部照旧
# ---------------------------------------------------------------------------


def _seed_r1_at_0905() -> None:
    put_records(V, R1, [{"date": "2026-09-05", "minutes": 120}])
    put_attribution(V, R1, [iv(A1, "2026-09-01", "2026-09-10")])


def test_conflict_on_attribution_replace_rolls_back_all() -> None:
    _seed_r1_at_0905()
    # R2 已有 09-05 外报源账，但还没有归属
    put_records(V, R2, [{"date": "2026-09-05", "minutes": 77}])

    version_before = ledger_summary(A1)["ledger_version"]
    resp = put_attribution(V, R2, [iv(A1, "2026-09-05", "2026-09-06")], expected=409)
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "landing_conflict"
    conflicts = detail["conflicts"]
    assert len(conflicts) == 1
    c = conflicts[0]
    assert c["elevator_id"] == A1 and c["report_date"] == "2026-09-05"
    report_keys = {(r["vendor_id"], r["report_no"]) for r in c["reports"]}
    assert (V, R1) in report_keys and (V, R2) in report_keys

    # R2 归属替换整体回滚：仍是空归属
    attr = client.get(f"/api/vendors/{V}/reports/{R2}/attribution").json()
    assert attr["attributions"] == []
    # A1 台账版本不变；09-05 仍是 R1 的 120，没有 R2 痕迹
    assert ledger_summary(A1)["ledger_version"] == version_before
    led = database.load_ledger(A1)
    assert led["dates"] == [date(2026, 9, 5)] and led["minutes"] == [120]
    with database.get_conn() as conn:
        landings = conn.execute(
            "SELECT vendor_id, report_no FROM external_landings ORDER BY report_no"
        ).fetchall()
    assert [(r["vendor_id"], r["report_no"]) for r in landings] == [(V, R1)]


def test_conflict_on_report_batch_rolls_back_source_and_ledger() -> None:
    # R1 先拿到 11-11 归属区间，但当时没有 11-11 日报
    put_attribution(V, R1, [iv(A1, "2026-11-11", "2026-11-12")])
    # R3 的 11-11 外报先成功落 A1
    put_records(V, "R3", [{"date": "2026-11-11", "minutes": 55}])
    put_attribution(V, "R3", [iv(A1, "2026-11-11", "2026-11-12")])

    version_before = ledger_summary(A1)["ledger_version"]
    resp = put_records(V, R1, [{"date": "2026-11-11", "minutes": 120}], expected=409)
    assert resp.status_code == 409
    c = resp.json()["detail"]["conflicts"][0]
    assert c["elevator_id"] == A1 and c["report_date"] == "2026-11-11"
    keys = {r["report_no"] for r in c["reports"]}
    assert {R1, "R3"} <= keys

    # 被退回的 R1 源报不存在
    view = client.get(f"/api/vendors/{V}/reports/{R1}/records").json()
    assert all(r["date"] != "2026-11-11" for r in view["records"])
    # A1 版本不变；11-11 台账行仍是 R3 的 55（external 溯源 R3）
    assert ledger_summary(A1)["ledger_version"] == version_before
    with database.get_conn() as conn:
        row = conn.execute(
            "SELECT minutes, origin, ext_vendor, ext_report_no FROM outage_records "
            "WHERE elevator_id=? AND date='2026-11-11'",
            (A1,),
        ).fetchone()
    assert row["minutes"] == 55 and row["origin"] == "external"
    assert row["ext_report_no"] == "R3"


def test_report_batch_multi_rows_rolls_back_together_on_conflict() -> None:
    """一批两行中一行冲突：upsert 与对账同事务，整批（含不冲突行）全部回滚。"""
    # R1 先持有 A1 [9/1,9/10) 归属区间但尚无日报
    put_attribution(V, R1, [iv(A1, "2026-09-01", "2026-09-10")])
    # R2 的 09-05 外报已成功落到 A1 09-05
    put_records(V, R2, [{"date": "2026-09-05", "minutes": 77}])
    put_attribution(V, R2, [iv(A1, "2026-09-05", "2026-09-06")])
    version_before = ledger_summary(A1)["ledger_version"]

    # R1 一批补两天：09-05 撞 R2，09-06 不撞
    resp = put_records(
        V,
        R1,
        [{"date": "2026-09-05", "minutes": 120}, {"date": "2026-09-06", "minutes": 130}],
        expected=409,
    )
    c = resp.json()["detail"]["conflicts"][0]
    assert c["elevator_id"] == A1 and c["report_date"] == "2026-09-05"

    # 整批回滚：R1 源账一行都没有（连不冲突的 09-06 也没入库）
    view = client.get(f"/api/vendors/{V}/reports/{R1}/records").json()
    assert view["total_records"] == 0
    with database.get_conn() as conn:
        n_r1_src = conn.execute(
            "SELECT COUNT(*) c FROM vendor_reports WHERE report_no=?", (R1,)
        ).fetchone()["c"]
        row_0905 = conn.execute(
            "SELECT minutes, ext_report_no FROM outage_records "
            "WHERE elevator_id=? AND date='2026-09-05'",
            (A1,),
        ).fetchone()
        n_r1_led = conn.execute(
            "SELECT COUNT(*) c FROM outage_records WHERE ext_report_no=?", (R1,)
        ).fetchone()["c"]
    assert n_r1_src == 0 and n_r1_led == 0
    assert row_0905["minutes"] == 77 and row_0905["ext_report_no"] == R2
    assert ledger_summary(A1)["ledger_version"] == version_before


# ---------------------------------------------------------------------------
# 原接口直登优先；null 仍算缺报；改归属不碰无关电梯
# ---------------------------------------------------------------------------


def test_direct_registered_report_takes_priority_and_null_is_missing() -> None:
    base = date(2026, 1, 1)
    records = [{"date": day(base, i), "minutes": 100 + i} for i in range(8)]  # 1/1..1/8
    put_records(V, R1, records)
    put_attribution(V, R1, [iv(A1, "2026-01-01", "2026-01-09")])
    assert ledger_summary(A1)["reported_days"] == 8

    # 原接口把 1/3 登成 null（缺报），把 1/4 更正为 200：直登认领该梯同日
    r = client.put(
        f"/api/elevators/{A1}/outage",
        json={
            "elevator_id": A1,
            "records": [
                {"date": "2026-01-03", "minutes": None},
                {"date": "2026-01-04", "minutes": 200},
            ],
        },
    )
    assert r.status_code == 200, r.text

    summary = ledger_summary(A1)
    assert (summary["total_days"], summary["reported_days"], summary["missing_days"]) == (8, 7, 1)

    with database.get_conn() as conn:
        null_row = conn.execute(
            "SELECT minutes, origin, ext_vendor, ext_report_no FROM outage_records "
            "WHERE elevator_id=? AND date='2026-01-03'",
            (A1,),
        ).fetchone()
        high_row = conn.execute(
            "SELECT minutes, origin, ext_report_no FROM outage_records "
            "WHERE elevator_id=? AND date='2026-01-04'",
            (A1,),
        ).fetchone()
    assert null_row["minutes"] is None and null_row["origin"] == "direct"
    assert null_row["ext_vendor"] is None and null_row["ext_report_no"] is None
    assert high_row["minutes"] == 200 and high_row["origin"] == "direct"

    # 外报源账原值不变，落点视图标记 direct_priority（API 响应日期为 ISO 字符串）
    view = client.get(f"/api/vendors/{V}/reports/{R1}/records").json()
    by_date = {r["date"]: r for r in view["records"]}
    assert by_date["2026-01-03"]["minutes"] == 102  # i=2 -> 100+2
    assert by_date["2026-01-03"]["landing_state"] == "direct_priority"
    assert by_date["2026-01-04"]["landing_state"] == "direct_priority"

    # 分段只用 7 个实报日（1/3 null 剔除），且 1/4 的直登值 200 进入均值
    t = trial(A1, 1)
    assert t["feasible"]
    seg = t["segments"][0]
    assert seg["reported_days"] == 7 and seg["missing_days"] == 1
    # 实报值：100,101, null, 200(直登),104,105,106,107 -> 和 = 723? 计算见下
    assert seg["mean_minutes"] == round((100 + 101 + 200 + 104 + 105 + 106 + 107) / 7, 2)


def test_direct_row_before_attribution_is_never_overwritten() -> None:
    # 先通过原接口登记 A1 2026-09-10 = 999
    r = client.put(
        f"/api/elevators/{A1}/outage",
        json={"elevator_id": A1, "records": [{"date": "2026-09-10", "minutes": 999}]},
    )
    assert r.status_code == 200
    # 后提交外报并让归属覆盖同一天
    put_records(V, R1, [{"date": "2026-09-10", "minutes": 123}])
    put_attribution(V, R1, [iv(A1, "2026-09-10", "2026-09-11")])

    led = database.load_ledger(A1)
    assert led["minutes"] == [999]  # 直登优先，外报 123 没有覆盖
    view = client.get(f"/api/vendors/{V}/reports/{R1}/records").json()
    assert view["records"][0]["landing_state"] == "direct_priority"


def test_attribution_change_does_not_touch_unrelated_elevator() -> None:
    other = "EL-OTHER"
    dates = [day(date(2026, 5, 1), i) for i in range(10)]
    r = client.put(
        f"/api/elevators/{other}/outage",
        json={"elevator_id": other, "records": [{"date": d, "minutes": 42} for d in dates]},
    )
    assert r.status_code == 200
    other_version = ledger_summary(other)["ledger_version"]
    other_ledger_before = database.load_ledger(other)

    # R1 只在 A1/A2 之间迁移
    sep = date(2026, 9, 1)
    put_records(V, R1, [{"date": day(sep, i), "minutes": 10} for i in range(10)])
    put_attribution(V, R1, [iv(A1, "2026-09-01", "2026-09-11")])
    put_attribution(
        V, R1, [iv(A1, "2026-09-01", "2026-09-06"), iv(A2, "2026-09-06", "2026-09-11")]
    )

    other_summary = ledger_summary(other)
    assert other_summary["ledger_version"] == other_version
    other_ledger_after = database.load_ledger(other)
    assert other_ledger_after["dates"] == other_ledger_before["dates"]
    assert other_ledger_after["minutes"] == other_ledger_before["minutes"]


# ---------------------------------------------------------------------------
# 只读视图 / 列表 / 快照一致性
# ---------------------------------------------------------------------------


def test_vendor_reports_list_and_snapshot() -> None:
    put_records(V, R1, [{"date": "2026-09-01", "minutes": 10}])
    put_attribution(V, R1, [iv(A1, "2026-09-01", "2026-09-02")])
    put_records(V, R2, [{"date": "2026-10-01", "minutes": 20}])

    resp = client.get(f"/api/vendors/{V}/reports")
    assert resp.status_code == 200
    reports = {item["report_no"]: item for item in resp.json()["reports"]}
    assert reports[R1]["record_count"] == 1 and reports[R1]["landed_count"] == 1
    assert reports[R1]["attribution_intervals"] == 1
    assert reports[R2]["record_count"] == 1 and reports[R2]["landed_count"] == 0

    # 版本与明细来自同一份快照
    version, ledger = database.load_versioned_ledger(A1)
    assert version == ledger_summary(A1)["ledger_version"]
    assert ledger["dates"] == [date(2026, 9, 1)] and ledger["minutes"] == [10]


def test_original_api_flows_still_work_alongside_attribution() -> None:
    """原接口的检修完工日 + 分段在归属功能加入后保持可用。"""
    eid = "EL-LEGACY"
    base = date(2026, 3, 1)
    records = [
        {"date": day(base, i), "minutes": 100 if i < 10 else 50}
        for i in range(21)
    ]
    client.put(f"/api/elevators/{eid}/outage", json={"elevator_id": eid, "records": records})
    client.put(
        f"/api/elevators/{eid}/maintenance",
        json={"elevator_id": eid, "completed_dates": [day(base, 9)]},
    )
    t = trial(eid, 2)
    assert t["feasible"] and t["total_sse"] == 0.0
    assert t["segments"][1]["mean_minutes"] == 50.0
