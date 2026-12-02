"""FastAPI application: rehearsal cue / costume-change scheduling API."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Response, status

from . import database as db
from .models import (
    ChangeIn,
    ChangeOut,
    CueBulkIn,
    CueOut,
    CueRevisionContext,
    CueRevisionConflict,
    CueRevisionCueOut,
    CueRevisionIn,
    CueRevisionOut,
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
        "结果发出后数据再变则标记 stale 并提示重排。提示表支持带版次的改表："
        "保留的提示注明原号并跟随原提示移动，已登记的离台/返场引用随之更新；"
        "涉及被删除提示或次序颠倒的改表会被拒绝并列出受影响换装。"
    ),
    version="1.1.0",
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


def _conflict(code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": code, "message": message, **extra},
    )


def _job_to_out(row: dict) -> ScheduleJobOut:
    with db.connect() as version_conn:
        current_version = db.get_version(version_conn)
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
    snapshot: dict = {}
    if row["snapshot_json"]:
        try:
            snapshot = json.loads(row["snapshot_json"])
        except json.JSONDecodeError:
            snapshot = {}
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
        cue_revision=snapshot.get("cue_revision"),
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
            "cue_revision": "GET /api/cues/revision, submit via POST /api/cues/revision",
        },
    }


@app.get("/api/cues", response_model=list[CueOut], tags=["cues"])
def get_cues(response: Response) -> list[dict]:
    with db.connect() as conn:
        response.headers["X-Cue-Revision"] = str(db.get_cue_revision(conn))
        return db.list_cues(conn)


@app.get(
    "/api/cues/revision",
    response_model=CueRevisionContext,
    tags=["cues"],
)
def get_cue_revision_context() -> CueRevisionContext:
    """取当前提示表与版次；改表时把 ``revision`` 原样带回。"""
    with db.connect() as conn:
        revision = db.get_cue_revision(conn)
        cues = db.list_cues(conn)
    return CueRevisionContext(
        revision=revision,
        cues=[
            CueRevisionCueOut(
                id=cue["id"],
                scheduled_second=cue["scheduled_second"],
                extra_cap=cue["extra_cap"],
                original_id=cue["id"],
            )
            for cue in cues
        ],
    )


@app.put("/api/cues", response_model=list[CueOut], tags=["cues"])
def put_cues(payload: CueBulkIn) -> list[dict]:
    """整套替换舞台提示（旧入口：提示号按位置 1..n 对应，引用按位置解释）。"""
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


@app.post(
    "/api/cues/revision",
    response_model=CueRevisionOut,
    responses={
        status.HTTP_409_CONFLICT: {
            "model": CueRevisionConflict,
            "description": (
                "提示表已改（cue_table_changed，需重取），或改表会删除被引用提示"
                "（revision_deletes_referenced_cue）/使离台不再早于返场"
                "（revision_inverts_change_window），后者带 affected_changes。"
            ),
        }
    },
    tags=["cues"],
)
def revise_cues(payload: CueRevisionIn) -> CueRevisionOut:
    """按新顺序改表；保留提示带 ``original_id``，每个原号只用一次。

    * ``revision`` 必须是取表时的版次；表已改则 409 并提示重取。
    * 删除被换装引用的提示，或使离台不再早于返场，则 409 列出受影响换装，
      原表与引用保持不变。
    * 只改试穿时长不会推进提示表版次，所以不会让本请求的草稿过期；本请求也
      不会触碰 ``duration_seconds``。
    """
    with db.write_lock(), db.connect() as conn:
        current_revision = db.get_cue_revision(conn)
        if payload.revision != current_revision:
            raise _conflict(
                "cue_table_changed",
                (
                    f"提示表已改为版次 {current_revision}（提交的草稿基于版次 "
                    f"{payload.revision}），请重新调用 GET /api/cues/revision 取表后再改。"
                ),
                current_revision=current_revision,
            )

        current_cues = db.list_cues(conn)
        by_number = {cue["id"]: cue for cue in current_cues}
        if not current_cues:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="尚未设置舞台提示，请先调用 PUT /api/cues。",
            )

        # --- validate original ids: known, unique, and retained ----------- #
        used_originals: dict[int, int] = {}
        for position, item in enumerate(payload.cues, start=1):
            if item.original_id is None:
                continue
            if item.original_id not in by_number:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"第 {position} 条提示的 original_id={item.original_id} "
                        f"不在当前提示表 1..{len(current_cues)} 中。"
                    ),
                )
            if item.original_id in used_originals:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"原号 {item.original_id} 被重复使用（第 "
                        f"{used_originals[item.original_id]} 条和第 {position} 条）。"
                    ),
                )
            used_originals[item.original_id] = position

        plan: list[dict[str, Any]] = []
        retained_positions: dict[int, int] = {}
        retained_originals: dict[int, int] = {}
        for position, item in enumerate(payload.cues, start=1):
            key = None
            if item.original_id is not None:
                key = by_number[item.original_id]["cue_key"]
                retained_positions[key] = position
                retained_originals[key] = item.original_id
            plan.append(
                {
                    "cue_key": key,
                    "scheduled_second": item.scheduled_second,
                    "extra_cap": item.extra_cap,
                }
            )

        # --- validate every registered reference against the new table --- #
        changes = db.list_changes(conn)
        dropped_refs = [
            change
            for change in changes
            if change["exit_key"] not in retained_positions
            or change["return_key"] not in retained_positions
        ]
        inverted_refs = [
            change
            for change in changes
            if change["exit_key"] in retained_positions
            and change["return_key"] in retained_positions
            and retained_positions[change["exit_key"]]
            >= retained_positions[change["return_key"]]
        ]

        def _affected(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                {
                    "id": change["id"],
                    "actor": change["actor"],
                    "exit_cue": change["exit_cue"],
                    "return_cue": change["return_cue"],
                    "duration_seconds": change["duration_seconds"],
                    "created_seq": change["created_seq"],
                }
                for change in rows
            ]

        if dropped_refs:
            raise _conflict(
                "revision_deletes_referenced_cue",
                (
                    "改表会删除仍被换装引用的提示；原表与引用保持不变。"
                    "受影响的换装见 affected_changes，可先调整或删除后再改表。"
                ),
                revision=current_revision,
                affected_changes=_affected(dropped_refs),
            )
        if inverted_refs:
            raise _conflict(
                "revision_inverts_change_window",
                (
                    "改表后部分换装的离台提示不再早于返场提示；原表与引用保持不变。"
                    "受影响的换装见 affected_changes，可先调整或删除后再改表。"
                ),
                revision=current_revision,
                affected_changes=_affected(inverted_refs),
            )

        rows = db.apply_cue_revision(conn, plan, retained_positions)
        changes = db.list_changes(conn)
        revision = db.get_cue_revision(conn)
        conn.commit()

    return CueRevisionOut(
        revision=revision,
        cues=[
            CueRevisionCueOut(
                id=cue["id"],
                scheduled_second=cue["scheduled_second"],
                extra_cap=cue["extra_cap"],
                original_id=retained_originals.get(cue["cue_key"]),
            )
            for cue in rows
        ],
        changes=changes,
    )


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
        cue_revision = db.get_cue_revision(conn)
        snapshot = json.dumps(
            {
                "version": version,
                "cue_revision": cue_revision,
                "cues": cues,
                "changes": changes,
            },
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
