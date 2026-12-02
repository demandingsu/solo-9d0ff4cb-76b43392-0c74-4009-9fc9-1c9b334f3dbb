"""FastAPI application: rehearsal cue / costume-change scheduling API."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, status

from . import database as db
from .models import (
    ChangeIn,
    ChangeOut,
    CueBulkIn,
    CueOut,
    DurationPatch,
    MAX_CHANGES,
    ScheduleJobOut,
)
from .worker import start_worker


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    start_worker()
    yield


app = FastAPI(
    title="排练调度 API",
    description=(
        "舞台提示补时与单人服装助理换装调度。可在最多三个提示前加整秒补时"
        "（每处上限 0-20 秒），补时顺延该提示及后续提示；最多登记六次换装，"
        "返回总补时最少的安排与每次换装的起止秒；排程期间时长更新会被自动纳入，"
        "结果发出后数据再变则标记 stale 并提示重排。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _validate_cue_refs(conn, exit_cue: int, return_cue: int) -> None:
    n_cues = len(db.list_cues(conn))
    if n_cues == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="尚未设置舞台提示，请先调用 PUT /api/cues。",
        )
    for label, value in (("exit_cue", exit_cue), ("return_cue", return_cue)):
        if not 1 <= value <= n_cues:
            raise HTTPException(
                status_code=422,
                detail=f"{label}={value} 超出提示号范围 1..{n_cues}。",
            )
    if exit_cue >= return_cue:
        raise HTTPException(
            status_code=422,
            detail="return_cue 必须晚于 exit_cue（换装发生在两个不同提示之间）。",
        )


def _job_to_out(row: dict) -> ScheduleJobOut:
    current_version = db.get_version(db.connect())
    stale = current_version != row["input_version"]
    hint = None
    if row["status"] in ("pending", "running") and stale:
        hint = (
            f"排程期间数据已更新（版本 {row['input_version']} → "
            f"{current_version}），完成时将自动按最新时长计算。"
        )
    elif row["status"] in ("feasible", "infeasible") and stale:
        hint = (
            f"本结果基于版本 {row['input_version']} 的数据，当前版本为 "
            f"{current_version}，时长或提示已变化；请调用 POST /api/schedules 重新排程。"
        )
    return ScheduleJobOut(
        id=row["id"],
        status=row["status"],
        stale=stale,
        current_version=current_version,
        input_version=row["input_version"],
        total_extra=row["total_extra"],
        extras=json.loads(row["extras_json"]) if row["extras_json"] else [],
        timeline=json.loads(row["timeline_json"]) if row["timeline_json"] else [],
        assignments=(
            json.loads(row["assignments_json"]) if row["assignments_json"] else []
        ),
        permutation=(
            json.loads(row["permutation_json"]) if row["permutation_json"] else []
        ),
        reasons=json.loads(row["reasons_json"]) if row["reasons_json"] else [],
        error=row["error"],
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        hint=hint,
    )


# --------------------------------------------------------------------------- #
# cues
# --------------------------------------------------------------------------- #
@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "rehearsal-scheduler",
        "docs": "/docs",
        "rules": {
            "max_extra_points": 3,
            "per_cue_cap_max": 20,
            "max_changes": MAX_CHANGES,
            "extra_unit": "whole seconds",
        },
    }


@app.get("/api/cues", response_model=list[CueOut], tags=["cues"])
def get_cues() -> list[dict]:
    with db.connect() as conn:
        return db.list_cues(conn)


@app.put("/api/cues", response_model=list[CueOut], tags=["cues"])
def put_cues(payload: CueBulkIn) -> list[dict]:
    """整套替换舞台提示（提示号按顺序为 1..n）。"""
    with db.write_lock(), db.connect() as conn:
        changes = db.list_changes(conn)
        n_new = len(payload.cues)
        for ch in changes:
            if not (1 <= ch["exit_cue"] <= n_new and 1 <= ch["return_cue"] <= n_new):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"换装 #{ch['id']} 引用的提示号超出新提示集范围 1..{n_new}，"
                        "请先调整或删除该换装记录。"
                    ),
                )
            if ch["exit_cue"] >= ch["return_cue"]:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"换装 #{ch['id']} 的 return_cue 必须晚于 exit_cue。",
                )
        rows = db.replace_cues(
            conn,
            [
                {
                    "scheduled_second": c.scheduled_second,
                    "extra_cap": c.extra_cap,
                }
                for c in payload.cues
            ],
        )
        conn.commit()
        return rows


# --------------------------------------------------------------------------- #
# changes
# --------------------------------------------------------------------------- #
@app.get("/api/changes", response_model=list[ChangeOut], tags=["changes"])
def get_changes() -> list[dict]:
    with db.connect() as conn:
        return db.list_changes(conn)


@app.post(
    "/api/changes",
    response_model=ChangeOut,
    status_code=status.HTTP_201_CREATED,
    tags=["changes"],
)
def post_change(payload: ChangeIn) -> dict:
    with db.write_lock(), db.connect() as conn:
        if db.count_changes(conn) >= MAX_CHANGES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"最多登记 {MAX_CHANGES} 次换装。",
            )
        _validate_cue_refs(conn, payload.exit_cue, payload.return_cue)
        row = db.insert_change(conn, payload.model_dump())
        conn.commit()
        return row


@app.patch("/api/changes/{change_id}", response_model=ChangeOut, tags=["changes"])
def patch_change(change_id: int, payload: DurationPatch) -> dict:
    """更新试穿时长（整秒）。排程期间照常允许，版本号随之递增。"""
    with db.write_lock(), db.connect() as conn:
        if db.get_change(conn, change_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"换装 #{change_id} 不存在。",
            )
        row = db.update_duration(conn, change_id, payload.duration_seconds)
        conn.commit()
        return row


@app.delete("/api/changes/{change_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["changes"])
def remove_change(change_id: int) -> None:
    with db.write_lock(), db.connect() as conn:
        if db.get_change(conn, change_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"换装 #{change_id} 不存在。",
            )
        db.delete_change(conn, change_id)
        conn.commit()


# --------------------------------------------------------------------------- #
# schedules (asynchronous jobs)
# --------------------------------------------------------------------------- #
@app.post(
    "/api/schedules",
    response_model=ScheduleJobOut,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["schedules"],
)
def create_schedule() -> dict:
    """提交一次排程请求；后台 worker 计算最小总补时安排。"""
    with db.write_lock(), db.connect() as conn:
        cues = db.list_cues(conn)
        if not cues:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="尚未设置舞台提示，请先调用 PUT /api/cues。",
            )
        changes = db.list_changes(conn)
        version = db.get_version(conn)
        snapshot = json.dumps(
            {"version": version, "cues": cues, "changes": changes},
            ensure_ascii=False,
        )
        job_id = db.create_job(conn, version, snapshot)
        conn.commit()
        row = db.get_job(conn, job_id)
    assert row is not None
    return _job_to_out(row)


@app.get("/api/schedules", tags=["schedules"])
def list_schedules() -> list[dict]:
    with db.connect() as conn:
        return db.list_jobs(conn)


@app.get("/api/schedules/{job_id}", response_model=ScheduleJobOut, tags=["schedules"])
def get_schedule(job_id: int) -> ScheduleJobOut:
    with db.connect() as conn:
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"排程任务 #{job_id} 不存在。",
            )
    return _job_to_out(row)
