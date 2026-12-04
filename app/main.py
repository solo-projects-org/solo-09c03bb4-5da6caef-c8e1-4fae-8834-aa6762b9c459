"""FastAPI 入口：分段复核接口。

端点
----
- GET  /health                         健康检查
- PUT  /api/elevators/{id}/outage      批量更正停运分钟数（缺报传 null），整批原子
- PUT  /api/elevators/{id}/maintenance 批量更正检修完工日，整批原子
- GET  /api/elevators/{id}/ledger      查看已提交台账摘要
- POST /api/segments/try               试算分段（同版本换 k 不重读逐日明细）
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from . import database, ledger_cache
from .config import MIN_REPORTED_DAYS_PER_SEGMENT
from .schemas import (
    BatchCommitResponse,
    LedgerSummaryResponse,
    MaintenanceBatchRequest,
    OutageBatchRequest,
    SegmentOut,
    SegmentTrialRequest,
    SegmentTrialResponse,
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
    ledger = database.load_ledger(elevator_id)
    dates, minutes = ledger["dates"], ledger["minutes"]
    reported = [m for m in minutes if m is not None]
    return LedgerSummaryResponse(
        elevator_id=elevator_id,
        ledger_version=database.get_version(elevator_id),
        date_from=dates[0] if dates else None,
        date_to=dates[-1] if dates else None,
        total_days=len(dates),
        reported_days=len(reported),
        missing_days=len(dates) - len(reported),
        maintenance_completed_dates=ledger["completed_dates"],
        overall_mean_minutes=round(sum(reported) / len(reported), 2) if reported else None,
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
