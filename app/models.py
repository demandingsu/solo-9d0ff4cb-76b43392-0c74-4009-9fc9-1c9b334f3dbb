"""Pydantic request/response models."""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

MAX_CHANGES = 6
MAX_EXTRA_POINTS = 3
MAX_EXTRA_SECONDS = 20


class CueIn(BaseModel):
    scheduled_second: int = Field(ge=0, description="预定开时秒数（非负整数）")
    extra_cap: int = Field(
        ge=0,
        le=MAX_EXTRA_SECONDS,
        description="该提示前允许追加的整秒补时上限（0-20）",
    )


class CueBulkIn(BaseModel):
    cues: list[CueIn] = Field(min_length=1, max_length=100)


class CueOut(BaseModel):
    id: int
    scheduled_second: int
    extra_cap: int


class ChangeIn(BaseModel):
    actor: str = Field(min_length=1, max_length=80)
    exit_cue: int = Field(description="离台提示号（cue id）")
    return_cue: int = Field(description="返场提示号（cue id）")
    duration_seconds: int = Field(ge=1, description="试穿/换装时长，整秒")


class DurationPatch(BaseModel):
    duration_seconds: int = Field(ge=1)


class ChangeOut(BaseModel):
    id: int
    actor: str
    exit_cue: int
    return_cue: int
    duration_seconds: int
    created_seq: int


class ExtraEntry(BaseModel):
    cue_id: int
    extra_seconds: int


class TimelineEntry(BaseModel):
    cue_id: int
    scheduled_second: int
    extra_seconds: int
    adjusted_second: int


class Assignment(BaseModel):
    change_id: int
    actor: str
    exit_cue: int
    return_cue: int
    start_second: int
    end_second: int


class ScheduleJobOut(BaseModel):
    id: int
    status: str
    stale: bool
    current_version: int
    input_version: int
    total_extra: Optional[int] = None
    extras: list[ExtraEntry] = []
    timeline: list[TimelineEntry] = []
    assignments: list[Assignment] = []
    permutation: list[int] = []
    reasons: list[str] = []
    error: Optional[str] = None
    created_at: str
    finished_at: Optional[str] = None
    hint: Optional[str] = None
