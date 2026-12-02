"""Unit tests for the scheduling core, including an exhaustive reference."""
from __future__ import annotations

from itertools import combinations, permutations

import pytest

from app.scheduler import adjusted_times, simulate, solve
from app.models import MAX_EXTRA_POINTS


def make_cues(scheduled, caps):
    return [
        {"id": i + 1, "scheduled_second": s, "extra_cap": c}
        for i, (s, c) in enumerate(zip(scheduled, caps))
    ]


def make_change(cid, actor, ex, ret, dur):
    return {
        "id": cid,
        "actor": actor,
        "exit_cue": ex,
        "return_cue": ret,
        "duration_seconds": dur,
        "created_seq": cid,
    }


def exhaustive_best(cues, changes):
    """Brute-force reference: minimum feasible total extra, or None."""
    scheduled = [c["scheduled_second"] for c in cues]
    caps = [c["extra_cap"] for c in cues]
    usable = [i for i, c in enumerate(cues) if c["extra_cap"] > 0]
    exit_idx = [ch["exit_cue"] - 1 for ch in changes]
    return_idx = [ch["return_cue"] - 1 for ch in changes]
    durations = [ch["duration_seconds"] for ch in changes]
    orders = list(permutations(range(len(changes))))

    best_total = None
    subsets: list[tuple] = [()]
    for size in range(1, min(MAX_EXTRA_POINTS, len(usable)) + 1):
        subsets.extend(combinations(usable, size))

    for subset in subsets:
        def rec(pos, extras, total):
            nonlocal best_total
            if best_total is not None and total >= best_total:
                return
            if pos == len(subset):
                adj = adjusted_times(scheduled, extras)
                if any(
                    adj[return_idx[k]] - adj[exit_idx[k]] < durations[k]
                    for k in range(len(changes))
                ):
                    return
                for order in orders:
                    _, reasons = simulate(
                        list(order), exit_idx, return_idx, durations, adj,
                        [ch["id"] for ch in changes],
                    )
                    if not reasons:
                        best_total = total if best_total is None else min(best_total, total)
                        return
                return
            idx = subset[pos]
            for amount in range(caps[idx] + 1):
                extras[idx] = amount
                rec(pos + 1, extras, total + amount)
            extras.pop(idx, None)

        rec(0, {}, 0)
    return best_total


def test_no_changes_needs_no_extra():
    cues = make_cues([0, 10, 20], [5, 5, 5])
    res = solve(cues, [])
    assert res["status"] == "feasible"
    assert res["total_extra"] == 0
    assert res["extras"] == []
    assert [t["adjusted_second"] for t in res["timeline"]] == [0, 10, 20]


def test_single_change_fits_without_extra():
    cues = make_cues([0, 30, 60], [20, 20, 20])
    changes = [make_change(1, "A", 1, 2, 20)]
    res = solve(cues, changes)
    assert res["status"] == "feasible"
    assert res["total_extra"] == 0
    assert res["assignments"][0]["start_second"] == 0
    assert res["assignments"][0]["end_second"] == 20
    # finishes before adjusted return cue at 30
    assert res["assignments"][0]["end_second"] <= 30


def test_single_change_needs_extra_before_return_cue():
    # window is 30..60 (30s), need 40s -> 10 extra seconds before cue 3,
    # which shifts cue 3 itself from 60 to 70
    cues = make_cues([0, 30, 60], [20, 20, 20])
    changes = [make_change(1, "A", 2, 3, 40)]
    res = solve(cues, changes)
    assert res["status"] == "feasible"
    assert res["total_extra"] == 10
    assert res["extras"] == [{"cue_id": 3, "extra_seconds": 10}]
    a = res["assignments"][0]
    assert (a["start_second"], a["end_second"]) == (30, 70)
    # earlier cues are untouched; return cue shifted from 60 to 70
    assert [t["adjusted_second"] for t in res["timeline"]] == [0, 30, 70]


def test_cap_blocks_infeasible():
    # need 10 extra but cap on every eligible cue is 5 -> infeasible
    cues = make_cues([0, 30, 60], [5, 5, 0])
    changes = [make_change(1, "A", 2, 3, 40)]
    res = solve(cues, changes)
    assert res["status"] == "infeasible"
    assert res["assignments"] == []
    assert any("窗口" in r for r in res["reasons"])


def test_two_changes_collision_and_minimal_resolution():
    # Both actors leave at cue 1 (t=0) and must return at cue 3 (t=50).
    # Each takes 30s; sequential they need 60s -> at least 10 extra.
    cues = make_cues([0, 20, 50], [20, 20, 20])
    changes = [
        make_change(1, "A", 1, 3, 30),
        make_change(2, "B", 1, 3, 30),
    ]
    res = solve(cues, changes)
    assert res["status"] == "feasible"
    assert res["total_extra"] == 10
    # intervals must not overlap
    a1, a2 = res["assignments"]
    assert a1["end_second"] <= a2["start_second"] or a2["end_second"] <= a1["start_second"]
    for a in res["assignments"]:
        assert a["end_second"] <= 60  # adjusted return cue
    assert exhaustive_best(cues, changes) == 10


def test_overlapping_windows_three_changes():
    # Three changes sharing one window of 40s, 20s each -> need 20 extra.
    cues = make_cues([0, 10, 50], [20, 20, 20])
    changes = [
        make_change(1, "A", 2, 3, 20),
        make_change(2, "B", 2, 3, 20),
        make_change(3, "C", 2, 3, 20),
    ]
    res = solve(cues, changes)
    assert res["status"] == "feasible"
    assert res["total_extra"] == 20
    starts = sorted(a["start_second"] for a in res["assignments"])
    ends = sorted(a["end_second"] for a in res["assignments"])
    assert starts == [10, 30, 50]
    assert ends == [30, 50, 70]
    assert exhaustive_best(cues, changes) == 20


def test_max_three_extra_points_enforced():
    # Four disjoint windows each short by 5s, but only three points allowed.
    cues = make_cues(
        [0, 10, 20, 30, 40, 50, 60, 70, 80],
        [5, 5, 5, 5, 5, 5, 5, 5, 5],
    )
    changes = [
        make_change(1, "A", 1, 2, 15),
        make_change(2, "B", 3, 4, 15),
        make_change(3, "C", 5, 6, 15),
        make_change(4, "D", 7, 8, 15),
    ]
    res = solve(cues, changes)
    assert res["status"] == "infeasible"
    assert len(res["extras"]) == 0


def test_extra_on_early_cue_shifts_later_cues_cumulatively():
    # 4 extra before cue 2 shifts cues 2,3,4; change window cue1->cue4
    # goes from 30s to 34s.
    cues = make_cues([0, 10, 20, 30], [0, 4, 4, 4])
    changes = [make_change(1, "A", 1, 4, 34)]
    res = solve(cues, changes)
    assert res["status"] == "feasible"
    assert res["extras"] == [{"cue_id": 2, "extra_seconds": 4}]
    assert [t["adjusted_second"] for t in res["timeline"]] == [0, 14, 24, 34]
    a = res["assignments"][0]
    assert (a["start_second"], a["end_second"]) == (0, 34)


def test_tie_break_prefers_fewer_points_then_earlier_cues():
    # Window cue1->cue3 is 40s; a 45s change needs 5 extra seconds.
    # A single point of 5 (on cue 2 or cue 3) and a 2+3 split over two
    # points both total 5; the single-point solution must win.
    cues = make_cues([0, 10, 40], [20, 20, 20])
    changes = [make_change(1, "A", 1, 3, 45)]
    res = solve(cues, changes)
    assert res["status"] == "feasible"
    assert res["total_extra"] == 5
    assert len(res["extras"]) == 1
    # with equal perturbation, the deterministic key picks the earlier cue
    assert res["extras"][0]["cue_id"] == 2


@pytest.mark.parametrize(
    "scheduled,caps,durations,windows",
    [
        ([0, 15, 40, 70], [3, 7, 4, 0], [10, 25], [(1, 3), (2, 4)]),
        ([0, 5, 12, 30, 31], [6, 2, 8, 1, 0], [8, 7, 12], [(1, 3), (2, 4), (1, 5)]),
        ([0, 20, 25, 60], [10, 0, 10, 0], [18, 30], [(1, 3), (2, 4)]),
    ],
)
def test_matches_exhaustive_reference(scheduled, caps, durations, windows):
    cues = make_cues(scheduled, caps)
    changes = [
        make_change(i + 1, f"actor{i}", ex, ret, dur)
        for i, (dur, (ex, ret)) in enumerate(zip(durations, windows))
    ]
    res = solve(cues, changes)
    ref = exhaustive_best(cues, changes)
    if ref is None:
        assert res["status"] == "infeasible"
    else:
        assert res["status"] == "feasible"
        assert res["total_extra"] == ref
        # verify the returned arrangement itself
        adj = [t["adjusted_second"] for t in res["timeline"]]
        intervals = sorted(
            ((a["start_second"], a["end_second"]) for a in res["assignments"]),
        )
        for (s1, e1), (s2, e2) in zip(intervals, intervals[1:]):
            assert e1 <= s2
        for a in res["assignments"]:
            assert a["end_second"] <= adj[a["return_cue"] - 1]
            assert a["start_second"] >= adj[a["exit_cue"] - 1]


def test_duration_update_can_flip_feasibility():
    # window cue1->cue3 = 30s; total usable cap in that window is cue3's 5
    cues = make_cues([0, 10, 30], [0, 0, 5])
    changes = [make_change(1, "A", 1, 3, 25)]
    assert solve(cues, changes)["status"] == "feasible"
    changes[0]["duration_seconds"] = 40
    res = solve(cues, changes)
    assert res["status"] == "infeasible"
