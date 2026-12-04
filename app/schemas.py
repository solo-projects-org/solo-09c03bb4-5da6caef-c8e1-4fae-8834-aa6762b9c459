"""请求/响应 Pydantic 模型（Pydantic v2）。"""

from __future__ import annotations

from datetime import date
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator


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


# ---------------------------------------------------------------------------
# 维保商报表编号归属（外报）
# ---------------------------------------------------------------------------


class VendorReportRow(BaseModel):
    date: date
    # 外报同样允许 null = 该日报缺报
    minutes: Optional[int] = Field(default=None, ge=0, le=24 * 60)


class VendorReportBatchRequest(BaseModel):
    vendor_id: str = Field(min_length=1, max_length=64)
    report_no: str = Field(min_length=1, max_length=128)
    records: list[VendorReportRow] = Field(min_length=1)

    @field_validator("records")
    @classmethod
    def _no_duplicate_dates(cls, value: list[VendorReportRow]) -> list[VendorReportRow]:
        days = [row.date for row in value]
        if len(set(days)) != len(days):
            raise ValueError("同一批外报记录中存在重复日报日期，请合并后再提交")
        return value


class AttributionRow(BaseModel):
    elevator_id: str = Field(min_length=1, max_length=64)
    start_date: date  # 含起日
    end_date: date    # 不含止日

    @model_validator(mode="after")
    def _half_open_range(self) -> "AttributionRow":
        if self.end_date <= self.start_date:
            raise ValueError(
                "归属区间必须满足 end_date > start_date（含起日、不含止日）"
            )
        return self


class AttributionReplaceRequest(BaseModel):
    vendor_id: str = Field(min_length=1, max_length=64)
    report_no: str = Field(min_length=1, max_length=128)
    # 空列表 = 整份清空该编号的归属表，已报日报全部迁出有效台账、留在源账
    attributions: list[AttributionRow] = Field(default_factory=list)

    @model_validator(mode="after")
    def _no_overlapping_intervals(self) -> "AttributionReplaceRequest":
        ordered = sorted(self.attributions, key=lambda row: (row.start_date, row.end_date))
        for prev, cur in zip(ordered, ordered[1:]):
            # 半开区间：cur.start == prev.end 是首尾相接，合法；严格小于才重叠
            if cur.start_date < prev.end_date:
                raise ValueError(
                    "同一维保商的同一报表编号不能有重叠区间："
                    f"电梯 {prev.elevator_id} [{prev.start_date}, {prev.end_date}) 与 "
                    f"电梯 {cur.elevator_id} [{cur.start_date}, {cur.end_date})；"
                    "含起日、不含止日，首尾相接允许"
                )
        return self


class AttributionItemOut(BaseModel):
    elevator_id: str
    start_date: date
    end_date: date


class AttributionViewResponse(BaseModel):
    vendor_id: str
    report_no: str
    attributions: list[AttributionItemOut]


class VendorReportRecordOut(BaseModel):
    date: date
    minutes: Optional[int]
    elevator_id: Optional[str] = None
    # unattributed=无归属留源账；effective=已入有效台账；direct_priority=原接口直登优先
    landing_state: str


class VendorReportListResponse(BaseModel):
    vendor_id: str
    report_no: str
    total_records: int
    unattributed_records: int
    landed_records: int
    effective_records: int
    direct_priority_records: int
    records: list[VendorReportRecordOut]


class VendorReportSummaryOut(BaseModel):
    report_no: str
    record_count: int
    landed_count: int
    attribution_intervals: int


class VendorReportsResponse(BaseModel):
    vendor_id: str
    reports: list[VendorReportSummaryOut]


class VendorCommitResponse(BaseModel):
    vendor_id: str
    report_no: str
    committed_rows: Optional[int] = None
    replaced_intervals: Optional[int] = None
    source_records: int
    landed_records: int
    effective_records: int
    direct_priority_records: int
    unattributed_records: int
    affected_elevators: list[str]
    ledger_versions: dict[str, int]
    message: str


class LandingConflictReport(BaseModel):
    vendor_id: str
    report_no: str


class LandingConflictItem(BaseModel):
    elevator_id: str
    report_date: date
    reports: list[LandingConflictReport]


class LandingConflictDetail(BaseModel):
    code: str = "landing_conflict"
    message: str
    conflicts: list[LandingConflictItem]
