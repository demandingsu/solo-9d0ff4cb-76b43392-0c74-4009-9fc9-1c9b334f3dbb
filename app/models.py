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


class CueRevisionItemIn(CueIn):
    original_id: Optional[int] = Field(
        default=None,
        ge=1,
        description="保留提示的原号；新增提示不填。每个原号只能使用一次。",
    )


class CueRevisionIn(BaseModel):
    revision: int = Field(
        ge=0, description="取表时得到的提示表版次（GET /api/cues/revision）"
    )
    cues: list[CueRevisionItemIn] = Field(min_length=1, max_length=100)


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


class CueRevisionCueOut(CueOut):
    original_id: Optional[int] = Field(
        default=None, description="该提示的原号；新增提示为 null"
    )


class CueRevisionOut(BaseModel):
    revision: int = Field(description="改表后的新版次")
    cues: list[CueRevisionCueOut]
    changes: list[ChangeOut] = Field(
        default=[], description="改表后的换装（提示号已按新顺序更新）"
    )


class CueRevisionContext(BaseModel):
    revision: int = Field(description="当前提示表版次，改表时原样带回")
    cues: list[CueRevisionCueOut]


class RevisionConflictDetail(BaseModel):
    """409 body when a revision is stale or would orphan/invert references."""

    code: str
    message: str
    revision: Optional[int] = Field(
        default=None, description="当前（未改变的）提示表版次"
    )
    current_revision: Optional[int] = Field(
        default=None, description="仅 cue_table_changed 时给出"
    )
    affected_changes: list[ChangeOut] = Field(default=[])


class CueRevisionConflict(BaseModel):
    detail: RevisionConflictDetail


class ExtraEntry(BaseModel):
    cue_id: int
    extra_seconds: int
    cue_key: Optional[int] = None


class TimelineEntry(BaseModel):
    cue_id: int
    scheduled_second: int
    extra_seconds: int
    adjusted_second: int
    cue_key: Optional[int] = None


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
    cue_revision: Optional[int] = Field(
        default=None, description="本次结果所依据的提示表版次"
    )
