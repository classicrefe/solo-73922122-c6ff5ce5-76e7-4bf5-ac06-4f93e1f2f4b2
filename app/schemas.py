"""Request/response schemas for the repair work-order API."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


MAX_BROKEN_INTERVALS = 20


class BrokenIntervalIn(BaseModel):
    left: int = Field(..., ge=1, description="脱线区间起点（1 基）")
    right: int = Field(..., ge=1, description="脱线区间终点（1 基，含）")

    @model_validator(mode="after")
    def _order(self) -> "BrokenIntervalIn":
        if self.right < self.left:
            raise ValueError("脱线区间 right 必须 >= left")
        return self


class SegmentIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, description="剪线段名称，同一工单内唯一")
    length: int = Field(..., ge=1, le=1_000_000, description="该剪线段的针数")
    broken_intervals: list[BrokenIntervalIn] = Field(
        default_factory=list, max_length=MAX_BROKEN_INTERVALS, description="脱线区间，至多 20 处"
    )
    lock_needles: list[int] | None = Field(
        default=None,
        description="可锁线的完好针号；省略时默认所有非脱线针都可锁线。",
    )

    @field_validator("lock_needles")
    @classmethod
    def _needle_numbers(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        if any(v < 1 for v in value):
            raise ValueError("锁线针号必须 >= 1")
        return sorted(set(value))


class WorkOrderIn(BaseModel):
    piece_code: str = Field(..., min_length=1, max_length=200, description="件号/绣件编号")
    segments: list[SegmentIn] = Field(..., min_length=1, description="各剪线段")
    remaining_threadings: int = Field(
        ..., ge=0, description="剩余穿线次数；每次领工（补绣走针）消耗一次"
    )
    max_needles_per_pass: int = Field(
        ..., ge=1, description="单次补绣走针的针数上限（走针区间长度，含首尾锁线针）"
    )

    @model_validator(mode="after")
    def _check(self) -> "WorkOrderIn":
        names = [s.name for s in self.segments]
        if len(names) != len(set(names)):
            raise ValueError("同一工单内剪线段名称必须唯一")
        total = sum(len(s.broken_intervals) for s in self.segments)
        if total > MAX_BROKEN_INTERVALS:
            raise ValueError(f"每件工单的脱线区间至多 {MAX_BROKEN_INTERVALS} 处（当前 {total} 处）")
        return self


class ClaimIn(BaseModel):
    request_id: str | None = Field(
        default=None, max_length=128, description="可选幂等键；相同键重复领取返回原领取记录"
    )


class ReportIn(BaseModel):
    claim_id: int = Field(..., ge=1, description="要报工的领取记录号")
    completed: bool = Field(..., description="是否已走完整个工段并锁好尾线")
    request_id: str | None = Field(default=None, max_length=128, description="可选报工幂等键")


class PassOut(BaseModel):
    seq: int
    segment: str
    start: int
    end: int
    needles_sewn: int
    broken_needles: int
    good_needles_resewn: int
    covered_broken_intervals: list[list[int]]
    status: str  # pending / claimed / repaired


class PlanOut(BaseModel):
    version: int
    feasible: bool
    reason: str | None = None
    stop_notice: str | None = None
    total_good_needles_resewn: int | None = None
    pass_count: int
    passes: list[PassOut]


class SegmentOut(BaseModel):
    name: str
    length: int
    lock_needles: list[int]
    broken_intervals: list[list[int]]
    pending_intervals: list[list[int]]
    repaired_intervals: list[list[int]]


class ProgressOut(BaseModel):
    initial_intervals: int
    repaired_intervals: int
    pending_intervals: int
    initial_broken_needles: int
    threadings_consumed: int


class OpenClaimOut(BaseModel):
    claim_id: int
    plan_version: int
    pass_seq: int
    pass_: dict = Field(..., alias="pass")
    threading_consumed: int
    remaining_after: int
    created_at: str
    reported_at: str | None = None
    report_completed: bool | None = None

    model_config = {"populate_by_name": True}


class RecoveryOut(BaseModel):
    """旧库恢复状态：clean（本版新建/账目一致）、recovered（已恢复并换清单）、
    held（存在已领未报旧段，结清后再换清单）、failed（恢复失败，原账保留、停发工段）。"""

    status: str
    open_claim_id: int | None = None
    staged_version: int | None = None
    activated_version: int | None = None
    error: str | None = None
    detail: dict = Field(default_factory=dict)
    updated_at: str | None = None


class WorkOrderOut(BaseModel):
    id: str
    piece_code: str
    status: str
    machine_stopped: bool
    remaining_threadings: int
    max_needles_per_pass: int
    stop_notice: str | None = None
    plan: PlanOut
    segments: list[SegmentOut]
    progress: ProgressOut
    open_claim: OpenClaimOut | None = None
    recovery: RecoveryOut | None = None
    created_at: str
    updated_at: str


class ClaimOut(BaseModel):
    claim_id: int
    order_id: str
    plan_version: int
    pass_: dict = Field(..., alias="pass")
    threading_consumed: int
    remaining_threadings: int
    reused: bool = False

    model_config = {"populate_by_name": True}
