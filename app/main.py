"""FastAPI 入口：分段复核 + 维保商报表编号归属。

端点
----
- GET  /health                                              健康检查
- PUT  /api/elevators/{id}/outage                          原接口：按电梯批量更正
                                                           停运分钟（缺报传 null）
- PUT  /api/elevators/{id}/maintenance                     批量更正检修完工日
- GET  /api/elevators/{id}/ledger                          已提交台账摘要（一份快照）
- POST /api/segments/try                                   分段试算（同版本换 k 不重读明细）
- PUT  /api/vendors/{v}/reports/{no}/records              按维保商+编号成批补报/更正外报
- PUT  /api/vendors/{v}/reports/{no}/attribution          整份替换该编号归属表（半开区间）
- GET  /api/vendors/{v}/reports/{no}/attribution           查看归属表
- GET  /api/vendors/{v}/reports/{no}/records               查看外报源账与落账状态
- GET  /api/vendors/{v}/reports                            列出该维保商的报表编号
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from . import database, ledger_cache, reporting
from .config import MIN_REPORTED_DAYS_PER_SEGMENT
from .schemas import (
    AttributionReplaceRequest,
    AttributionViewResponse,
    BatchCommitResponse,
    LandingConflictDetail,
    LedgerSummaryResponse,
    MaintenanceBatchRequest,
    OutageBatchRequest,
    SegmentOut,
    SegmentTrialRequest,
    SegmentTrialResponse,
    VendorCommitResponse,
    VendorReportBatchRequest,
    VendorReportListResponse,
    VendorReportsResponse,
)
from .segmentation import find_best_segmentation


@asynccontextmanager
async def lifespan(_app: FastAPI):
    database.init_db()
    yield


app = FastAPI(
    title="电梯日停运时长分段复核服务",
    version="1.0.0",
    description=(
        "维保组复核：只允许从检修完工次日切段，每段至少 7 天实报，"
        "返回总平方差最小的分段方案。"
    ),
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# 批量更正：失败回滚，不改变原台账；成功后失效缓存
# ---------------------------------------------------------------------------


@app.put("/api/elevators/{elevator_id}/outage", response_model=BatchCommitResponse)
def replace_outage(elevator_id: str, payload: OutageBatchRequest) -> BatchCommitResponse:
    if payload.elevator_id != elevator_id:
        raise HTTPException(status_code=400, detail="路径与报文中的 elevator_id 不一致")
    rows = [(row.date.isoformat(), row.minutes) for row in payload.records]
    try:
        version = database.replace_outage_batch(elevator_id, rows)
    except Exception as exc:  # 事务已回滚，原台账不变
        raise HTTPException(status_code=500, detail=f"更正失败，台账未改动：{exc}") from exc
    ledger_cache.invalidate(elevator_id)
    return BatchCommitResponse(
        elevator_id=elevator_id,
        committed_rows=len(rows),
        ledger_version=version,
        message="批量更正已提交（upsert），试算将使用新台账。",
    )


@app.put("/api/elevators/{elevator_id}/maintenance", response_model=BatchCommitResponse)
def replace_maintenance(
    elevator_id: str, payload: MaintenanceBatchRequest
) -> BatchCommitResponse:
    if payload.elevator_id != elevator_id:
        raise HTTPException(status_code=400, detail="路径与报文中的 elevator_id 不一致")
    days = [day.isoformat() for day in payload.completed_dates]
    try:
        version = database.replace_maintenance_batch(elevator_id, days)
    except Exception as exc:  # 事务已回滚
        raise HTTPException(status_code=500, detail=f"更正失败，台账未改动：{exc}") from exc
    ledger_cache.invalidate(elevator_id)
    return BatchCommitResponse(
        elevator_id=elevator_id,
        committed_rows=len(days),
        ledger_version=version,
        message="检修完工日已提交（upsert），试算将使用新台账。",
    )


# ---------------------------------------------------------------------------
# 台账摘要
# ---------------------------------------------------------------------------


@app.get("/api/elevators/{elevator_id}/ledger", response_model=LedgerSummaryResponse)
def ledger_summary(elevator_id: str) -> LedgerSummaryResponse:
    # 版本号与逐日明细来自同一份已提交快照（同版本走缓存），不做两次独立读
    ledger = ledger_cache.get_ledger(elevator_id)
    dates, minutes = ledger.dates, ledger.minutes
    reported = [m for m in minutes if m is not None]
    return LedgerSummaryResponse(
        elevator_id=elevator_id,
        ledger_version=ledger.version,
        date_from=dates[0] if dates else None,
        date_to=dates[-1] if dates else None,
        total_days=len(dates),
        reported_days=len(reported),
        missing_days=len(dates) - len(reported),
        maintenance_completed_dates=ledger.completed_dates,
        overall_mean_minutes=round(sum(reported) / len(reported), 2) if reported else None,
    )


# ---------------------------------------------------------------------------
# 维保商报表编号归属：外报批量补报/更正、归属表整份替换与查询
# 所有写操作在 reporting 层的单个事务内完成；冲突 -> 409，整批退回。
# ---------------------------------------------------------------------------


def _conflict_http_exception(exc: reporting.LandingConflict) -> HTTPException:
    detail = LandingConflictDetail(
        message=(
            "改报或改归属后有两条外报会落到同一电梯同一天，已整批退回；"
            "外报源账、归属表与有效台账均保持原样。"
        ),
        conflicts=exc.conflicts,  # type: ignore[arg-type]
    )
    return HTTPException(status_code=409, detail=detail.model_dump(mode="json"))


def _invalidate_affected(versions: dict[str, int]) -> None:
    for elevator_id in versions:
        ledger_cache.invalidate(elevator_id)


@app.put(
    "/api/vendors/{vendor_id}/reports/{report_no}/records",
    response_model=VendorCommitResponse,
)
def put_vendor_report_records(
    vendor_id: str, report_no: str, payload: VendorReportBatchRequest
) -> VendorCommitResponse:
    if payload.vendor_id != vendor_id or payload.report_no != report_no:
        raise HTTPException(status_code=400, detail="路径中的维保商/报表编号与报文中不一致")
    rows = [(row.date.isoformat(), row.minutes) for row in payload.records]
    try:
        stats = reporting.submit_report_batch(vendor_id, report_no, rows)
    except reporting.LandingConflict as exc:
        raise _conflict_http_exception(exc) from exc
    except Exception as exc:  # 事务已回滚，源账与台账照旧
        raise HTTPException(status_code=500, detail=f"外报批量提交失败，整批未改动：{exc}") from exc
    _invalidate_affected(stats["ledger_versions"])
    return VendorCommitResponse(
        **stats,
        message=(
            f"外报 {stats['committed_rows']} 行已提交并按当前归属对账："
            f"{stats['effective_records']} 行入梯台账、"
            f"{stats['direct_priority_records']} 行被原接口直登优先遮蔽、"
            f"{stats['unattributed_records']} 行无归属留在源账。"
        ),
    )


@app.put(
    "/api/vendors/{vendor_id}/reports/{report_no}/attribution",
    response_model=VendorCommitResponse,
)
def put_report_attribution(
    vendor_id: str, report_no: str, payload: AttributionReplaceRequest
) -> VendorCommitResponse:
    if payload.vendor_id != vendor_id or payload.report_no != report_no:
        raise HTTPException(status_code=400, detail="路径中的维保商/报表编号与报文中不一致")
    intervals = [
        (row.elevator_id, row.start_date.isoformat(), row.end_date.isoformat())
        for row in payload.attributions
    ]
    try:
        stats = reporting.replace_attribution(vendor_id, report_no, intervals)
    except ValueError as exc:  # 服务层兜底的区间非法/重叠
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except reporting.LandingConflict as exc:
        raise _conflict_http_exception(exc) from exc
    except Exception as exc:  # 事务已回滚，旧归属与台账照旧
        raise HTTPException(status_code=500, detail=f"归属替换失败，整份归属与台账未改动：{exc}") from exc
    _invalidate_affected(stats["ledger_versions"])
    return VendorCommitResponse(
        **stats,
        message=(
            f"归属表已整份替换为 {stats['replaced_intervals']} 个区间并完成对账："
            f"{stats['effective_records']} 份外报在梯台账生效、"
            f"{stats['direct_priority_records']} 份被直登优先遮蔽、"
            f"{stats['unattributed_records']} 份无归属留在源账；"
            "已报日报已随新归属迁入/迁出对应电梯。"
        ),
    )


@app.get(
    "/api/vendors/{vendor_id}/reports/{report_no}/attribution",
    response_model=AttributionViewResponse,
)
def get_report_attribution(vendor_id: str, report_no: str) -> AttributionViewResponse:
    rows = reporting.get_attribution(vendor_id, report_no)
    return AttributionViewResponse(
        vendor_id=vendor_id,
        report_no=report_no,
        attributions=rows,  # type: ignore[arg-type]
    )


@app.get(
    "/api/vendors/{vendor_id}/reports/{report_no}/records",
    response_model=VendorReportListResponse,
)
def get_vendor_report_records(
    vendor_id: str, report_no: str
) -> VendorReportListResponse:
    return VendorReportListResponse(**reporting.list_report_records(vendor_id, report_no))


@app.get("/api/vendors/{vendor_id}/reports", response_model=VendorReportsResponse)
def list_vendor_reports(vendor_id: str) -> VendorReportsResponse:
    return VendorReportsResponse(
        vendor_id=vendor_id, reports=reporting.list_vendor_reports(vendor_id)
    )


# ---------------------------------------------------------------------------
# 分段试算：同一份已提交台账；同版本换段数不重读逐日明细
# ---------------------------------------------------------------------------


@app.post("/api/segments/try", response_model=SegmentTrialResponse)
def try_segments(payload: SegmentTrialRequest) -> SegmentTrialResponse:
    version_before = database.get_version(payload.elevator_id)
    cached_before = ledger_cache.cache_snapshot().get(payload.elevator_id)
    ledger = ledger_cache.get_ledger(payload.elevator_id)
    cache_hit = cached_before == version_before and version_before > 0

    result = find_best_segmentation(
        dates=ledger.dates,
        minutes=ledger.minutes,
        completed_dates=ledger.completed_dates,
        k=payload.k,
        min_reported=MIN_REPORTED_DAYS_PER_SEGMENT,
    )

    segments_out: list[SegmentOut] = []
    previous_mean: float | None = None
    for seg in result.segments:
        delta = None if previous_mean is None else round(seg.mean_minutes - previous_mean, 2)
        segments_out.append(
            SegmentOut(
                index=seg.index,
                start_date=seg.start_date,
                end_date=seg.end_date,
                days=seg.days,
                reported_days=seg.reported_days,
                missing_days=seg.missing_days,
                mean_minutes=seg.mean_minutes,
                sse=seg.sse,
                cut_after_completed_date=seg.cut_after_completed_date,
                mean_delta_vs_previous=delta,
            )
        )
        previous_mean = seg.mean_minutes

    return SegmentTrialResponse(
        elevator_id=payload.elevator_id,
        k=payload.k,
        feasible=result.feasible,
        reason=result.reason,
        total_sse=result.total_sse,
        max_feasible_segments=result.max_feasible_segments,
        candidate_cuts=result.candidate_cuts,
        ledger_version=ledger.version,
        cache_hit=cache_hit,
        segments=segments_out,
    )
