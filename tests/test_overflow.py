"""溢水补记 / 本轮累计溢水范围 / 更正退回 的端到端与纯逻辑测试。

运行：PYTHONPATH=/tmp/pylibs python -m pytest tests/test_overflow.py -q
（与 tests/test_api.py 同跑时，本模块在导入时把 DB_PATH 指到独立临时库；
每个用例仍通过 /admin/reset 获得干净账本。）
"""

from __future__ import annotations

import os
import random
import shutil
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_tmp = tempfile.mkdtemp(prefix="waterhall-overflow-test-")
os.environ["DB_PATH"] = os.path.join(_tmp, "overflow-test.db")
os.environ["POOL_CAPACITY"] = "1000"
os.environ["INITIAL_LEVEL"] = "600"

from app.db import Database  # noqa: E402
from app.main import app  # noqa: E402
from app.overflow import analyze_overflow  # noqa: E402
from app.reconciliation import Entry, _delta_bounds  # noqa: E402
from app.schemas import OverflowRequest  # noqa: E402
from app.service import WaterService  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"
OLD_DB = DATA_DIR / "demo.db"


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.post("/admin/reset", json={"capacity": 1000, "initial_level": 600})
        yield c


def bf(client, direction, lo, hi=None, measured=None):
    body = {"direction": direction, "amount_lo": lo}
    if hi is not None:
        body["amount_hi"] = hi
    if measured is not None:
        body["measured_after"] = measured
    return client.post("/entries/backfill", json=body)


def ovf(client, **kw):
    return client.post("/entries/overflow", json=kw)


def witness_totals(summary):
    """校验两条见证链的连续性，返回 (min_sum, max_sum, min_end, max_end)。"""
    def chain(w):
        assert w, "见证链不能为空"
        level = None
        total = 0
        for i, s in enumerate(w):
            if i == 0:
                level = s["prev_level"]
            assert s["prev_level"] == level, "见证链前后水位不衔接"
            assert 0 <= s["next_level"] <= summary["capacity"]
            assert s["overflow"] >= 0
            total += s["overflow"]
            level = s["next_level"]
        return total, level

    mn_sum, mn_end = chain(summary["min_witness"])
    mx_sum, mx_end = chain(summary["max_witness"])
    return mn_sum, mx_sum, mn_end, mx_end


# ---------------------------------------------------------------------------
# 1. 基础：确定初始水量下溢水笔的饱和耦合
# ---------------------------------------------------------------------------

def test_of_01_deterministic_overflow(client):
    r = ovf(client, poured_total=500)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["entry_id"] == 1
    assert (body["current_lo"], body["current_hi"]) == (1000, 1000)
    # 600 + 500 - 1000 = 100 溢水
    assert (body["cumulative_overflow_lo"],
            body["cumulative_overflow_hi"]) == (100, 100)

    s = client.get("/overflow").json()
    assert s["cumulative_overflow_lo"] == s["cumulative_overflow_hi"] == 100
    assert s["overflow_entries_count"] == 1
    w = s["min_witness"][0]
    assert (w["prev_level"], w["next_level"], w["overflow"]) == (600, 1000, 100)
    # 别名路由与字段别名
    assert client.get("/overflow/summary").json()["cumulative_overflow_hi"] == 100
    assert client.get("/entries/overflow").json()["overflow_max"] == 100

    led = client.get("/ledger").json()["entries"]
    assert len(led) == 1 and led[0]["kind"] == "overflow"
    assert led[0]["poured_total"] == 500
    assert led[0]["amount_lo"] is None and led[0]["delta_lo"] is None
    assert (led[0]["feasible_after_lo"], led[0]["feasible_after_hi"]) == (1000, 1000)


def test_of_02_prior_uncertainty_gives_range_and_both_witnesses(client):
    # 先前回水 [100,200]：池前 x ∈ [700,800]
    r = bf(client, "in", 100, 200)
    assert r.status_code == 201
    # 溢水 P=450：o = x + 450 - 1000 = x - 550 ∈ [150,250]，池后恒满
    r = ovf(client, poured_total=450)
    assert r.status_code == 201, r.text
    assert (r.json()["cumulative_overflow_lo"],
            r.json()["cumulative_overflow_hi"]) == (150, 250)

    s = client.get("/overflow").json()
    assert (s["cumulative_overflow_lo"], s["cumulative_overflow_hi"]) == (150, 250)

    mn_sum, mx_sum, mn_end, mx_end = witness_totals(s)
    assert mn_sum == 150 and mx_sum == 250
    assert mn_end == mx_end == 1000

    min_ovf = [w for w in s["min_witness"] if w["kind"] == "overflow"][0]
    max_ovf = [w for w in s["max_witness"] if w["kind"] == "overflow"][0]
    assert (min_ovf["prev_level"], min_ovf["next_level"], min_ovf["overflow"]) == (700, 1000, 150)
    assert (max_ovf["prev_level"], max_ovf["next_level"], max_ovf["overflow"]) == (800, 1000, 250)
    # 端点必须由完整过程达到：第一条普通笔的选择与溢水前态衔接
    assert s["min_witness"][0]["next_level"] == 700
    assert s["max_witness"][0]["next_level"] == 800


# ---------------------------------------------------------------------------
# 2. 桶测闭区间缩窄；不相容桶测最早冲突且原账保留
# ---------------------------------------------------------------------------

def test_of_03_bucket_interval_narrows_and_conflict_keeps_ledger(client):
    bf(client, "in", 100, 200)
    r = ovf(client, poured_total=450, overflow_lo=180, overflow_hi=220)
    assert r.status_code == 201, r.text
    assert (r.json()["cumulative_overflow_lo"],
            r.json()["cumulative_overflow_hi"]) == (180, 220)

    s = client.get("/overflow").json()
    min_ovf = [w for w in s["min_witness"] if w["kind"] == "overflow"][0]
    max_ovf = [w for w in s["max_witness"] if w["kind"] == "overflow"][0]
    assert min_ovf["overflow"] == 180 and min_ovf["prev_level"] == 730
    assert max_ovf["overflow"] == 220 and max_ovf["prev_level"] == 770

    # 倒挂区间由请求校验拒绝（不入库）
    r = ovf(client, poured_total=10, overflow_lo=20, overflow_hi=5)
    assert r.status_code == 422

    # 换一个干净子场景：桶测 [300,400] 与该笔物理可能区间 [150,250] 不相交
    client.post("/admin/reset", json={"capacity": 1000, "initial_level": 600})
    bf(client, "in", 100, 200)  # #1 -> 池前 [700,800]
    r = ovf(client, poured_total=450, overflow_lo=300, overflow_hi=400)  # 试入 #2
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "ledger_infeasible"
    c = err["conflict"]
    assert c["reason"] == "overflow_bucket"
    assert c["entry_id"] == 2
    assert (c["overflow_lo"], c["overflow_hi"]) == (150, 250)
    assert (c["bucket_lo"], c["bucket_hi"]) == (300, 400)

    # 被拒溢水笔未写库：原账只有 #1，累计溢水为 0，原账照用
    led = client.get("/ledger").json()["entries"]
    assert [e["id"] for e in led] == [1]
    s2 = client.get("/overflow").json()
    assert (s2["cumulative_overflow_lo"], s2["cumulative_overflow_hi"]) == (0, 0)


# ---------------------------------------------------------------------------
# 3. 后续池量实测反向约束早先溢水（本轮演示核心）
# ---------------------------------------------------------------------------

def test_of_04_later_measurement_narrows_earlier_overflow(client):
    # 先有不确定回水 [0,400]：池前 x ∈ [600,1000]
    assert bf(client, "in", 0, 400).status_code == 201
    # 溢水 P=300：o=max(0,x-700) ∈ [0,300]，池后 y=min(1000,x+300) ∈ [900,1000]
    r = ovf(client, poured_total=300)
    assert r.status_code == 201
    assert (r.json()["cumulative_overflow_lo"],
            r.json()["cumulative_overflow_hi"]) == (0, 300)

    # 后续零变化实测 950：把溢水后池量钉到 950 -> 只能走不溢支 x=650 -> o=0
    r = bf(client, "in", 0, 0, measured=950)
    assert r.status_code == 201, r.text
    assert (r.json()["current_lo"], r.json()["current_hi"]) == (950, 950)

    s = client.get("/overflow").json()
    assert (s["cumulative_overflow_lo"], s["cumulative_overflow_hi"]) == (0, 0)
    assert s["current_lo"] == s["current_hi"] == 950
    # 最小/最大见证收敛为同一条过程：600 ->(回水50) 650 ->(倒300) 950 ->实测950
    for w in (s["min_witness"], s["max_witness"]):
        ov = [st for st in w if st["kind"] == "overflow"][0]
        assert (ov["prev_level"], ov["next_level"], ov["overflow"]) == (650, 950, 0)
    rep = client.get("/reconcile").json()
    assert rep["ok"] is True
    assert [st["entry_id"] for st in rep["steps"]] == [1, 2, 3]


def test_of_05_later_measurement_incompatible_is_earliest_conflict(client):
    bf(client, "in", 0, 400)
    ovf(client, poured_total=300)  # 池后 ∈ [900,1000]
    # 实测 800 不在溢水后可行区间 -> 拒绝该实测笔（#3），原账不动
    r = bf(client, "in", 0, 0, measured=800)
    assert r.status_code == 422
    c = r.json()["error"]["conflict"]
    assert c["reason"] == "measurement" and c["entry_id"] == 3
    assert client.get("/overflow").json()["cumulative_overflow_hi"] == 300


# ---------------------------------------------------------------------------
# 4. 溢水笔更正两阶段：缩窄生效 + 坏更正退回原账
# ---------------------------------------------------------------------------

def test_of_06_overflow_correction_narrow_then_rollback(client):
    bf(client, "in", 100, 200)  # #1 -> [700,800]
    r = ovf(client, poured_total=450)  # #2 累计 [150,250]
    eid = r.json()["entry_id"]

    # pending 更正附桶测 [180,220]：预检通过，但不影响现账
    r = client.post(f"/corrections?entry_id={eid}",
                    json={"poured_total": 450, "overflow_lo": 180,
                          "overflow_hi": 220})
    assert r.status_code == 201, r.text
    cid = r.json()["correction_id"]
    assert r.json()["precheck_ok"] is True
    assert r.json()["target_kind"] == "overflow"
    assert client.get("/overflow").json()["cumulative_overflow_hi"] == 250

    r = client.post(f"/corrections/{cid}/apply")
    assert r.status_code == 200, r.text
    assert r.json()["target_kind"] == "overflow"
    s = client.get("/overflow").json()
    assert (s["cumulative_overflow_lo"], s["cumulative_overflow_hi"]) == (180, 220)

    # 再提交一个无解更正（桶测 [300,400]）：预检失败，apply 422，原账退回
    r = client.post(f"/corrections?entry_id={eid}",
                    json={"poured_total": 450, "overflow_lo": 300,
                          "overflow_hi": 400})
    assert r.status_code == 201
    cid2 = r.json()["correction_id"]
    assert r.json()["precheck_ok"] is False
    assert r.json()["precheck_conflict"]["reason"] == "overflow_bucket"
    r = client.post(f"/corrections/{cid2}/apply")
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "ledger_infeasible"
    assert err["conflict"]["entry_id"] == eid  # 替换目标笔自身即最早冲突
    assert err["conflict"]["reason"] == "overflow_bucket"
    assert (err["conflict"]["overflow_lo"],
            err["conflict"]["overflow_hi"]) == (150, 250)

    # 原溢水记录与累计范围保持 [180,220]
    entry = [e for e in client.get("/ledger").json()["entries"]
             if e["id"] == eid][0]
    assert (entry["overflow_lo"], entry["overflow_hi"]) == (180, 220)
    s2 = client.get("/overflow").json()
    assert (s2["cumulative_overflow_lo"], s2["cumulative_overflow_hi"]) == (180, 220)

    # 更正单列表保留 applied 与 pending(坏) 两条
    corr = client.get("/corrections").json()["corrections"]
    statuses = {c["id"]: c["status"] for c in corr}
    assert statuses[cid] == "applied" and statuses[cid2] == "pending"


def test_of_07_mixed_ledger_correction_conflict_points_earliest(client):
    # 溢水账中更正早先普通补记为超容量值 -> 最早冲突是 #1，原账与溢水盘点不变
    bf(client, "in", 100, 200)                 # #1
    ovf(client, poured_total=450)               # #2 -> [150,250]
    r = client.post("/corrections?entry_id=1",
                    json={"direction": "in", "amount_lo": 900})
    cid = r.json()["correction_id"]
    assert r.json()["precheck_ok"] is False
    r = client.post(f"/corrections/{cid}/apply")
    assert r.status_code == 422
    assert r.json()["error"]["conflict"]["entry_id"] == 1
    first = client.get("/ledger").json()["entries"][0]
    assert (first["amount_lo"], first["amount_hi"]) == (100, 200)
    assert client.get("/overflow").json()["cumulative_overflow_lo"] == 150


def test_of_08_intake_target_still_not_correctable(client):
    r = client.post("/locks/intake", json={"lock_id": 1, "amount": 50})
    intake_id = r.json()["entry_id"]
    r = client.post(f"/corrections?entry_id={intake_id}",
                    json={"poured_total": 10})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "correction_target_invalid"


# ---------------------------------------------------------------------------
# 5. 与两闸放行联动：当前可行最低池量；溢水后池满
# ---------------------------------------------------------------------------

def test_of_09_gate_release_uses_feasible_level_with_overflow(client):
    r = ovf(client, poured_total=500)  # 600+500=1100 -> 溢100，池满 1000
    assert r.status_code == 201
    r = client.post("/locks/intake", json={"lock_id": 1, "amount": 900})
    assert r.status_code == 200 and r.json()["granted"] is True
    assert (r.json()["current_lo"], r.json()["current_hi"]) == (100, 100)

    r = client.post("/locks/intake", json={"lock_id": 2, "amount": 101})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "insufficient_water"
    assert r.json()["error"]["shortfall"] == 1

    r = client.post("/locks/intake", json={"lock_id": 2, "amount": 100})
    assert r.status_code == 200
    assert r.json()["current_lo"] == 0

    # 池空后再倒 10 升：未满不溢，累计溢水仍为第一轮的 100
    r = ovf(client, poured_total=10)
    assert r.status_code == 201
    assert (r.json()["current_lo"], r.json()["current_hi"]) == (10, 10)
    assert (r.json()["cumulative_overflow_lo"],
            r.json()["cumulative_overflow_hi"]) == (100, 100)


# ---------------------------------------------------------------------------
# 6. 容量上限 2000 与字段别名
# ---------------------------------------------------------------------------

def test_of_10_capacity_limit_2000(client):
    r = client.post("/admin/reset", json={"capacity": 2000, "initial_level": 1000})
    assert r.status_code == 200
    r = ovf(client, poured_total=1500)  # 1000+1500=2500 -> 溢500，池到 2000
    assert r.status_code == 201, r.text
    assert (r.json()["cumulative_overflow_lo"],
            r.json()["cumulative_overflow_hi"]) == (500, 500)

    # 2001 升模型池不允许溢水补记
    client.post("/admin/reset", json={"capacity": 2001, "initial_level": 1000})
    r = ovf(client, poured_total=100)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "overflow_capacity_unsupported"
    assert err["max_capacity"] == 2000 and err["capacity"] == 2001

    # 1999 仍可用
    client.post("/admin/reset", json={"capacity": 1999, "initial_level": 0})
    r = ovf(client, poured_total=10)
    assert r.status_code == 201, r.text


def test_of_11_request_aliases_and_single_value_interval(client):
    # 别名路由 + 别名字段 + 单点桶测区间
    r = client.post("/overflow/backfill",
                    json={"total_poured": 500, "spill_lo": 100})
    assert r.status_code == 201, r.text
    assert r.json()["overflow_lo"] == 100 and r.json()["overflow_hi"] == 100
    assert r.json()["cumulative_overflow_hi"] == 100

    # 直接构造模型验证别名归一
    m = OverflowRequest(**{"poured": 300, "overflow_amount_lo": 10,
                           "overflow_amount_hi": 20})
    assert (m.poured_total, m.overflow_lo, m.overflow_hi) == (300, 10, 20)


# ---------------------------------------------------------------------------
# 7. 纯逻辑：DP 极值与小规模暴力枚举完全一致（含相关性/实测/多溢水笔）
# ---------------------------------------------------------------------------

def _brute_extremes(entries, initial, capacity):
    totals = []

    def rec(k, level, total):
        if k == len(entries):
            totals.append(total)
            return
        e = entries[k]
        if e.kind == "overflow":
            p = e.poured_total or 0
            t = level + p
            o = max(0, t - capacity)
            y = min(capacity, t)
            if e.overflow_lo is not None and o < e.overflow_lo:
                return
            if e.overflow_hi is not None and o > e.overflow_hi:
                return
            if e.measured_after is not None and y != e.measured_after:
                return
            rec(k + 1, y, total + o)
        else:
            dlo, dhi = _delta_bounds(e)
            for d in range(dlo, dhi + 1):
                y = level + d
                if y < 0 or y > capacity:
                    continue
                if e.measured_after is not None and y != e.measured_after:
                    continue
                rec(k + 1, y, total)

    rec(0, initial, 0)
    return (min(totals), max(totals)) if totals else (None, None)


def _random_entry(rng, c):
    kind = rng.choice(["lin_in", "lin_out", "ovf", "ovf_meas", "lin_meas"])
    if kind == "lin_in":
        lo = rng.randint(0, c + 2)
        return Entry(rng.randint(1, 10**6), "backfill", "in",
                     lo, lo + rng.randint(0, 3), None, None)
    if kind == "lin_out":
        lo = rng.randint(0, c + 2)
        return Entry(rng.randint(1, 10**6), "backfill", "out",
                     lo, lo + rng.randint(0, 3), None, None)
    if kind in ("ovf", "ovf_meas"):
        blo = rng.choice([None, rng.randint(0, c + 2)])
        bhi = None
        if blo is not None and rng.random() < 0.8:
            bhi = blo + rng.randint(0, 3)
        meas = rng.randint(0, c) if kind == "ovf_meas" else None
        return Entry(rng.randint(1, 10**6), "overflow", "in", None, None,
                     meas, None, poured_total=rng.randint(0, c + 3),
                     overflow_lo=blo, overflow_hi=bhi)
    m = rng.randint(0, c)
    return Entry(rng.randint(1, 10**6), "backfill", "in", 0, 0, m, None)


def test_of_12_dp_matches_brute_force_random_ledgers():
    rng = random.Random(20261204)
    for trial in range(300):
        c = rng.randint(4, 12)
        initial = rng.randint(0, c)
        n = rng.randint(1, 5)
        entries = [_random_entry(rng, c) for _ in range(n)]
        # 让 id 与顺序一致（纯逻辑不依赖 id，但见证里会带）
        entries = [Entry(i + 1, e.kind, e.direction, e.amount_lo, e.amount_hi,
                         e.measured_after, e.lock_id, e.poured_total,
                         e.overflow_lo, e.overflow_hi)
                   for i, e in enumerate(entries)]
        ana = analyze_overflow(entries, initial, c)
        bmin, bmax = _brute_extremes(entries, initial, c)
        if bmin is None:
            assert ana.ok is False
            continue
        assert ana.ok is True
        assert (ana.min_total, ana.max_total) == (bmin, bmax), (
            trial, c, initial,
            [(e.kind, e.amount_lo, e.amount_hi, e.measured_after,
              e.poured_total, e.overflow_lo, e.overflow_hi) for e in entries],
            (ana.min_total, ana.max_total), (bmin, bmax),
        )
        # 见证链本身必须是一条合法过程且累计等于端点
        for witness, expected in ((ana.min_witness, bmin),
                                  (ana.max_witness, bmax)):
            level = initial
            total = 0
            by_id = {e.id: e for e in entries}
            for st in witness:
                assert st.prev_level == level
                e = by_id[st.entry_id]
                if e.kind == "overflow":
                    p = e.poured_total or 0
                    assert st.next_level == min(c, level + p)
                    assert st.overflow == max(0, level + p - c)
                    if e.overflow_lo is not None:
                        assert e.overflow_lo <= st.overflow <= (e.overflow_hi or 10**9)
                    if e.measured_after is not None:
                        assert st.next_level == e.measured_after
                    total += st.overflow
                else:
                    dlo, dhi = _delta_bounds(e)
                    assert dlo <= st.next_level - level <= dhi
                    if e.measured_after is not None:
                        assert st.next_level == e.measured_after
                level = st.next_level
            assert total == expected


def test_of_13_dp_infeasible_when_measurement_impossible():
    entries = [Entry(1, "backfill", "in", 0, 0, 5, None)]
    ana = analyze_overflow(entries, initial_level=6, capacity=10)
    assert ana.ok is False


# ---------------------------------------------------------------------------
# 8. 旧 SQLite 库（data/demo.db）启动迁移：历史账与更正单保留、可继续核账
# ---------------------------------------------------------------------------

def test_of_14_migrate_shipped_old_sqlite_library():
    if not OLD_DB.exists():
        pytest.skip("仓库未附带 data/demo.db")
    tmp = Path(tempfile.mkdtemp(prefix="waterhall-migrate-"))
    for name in ("demo.db", "demo.db-wal", "demo.db-shm"):
        src = DATA_DIR / name
        if src.exists():
            shutil.copy2(src, tmp / name)
    db_path = str(tmp / "demo.db")

    db = Database(db_path)
    try:
        meta = db.get_meta()
        assert meta == {"capacity": 1000, "initial_level": 600}
        rows = db.list_entries()
        assert [r["id"] for r in rows] == [1, 2]
        assert rows[0]["kind"] == "backfill"
        assert (rows[0]["amount_lo"], rows[0]["amount_hi"]) == (300, 400)
        assert rows[1]["kind"] == "intake" and rows[1]["lock_id"] == 1
        # 新列存在且旧行均为 NULL
        assert rows[0]["poured_total"] is None

        corrs = db.list_corrections()
        assert len(corrs) == 2
        pending_bad = [c for c in corrs if c["status"] == "pending"][0]
        assert pending_bad["amount_lo"] == 401
        assert pending_bad["conflict_json"] is not None

        svc = WaterService(db)
        # 旧账核账仍有解：600+[300,400]-200 = [700,800]
        pool = svc.pool_range()
        assert (pool["current_lo"], pool["current_hi"]) == (700, 800)

        # 迁移后的库可以直接新增溢水补记并盘点
        res = svc.add_overflow(OverflowRequest(poured_total=450))
        assert (res["cumulative_overflow_lo"],
                res["cumulative_overflow_hi"]) == (150, 250)

        # 旧的坏更正单（401 回水）生效仍被拒绝且原账保留（更正退回）
        with pytest.raises(Exception) as ei:
            svc.apply_correction(pending_bad["id"])
        assert ei.value.status_code == 422
        assert ei.value.code == "ledger_infeasible"
        assert db.get_entry(1)["amount_lo"] == 300
    finally:
        db.close()

    # 再次打开：迁移幂等，不报错且数据还在
    db2 = Database(db_path)
    try:
        assert len(db2.list_entries()) == 3
        assert len(db2.list_corrections()) == 2
    finally:
        db2.close()
