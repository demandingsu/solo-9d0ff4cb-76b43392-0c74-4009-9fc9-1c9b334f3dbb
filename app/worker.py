"""Background worker that runs pending schedule jobs off the request thread.

Before a job's result is emitted, the worker re-reads the current data version;
if durations changed while the job was running, the job is solved once more
against the fresh data ("结果发出前若时长已变，按新时长给结果"). A change
landing after the final solve is surfaced to the client via the ``stale`` flag
and a re-schedule hint on GET.

Cue-table revisions are all-or-nothing under the write lock: a job captures its
snapshot (cues, changes, version, cue revision) while holding the same lock that
the revision endpoint holds for its whole validate-and-apply transaction. The
worker therefore reads either the complete pre-revision set or the complete
post-revision set, never a mix. Every result carries the ``cue_revision`` and
per-cue ``cue_key`` it was computed from, and job rows already finished keep
their stored ids and numbers unchanged.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

from . import database as db
from .scheduler import solve

logger = logging.getLogger("rehearsal.worker")
POLL_INTERVAL = float(os.environ.get("REHEARSAL_POLL_INTERVAL", "0.1"))
# Extra artificial latency per job (seconds) so concurrent updates can be
# demonstrated deterministically; 0 in normal operation.
JOB_DELAY = float(os.environ.get("REHEARSAL_JOB_DELAY", "0"))


def _snapshot() -> tuple[list[dict], list[dict], int, int, str]:
    with db.write_lock(), db.connect() as conn:
        cues = db.list_cues(conn)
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
    return cues, changes, version, cue_revision, snapshot


def _solve_with_cue_revision(cues: list[dict], changes: list[dict], revision: int) -> dict:
    """Solve and stamp the cue identity + table revision onto the result."""
    result = solve(cues, changes)
    for entry in result["timeline"]:
        entry["cue_key"] = cues[entry["cue_id"] - 1]["cue_key"]
    for extra in result["extras"]:
        extra["cue_key"] = cues[extra["cue_id"] - 1]["cue_key"]
    result["cue_revision"] = revision
    return result


def _run_job(job_id: int) -> None:
    with db.write_lock(), db.connect() as conn:
        db.mark_running(conn, job_id)
    cues, changes, version, cue_revision, snapshot = _snapshot()

    if JOB_DELAY:
        time.sleep(JOB_DELAY)

    result = _solve_with_cue_revision(cues, changes, cue_revision)

    # Re-check before emitting: if data changed during solving, solve once more
    # against the newest data (durations and cue tables alike).
    with db.write_lock(), db.connect() as conn:
        current_version = db.get_version(conn)
        if current_version != version:
            cues = db.list_cues(conn)
            changes = db.list_changes(conn)
            version = current_version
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
            result = _solve_with_cue_revision(cues, changes, cue_revision)
        payload = {
            "status": result["status"],
            "total_extra": result["total_extra"],
            "extras_json": json.dumps(result["extras"], ensure_ascii=False),
            "timeline_json": json.dumps(result["timeline"], ensure_ascii=False),
            "assignments_json": json.dumps(
                result["assignments"], ensure_ascii=False
            ),
            "permutation_json": json.dumps(result["permutation"]),
            "reasons_json": json.dumps(result["reasons"], ensure_ascii=False),
            "input_version": version,
            "snapshot_json": snapshot,
            "error": None,
        }
        db.save_job_result(conn, job_id, payload)


def worker_loop() -> None:
    while True:
        try:
            with db.write_lock(), db.connect() as conn:
                row = conn.execute(
                    "SELECT id FROM schedule_jobs "
                    "WHERE status IN ('pending', 'running') ORDER BY id LIMIT 1"
                ).fetchone()
                job_id = row["id"] if row else None
            if job_id is None:
                time.sleep(POLL_INTERVAL)
                continue
            _run_job(job_id)
        except Exception:  # pragma: no cover - defensive, keep worker alive
            logger.exception("schedule worker iteration failed")
            time.sleep(POLL_INTERVAL)


def start_worker() -> threading.Thread:
    thread = threading.Thread(target=worker_loop, name="schedule-worker", daemon=True)
    thread.start()
    return thread
