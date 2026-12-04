"""请求/响应 Pydantic 模型（Pydantic v2）。"""

from __future__ import annotations

from datetime import date
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class OutageRow(BaseModel):
    date: date
    # 缺报留空：传 null；实报必须是非负整数分钟
    minutes: Optional[int] = Field(default=None, ge=0, le=24 * 60)


class OutageBatchRequest(BaseModel):
    elevator_id: str = Field(min_length=1, max_length=64)
    records: list[OutageRow] = Field(min_length=1)

    @field_validator("records")
    @classmethod
    def _no_duplicate_dates(cls, value: list[OutageRow]) -> list[OutageRow]:
        days = [row.date for row in value]
        if len(set(days)) != len(days):
            raise ValueError("同一批记录中存在重复日期，请合并后再提交")
        return value


class MaintenanceBatchRequest(BaseModel):
    elevator_id: str = Field(min_length=1, max_length=64)
    completed_dates: list[date] = Field(min_length=1)

    @field_validator("completed_dates")
    @classmethod
    def _no_duplicate_dates(cls, value: list[date]) -> list[date]:
        if len(set(value)) != len(value):
            raise ValueError("同一批完工日中存在重复日期，请去重后再提交")
        return value


class SegmentTrialRequest(BaseModel):
    elevator_id: str = Field(min_length=1, max_length=64)
    k: int = Field(ge=1, description="指定段数")


class SegmentOut(BaseModel):
    index: int
    start_date: date
    end_date: date
    days: int
    reported_days: int
    missing_days: int
    mean_minutes: float
    sse: float
    cut_after_completed_date: Optional[date] = None
    mean_delta_vs_previous: Optional[float] = None  # 与上一段均值之差，直观体现“变了一档”


class SegmentTrialResponse(BaseModel):
    elevator_id: str
    k: int
    feasible: bool
    reason: Optional[str]
    total_sse: Optional[float]
    max_feasible_segments: int
    candidate_cuts: int
    ledger_version: int
    cache_hit: bool
    segments: list[SegmentOut]


class BatchCommitResponse(BaseModel):
    elevator_id: str
    committed_rows: int
    ledger_version: int
    message: str


class LedgerSummaryResponse(BaseModel):
    elevator_id: str
    ledger_version: int
    date_from: Optional[date]
    date_to: Optional[date]
    total_days: int
    reported_days: int
    missing_days: int
    maintenance_completed_dates: list[date]
    overall_mean_minutes: Optional[float]
