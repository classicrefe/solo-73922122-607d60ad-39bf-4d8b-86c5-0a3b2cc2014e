"""蓄水池核账纯逻辑。

核心模型：
- 普通流水（补记取/回水、船闸取水）的池量变化量 delta 是整数闭区间：
  - 回水 direction='in'  amount ∈ [amount_lo, amount_hi]：delta ∈ [a,b]
  - 取水 direction='out' amount ∈ [a,b]：delta ∈ [-b,-a]
- 溢水补记（kind='overflow'）是一次“倒入池口总量”为 poured_total 的补水：
  池满后余水全部进回收桶，故对实际池前水位 x 有
      溢水量 o = max(0, x + P - capacity)
      池后水位 y = min(capacity, x + P)
  量桶测得的本笔溢水闭区间 [overflow_lo, overflow_hi] 是对 o 的约束；
  溢水笔也可带操作后实测池量 measured_after（与普通笔同一约束）。
- 从初始水量出发逐笔传播可行池量区间（整数闭区间），并施加约束：
  1. 普通流水转移后的区间必须整体落在 [0, capacity]（溢水的超量部分进桶，
     由饱和关系显式建模，不算越界）；
  2. 若带操作后实测池量，实测值必须落在传播后的可行区间内，且其后以实测为准。
- 区间传播对普通线性转移是精确的；溢水转移按“不溢/溢出”两支解析合并，
  得到的池后可行集仍是整数闭区间。首次传播失败的那笔就是“最早对不上的一笔”。

注意：累计溢水的全局最小/最大（要求两端各有一条满足全账的过程）由
app/overflow.py 的整数状态 DP 精确求解；本模块只负责逐笔核账与最早冲突。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Entry:
    id: int
    kind: str  # 'backfill' 普通补记 | 'intake' 船闸取水 | 'overflow' 溢水补记
    direction: str  # 'in' 回水/注水 | 'out' 取水（溢水笔约定为 'in'）
    amount_lo: int | None
    amount_hi: int | None
    measured_after: int | None
    lock_id: int | None
    # 溢水补记专用字段（普通流水为 None）
    poured_total: int | None = None
    overflow_lo: int | None = None
    overflow_hi: int | None = None


@dataclass(frozen=True)
class Step:
    entry_id: int
    after_lo: int
    after_hi: int


@dataclass(frozen=True)
class Conflict:
    entry_id: int
    reason: str  # 'level_range' | 'measurement' | 'overflow_bucket'
    message: str
    propagated_lo: int
    propagated_hi: int
    feasible_lo: int
    feasible_hi: int
    measurement: int | None
    # 溢水桶测冲突时附带：物理可能溢水区间与桶测区间
    overflow_lo: int | None = None
    overflow_hi: int | None = None
    bucket_lo: int | None = None
    bucket_hi: int | None = None


@dataclass(frozen=True)
class Report:
    ok: bool
    capacity: int
    initial_level: int
    current_lo: int | None
    current_hi: int | None
    steps: tuple[Step, ...]
    conflict: Conflict | None


def _delta_bounds(entry: Entry) -> tuple[int, int]:
    """把一笔普通流水换算成池量变化量的闭区间 [dlo, dhi]。"""
    if entry.direction == "in":
        return entry.amount_lo, entry.amount_hi  # type: ignore[return-value]
    # 取水：池量变化为 -amount，区间取反
    return -entry.amount_hi, -entry.amount_lo  # type: ignore[operator]


class _OverflowBucketInfeasible(Exception):
    """溢水桶测区间与前段可行水位推出的物理溢水区间不相交。"""

    def __init__(self, raw_o_lo: int, raw_o_hi: int,
                 bucket_lo: int | None, bucket_hi: int | None):
        self.raw_o_lo = raw_o_lo
        self.raw_o_hi = raw_o_hi
        self.bucket_lo = bucket_lo
        self.bucket_hi = bucket_hi


def _overflow_transfer(
    lo: int,
    hi: int,
    capacity: int,
    poured: int,
    bucket_lo: int | None,
    bucket_hi: int | None,
) -> tuple[int, int, int, int]:
    """溢水笔的精确前向转移。

    输入进入本笔前的可行池量区间 [lo, hi]，返回
    ``(after_lo, after_hi, overflow_lo, overflow_hi)``：
    施加桶测约束后，池后水位与本笔溢水量各自的精确整数闭区间。
    桶测把所有物理可能都排除时抛 ``_OverflowBucketInfeasible``。
    """
    c = capacity
    p = poured

    # 物理溢水区间（不考虑桶测），用于冲突提示
    raw_o_lo = max(0, lo + p - c)
    raw_o_hi = max(0, hi + p - c)

    blo = 0 if bucket_lo is None else bucket_lo
    bhi = bucket_hi  # None 表示上界无穷

    # 支 A：x + P <= C，不溢水：o=0, y=x+P
    a_x_hi = min(hi, c - p)
    a_exists = lo <= a_x_hi
    a_y: tuple[int, int] | None = (lo + p, a_x_hi + p) if a_exists else None
    # 桶测包含 0 时支 A 才存活（blo >= 0）
    a_ok = a_y is not None and blo == 0 and (bhi is None or bhi >= 0)

    # 支 B：x + P > C，池满：y=C, o=x+P-C >= 1
    b_x_lo = max(lo, c - p + 1)
    b_exists = b_x_lo <= hi
    b_o_raw: tuple[int, int] | None = (
        b_x_lo + p - c, hi + p - c
    ) if b_exists else None
    b_o: tuple[int, int] | None = None
    if b_o_raw is not None:
        o_lo = max(b_o_raw[0], blo)
        o_hi = min(b_o_raw[1], bhi if bhi is not None else b_o_raw[1])
        if o_lo <= o_hi:
            b_o = (o_lo, o_hi)
    b_ok = b_o is not None

    if not a_ok and not b_ok:
        raise _OverflowBucketInfeasible(raw_o_lo, raw_o_hi, bucket_lo, bucket_hi)

    y_bounds: list[tuple[int, int]] = []
    o_bounds: list[tuple[int, int]] = []
    if a_ok and a_y is not None:
        y_bounds.append(a_y)
        o_bounds.append((0, 0))
    if b_ok and b_o is not None:
        y_bounds.append((c, c))
        o_bounds.append(b_o)

    after_lo = min(iv[0] for iv in y_bounds)
    after_hi = max(iv[1] for iv in y_bounds)
    o_lo = min(iv[0] for iv in o_bounds)
    o_hi = max(iv[1] for iv in o_bounds)
    return after_lo, after_hi, o_lo, o_hi


def reconcile(
    entries: list[Entry], initial_level: int, capacity: int
) -> Report:
    """对给定流水序列做核账，返回完整报告（含最早冲突点）。"""
    if not (0 <= initial_level <= capacity):
        raise ValueError("初始水量必须满足 0 <= initial <= capacity")

    lo = hi = initial_level
    steps: list[Step] = []

    for entry in entries:
        if entry.kind == "overflow":
            p = entry.poured_total if entry.poured_total is not None else 0
            try:
                nlo, nhi, _olo, _ohi = _overflow_transfer(
                    lo, hi, capacity, p,
                    entry.overflow_lo, entry.overflow_hi,
                )
            except _OverflowBucketInfeasible as exc:
                bucket_text = (
                    f"[{exc.bucket_lo}, {exc.bucket_hi}]"
                    if exc.bucket_lo is not None else "无"
                )
                conflict = Conflict(
                    entry_id=entry.id,
                    reason="overflow_bucket",
                    message=(
                        f"溢水流水 #{entry.id} 的桶测溢水区间 {bucket_text} "
                        f"与按全账前段确定的物理可能溢水区间 "
                        f"[{exc.raw_o_lo}, {exc.raw_o_hi}] 不相交"
                        f"（倒入池口 {p} 升、池容 {capacity} 升），"
                        "不存在满足全账的变化过程"
                    ),
                    propagated_lo=exc.raw_o_lo,
                    propagated_hi=exc.raw_o_hi,
                    feasible_lo=exc.raw_o_lo,
                    feasible_hi=exc.raw_o_hi,
                    measurement=entry.measured_after,
                    overflow_lo=exc.raw_o_lo,
                    overflow_hi=exc.raw_o_hi,
                    bucket_lo=exc.bucket_lo,
                    bucket_hi=exc.bucket_hi,
                )
                return Report(
                    ok=False,
                    capacity=capacity,
                    initial_level=initial_level,
                    current_lo=None,
                    current_hi=None,
                    steps=tuple(steps),
                    conflict=conflict,
                )
            lo, hi = nlo, nhi
        else:
            dlo, dhi = _delta_bounds(entry)
            nlo, nhi = lo + dlo, hi + dhi  # 转移后的未约束可行区间

            # 约束 1：普通流水的池量变化必须始终落在 [0, capacity]
            if nlo < 0 or nhi > capacity:
                clo, chi = max(0, nlo), min(capacity, nhi)
                conflict = Conflict(
                    entry_id=entry.id,
                    reason="level_range",
                    message=(
                        f"流水 #{entry.id} 传播后池量区间 [{nlo}, {nhi}] "
                        f"越过合法范围 [0, {capacity}]，不存在可行变化过程"
                    ),
                    propagated_lo=nlo,
                    propagated_hi=nhi,
                    feasible_lo=clo,
                    feasible_hi=chi,
                    measurement=None,
                )
                return Report(
                    ok=False,
                    capacity=capacity,
                    initial_level=initial_level,
                    current_lo=None,
                    current_hi=None,
                    steps=tuple(steps),
                    conflict=conflict,
                )

            lo, hi = nlo, nhi

        # 约束 2：操作后实测池量必须落在可行区间内
        if entry.measured_after is not None:
            m = entry.measured_after
            if not (lo <= m <= hi):
                conflict = Conflict(
                    entry_id=entry.id,
                    reason="measurement",
                    message=(
                        f"流水 #{entry.id} 的实测池量 {m} 不在可行区间 "
                        f"[{lo}, {hi}] 内"
                    ),
                    propagated_lo=lo,
                    propagated_hi=hi,
                    feasible_lo=lo,
                    feasible_hi=hi,
                    measurement=m,
                )
                return Report(
                    ok=False,
                    capacity=capacity,
                    initial_level=initial_level,
                    current_lo=None,
                    current_hi=None,
                    steps=tuple(steps),
                    conflict=conflict,
                )
            lo = hi = m  # 实测收敛为确定值，后续以此为准

        steps.append(Step(entry_id=entry.id, after_lo=lo, after_hi=hi))

    return Report(
        ok=True,
        capacity=capacity,
        initial_level=initial_level,
        current_lo=lo,
        current_hi=hi,
        steps=tuple(steps),
        conflict=None,
    )
