"""Algorithm tests: minimal good-needle re-sewing, locking, caps, budgets."""

import itertools
import random

import pytest

from app.model import (
    REASON_NEEDLE_CAP,
    REASON_NO_LOCK,
    REASON_THREADING_BUDGET,
    Interval,
    PlanningError,
    Segment,
    solve_item,
)


def _dense_segment(length, intervals):
    return Segment("S", length, tuple(Interval(a, b) for a, b in intervals), None)


def test_single_break_picks_tight_lock_needles():
    out = solve_item([_dense_segment(20, [(5, 8)])], threading_budget=1, max_needles_per_pass=10)
    assert out.plan is not None
    p = out.plan.passes[0]
    assert (p.start, p.end) == (4, 9)
    assert p.good_cost == 2  # needles 4 and 9
    assert out.plan.total_good == 2


def test_two_breaks_grouped_when_cheaper_than_two_passes():
    # Tight ends cost 2 each. Grouping re-sews everything between, which here is
    # 2 + gap(10..13) + ... clearly worse than two tight passes.
    out = solve_item(
        [_dense_segment(30, [(5, 8), (15, 17)])], threading_budget=5, max_needles_per_pass=100
    )
    assert out.plan is not None
    assert out.plan.pass_count == 2
    assert out.plan.total_good == 4


def test_grouping_is_chosen_when_cheaper():
    # Breaks [4,6] and [8,10]: tight passes cost needle 3 + 7 + 7 + 11 = 4 good,
    # a single pass [3,11] costs 3 + 7 + 11 = 3 good.
    out = solve_item([_dense_segment(20, [(4, 6), (8, 10)])], 5, 100)
    assert out.plan is not None
    assert out.plan.pass_count == 1
    assert out.plan.passes[0].covered == (Interval(4, 6), Interval(8, 10))
    assert out.plan.total_good == 3


def test_adjacent_breaks_merge_into_one_interval():
    seg = _dense_segment(20, [(4, 6), (7, 9)])
    assert seg.intervals == (Interval(4, 9),)


def test_no_lock_on_left_is_infeasible():
    out = solve_item([_dense_segment(20, [(1, 3)])], 10, 100)
    assert out.reason == REASON_NO_LOCK


def test_no_lock_on_right_is_infeasible():
    out = solve_item([_dense_segment(20, [(18, 20)])], 10, 100)
    assert out.reason == REASON_NO_LOCK


def test_explicit_lock_needles_limit_endpoints():
    # Only needles 2 and 12 are lockable; the break [5,9] then must be sewn [2,12].
    seg = Segment("S", 20, (Interval(5, 9),), (2, 12))
    out = solve_item([seg], 1, 100)
    assert out.plan is not None
    p = out.plan.passes[0]
    assert (p.start, p.end) == (2, 12)
    assert p.good_cost == 6  # width 11 - 5 broken needles


def test_explicit_lock_needles_correct_cost():
    seg = Segment("S", 20, (Interval(5, 9),), (2, 12))
    out = solve_item([seg], 1, 100)
    assert out.plan.total_good == 6


def test_needle_cap_rejects_when_tight_pass_is_too_wide():
    # Tight pass [4,9] has width 6.
    out = solve_item([_dense_segment(30, [(5, 8)])], 5, 5)
    assert out.reason == REASON_NEEDLE_CAP


def test_needle_cap_accepts_exact_width():
    out = solve_item([_dense_segment(30, [(5, 8)])], 5, 6)
    assert out.plan is not None and out.plan.total_good == 2


def test_threading_budget_too_small():
    # With a width cap of 6 a grouped pass [4,19] (width 16) is impossible, so
    # the two breaks need two passes; a budget of 1 is then too small.
    out = solve_item([_dense_segment(30, [(5, 8), (15, 18)])], 1, 6)
    assert out.reason == REASON_THREADING_BUDGET


def test_threading_budget_allows_grouping_when_width_permits():
    out = solve_item([_dense_segment(30, [(5, 8), (15, 18)])], 1, 100)
    assert out.plan is not None
    assert out.plan.pass_count == 1
    assert out.plan.total_good == 8


def test_zero_threadings_with_breaks():
    out = solve_item([_dense_segment(30, [(5, 8)])], 0, 100)
    assert out.reason == REASON_THREADING_BUDGET


def test_multi_segment_budget_is_shared():
    segs = [
        Segment("A", 30, (Interval(5, 8),), None),
        Segment("B", 20, (Interval(9, 11),), None),
    ]
    ok = solve_item(segs, 2, 100)
    assert ok.plan is not None and ok.plan.pass_count == 2
    short = solve_item(segs, 1, 100)
    assert short.reason == REASON_THREADING_BUDGET


def test_interval_limit():
    with pytest.raises(PlanningError):
        _dense_segment(100, [(i * 4 + 1, i * 4 + 2) for i in range(21)])


def test_lock_needle_inside_break_rejected():
    with pytest.raises(PlanningError):
        Segment("S", 20, (Interval(5, 9),), (7,))


def _bruteforce(seg, budget, maxw):
    locks = list(seg.lock_needles or ())
    if seg.lock_needles is None:
        broken = set()
        for iv in seg.intervals:
            broken.update(range(iv.left, iv.right + 1))
        locks = [g for g in range(1, seg.length + 1) if g not in broken]
    broken = set()
    for iv in seg.intervals:
        broken.update(range(iv.left, iv.right + 1))
    m = len(seg.intervals)
    best = None
    for r in range(1, m + 1):
        for cuts in itertools.combinations(range(1, m), r - 1):
            bounds, prev = [], 0
            for c in cuts:
                bounds.append((prev, c))
                prev = c
            bounds.append((prev, m))
            passes, ok = [], True
            for i, j in ((i, j - 1) for i, j in bounds):
                left, right = seg.intervals[i].left, seg.intervals[j].right
                ll = [g for g in locks if g < left]
                rr = [g for g in locks if g > right]
                if not ll or not rr:
                    ok = False
                    break
                a, b = max(ll), min(rr)
                if b - a + 1 > maxw:
                    ok = False
                    break
                passes.append((a, b))
            if not ok or len(passes) > budget:
                continue
            cost = sum(sum(1 for x in range(a, b + 1) if x not in broken) for a, b in passes)
            key = (cost, len(passes))
            if best is None or key < best:
                best = key
    return best


@pytest.mark.parametrize("seed", range(6))
def test_random_against_bruteforce(seed):
    rng = random.Random(seed)
    for _ in range(60):
        length = rng.randint(6, 20)
        intervals, pos = [], 1
        while pos <= length and len(intervals) < 4:
            pos += rng.randint(1, 3)
            ln = rng.randint(1, 2)
            if pos + ln - 1 > length:
                break
            intervals.append((pos, pos + ln - 1))
            pos += ln
        if not intervals:
            continue
        seg = Segment("S", length, tuple(Interval(a, b) for a, b in intervals), None)
        budget = rng.randint(0, 5)
        maxw = rng.randint(2, length)
        out = solve_item([seg], budget, maxw)
        expected = _bruteforce(seg, budget, maxw)
        if expected is None:
            assert out.plan is None, (length, intervals, budget, maxw, out)
        else:
            assert out.plan is not None, (length, intervals, budget, maxw, expected)
            assert (out.plan.total_good, out.plan.pass_count) == expected


def test_covered_intervals_partition_every_break():
    seg = _dense_segment(40, [(3, 5), (9, 12), (18, 19), (30, 32)])
    out = solve_item([seg], 10, 100)
    covered = [iv for p in out.plan.passes for iv in p.covered]
    assert covered == list(seg.intervals)


def test_large_line_is_fast():
    # 1e6-needle line: dense lock lookup must not materialise ranges.
    seg = Segment("S", 1_000_000, (Interval(10, 20), Interval(500_000, 500_010)), None)
    out = solve_item([seg], 2, 1_000_000)
    assert out.plan is not None
    assert out.plan.total_good == 4
