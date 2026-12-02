"""SQLite persistence for cues, costume changes and schedule jobs.

A single file database is used. Write transactions are serialized process-wide
with a lock; reads open short-lived connections. WAL mode allows readers and the
background worker to coexist.

Cue identity
------------
A cue has two notions of "number":

* ``cue_key`` - a stable identity that never changes while the cue is retained
  across table revisions. Costume changes store these keys, so a registered
  exit/return keeps pointing at the same cue even when a cue is inserted before
  it.
* ``id`` - the current positional number (1..n) shown by the API. It is the
  number used by the scheduler and by ``exit_cue`` / ``return_cue`` on
  ``ChangeOut``. A table revision rebuilds this numbering and rewrites the
  denormalized ``exit_cue`` / ``return_cue`` numbers on changes.

The cue table has its own ``cue_revision`` in ``meta``. It advances only when
the *table* changes, not when a try-on duration is patched, so a revision draft
held by a stage manager survives duration edits. Duration PATCH statements only
touch ``duration_seconds``; a table revision only touches cue rows and the two
reference numbers of changes, so the two kinds of update cannot overwrite each
other.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

_WRITE_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS cues (
    cue_key          INTEGER PRIMARY KEY AUTOINCREMENT,
    id               INTEGER NOT NULL UNIQUE,
    scheduled_second INTEGER NOT NULL CHECK (scheduled_second >= 0),
    extra_cap        INTEGER NOT NULL CHECK (extra_cap >= 0 AND extra_cap <= 20)
);
CREATE TABLE IF NOT EXISTS changes (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    actor            TEXT    NOT NULL,
    exit_cue         INTEGER NOT NULL,
    return_cue       INTEGER NOT NULL,
    exit_key         INTEGER NOT NULL DEFAULT 0,
    return_key       INTEGER NOT NULL DEFAULT 0,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds > 0),
    created_seq      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule_jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    status           TEXT    NOT NULL,
    total_extra      INTEGER,
    extras_json      TEXT,
    timeline_json    TEXT,
    assignments_json TEXT,
    permutation_json TEXT,
    reasons_json     TEXT,
    input_version    INTEGER NOT NULL,
    snapshot_json    TEXT,
    error            TEXT,
    created_at       TEXT    NOT NULL,
    finished_at      TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

CUES_SCHEMA = """
CREATE TABLE cues (
    cue_key          INTEGER PRIMARY KEY AUTOINCREMENT,
    id               INTEGER NOT NULL UNIQUE,
    scheduled_second INTEGER NOT NULL CHECK (scheduled_second >= 0),
    extra_cap        INTEGER NOT NULL CHECK (extra_cap >= 0 AND extra_cap <= 20)
)
"""


def db_path() -> str:
    return os.environ.get("REHEARSAL_DB", "/data/rehearsal.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring a pre-identity database up to the current schema."""
    cue_columns = _columns(conn, "cues")
    if cue_columns and "cue_key" not in cue_columns:
        # Old cue ids were positional. Give every existing cue a stable key
        # equal to its old id; old change refs use the same old numbers.
        conn.execute("ALTER TABLE cues RENAME TO cues_legacy")
        conn.execute(CUES_SCHEMA)
        conn.execute(
            "INSERT INTO cues(cue_key, id, scheduled_second, extra_cap) "
            "SELECT id, id, scheduled_second, extra_cap FROM cues_legacy"
        )
        conn.execute("DROP TABLE cues_legacy")

    change_columns = _columns(conn, "changes")
    if change_columns and "exit_key" not in change_columns:
        conn.execute(
            "ALTER TABLE changes ADD COLUMN exit_key INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute(
            "ALTER TABLE changes ADD COLUMN return_key INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute("UPDATE changes SET exit_key = exit_cue, return_key = return_cue")

    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('data_version', '0')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('cue_revision', '0')"
    )
    # `cue_key_seq` makes identity keys monotonic even after deletions, so a
    # key stored in a finished schedule is never handed to a new cue.
    existing_seq = conn.execute(
        "SELECT value FROM meta WHERE key = 'cue_key_seq'"
    ).fetchone()
    used = conn.execute(
        "SELECT COALESCE(MAX(cue_key), 0) AS k FROM cues"
    ).fetchone()["k"]
    if existing_seq is None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('cue_key_seq', ?)",
            (str(used),),
        )
    elif int(existing_seq["value"]) < used:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'cue_key_seq'", (str(used),)
        )


def init_db() -> None:
    with _WRITE_LOCK, connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()


def write_lock() -> threading.RLock:
    return _WRITE_LOCK


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# versioning
# --------------------------------------------------------------------------- #
def get_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'data_version'"
    ).fetchone()
    return int(row["value"])


def bump_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE meta SET value = CAST(value AS INTEGER) + 1 "
        "WHERE key = 'data_version'"
    )
    return get_version(conn)


def get_cue_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'cue_revision'"
    ).fetchone()
    return int(row["value"])


def bump_cue_revision(conn: sqlite3.Connection) -> int:
    """Advance the cue-table revision (and the global data version)."""
    conn.execute(
        "UPDATE meta SET value = CAST(value AS INTEGER) + 1 "
        "WHERE key = 'cue_revision'"
    )
    bump_version(conn)
    return get_cue_revision(conn)


# --------------------------------------------------------------------------- #
# cues
# --------------------------------------------------------------------------- #
def list_cues(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, cue_key, scheduled_second, extra_cap FROM cues ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def _allocate_cue_keys(conn: sqlite3.Connection, count: int) -> list[int]:
    """Reserve ``count`` fresh identity keys, monotonically increasing."""
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'cue_key_seq'"
    ).fetchone()
    seq = int(row["value"])
    used = conn.execute(
        "SELECT COALESCE(MAX(cue_key), 0) AS k FROM cues"
    ).fetchone()["k"]
    seq = max(seq, int(used))
    keys = [seq + offset for offset in range(1, count + 1)]
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'cue_key_seq'",
        (str(seq + count),),
    )
    return keys


def replace_cues(conn: sqlite3.Connection, cues: list[dict[str, int]]) -> list[dict[str, Any]]:
    """Legacy whole-table replacement: ids stay 1..n in the given order.

    Positional semantics are preserved: a change that referenced number k still
    references number k. Under the hood the identity key of the cue previously
    occupying position k is kept, so change identity keys remain resolvable and
    values can be replaced without touching try-on durations.
    """
    old = list_cues(conn)
    old_by_number = {cue["id"]: cue for cue in old}
    keys_by_number: dict[int, int] = {
        number: cue["cue_key"] for number, cue in old_by_number.items()
    }
    new_keys = _allocate_cue_keys(conn, max(0, len(cues) - len(keys_by_number)))
    new_keys_iter = iter(new_keys)
    for number in range(1, len(cues) + 1):
        if number not in keys_by_number:
            keys_by_number[number] = next(new_keys_iter)

    # Callers have already validated that every reference stays in 1..n.
    for change in list_changes(conn):
        conn.execute(
            "UPDATE changes SET exit_key = ?, return_key = ? WHERE id = ?",
            (
                keys_by_number[change["exit_cue"]],
                keys_by_number[change["return_cue"]],
                change["id"],
            ),
        )

    conn.execute("DELETE FROM cues")
    for idx, cue in enumerate(cues, start=1):
        conn.execute(
            "INSERT INTO cues(cue_key, id, scheduled_second, extra_cap) "
            "VALUES (?, ?, ?, ?)",
            (
                keys_by_number[idx],
                idx,
                cue["scheduled_second"],
                cue["extra_cap"],
            ),
        )
    bump_cue_revision(conn)
    return list_cues(conn)


def apply_cue_revision(
    conn: sqlite3.Connection,
    plan: list[dict[str, Any]],
    retained_positions: dict[int, int],
) -> list[dict[str, Any]]:
    """Install a validated revision plan and renumber change references.

    ``plan`` entries carry ``cue_key`` (None for a newly inserted cue),
    ``scheduled_second`` and ``extra_cap``. ``retained_positions`` maps the
    stable key of every retained cue to its new 1-based position. Only the two
    reference numbers of each change are rewritten; durations and identity keys
    are left untouched.
    """
    new_count = sum(1 for item in plan if item["cue_key"] is None)
    new_keys = iter(_allocate_cue_keys(conn, new_count))
    conn.execute("DELETE FROM cues")
    for position, item in enumerate(plan, start=1):
        key = item["cue_key"]
        if key is None:
            key = next(new_keys)
        conn.execute(
            "INSERT INTO cues(cue_key, id, scheduled_second, extra_cap) "
            "VALUES (?, ?, ?, ?)",
            (key, position, item["scheduled_second"], item["extra_cap"]),
        )

    for change in list_changes(conn):
        new_exit = retained_positions[change["exit_key"]]
        new_return = retained_positions[change["return_key"]]
        conn.execute(
            "UPDATE changes SET exit_cue = ?, return_cue = ? WHERE id = ?",
            (new_exit, new_return, change["id"]),
        )
    bump_cue_revision(conn)
    return list_cues(conn)


# --------------------------------------------------------------------------- #
# changes
# --------------------------------------------------------------------------- #
def list_changes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, actor, exit_cue, return_cue, exit_key, return_key, "
        "duration_seconds, created_seq FROM changes ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def count_changes(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM changes").fetchone()["n"]


def get_change(conn: sqlite3.Connection, change_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, actor, exit_cue, return_cue, exit_key, return_key, "
        "duration_seconds, created_seq FROM changes WHERE id = ?",
        (change_id,),
    ).fetchone()
    return dict(row) if row else None


def cue_keys_by_number(conn: sqlite3.Connection) -> dict[int, int]:
    rows = conn.execute("SELECT id, cue_key FROM cues").fetchall()
    return {int(r["id"]): int(r["cue_key"]) for r in rows}


def insert_change(conn: sqlite3.Connection, change: dict[str, Any]) -> dict[str, Any]:
        next_seq = conn.execute(
            "SELECT COALESCE(MAX(created_seq), 0) + 1 AS s FROM changes"
        ).fetchone()["s"]
        keys = cue_keys_by_number(conn)
        cur = conn.execute(
            "INSERT INTO changes(actor, exit_cue, return_cue, exit_key, return_key, "
            "duration_seconds, created_seq) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                change["actor"],
                change["exit_cue"],
                change["return_cue"],
                keys[change["exit_cue"]],
                keys[change["return_cue"]],
                change["duration_seconds"],
                next_seq,
            ),
        )
        bump_version(conn)
        row = get_change(conn, cur.lastrowid)
        assert row is not None
        return row


def update_duration(conn: sqlite3.Connection, change_id: int, duration: int) -> dict[str, Any]:
    """Update only the try-on duration; never touches cue references."""
    conn.execute(
        "UPDATE changes SET duration_seconds = ? WHERE id = ?",
        (duration, change_id),
    )
    bump_version(conn)
    row = get_change(conn, change_id)
    assert row is not None
    return row


def delete_change(conn: sqlite3.Connection, change_id: int) -> None:
    conn.execute("DELETE FROM changes WHERE id = ?", (change_id,))
    bump_version(conn)


# --------------------------------------------------------------------------- #
# schedule jobs
# --------------------------------------------------------------------------- #
def create_job(conn: sqlite3.Connection, input_version: int, snapshot: str) -> int:
    cur = conn.execute(
        "INSERT INTO schedule_jobs(status, input_version, snapshot_json, created_at) "
        "VALUES ('pending', ?, ?, ?)",
        (input_version, snapshot, now_iso()),
    )
    return cur.lastrowid


def mark_running(conn: sqlite3.Connection, job_id: int) -> None:
    conn.execute("UPDATE schedule_jobs SET status = 'running' WHERE id = ?", (job_id,))


def save_job_result(conn: sqlite3.Connection, job_id: int, result: dict[str, Any]) -> None:
    conn.execute(
        "UPDATE schedule_jobs SET status=?, total_extra=?, extras_json=?, "
        "timeline_json=?, assignments_json=?, permutation_json=?, reasons_json=?, "
        "input_version=?, snapshot_json=?, error=?, finished_at=? WHERE id=?",
        (
            result["status"],
            result.get("total_extra"),
            result.get("extras_json"),
            result.get("timeline_json"),
            result.get("assignments_json"),
            result.get("permutation_json"),
            result.get("reasons_json"),
            result["input_version"],
            result.get("snapshot_json"),
            result.get("error"),
            now_iso(),
            job_id,
        ),
    )


def get_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM schedule_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return dict(row) if row else None


def list_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, status, total_extra, input_version, created_at, finished_at "
        "FROM schedule_jobs ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]
