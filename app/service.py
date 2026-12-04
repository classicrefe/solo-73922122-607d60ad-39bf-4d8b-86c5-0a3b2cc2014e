"""业务服务层：所有核账、放行、溢水盘点、更正规则集中在此。

线程模型：Database 自带 RLock，以下每个公开操作在一把锁内完成“读账 ->
核账 -> 写账”，保证复核期间两闸并发取水、溢水补记与更正的判定与入账
是原子的。
"""

from __future__ import annotations

import json
from dataclasses import asdict

from .db import Database
from .overflow import analyze_overflow
from .reconciliation import Conflict, Entry, Report, reconcile
from .schemas import CorrectionRequest, OverflowRequest

OVERFLOW_MAX_CAPACITY = 2000


class ServiceError(Exception):
    """带 HTTP 状态码的业务错误。"""

    def __init__(self, status_code: int, code: str, message: str,
                 extra: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


def _row_to_entry(row) -> Entry:
    return Entry(
        id=row["id"],
        kind=row["kind"],
        direction=row["direction"],
        amount_lo=row["amount_lo"],
        amount_hi=row["amount_hi"],
        measured_after=row["measured_after"],
        lock_id=row["lock_id"],
        poured_total=row["poured_total"] if "poured_total" in row.keys() else None,
        overflow_lo=row["overflow_lo"] if "overflow_lo" in row.keys() else None,
        overflow_hi=row["overflow_hi"] if "overflow_hi" in row.keys() else None,
    )


def _conflict_dict(conflict: Conflict | None) -> dict | None:
    return asdict(conflict) if conflict is not None else None


class WaterService:
    def __init__(self, db: Database):
        self.db = db

    # ---------- 内部工具 ----------
    def _meta(self) -> dict:
        return self.db.get_meta()

    def _active_entries(self) -> list[Entry]:
        return [_row_to_entry(r) for r in self.db.list_entries()]

    def _reconcile_active(self) -> tuple[list[Entry], Report]:
        """对当前已生效的账核账（应始终有解；入库前都经过校验）。"""
        entries = self._active_entries()
        meta = self._meta()
        report = reconcile(entries, meta["initial_level"], meta["capacity"])
        return entries, report

    def _check_measured(self, measured_after: int | None) -> None:
        if measured_after is None:
            return
        cap = self._meta()["capacity"]
        if measured_after > cap:
            raise ServiceError(
                422, "measurement_out_of_range",
                f"实测池量 {measured_after} 超过池容量 {cap}",
                {"capacity": cap, "measured_after": measured_after},
            )
        if measured_after < 0:
            raise ServiceError(
                422, "measurement_out_of_range",
                f"实测池量 {measured_after} 不能为负",
                {"capacity": cap, "measured_after": measured_after},
            )

    def _ensure_overflow_capacity(self, meta: dict | None = None) -> None:
        """溢水补记仅用于容量不超过 2000 升的模型池。"""
        cap = (meta or self._meta())["capacity"]
        if cap > OVERFLOW_MAX_CAPACITY:
            raise ServiceError(
                422,
                "overflow_capacity_unsupported",
                f"溢水补记仅适用于容量不超过 {OVERFLOW_MAX_CAPACITY} 升的模型池，"
                f"当前池容量为 {cap} 升",
                {"capacity": cap, "max_capacity": OVERFLOW_MAX_CAPACITY},
            )

    def _reject_if_conflict(self, report: Report) -> None:
        if report.ok:
            return
        c = report.conflict
        extra = {"conflict": _conflict_dict(c)}
        raise ServiceError(
            422,
            "ledger_infeasible",
            f"全账无解，最早对不上的是流水 #{c.entry_id}：{c.message}",
            extra,
        )

    # ---------- 查询 ----------
    def pool_range(self) -> dict:
        """当前池量范围；只用已生效的账（pending 更正不参与）。"""
        meta = self._meta()
        _, report = self._reconcile_active()
        if not report.ok:  # 理论上不可达：生效账入库前已校验
            raise ServiceError(500, "corrupt_ledger",
                               "已生效账出现无解状态，请检查数据")
        return {
            "capacity": meta["capacity"],
            "initial_level": meta["initial_level"],
            "current_lo": report.current_lo,
            "current_hi": report.current_hi,
            "entries_count": len(report.steps),
        }

    def ledger(self) -> dict:
        meta = self._meta()
        entries, report = self._reconcile_active()
        ranges = {s.entry_id: (s.after_lo, s.after_hi) for s in report.steps}
        out = []
        for e in entries:
            lo, hi = ranges.get(e.id, (None, None))
            if e.kind == "overflow":
                out.append({
                    "id": e.id,
                    "kind": e.kind,
                    "direction": e.direction,
                    "poured_total": e.poured_total,
                    "overflow_lo": e.overflow_lo,
                    "overflow_hi": e.overflow_hi,
                    "amount_lo": None,
                    "amount_hi": None,
                    "delta_lo": None,
                    "delta_hi": None,
                    "measured_after": e.measured_after,
                    "lock_id": e.lock_id,
                    "feasible_after_lo": lo,
                    "feasible_after_hi": hi,
                })
            else:
                out.append({
                    "id": e.id,
                    "kind": e.kind,
                    "direction": e.direction,
                    "amount_lo": e.amount_lo,
                    "amount_hi": e.amount_hi,
                    "delta_lo": e.amount_lo if e.direction == "in" else -e.amount_hi,
                    "delta_hi": e.amount_hi if e.direction == "in" else -e.amount_lo,
                    "measured_after": e.measured_after,
                    "lock_id": e.lock_id,
                    "feasible_after_lo": lo,
                    "feasible_after_hi": hi,
                })
        return {
            "capacity": meta["capacity"],
            "initial_level": meta["initial_level"],
            "entries": out,
            "conflict": _conflict_dict(report.conflict),
        }

    def reconcile_report(self) -> dict:
        _, report = self._reconcile_active()
        return {
            "ok": report.ok,
            "capacity": report.capacity,
            "initial_level": report.initial_level,
            "current_lo": report.current_lo,
            "current_hi": report.current_hi,
            "steps": [asdict(s) for s in report.steps],
            "conflict": _conflict_dict(report.conflict),
        }

    def overflow_summary(self) -> dict:
        """本轮累计溢水的全局精确最小/最大及两端过程见证。

        与普通核账不同，这里用整数状态 DP 在“整条已生效账”上求极值，
        因此后续池量实测会反向约束早先溢水，且两个端点各有一条完整过程。
        """
        with self.db.lock:
            meta = self._meta()
            entries = self._active_entries()
            report = reconcile(
                entries, meta["initial_level"], meta["capacity"]
            )
            if not report.ok:
                # 生效账入库/更正生效前都做过全账试算，理论不可达
                raise ServiceError(
                    500, "corrupt_ledger",
                    "已生效账出现无解状态，无法盘点累计溢水",
                    {"conflict": _conflict_dict(report.conflict)},
                )
            analysis = analyze_overflow(
                entries, meta["initial_level"], meta["capacity"]
            )
            if not analysis.ok:
                raise ServiceError(500, "corrupt_ledger",
                                   "累计溢水极值求解失败：全账无可行过程")

            overflow_entries = [
                {
                    "entry_id": e.id,
                    "poured_total": e.poured_total,
                    "bucket_overflow_lo": e.overflow_lo,
                    "bucket_overflow_hi": e.overflow_hi,
                    "measured_after": e.measured_after,
                }
                for e in entries if e.kind == "overflow"
            ]
            return {
                "capacity": meta["capacity"],
                "initial_level": meta["initial_level"],
                "current_lo": report.current_lo,
                "current_hi": report.current_hi,
                "overflow_entries": overflow_entries,
                "overflow_entries_count": len(overflow_entries),
                # 主字段：本轮累计溢水的最小/最大整数升数
                "cumulative_overflow_lo": analysis.min_total,
                "cumulative_overflow_hi": analysis.max_total,
                # 兼容别名（不同调用方的字段命名习惯）
                "overflow_lo": analysis.min_total,
                "overflow_hi": analysis.max_total,
                "overflow_min": analysis.min_total,
                "overflow_max": analysis.max_total,
                "min_overflow": analysis.min_total,
                "max_overflow": analysis.max_total,
                "total_overflow_lo": analysis.min_total,
                "total_overflow_hi": analysis.max_total,
                "min_witness": [asdict(s) for s in analysis.min_witness],
                "max_witness": [asdict(s) for s in analysis.max_witness],
            }

    # ---------- 写入：普通补记 ----------
    def add_backfill(self, direction: str, amount_lo: int, amount_hi: int,
                     measured_after: int | None) -> dict:
        with self.db.lock:
            self._check_measured(measured_after)
            # 试算条目尚未入库，用下一个自增 id 占位，使冲突信息指向新笔
            trial_entry = Entry(
                id=self.db.next_entry_id(),
                kind="backfill",
                direction=direction,
                amount_lo=amount_lo,
                amount_hi=amount_hi,
                measured_after=measured_after,
                lock_id=None,
            )
            candidate = self._active_entries() + [trial_entry]
            meta = self._meta()
            report = reconcile(candidate, meta["initial_level"],
                               meta["capacity"])
            self._reject_if_conflict(report)
            new_id = self.db.add_entry(
                "backfill", direction, amount_lo, amount_hi, measured_after,
                None,
            )
            return {
                "entry_id": new_id,
                "current_lo": report.current_lo,
                "current_hi": report.current_hi,
            }

    # ---------- 写入：溢水补记 ----------
    def add_overflow(self, body: OverflowRequest) -> dict:
        """溢水补记：录入倒入池口总量，可选本笔桶测溢水闭区间。

        先在“现账 + 新笔”上做全账试算；无解则 422 并指出最早冲突笔，
        不写库，原账照用。
        """
        with self.db.lock:
            meta = self._meta()
            self._ensure_overflow_capacity(meta)
            self._check_measured(body.measured_after)

            trial_entry = Entry(
                id=self.db.next_entry_id(),
                kind="overflow",
                direction="in",
                amount_lo=None,
                amount_hi=None,
                measured_after=body.measured_after,
                lock_id=None,
                poured_total=body.poured_total,
                overflow_lo=body.overflow_lo,
                overflow_hi=body.overflow_hi,
            )
            candidate = self._active_entries() + [trial_entry]
            report = reconcile(candidate, meta["initial_level"],
                               meta["capacity"])
            self._reject_if_conflict(report)

            new_id = self.db.add_entry(
                "overflow", "in", None, None, body.measured_after, None,
                poured_total=body.poured_total,
                overflow_lo=body.overflow_lo,
                overflow_hi=body.overflow_hi,
            )
            analysis = analyze_overflow(
                self._active_entries(), meta["initial_level"], meta["capacity"]
            )
            return {
                "entry_id": new_id,
                "kind": "overflow",
                "poured_total": body.poured_total,
                "overflow_lo": body.overflow_lo,
                "overflow_hi": body.overflow_hi,
                "measured_after": body.measured_after,
                "current_lo": report.current_lo,
                "current_hi": report.current_hi,
                "cumulative_overflow_lo": analysis.min_total,
                "cumulative_overflow_hi": analysis.max_total,
                "overflow_min": analysis.min_total,
                "overflow_max": analysis.max_total,
                "min_overflow": analysis.min_total,
                "max_overflow": analysis.max_total,
            }

    # ---------- 写入：船闸取水 ----------
    def request_intake(self, lock_id: int, amount: int) -> dict:
        """只有当前可能的最低池量够用才放行，并把这笔确定取水同时入账。"""
        with self.db.lock:
            meta = self._meta()
            entries, report = self._reconcile_active()
            if not report.ok:
                raise ServiceError(500, "corrupt_ledger",
                                   "已生效账无解，无法受理取水")
            min_level = report.current_lo
            if min_level < amount:
                raise ServiceError(
                    409, "insufficient_water",
                    f"{lock_id} 号闸申请取水 {amount} 升，但当前可能的最低池量 "
                    f"仅 {min_level} 升，不予放行",
                    {
                        "lock_id": lock_id,
                        "requested": amount,
                        "current_lo": report.current_lo,
                        "current_hi": report.current_hi,
                        "shortfall": amount - min_level,
                    },
                )
            # 确定取水：区间退化为单点 amount，方向 out
            new_id = self.db.add_entry(
                "intake", "out", amount, amount, None, lock_id
            )
            after = reconcile(
                entries + [Entry(new_id, "intake", "out", amount, amount,
                                 None, lock_id)],
                meta["initial_level"], meta["capacity"],
            )
            return {
                "granted": True,
                "entry_id": new_id,
                "lock_id": lock_id,
                "amount": amount,
                "current_lo": after.current_lo,
                "current_hi": after.current_hi,
            }

    # ---------- 更正（普通补记与溢水补记共用两阶段流程） ----------
    def submit_correction(self, entry_id: int,
                          body: CorrectionRequest) -> dict:
        """提交更正（pending）。立即按当前已生效账做一次预检并记录冲突快照；
        无论是否有解都生成更正单，但只有有解时日后才能生效。

        溢水流水入账后不可直接改账，所有修订都走本更正流程：生效前整账
        试算，有解才覆盖；失败则原账与累计盘点原样保留。
        """
        with self.db.lock:
            row = self.db.get_entry(entry_id)
            if row is None:
                raise ServiceError(404, "entry_not_found",
                                   f"流水 #{entry_id} 不存在")
            if row["kind"] == "intake":
                raise ServiceError(
                    422, "correction_target_invalid",
                    f"流水 #{entry_id} 是船闸确定取水（kind=intake），"
                    "不可更正；只能更正补记/溢水补记流水",
                )
            self._check_measured(body.measured_after)

            if row["kind"] == "overflow":
                self._ensure_overflow_capacity()
                if body.poured_total is None:
                    raise ServiceError(
                        422, "correction_payload_invalid",
                        f"更正溢水流水 #{entry_id} 必须提供 poured_total"
                        "（倒入池口总量，整数升）",
                        {"entry_id": entry_id, "target_kind": "overflow"},
                    )
                trial = self._trial(
                    entry_id,
                    direction="in",
                    amount_lo=None,
                    amount_hi=None,
                    measured_after=body.measured_after,
                    poured_total=body.poured_total,
                    overflow_lo=body.overflow_lo,
                    overflow_hi=body.overflow_hi,
                )
                conflict_json = None
                if not trial.ok:
                    conflict_json = json.dumps(
                        _conflict_dict(trial.conflict), ensure_ascii=False
                    )
                correction_id = self.db.add_correction(
                    entry_id, "in", None, None, body.measured_after,
                    conflict_json,
                    poured_total=body.poured_total,
                    overflow_lo=body.overflow_lo,
                    overflow_hi=body.overflow_hi,
                )
            else:
                if body.direction is None or body.amount_lo is None:
                    raise ServiceError(
                        422, "correction_payload_invalid",
                        f"更正普通补记流水 #{entry_id} 必须提供 direction 与 "
                        "amount_lo（整数升区间）",
                        {"entry_id": entry_id, "target_kind": "backfill"},
                    )
                trial = self._trial(
                    entry_id,
                    direction=body.direction,
                    amount_lo=body.amount_lo,
                    amount_hi=body.amount_hi,
                    measured_after=body.measured_after,
                )
                conflict_json = None
                if not trial.ok:
                    conflict_json = json.dumps(
                        _conflict_dict(trial.conflict), ensure_ascii=False
                    )
                correction_id = self.db.add_correction(
                    entry_id, body.direction, body.amount_lo, body.amount_hi,
                    body.measured_after, conflict_json,
                )

            return {
                "correction_id": correction_id,
                "entry_id": entry_id,
                "target_kind": row["kind"],
                "status": "pending",
                "precheck_ok": trial.ok,
                "precheck_conflict": _conflict_dict(trial.conflict),
            }

    def apply_correction(self, correction_id: int) -> dict:
        """更正生效：生效前按最新已生效账（含先入账的取水/溢水）重算，
        有解才覆盖原笔；无解返回 422 且原账照用（更正退回）。"""
        with self.db.lock:
            row = self.db.get_correction(correction_id)
            if row is None:
                raise ServiceError(404, "correction_not_found",
                                   f"更正单 #{correction_id} 不存在")
            if row["status"] != "pending":
                raise ServiceError(
                    409, "correction_not_pending",
                    f"更正单 #{correction_id} 状态为 {row['status']}，"
                    "无法生效",
                )
            entry_id = row["entry_id"]
            target = self.db.get_entry(entry_id)
            if target is None:  # 外键已防，兜底
                raise ServiceError(404, "entry_not_found",
                                   f"流水 #{entry_id} 不存在")
            if target["kind"] == "intake":
                raise ServiceError(
                    422, "correction_target_invalid",
                    f"流水 #{entry_id} 是船闸确定取水，不可更正",
                )

            is_overflow = target["kind"] == "overflow"
            if is_overflow:
                self._ensure_overflow_capacity()
                trial = self._trial(
                    entry_id,
                    direction="in",
                    amount_lo=None,
                    amount_hi=None,
                    measured_after=row["measured_after"],
                    poured_total=row["poured_total"],
                    overflow_lo=row["overflow_lo"],
                    overflow_hi=row["overflow_hi"],
                )
            else:
                trial = self._trial(
                    entry_id,
                    direction=row["direction"],
                    amount_lo=row["amount_lo"],
                    amount_hi=row["amount_hi"],
                    measured_after=row["measured_after"],
                )
            self._reject_if_conflict(trial)

            if is_overflow:
                self.db.apply_correction(
                    entry_id, "in", None, None, row["measured_after"],
                    correction_id,
                    poured_total=row["poured_total"],
                    overflow_lo=row["overflow_lo"],
                    overflow_hi=row["overflow_hi"],
                )
            else:
                self.db.apply_correction(
                    entry_id, row["direction"], row["amount_lo"],
                    row["amount_hi"], row["measured_after"], correction_id,
                )

            return {
                "correction_id": correction_id,
                "entry_id": entry_id,
                "target_kind": target["kind"],
                "status": "applied",
                "current_lo": trial.current_lo,
                "current_hi": trial.current_hi,
            }

    def cancel_correction(self, correction_id: int) -> dict:
        with self.db.lock:
            row = self.db.get_correction(correction_id)
            if row is None:
                raise ServiceError(404, "correction_not_found",
                                   f"更正单 #{correction_id} 不存在")
            if row["status"] != "pending":
                raise ServiceError(
                    409, "correction_not_pending",
                    f"更正单 #{correction_id} 状态为 {row['status']}，"
                    "无法撤销",
                )
            self.db.cancel_correction(correction_id)
            return {"correction_id": correction_id, "status": "cancelled"}

    def list_corrections(self, status: str | None) -> dict:
        rows = self.db.list_corrections(status)
        items = []
        for r in rows:
            target = self.db.get_entry(r["entry_id"])
            items.append({
                "id": r["id"],
                "entry_id": r["entry_id"],
                "target_kind": target["kind"] if target is not None else None,
                "direction": r["direction"],
                "amount_lo": r["amount_lo"],
                "amount_hi": r["amount_hi"],
                "measured_after": r["measured_after"],
                "poured_total": r["poured_total"],
                "overflow_lo": r["overflow_lo"],
                "overflow_hi": r["overflow_hi"],
                "status": r["status"],
                "created_at": r["created_at"],
                "applied_at": r["applied_at"],
                "precheck_conflict": (
                    json.loads(r["conflict_json"])
                    if r["conflict_json"] else None
                ),
            })
        return {"corrections": items}

    def _trial(self, entry_id: int, direction: str | None,
               amount_lo: int | None, amount_hi: int | None,
               measured_after: int | None,
               poured_total: int | None = None,
               overflow_lo: int | None = None,
               overflow_hi: int | None = None) -> Report:
        """用替换后的账目做一次试算（含当前所有已生效取水/溢水）。"""
        meta = self._meta()
        candidate: list[Entry] = []
        for e in self._active_entries():
            if e.id == entry_id:
                if e.kind == "overflow":
                    candidate.append(Entry(
                        id=e.id, kind="overflow", direction="in",
                        amount_lo=None, amount_hi=None,
                        measured_after=measured_after, lock_id=None,
                        poured_total=poured_total,
                        overflow_lo=overflow_lo, overflow_hi=overflow_hi,
                    ))
                else:
                    candidate.append(Entry(
                        id=e.id, kind=e.kind, direction=direction or e.direction,
                        amount_lo=amount_lo, amount_hi=amount_hi,
                        measured_after=measured_after, lock_id=e.lock_id,
                    ))
            else:
                candidate.append(e)
        return reconcile(candidate, meta["initial_level"], meta["capacity"])
