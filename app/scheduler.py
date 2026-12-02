"""Scheduling core.

Model
-----
* Cues have a fixed scheduled second and a per-cue cap (0..20) on the extra
  seconds that may be inserted *before* that cue.
* At most three cues may carry extra time; each extra is a whole second not
  exceeding that cue's cap. Extra time before cue k shifts cue k and every later
  cue by the same amount (cumulative).
* A costume change starts exactly when the actor leaves at the exit cue and
  must finish at or before the adjusted second of the return cue. There is one
  assistant, so the work intervals of the changes must not overlap. The
  assistant performs changes in some order (a permutation of the registered
  changes); each change is served at the first available moment that is not
  earlier than its exit cue.

The search enumerates every feasible choice of up to three extra-point cues
and, for each, walks whole-second totals from low to high (bounded by each
cue's cap), checking every assistant order (at most 6! permutations). The first
feasible arrangement with the globally minimal total wins; ties are broken
deterministically.
"""
from __future__ import annotations

from itertools import combinations, permutations

from .models import MAX_EXTRA_POINTS


def adjusted_times(scheduled: list[int], extras: dict[int, int]) -> list[int]:
    """Adjusted second of each cue given extras keyed by cue *index*.

    Extra seconds inserted before cue k shift cue k itself and every later cue
    by the same amount (cumulative).
    """
    times: list[int] = []
    for idx, base in enumerate(scheduled):
        cumulative = sum(e for j, e in extras.items() if j <= idx)
        times.append(base + cumulative)
    return times


def simulate(
    order: list[int],
    exit_idx: list[int],
    return_idx: list[int],
    durations: list[int],
    adj: list[int],
    change_ids: list[int],
) -> tuple[list[tuple[int, int]], list[str]]:
    """Run the assistant through changes in ``order``.

    Returns the (start, end) interval per change in registration order and a
    list of human-readable failure reasons (empty on success).
    """
    assistant_free = 0
    intervals: dict[int, tuple[int, int]] = {}
    reasons: list[str] = []
    for cid in order:
        start = max(assistant_free, adj[exit_idx[cid]])
        end = start + durations[cid]
        intervals[cid] = (start, end)
        if end > adj[return_idx[cid]]:
            reasons.append(
                f"换装 #{change_ids[cid]}：还差 {end - adj[return_idx[cid]]} 秒赶不上返场提示"
                f"（须在 {adj[return_idx[cid]]} 秒前完成，实际 {end} 秒完成）"
            )
        assistant_free = end
    return [intervals[i] for i in range(len(durations))], reasons


def _bounded_compositions(caps: list[int], total: int) -> list[list[int]]:
    """All vectors a with 0 <= a[i] <= caps[i] and sum(a) == total."""
    out: list[list[int]] = []

    def rec(pos: int, remaining: int, acc: list[int]) -> None:
        if pos == len(caps):
            if remaining == 0:
                out.append(list(acc))
            return
        upper = min(caps[pos], remaining)
        # Remaining positions must be able to absorb the rest.
        rest_cap = sum(caps[pos + 1:])
        for amount in range(upper + 1):
            if remaining - amount <= rest_cap:
                acc.append(amount)
                rec(pos + 1, remaining - amount, acc)
                acc.pop()

    rec(0, total, [])
    return out


def solve(cues: list[dict], changes: list[dict]) -> dict:
    """Find the minimum-total-extra feasible arrangement."""
    n_cues = len(cues)
    scheduled = [c["scheduled_second"] for c in cues]
    exit_idx = [ch["exit_cue"] - 1 for ch in changes]
    return_idx = [ch["return_cue"] - 1 for ch in changes]
    durations = [ch["duration_seconds"] for ch in changes]
    change_ids = [ch["id"] for ch in changes]
    n_changes = len(changes)

    def build_result(
        status: str,
        extras_idx: dict[int, int],
        order: list[int] | None,
        all_reasons: list[str],
    ) -> dict:
        adj = adjusted_times(scheduled, extras_idx)
        extras_out = [
            {"cue_id": i + 1, "extra_seconds": e}
            for i, e in sorted(extras_idx.items())
            if e > 0
        ]
        timeline = [
            {
                "cue_id": i + 1,
                "scheduled_second": scheduled[i],
                "extra_seconds": extras_idx.get(i, 0),
                "adjusted_second": adj[i],
            }
            for i in range(n_cues)
        ]
        assignments: list[dict] = []
        if order is not None:
            intervals, _ = simulate(
                order, exit_idx, return_idx, durations, adj, change_ids
            )
            for cid, (start, end) in enumerate(intervals):
                ch = changes[cid]
                assignments.append(
                    {
                        "change_id": ch["id"],
                        "actor": ch["actor"],
                        "exit_cue": ch["exit_cue"],
                        "return_cue": ch["return_cue"],
                        "start_second": start,
                        "end_second": end,
                    }
                )
        return {
            "status": status,
            "total_extra": sum(extras_idx.values()),
            "extras": extras_out,
            "timeline": timeline,
            "assignments": assignments,
            "permutation": [changes[i]["id"] for i in order] if order else [],
            "reasons": all_reasons,
        }

    if n_changes == 0:
        return build_result("feasible", {}, [], [])

    adj0 = adjusted_times(scheduled, {})
    base_reasons: list[str] = []
    for cid in range(n_changes):
        window = adj0[return_idx[cid]] - adj0[exit_idx[cid]]
        if window < durations[cid]:
            base_reasons.append(
                f"换装 #{changes[cid]['id']}（{changes[cid]['actor']}）："
                f"提示 {changes[cid]['exit_cue']}→{changes[cid]['return_cue']} "
                f"窗口仅 {window} 秒，少于所需 {durations[cid]} 秒"
            )

    usable = [(i, c["extra_cap"]) for i, c in enumerate(cues) if c["extra_cap"] > 0]
    orders = list(permutations(range(n_changes)))
    failure_reasons: list[str] = base_reasons[:]

    # Zero extra is allowed ("at most" three points); check it first since it
    # is the globally minimal total whenever feasible.
    zero_feasible_order = None
    for order in orders:
        _, reasons = simulate(
            list(order), exit_idx, return_idx, durations, adj0, change_ids
        )
        if not reasons:
            zero_feasible_order = list(order)
            break
    if zero_feasible_order is not None:
        return build_result("feasible", {}, zero_feasible_order, [])

    # Keep one representative ordering's detail rather than repeating the same
    # collisions for every permutation.
    _, rep_reasons = simulate(
        list(orders[0]), exit_idx, return_idx, durations, adj0, change_ids
    )
    failure_reasons.extend(rep_reasons)

    point_subsets: list[tuple[int, ...]] = []
    for size in range(1, min(MAX_EXTRA_POINTS, len(usable)) + 1):
        point_subsets.extend(combinations(range(len(usable)), size))

    best: dict | None = None
    best_key: tuple | None = None

    for subset in point_subsets:
        chosen = [usable[k] for k in subset]
        sub_caps = [cap for _, cap in chosen]
        cap_sum = sum(sub_caps)
        # A solution already exists: only strictly smaller totals can beat it.
        upper_total = cap_sum if best is None else min(cap_sum, best["total_extra"] - 1)
        for total in range(1, upper_total + 1):
            for amounts in _bounded_compositions(sub_caps, total):
                extras_idx = {
                    chosen[pos][0]: amount for pos, amount in enumerate(amounts)
                }
                adj = adjusted_times(scheduled, extras_idx)
                if any(
                    adj[return_idx[cid]] - adj[exit_idx[cid]] < durations[cid]
                    for cid in range(n_changes)
                ):
                    continue
                feasible_order = None
                for order in orders:
                    _, reasons = simulate(
                        list(order), exit_idx, return_idx, durations, adj, change_ids
                    )
                    if not reasons:
                        feasible_order = list(order)
                        break
                if feasible_order is None:
                    # representative detail for this allocation (first ordering)
                    _, alloc_reasons = simulate(
                        list(orders[0]), exit_idx, return_idx, durations, adj,
                        change_ids,
                    )
                    failure_reasons.extend(alloc_reasons)
                if feasible_order is not None:
                    # Subsets are enumerated fewest-points-first then by cue
                    # order, and later subsets are only allowed strictly
                    # smaller totals by the upper_total pruning. So an equal
                    # total can only be tied between allocations inside one
                    # subset; among those, break ties deterministically by the
                    # lexicographic amount vector (smaller amounts first).
                    key = (
                        total,
                        tuple(extras_idx.get(i, 0) for i in range(n_cues)),
                    )
                    if best_key is None or key < best_key:
                        best_key = key
                        best = build_result(
                            "feasible", extras_idx, feasible_order, []
                        )
                    # Keep scanning other compositions of this total so the
                    # deterministic tie-break key can pick among them too.

    if best is not None:
        return best

    if not failure_reasons:
        failure_reasons = [
            "在最多三处、每处不超过各自上限（最大 20 秒）的整秒补时下，"
            "助理仍无法在返场提示前连续完成全部换装（各次工作时间互相重叠）。"
        ]
    seen: set[str] = set()
    uniq = [r for r in failure_reasons if not (r in seen or seen.add(r))]
    return build_result("infeasible", {}, None, uniq)
