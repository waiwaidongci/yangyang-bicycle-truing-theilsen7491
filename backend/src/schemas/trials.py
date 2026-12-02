"""Request/response contracts for the paired spoke-cap trial API."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.domain import trial

_RIM_ID = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
_NOTE = Field(default=None, min_length=1, max_length=600)


class RimEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rim_id: str = _RIM_ID
    bench_kind: str = Field(min_length=1, max_length=64)
    estimate_minutes: float = Field(ge=0, le=1800)
    out_of_range: bool = False


class TrialCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    run_id: UUID | None = None
    rims: list[RimEstimate] | None = Field(default=None, min_length=2, max_length=5000)
    seed: int = Field(default=trial.DEFAULT_LOTTERY_SEED, ge=0, le=2_147_483_647)
    missing_hours_low: float = Field(default=trial.MISSING_HOURS_LOW, ge=0, le=24)
    missing_hours_high: float = Field(default=trial.MISSING_HOURS_HIGH, ge=0, le=24)

    @model_validator(mode="after")
    def _require_source(self):
        if self.run_id is None and not self.rims:
            raise ValueError("Provide run_id of an approved release or explicit rims.")
        if self.missing_hours_high < self.missing_hours_low:
            raise ValueError("missing_hours_high must be >= missing_hours_low.")
        return self


class WorkRecordInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rim_id: str = _RIM_ID
    minutes: float = Field(ge=0, le=1440)
    note: str | None = Field(default=None, max_length=300)


class WorkRecordsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    records: list[WorkRecordInput] = Field(min_length=1, max_length=5000)


class CorrectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rim_id: str = _RIM_ID
    minutes: float = Field(ge=0, le=1440)
    note: str = Field(min_length=4, max_length=600)


class CorrectionsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    corrections: list[CorrectionInput] = Field(min_length=1, max_length=5000)


class SwitchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rim_id: str = _RIM_ID
    to_method: Literal["new", "old"]
    at: datetime | None = None
    note: str | None = Field(default=None, max_length=600)


class SwitchEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    switches: list[SwitchInput] = Field(min_length=1, max_length=5000)


class OrderIssueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rim_ids: list[str] = Field(min_length=1, max_length=500)


class StartReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_no: str = Field(min_length=1, max_length=64, pattern=r"^NWO-[A-Za-z0-9._-]+$")
    started_at: datetime
    offline: bool = True


class SyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    starts: list[StartReport] = Field(min_length=1, max_length=500)
    merged_at: datetime | None = None


class ReviewResolveInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["confirm_original", "void_order"]
    note: str = Field(min_length=8, max_length=600)


class TrialListItem(BaseModel):
    id: UUID
    name: str
    state: str
    seed: int
    created_at: datetime
    updated_at: datetime
