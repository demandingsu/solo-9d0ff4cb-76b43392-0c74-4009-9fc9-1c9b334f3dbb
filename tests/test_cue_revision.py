"""Tests for cue-table revisions: identity-preserving insertion, guarded
deletion/reordering, revision tokens and interaction with try-on patches."""
from __future__ import annotations

import sqlite3
import time

import pytest


@pytest.fixture(scope="module")
def client_factory(tmp_path_factory):
    import os

    tmpdir = tmp_path_factory.mktemp("revision-db")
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
    with db.write_lock(), db.connect() as conn:
        conn.execute("DELETE FROM changes")
        conn.execute("DELETE FROM cues")
        conn.execute("DELETE FROM schedule_jobs")
        conn.execute("UPDATE meta SET value='0' WHERE key='data_version'")
        conn.execute("UPDATE meta SET value='0' WHERE key='cue_revision'")
        conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('changes', 'schedule_jobs')")
        conn.commit()
    yield c


def _seed(client, scheduled_caps):
    payload = {
        "cues": [
            {"scheduled_second": s, "extra_cap": cap} for s, cap in scheduled_caps
        ]
    }
    r = client.put("/api/cues", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _ctx(client):
    r = client.get("/api/cues/revision")
    assert r.status_code == 200
    return r.json()


def _wait_job(client, job_id, timeout=6.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/api/schedules/{job_id}").json()
        if body["status"] in ("feasible", "infeasible", "failed"):
            return body
        time.sleep(0.03)
    raise AssertionError("job did not finish in time")


def _revision_payload(revision, items):
    return {
        "revision": revision,
        "cues": [
            {
                "original_id": original,
                "scheduled_second": second,
                "extra_cap": cap,
            }
            for original, second, cap in items
        ],
    }


def test_revision_can_delete_and_reorder_unreferenced_cues(client):
    """Deleting an unreferenced cue and reordering retained cues is allowed."""
    _seed(client, [(0, 20), (20, 20), (50, 20), (70, 20)])
    r = client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 1, "return_cue": 3, "duration_seconds": 10},
    )
    ctx = _ctx(client)

    # drop cue 4 (unreferenced) and swap cues 2 and 3: exit 1 stays before
    # return 3, so references are still valid and follow their original cues
    body = _revision_payload(
        ctx["revision"],
        [(1, 0, 20), (3, 30, 20), (2, 20, 20)],
    )
    r = client.post("/api/cues/revision", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert [c["original_id"] for c in out["cues"]] == [1, 3, 2]
    assert [c["scheduled_second"] for c in out["cues"]] == [0, 30, 20]
    # original cue 3 is now number 2; the change still returns to that cue
    assert out["changes"][0]["return_cue"] == 2
    assert out["changes"][0]["exit_cue"] == 1
    # old cue 4's values are gone
    assert 4 not in [c["id"] for c in out["cues"]]


def test_revision_can_insert_at_front(client):
    _seed(client, [(0, 20), (20, 20), (50, 20)])
    r = client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 2, "return_cue": 3, "duration_seconds": 10},
    )
    ctx = _ctx(client)
    body = _revision_payload(
        ctx["revision"],
        [(None, 5, 20), (1, 0, 20), (2, 20, 20), (3, 50, 20)],
    )
    r = client.post("/api/cues/revision", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert [c["original_id"] for c in out["cues"]] == [None, 1, 2, 3]
    assert out["changes"][0]["exit_cue"] == 3
    assert out["changes"][0]["return_cue"] == 4
    # a newly inserted cue starts at the front of the timeline
    job = _wait_job(client, client.post("/api/schedules").json()["id"])
    assert job["timeline"][0]["scheduled_second"] == 5
    assert job["timeline"][0]["cue_key"] != job["timeline"][1]["cue_key"]


def test_revision_inserts_cue_and_moves_references(client):
    _seed(client, [(0, 20), (20, 20), (50, 20)])
    r = client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 2, "return_cue": 3, "duration_seconds": 20},
    )
    change_id = r.json()["id"]
    ctx = _ctx(client)
    assert ctx["revision"] == 1
    assert [c["original_id"] for c in ctx["cues"]] == [1, 2, 3]

    body = _revision_payload(
        ctx["revision"],
        [(1, 0, 20), (None, 10, 20), (2, 20, 20), (3, 50, 20)],
    )
    r = client.post("/api/cues/revision", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["revision"] == 2
    assert [c["id"] for c in out["cues"]] == [1, 2, 3, 4]
    assert [c["original_id"] for c in out["cues"]] == [1, None, 2, 3]
    # inserted cue has the new scheduled second; retained cues keep theirs
    assert out["cues"][1]["scheduled_second"] == 10

    # the registered change now names the new cue numbers for the same cues
    assert out["changes"] == [
        {
            "id": change_id,
            "actor": "甲",
            "exit_cue": 3,
            "return_cue": 4,
            "duration_seconds": 20,
            "created_seq": 1,
        }
    ]
    assert client.get("/api/changes").json()[0]["exit_cue"] == 3
    assert client.get("/api/changes").json()[0]["return_cue"] == 4

    # scheduling uses the new numbers
    job = _wait_job(client, client.post("/api/schedules").json()["id"])
    assert job["status"] == "feasible"
    assert job["cue_revision"] == 2
    timeline = {t["cue_id"]: t for t in job["timeline"]}
    assert timeline[3]["scheduled_second"] == 20
    assert timeline[4]["scheduled_second"] == 50
    assert job["assignments"][0]["exit_cue"] == 3
    assert job["assignments"][0]["return_cue"] == 4

    # inserting in the middle must not invalidate the table (re-fetch works)
    ctx2 = _ctx(client)
    assert ctx2["revision"] == 2
    assert [c["original_id"] for c in ctx2["cues"]] == [1, 2, 3, 4]


def test_revision_rejects_stale_draft(client):
    _seed(client, [(0, 20), (20, 20)])
    draft = _ctx(client)
    # another editor changes the table first
    r = client.post(
        "/api/cues/revision",
        json=_revision_payload(draft["revision"], [(1, 0, 20), (None, 10, 20), (2, 20, 20)]),
    )
    assert r.status_code == 200
    r = client.post(
        "/api/cues/revision",
        json=_revision_payload(draft["revision"], [(1, 0, 20), (2, 20, 20)]),
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "cue_table_changed"
    assert detail["current_revision"] == 2
    assert "重新" in detail["message"] and "取表" in detail["message"]
    # nothing changed
    assert [c["scheduled_second"] for c in client.get("/api/cues").json()] == [
        0,
        10,
        20,
    ]


def test_revision_rejects_deleting_referenced_cue(client):
    _seed(client, [(0, 20), (20, 20), (50, 20)])
    client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 1, "return_cue": 3, "duration_seconds": 10},
    )
    before_cues = client.get("/api/cues").json()
    before_changes = client.get("/api/changes").json()
    ctx = _ctx(client)

    # drop cue 3, which the change returns to
    body = _revision_payload(ctx["revision"], [(1, 0, 20), (2, 20, 20)])
    r = client.post("/api/cues/revision", json=body)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "revision_deletes_referenced_cue"
    assert [ch["id"] for ch in detail["affected_changes"]] == [1]
    assert detail["affected_changes"][0]["exit_cue"] == 1
    assert detail["affected_changes"][0]["return_cue"] == 3

    # original table, references and revision all unchanged
    assert client.get("/api/cues").json() == before_cues
    assert client.get("/api/changes").json() == before_changes
    assert _ctx(client)["revision"] == ctx["revision"]


def test_revision_rejects_inverted_change_window(client):
    _seed(client, [(0, 20), (20, 20), (50, 20)])
    client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 1, "return_cue": 3, "duration_seconds": 10},
    )
    before_cues = client.get("/api/cues").json()
    before_changes = client.get("/api/changes").json()
    ctx = _ctx(client)

    # reorder retained cues so the return cue now comes before the exit cue
    body = _revision_payload(ctx["revision"], [(3, 0, 20), (2, 20, 20), (1, 50, 20)])
    r = client.post("/api/cues/revision", json=body)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "revision_inverts_change_window"
    assert [ch["id"] for ch in detail["affected_changes"]] == [1]
    assert client.get("/api/cues").json() == before_cues
    assert client.get("/api/changes").json() == before_changes
    assert _ctx(client)["revision"] == ctx["revision"]


def test_revision_rejects_duplicate_and_unknown_original_ids(client):
    _seed(client, [(0, 20), (20, 20)])
    ctx = _ctx(client)
    r = client.post(
        "/api/cues/revision",
        json=_revision_payload(ctx["revision"], [(1, 0, 20), (1, 10, 20)]),
    )
    assert r.status_code == 422
    assert "重复" in r.json()["detail"]

    r = client.post(
        "/api/cues/revision",
        json=_revision_payload(ctx["revision"], [(1, 0, 20), (9, 10, 20)]),
    )
    assert r.status_code == 422
    assert "不在当前提示表" in r.json()["detail"]


def test_duration_patch_keeps_draft_valid_and_revision_keeps_duration(client):
    _seed(client, [(0, 20), (20, 20), (50, 20)])
    r = client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 1, "return_cue": 3, "duration_seconds": 20},
    )
    change_id = r.json()["id"]
    ctx = _ctx(client)
    assert ctx["revision"] == 1

    # try-on patch after fetching the table: revision token survives
    r = client.patch(f"/api/changes/{change_id}", json={"duration_seconds": 35})
    assert r.status_code == 200
    assert _ctx(client)["revision"] == 1

    # apply the draft fetched before the patch
    body = _revision_payload(
        ctx["revision"],
        [(1, 0, 20), (None, 10, 20), (2, 25, 20), (3, 50, 20)],
    )
    r = client.post("/api/cues/revision", json=body)
    assert r.status_code == 200, r.text
    change = r.json()["changes"][0]
    # revision does not overwrite the concurrent try-on update
    assert change["duration_seconds"] == 35
    assert change["exit_cue"] == 1
    assert change["return_cue"] == 4

    # try-on update after revision also survives
    r = client.patch(f"/api/changes/{change_id}", json={"duration_seconds": 40})
    assert r.status_code == 200
    assert r.json()["duration_seconds"] == 40
    assert _ctx(client)["revision"] == 2


def test_revision_and_duration_patch_are_not_lost_under_concurrency(client, monkeypatch):
    """A table revision and a try-on patch racing each other: both survive.

    The revision endpoint validates and applies under the same write lock the
    patch uses, and each touches disjoint columns (cue rows + reference numbers
    vs. ``duration_seconds``), so no update overwrites the other.
    """
    import threading

    _seed(client, [(0, 20), (20, 20), (50, 20)])
    r = client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 1, "return_cue": 3, "duration_seconds": 20},
    )
    change_id = r.json()["id"]
    ctx = _ctx(client)  # draft fetched before concurrent writes
    assert ctx["revision"] == 1
    body = _revision_payload(
        ctx["revision"],
        [(1, 0, 20), (None, 10, 20), (2, 20, 20), (3, 50, 20)],
    )

    revision_status: list[int] = []
    patch_status: list[int] = []
    start = threading.Barrier(2)

    def do_revision():
        start.wait()
        revision_status.append(client.post("/api/cues/revision", json=body).status_code)

    def do_patch():
        start.wait()
        patch_status.append(
            client.patch(
                f"/api/changes/{change_id}", json={"duration_seconds": 37}
            ).status_code
        )

    threads = [threading.Thread(target=do_revision), threading.Thread(target=do_patch)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert revision_status == [200]
    assert patch_status == [200]
    change = client.get("/api/changes").json()[0]
    assert change["duration_seconds"] == 37  # patch not lost
    assert change["exit_cue"] == 1 and change["return_cue"] == 4  # revision applied
    assert _ctx(client)["revision"] == 2
    assert [c["scheduled_second"] for c in client.get("/api/cues").json()] == [
        0,
        10,
        20,
        50,
    ]


def test_schedule_reads_complete_pre_or_post_revision_set(client, monkeypatch):
    """A job running while the table is revised emits one coherent snapshot."""
    from app import worker

    _seed(client, [(0, 20), (20, 20), (50, 20)])
    r = client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 1, "return_cue": 3, "duration_seconds": 20},
    )
    monkeypatch.setattr(worker, "JOB_DELAY", 0.5)
    r = client.post("/api/schedules")
    job_id = r.json()["id"]
    time.sleep(0.1)

    ctx = _ctx(client)
    body = _revision_payload(
        ctx["revision"],
        [(1, 0, 20), (None, 10, 20), (2, 20, 20), (3, 50, 20)],
    )
    rev = client.post("/api/cues/revision", json=body)
    assert rev.status_code == 200

    job = _wait_job(client, job_id)
    monkeypatch.setattr(worker, "JOB_DELAY", 0)
    assert job["status"] == "feasible"
    # worker re-solved against the complete post-revision table
    assert job["cue_revision"] == rev.json()["revision"]
    assert [t["cue_id"] for t in job["timeline"]] == [1, 2, 3, 4]
    assert job["assignments"][0]["exit_cue"] == 1
    assert job["assignments"][0]["return_cue"] == 4


def test_completed_schedule_keeps_original_numbers(client):
    _seed(client, [(0, 10), (20, 10), (50, 10)])
    r = client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 1, "return_cue": 3, "duration_seconds": 40},
    )
    job = _wait_job(client, client.post("/api/schedules").json()["id"])
    before = client.get(f"/api/schedules/{job['id']}").json()
    assert before["assignments"][0]["return_cue"] == 3
    assert before["cue_revision"] == 1

    ctx = _ctx(client)
    r = client.post(
        "/api/cues/revision",
        json=_revision_payload(
            ctx["revision"],
            [(1, 0, 10), (None, 15, 10), (2, 20, 10), (3, 50, 10)],
        ),
    )
    assert r.status_code == 200

    # old completed result is retained verbatim (and flagged stale)
    after = client.get(f"/api/schedules/{job['id']}").json()
    assert after["assignments"] == before["assignments"]
    assert after["timeline"] == before["timeline"]
    assert after["cue_revision"] == 1
    assert after["stale"] is True
    assert "重新排程" in after["hint"]

    # a new schedule uses the post-revision numbers and identity keys
    job2 = _wait_job(client, client.post("/api/schedules").json()["id"])
    assert job2["cue_revision"] == 2
    assert job2["assignments"][0]["return_cue"] == 4
    timeline = {t["cue_id"]: t["cue_key"] for t in job2["timeline"]}
    assert timeline[4] == job["timeline"][2]["cue_key"]


def test_deleted_cue_identity_is_not_reused(client):
    """A cue key kept by an old finished schedule never lands on a new cue."""
    _seed(client, [(0, 20), (20, 20), (50, 20)])
    job = _wait_job(client, client.post("/api/schedules").json()["id"])
    old_keys = [t["cue_key"] for t in job["timeline"]]

    ctx = _ctx(client)
    # delete cue 3 and insert two new cues around cue 1
    r = client.post(
        "/api/cues/revision",
        json=_revision_payload(
            ctx["revision"],
            [(None, 3, 20), (1, 0, 20), (None, 30, 20)],
        ),
    )
    assert r.status_code == 200, r.text
    new_job = _wait_job(client, client.post("/api/schedules").json()["id"])
    new_keys = [t["cue_key"] for t in new_job["timeline"]]
    # cue 1's identity is carried over; every other identity is brand new
    inserted = new_keys[0], new_keys[2]
    assert not set(inserted) & set(old_keys)
    assert new_keys[1] == old_keys[0]


def test_legacy_put_still_replaces_whole_table(client):
    _seed(client, [(0, 20), (20, 20), (50, 20)])
    client.post(
        "/api/changes",
        json={"actor": "甲", "exit_cue": 1, "return_cue": 3, "duration_seconds": 10},
    )
    r = client.put(
        "/api/cues",
        json={
            "cues": [
                {"scheduled_second": 0, "extra_cap": 20},
                {"scheduled_second": 40, "extra_cap": 20},
                {"scheduled_second": 80, "extra_cap": 20},
            ]
        },
    )
    assert r.status_code == 200
    assert [c["id"] for c in r.json()] == [1, 2, 3]
    assert client.get("/api/changes").json()[0]["return_cue"] == 3
    # a table replacement advances the revision token so drafts re-fetch
    assert _ctx(client)["revision"] == 2


def test_legacy_database_is_migrated(tmp_path, monkeypatch):
    """Old positional-cue databases acquire identity keys without data loss."""
    from app import database as db

    path = str(tmp_path / "legacy.db")
    monkeypatch.setenv("REHEARSAL_DB", path)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE cues (
            id INTEGER PRIMARY KEY,
            scheduled_second INTEGER NOT NULL,
            extra_cap INTEGER NOT NULL
        );
        CREATE TABLE changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL,
            exit_cue INTEGER NOT NULL,
            return_cue INTEGER NOT NULL,
            duration_seconds INTEGER NOT NULL,
            created_seq INTEGER NOT NULL
        );
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO cues VALUES (1, 0, 20), (2, 30, 20);
        INSERT INTO changes(actor, exit_cue, return_cue, duration_seconds, created_seq)
            VALUES ('甲', 1, 2, 10, 1);
        INSERT INTO meta VALUES ('data_version', '4');
        """
    )
    conn.commit()
    conn.close()

    db.init_db()
    with db.connect() as c:
        cues = db.list_cues(c)
        changes = db.list_changes(c)
    assert [(x["id"], x["cue_key"]) for x in cues] == [(1, 1), (2, 2)]
    assert changes[0]["exit_key"] == 1 and changes[0]["return_key"] == 2
    assert db.get_cue_revision(db.connect()) == 0
