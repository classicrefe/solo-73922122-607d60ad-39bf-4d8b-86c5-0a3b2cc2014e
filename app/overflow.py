"""本轮累计溢水的全局精确极值（整数动态规划）。

``reconciliation.reconcile`` 只做前向区间传播，回答“全账是否有解、最早
对不上的是哪一笔、当前池量可行区间”。但“本轮累计溢水的最小/最大升数”
还有两个更强的要求：

1. 溢水把池前水位 x、倒入总量 P、池后水位 y、本笔溢水量 o 用饱和关系
   耦合：``y = min(C, x + P)``、``o = max(0, x + P - C)``，桶测区间是
   对 o 的约束；区间各自传播会丢掉相关性，直接把各笔溢水区间相加得到的
   累计上下界未必能由同一条过程同时达到。
2. 后面的池量实测（以及后续流水）会反向约束早先溢水的取值。

因此这里在整数水位状态 ``0..capacity`` 上做精确 DP：

- 状态 ``dp[y]``：处理完当前前缀、池量恰为 y 时，累计溢水量的最优值
  （最小或最大）；
- 普通流水（区间 delta）：``y - x ∈ [dlo, dhi]``，转移是窗口极值，用
  单调队列在 O(C) 内完成；实测笔把状态钉到 m；
- 溢水笔：每个 x 唯一确定 ``(y, o)``，再叠加桶测区间与操作后实测；
- 每一步保留回溯指针，分别为最小/最大端点重建一条完整过程见证。

溢水补记只用于 capacity <= 2000 的模型池，故每笔 O(C)、全程 O(nC)
完全够用；算法本身对更大容量同样正确。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .reconciliation import Entry, _delta_bounds

_INF = 10**30


@dataclass(frozen=True)
class WitnessStep:
    """端点见证中的一笔：选择的池前/池后水位与本笔溢水量。"""

    entry_id: int
    kind: str
    prev_level: int
    next_level: int
    overflow: int


@dataclass(frozen=True)
class OverflowAnalysis:
    ok: bool
    min_total: int | None
    max_total: int | None
    min_witness: tuple[WitnessStep, ...]
    max_witness: tuple[WitnessStep, ...]


def _dp_extreme(
    entries: list[Entry],
    initial_level: int,
    capacity: int,
    want_min: bool,
) -> tuple[int | None, tuple[WitnessStep, ...]]:
    """求累计溢水的一个极值，并回溯出达到该极值的完整过程。"""
    c = capacity
    neutral = _INF if want_min else -_INF
    better = lambda a, b: a < b if want_min else a > b  # noqa: E731

    dp = [neutral] * (c + 1)
    dp[initial_level] = 0
    # parents[k][y] = (上一笔后水位 x, 本笔溢水量 o)
    parents: list[list[tuple[int, int] | None]] = []

    for entry in entries:
        par: list[tuple[int, int] | None] = [None] * (c + 1)
        nxt = [neutral] * (c + 1)

        if entry.kind == "overflow":
            poured = entry.poured_total if entry.poured_total is not None else 0
            b_lo = entry.overflow_lo
            b_hi = entry.overflow_hi
            measured = entry.measured_after
            for x in range(c + 1):
                cur = dp[x]
                if cur == neutral:
                    continue
                total_in = x + poured
                if total_in > c:
                    overflow = total_in - c
                    y = c
                else:
                    overflow = 0
                    y = total_in
                if b_lo is not None and overflow < b_lo:
                    continue
                if b_hi is not None and overflow > b_hi:
                    continue
                if measured is not None and y != measured:
                    continue
                candidate = cur + overflow
                if better(candidate, nxt[y]):
                    nxt[y] = candidate
                    par[y] = (x, overflow)
        else:
            dlo, dhi = _delta_bounds(entry)
            measured = entry.measured_after
            # 对每个 y，可选的前态 x 落在窗口 [y-dhi, y-dlo] ∩ [0,C]。
            dq: deque[int] = deque()
            added_up_to = -1
            for y in range(c + 1):
                left = max(0, y - dhi)
                right = min(c, y - dlo)
                if right >= 0:
                    start = max(added_up_to + 1, 0)
                    for x in range(start, right + 1):
                        while dq:
                            bx = dq[-1]
                            # 单调队列：最小值方向保持 dp 递增，最大值方向递减
                            if (dp[bx] >= dp[x]) if want_min else (dp[bx] <= dp[x]):
                                dq.pop()
                            else:
                                break
                        dq.append(x)
                    added_up_to = right
                while dq and dq[0] < left:
                    dq.popleft()
                if dq:
                    bx = dq[0]
                    bv = dp[bx]
                    if bv != neutral and better(bv, nxt[y]):
                        nxt[y] = bv
                        par[y] = (bx, 0)

            if measured is not None:
                m = measured
                if 0 <= m <= c:
                    kept_value = nxt[m]
                    kept_par = par[m]
                    nxt = [neutral] * (c + 1)
                    par = [None] * (c + 1)
                    nxt[m] = kept_value
                    par[m] = kept_par
                # 实测越界由核账/入参校验先行拒绝；这里若越界则该笔无状态

        dp = nxt
        parents.append(par)

    # 选最终水位端点
    if want_min:
        end_y = None
        for y in range(c + 1):
            if dp[y] != neutral and (end_y is None or dp[y] < dp[end_y]):
                end_y = y
    else:
        end_y = None
        for y in range(c + 1):
            if dp[y] != neutral and (end_y is None or dp[y] > dp[end_y]):
                end_y = y

    if end_y is None:
        return None, ()

    total = dp[end_y]
    steps: list[WitnessStep] = []
    y = end_y
    for k in range(len(entries) - 1, -1, -1):
        link = parents[k][y]
        if link is None:
            return None, ()
        prev_x, overflow = link
        entry = entries[k]
        steps.append(WitnessStep(
            entry_id=entry.id,
            kind=entry.kind,
            prev_level=prev_x,
            next_level=y,
            overflow=overflow,
        ))
        y = prev_x
    steps.reverse()
    return total, tuple(steps)


def analyze_overflow(
    entries: list[Entry], initial_level: int, capacity: int
) -> OverflowAnalysis:
    """计算全账约束下本轮累计溢水的精确最小/最大及两端见证。"""
    if not (0 <= initial_level <= capacity):
        return OverflowAnalysis(False, None, None, (), ())
    min_total, min_witness = _dp_extreme(entries, initial_level, capacity, True)
    max_total, max_witness = _dp_extreme(entries, initial_level, capacity, False)
    if min_total is None or max_total is None:
        return OverflowAnalysis(False, None, None, (), ())
    return OverflowAnalysis(
        ok=True,
        min_total=min_total,
        max_total=max_total,
        min_witness=min_witness,
        max_witness=max_witness,
    )
