"""补绣（embroidery repair）核心算法。

针位与几何
==========

一条「剪线段」的针位编号为 ``1 .. L``。

* 完好针（good needle）：没有断线、不需要重扎的针位。
* 脱线针（broken needle）：需要补齐的针位。
* 脱线区间（broken interval）：一段连续的脱线针位 ``[l, r]``。相互接触的两个
  区间（``[1,3]`` 与 ``[4,6]``）之间没有完好针可用于锁线，逻辑上必须一次补齐，
  因此自动合并为一个区间。
* 锁线针（lockable good needle）：由师傅给出的、可用于补绣首尾打结锁线的完好
  针位；锁线针一定不能落在脱线区间内。未给出锁线针时，默认所有非脱线针位都
  可锁线（「密集锁线」模式）。

一次补绣走针（pass）必须：

1. 落在同一条剪线段内；
2. 连续覆盖一个或多个完整的脱线区间；
3. 首尾都停在锁线针上（``a``、``b`` 均为锁线针），用于锁住首尾线。

因此一次补绣等价于闭区间 ``[a, b]``。对于选定的一组脱线区间，最优走针一定是
「刚好包住这组区间」的最小形式：``a`` 是第一个区间左侧最近的锁线针，``b`` 是
最后一个区间右侧最近的锁线针；走得更宽只会多扎完好针。

若某次走针区间完整包住了后面的脱线区间，这些区间也被这次连续走针补到了，
一律计入本次走针（规范化），每一针只归属一次。

代价
====

「重扎完好针总次数」= 所有走针区间内非脱线针位的总和。前后两次走针共用同一
个锁线端点时，该锁线针被扎两次，计两次。

目标
====

在

* 每个补绣走针首尾都能锁线（否则无解，必须停工），
* 单次走针的针数（``b - a + 1``）不超过「单次针数上限」，
* 补绣走针总数不超过「剩余穿线次数」（每次走针消耗一次穿线），

的前提下，覆盖全部脱线区间，并使重扎完好针总次数最少；总次数相同时优先走针
次数更少的方案。

求解
====

对每条剪线段，``dp[i][k]`` 表示「已补齐前 ``i`` 个脱线区间、用了 ``k`` 次
走针」的最小完好针代价。从状态 ``i`` 出发，枚举下一针的结束锁线针，按规范化
规则确定实际覆盖到的最后一个区间 ``j``，转移到 ``dp[j+1][k+1]``。剪线段之间
互不影响（走针不能跨段），最后用按「总走针次数 ≤ 穿线次数」的背包把各段合并。
脱线区间总数上限为 20，求解是毫秒级。

失败原因分三类：

* ``no_lock``：某处脱线区间一侧根本没有锁线针，属于结构性无解；
* ``needle_cap``：放宽针数上限能排，但按当前上限排不出；
* ``threading_budget``：能排，但所需走针次数超过剩余穿线次数。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import Sequence

MAX_BROKEN_INTERVALS = 20

REASON_NO_LOCK = "no_lock"
REASON_NEEDLE_CAP = "needle_cap"
REASON_THREADING_BUDGET = "threading_budget"

REASON_MESSAGES = {
    REASON_NO_LOCK: "存在脱线区间无法在首尾用完好针锁线，工序无解，请停工",
    REASON_NEEDLE_CAP: "单次针数上限过小，无法在段内连续补齐全部脱线区间，工序无解，请停工",
    REASON_THREADING_BUDGET: "剩余穿线次数不足，无法补齐全部脱线区间，工序无解，请停工",
}


class PlanningError(ValueError):
    """输入数据不合法，无法排产。"""


@dataclass(frozen=True)
class Interval:
    """一个脱线区间 ``[left, right]``（1 基，闭区间）。"""

    left: int
    right: int

    @property
    def length(self) -> int:
        return self.right - self.left + 1

    def as_list(self) -> list[int]:
        return [self.left, self.right]


@dataclass(frozen=True)
class Segment:
    """一条剪线段：长度、脱线区间、可锁线的完好针号。

    ``lock_needles=None`` 表示默认所有非脱线针位都可锁线。
    """

    name: str
    length: int
    intervals: tuple[Interval, ...] = ()
    lock_needles: tuple[int, ...] | None = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "intervals", tuple(self.intervals))
        if self.lock_needles is not None:
            object.__setattr__(self, "lock_needles", tuple(sorted(set(self.lock_needles)))
                               )
        if self.length <= 0:
            raise PlanningError("剪线段针数必须为正")
        if self.length > 1_000_000:
            raise PlanningError("剪线段针数超出支持范围（1..1000000）")

        merged: list[Interval] = []
        for iv in sorted(self.intervals, key=lambda x: (x.left, x.right)):
            if iv.left < 1 or iv.right > self.length or iv.left > iv.right:
                raise PlanningError(f"脱线区间 [{iv.left}, {iv.right}] 超出剪线段范围")
            if merged and iv.left <= merged[-1].right:
                raise PlanningError("同一剪线段内的脱线区间不能重叠")
            if merged and iv.left == merged[-1].right + 1:
                # 两段之间没有完好针，无法分开锁线，合并处理。
                merged[-1] = Interval(merged[-1].left, iv.right)
            else:
                merged.append(iv)
        object.__setattr__(self, "intervals", tuple(merged))
        if len(merged) > MAX_BROKEN_INTERVALS:
            raise PlanningError(f"单条剪线段的脱线区间至多 {MAX_BROKEN_INTERVALS} 处")

        for g in self.lock_needles or ():
            if not 1 <= g <= self.length:
                raise PlanningError(f"锁线针 {g} 超出剪线段范围")
            for iv in merged:
                if iv.left <= g <= iv.right:
                    raise PlanningError(f"锁线针 {g} 落在脱线区间内，不能用于锁线")

    @property
    def dense_locks(self) -> bool:
        return self.lock_needles is None

    def lock_before(self, pos: int) -> int | None:
        """``pos`` 左侧最近的锁线针（严格小于 pos）。pos 取区间左端点。"""
        if self.dense_locks:
            # 区间已合并，左端点前一个针位一定不是脱线针。
            return pos - 1 if pos - 1 >= 1 else None
        idx = bisect_left(self.lock_needles, pos) - 1
        return self.lock_needles[idx] if idx >= 0 else None

    def lock_after(self, pos: int) -> int | None:
        """``pos`` 右侧最近的锁线针（严格大于 pos）。pos 取区间右端点。"""
        if self.dense_locks:
            return pos + 1 if pos + 1 <= self.length else None
        idx = bisect_right(self.lock_needles, pos)
        return self.lock_needles[idx] if idx < len(self.lock_needles) else None

    def broken_between(self, lo: int, hi: int) -> int:
        """闭区间 ``[lo, hi]`` 内的脱线针数。"""
        total = 0
        for iv in self.intervals:
            a = max(iv.left, lo)
            b = min(iv.right, hi)
            if a <= b:
                total += b - a + 1
        return total


@dataclass(frozen=True)
class Pass:
    """一次补绣走针：同一剪线段内连续走针 ``[start, end]``。"""

    segment: str
    start: int
    end: int
    covered: tuple[Interval, ...]
    good_cost: int

    @property
    def width(self) -> int:
        return self.end - self.start + 1

    @property
    def broken_needles(self) -> int:
        return sum(iv.length for iv in self.covered)


@dataclass(frozen=True)
class Plan:
    passes: tuple[Pass, ...]
    total_good: int

    @property
    def pass_count(self) -> int:
        return len(self.passes)


@dataclass(frozen=True)
class Outcome:
    plan: Plan | None
    reason: str | None = None

    @property
    def message(self) -> str:
        return "" if self.reason is None else REASON_MESSAGES[self.reason]


def _segment_solutions(
    seg: Segment, max_width: int | None
) -> dict[int, tuple[int, tuple[Pass, ...]]]:
    """该剪线段用 ``k`` 次走针时的最小完好针代价；空字典表示无解。"""

    m = len(seg.intervals)
    if m == 0:
        return {0: (0, ())}
    rights = [iv.right for iv in seg.intervals]

    # dp[i][k] = (最小完好针代价, 已选走针)；表示前 i 个区间、k 次走针。
    dp: list[list[tuple[int, tuple[Pass, ...]] | None]] = [[None] * (m + 1) for _ in range(m + 1)]
    dp[0][0] = (0, ())

    for i in range(m):
        start = seg.lock_before(seg.intervals[i].left)
        if start is None:
            # 区间 i 左侧没有锁线针，任何以它开头的分组都无法锁头。
            continue
        for k in range(i + 1):
            state = dp[i][k]
            if state is None:
                continue
            cost_so_far, passes_so_far = state
            for j in range(i, m):
                end = seg.lock_after(rights[j])
                if end is None:
                    # 右侧没有锁线针；区间更靠后，只会同样失败。
                    break
                width = end - start + 1
                if max_width is not None and width > max_width:
                    # end 随 j 单调增大，后面只会更宽。
                    break
                # 规范化：走针 [start, end] 实际覆盖所有右端 < end 的区间。
                last = bisect_left(rights, end) - 1
                last = max(last, i)
                broken = seg.broken_between(start, end)
                good = width - broken
                candidate = (cost_so_far + good,
                             passes_so_far + (Pass(seg.name, start, end,
                                                   seg.intervals[i:last + 1], good),))
                target = last + 1
                current = dp[target][k + 1]
                if current is None or candidate[0] < current[0]:
                    dp[target][k + 1] = candidate

    return {k: dp[m][k] for k in range(m + 1) if dp[m][k] is not None}


def solve_item(
    segments: Sequence[Segment],
    threading_budget: int,
    max_needles_per_pass: int,
) -> Outcome:
    """为一件工单排产。

    ``threading_budget``：当前剩余穿线次数（每次走针消耗一次）。
    ``max_needles_per_pass``：单次走针的针数上限（走针区间长度）。
    """

    if max_needles_per_pass < 1:
        raise PlanningError("单次针数上限必须 >= 1")
    budget = max(0, int(threading_budget))
    total_intervals = sum(len(seg.intervals) for seg in segments)
    if total_intervals > MAX_BROKEN_INTERVALS:
        raise PlanningError(f"每件工单的脱线区间至多 {MAX_BROKEN_INTERVALS} 处")

    solutions: list[dict[int, tuple[int, tuple[Pass, ...]]]] = []
    for seg in segments:
        capped = _segment_solutions(seg, max_needles_per_pass)
        if not capped:
            if not _segment_solutions(seg, None):
                return Outcome(None, REASON_NO_LOCK)
            return Outcome(None, REASON_NEEDLE_CAP)
        solutions.append(capped)

    # 按总走针次数做背包：agg[k] = (最小总代价, 各段选取的走针次数)。
    agg: dict[int, tuple[int, tuple[tuple[int, int], ...]]] = {0: (0, ())}
    for idx, sol in enumerate(solutions):
        merged: dict[int, tuple[int, tuple[tuple[int, int], ...]]] = {}
        for used, (cost, choices) in agg.items():
            for k2, (cost2, _passes) in sol.items():
                total_k = used + k2
                if total_k > budget:
                    continue
                new_cost = cost + cost2
                if total_k not in merged or new_cost < merged[total_k][0]:
                    merged[total_k] = (new_cost, choices + ((idx, k2),))
        agg = merged
        if not agg:
            return Outcome(None, REASON_THREADING_BUDGET)

    _best_k, (best_cost, choices) = min(agg.items(), key=lambda kv: (kv[1][0], kv[0]))
    passes: list[Pass] = []
    for idx, k2 in choices:
        passes.extend(solutions[idx][k2][1])
    return Outcome(Plan(tuple(passes), best_cost), None)
