"""End-to-end API tests with a real SQLite file and the background worker."""
from __future__ import annotations

import os
import tempfile
import time

import pytest


@pytest.fixture(scope="module")
def client_factory(tmp_path_factory):
    tmpdir = tmp_path_factory.mktemp("db")
    db_file = str(tmpdir / "test.db")
    os.environ["REHEARSAL_DB"] = db_file
    os.environ["REHEARSAL_JOB_DELAY"] = "0"
    os.environ["REHEARSAL_POLL_INTERVAL"] = "0.02"

    from fastapi.testclient import TestClient

    from app import database as db
    from app.main import app

    db.init_db()
    with TestClient(app) as c:
        yield c, db


@pytest.fixture()
def client(client_factory):
    c, db = client_factory
    # reset data before each test
    with db.write_lock(), db.connect() as conn:
        conn.execute("DELETE FROM changes")
        conn.execute("DELETE FROM cues")
        conn.execute("DELETE FROM schedule_jobs")
        conn.execute("UPDATE meta SET value='0' WHERE key='data_version'")
        conn.commit()
    yield c


def _seed_cues(client, scheduled_caps):
    payload = {
        "cues": [
            {"scheduled_second": s, "extra_cap": cap} for s, cap in scheduled_caps
        ]
    }
    r = client.put("/api/cues", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _wait_job(client, job_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/schedules/{job_id}")
        assert r.status_code == 200
        body = r.json()
        if body["status"] in ("feasible", "infeasible", "failed"):
            return body
        time.sleep(0.03)
    raise AssertionError("job did not finish in time")


def test_docs_openapi_available(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/api/schedules" in spec["paths"]


def test_cue_crud_and_validation(client):
    r = client.put(
        "/api/cues",
        json={
            "cues": [
                {"scheduled_second": 0, "extra_cap": 20},
                {"scheduled_second": 30, "extra_cap": 21},
            ]
        },
    )
    assert r.status_code == 422  # cap > 20 rejected

    cues = _seed_cues(client, [(0, 20), (30, 10), (60, 0)])
    assert [c["id"] for c in cues] == [1, 2, 3]
    assert cues[1]["extra_cap"] == 10


def test_change_registration_limits_and_refs(client):
    _seed_cues(client, [(0, 20), (30, 20), (60, 20)])

    r = client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 2, "return_cue": 2, "duration_seconds": 10},
    )
    assert r.status_code == 422  # return must be later than exit

    r = client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 2, "return_cue": 9, "duration_seconds": 10},
    )
    assert r.status_code == 422  # unknown cue

    for i in range(6):
        r = client.post(
            "/api/changes",
            json={"actor": f"actor{i}", "exit_cue": 1, "return_cue": 3,
                  "duration_seconds": 5},
        )
        assert r.status_code == 201, r.text

    r = client.post(
        "/api/changes",
        json={"actor": "one-too-many", "exit_cue": 1, "return_cue": 3,
              "duration_seconds": 5},
    )
    assert r.status_code == 409  # seventh rejected


def test_schedule_feasible_with_intervals(client):
    _seed_cues(client, [(0, 20), (20, 20), (50, 20)])
    client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 1, "return_cue": 3, "duration_seconds": 30},
    )
    client.post(
        "/api/changes",
        json={"actor": "B", "exit_cue": 1, "return_cue": 3, "duration_seconds": 30},
    )
    r = client.post("/api/schedules")
    assert r.status_code == 202
    job = _wait_job(client, r.json()["id"])
    assert job["status"] == "feasible"
    assert job["total_extra"] == 10
    assert job["stale"] is False
    assert len(job["assignments"]) == 2
    a1, a2 = sorted(job["assignments"], key=lambda a: a["start_second"])
    assert a1["end_second"] <= a2["start_second"]  # no overlap, one assistant
    assert a2["end_second"] <= next(
        t["adjusted_second"] for t in job["timeline"] if t["cue_id"] == 3
    )


def test_schedule_infeasible_explains(client):
    _seed_cues(client, [(0, 5), (30, 5), (60, 5)])
    client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 2, "return_cue": 3, "duration_seconds": 40},
    )
    r = client.post("/api/schedules")
    job = _wait_job(client, r.json()["id"])
    assert job["status"] == "infeasible"
    assert job["total_extra"] == 0
    assert job["reasons"]  # explanation present
    assert job["assignments"] == []


def test_duration_patch_then_reschedule(client):
    _seed_cues(client, [(0, 10), (20, 10), (50, 10)])
    r = client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 1, "return_cue": 3, "duration_seconds": 40},
    )
    change_id = r.json()["id"]

    r = client.post("/api/schedules")
    job = _wait_job(client, r.json()["id"])
    assert job["status"] == "feasible"
    first_total = job["total_extra"]
    assert first_total == 0  # 50s window fits 40s change

    # try-on duration grows after the schedule was emitted -> result goes stale
    r = client.patch(f"/api/changes/{change_id}", json={"duration_seconds": 55})
    assert r.status_code == 200
    old = client.get(f"/api/schedules/{job['id']}").json()
    assert old["stale"] is True
    assert "重新排程" in old["hint"]

    r = client.post("/api/schedules")
    job2 = _wait_job(client, r.json()["id"])
    assert job2["status"] == "feasible"
    assert job2["total_extra"] == 5  # window 50 -> needs 55
    assert job2["stale"] is False
    assert job2["assignments"][0]["end_second"] == 55


def test_schedule_running_picks_up_duration_change(client, monkeypatch):
    """Duration updated while a job is running: emitted result uses new data."""
    from app import worker

    _seed_cues(client, [(0, 10), (20, 10), (50, 10)])
    r = client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 1, "return_cue": 3, "duration_seconds": 40},
    )
    change_id = r.json()["id"]

    monkeypatch.setattr(worker, "JOB_DELAY", 0.6)
    r = client.post("/api/schedules")
    job_id = r.json()["id"]
    time.sleep(0.15)
    pending = client.get(f"/api/schedules/{job_id}").json()
    assert pending["status"] in ("pending", "running")

    # update during scheduling — allowed, version bumps
    r = client.patch(f"/api/changes/{change_id}", json={"duration_seconds": 55})
    assert r.status_code == 200

    job = _wait_job(client, job_id)
    monkeypatch.setattr(worker, "JOB_DELAY", 0)
    assert job["status"] == "feasible"
    # worker re-solved against the new duration before emitting
    assert job["input_version"] == job["current_version"]
    assert job["stale"] is False
    assert job["total_extra"] == 5
    assert job["assignments"][0]["end_second"] == 55


def test_change_after_final_solve_is_flagged_stale(client, monkeypatch):
    """Change landing after the worker's final version check -> stale + hint."""
    from app import worker

    _seed_cues(client, [(0, 10), (20, 10), (50, 10)])
    r = client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 1, "return_cue": 3, "duration_seconds": 40},
    )
    change_id = r.json()["id"]

    real_run = worker._run_job

    def patched_run(jid):
        real_run(jid)
        # the solve+save has completed; now mutate duration
        client.patch(f"/api/changes/{change_id}", json={"duration_seconds": 48})

    monkeypatch.setattr(worker, "_run_job", patched_run)
    r = client.post("/api/schedules")
    job = _wait_job(client, r.json()["id"])
    monkeypatch.setattr(worker, "_run_job", real_run)
    assert job["status"] == "feasible"
    assert job["stale"] is True
    assert job["current_version"] == job["input_version"] + 1
    assert "重新排程" in job["hint"]


def test_cue_replace_guards_referenced_change(client):
    _seed_cues(client, [(0, 20), (30, 20), (60, 20)])
    client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 1, "return_cue": 3, "duration_seconds": 10},
    )
    r = client.put(
        "/api/cues", json={"cues": [{"scheduled_second": 0, "extra_cap": 5}]}
    )
    assert r.status_code == 409


def test_delete_change(client):
    _seed_cues(client, [(0, 20), (30, 20)])
    r = client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 1, "return_cue": 2, "duration_seconds": 10},
    )
    cid = r.json()["id"]
    assert client.delete(f"/api/changes/{cid}").status_code == 204
    assert client.delete(f"/api/changes/{cid}").status_code == 404
