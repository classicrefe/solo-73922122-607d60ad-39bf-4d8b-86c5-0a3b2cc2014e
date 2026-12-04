"""水运馆双闸蓄水池取水放行 API。

启动配置（环境变量，均有默认值）：
- DB_PATH：SQLite 文件路径，默认 /data/waterhall.db
- POOL_CAPACITY：池容量（整数升），默认 1000
- INITIAL_LEVEL：初始水量（整数升），默认 600
仅在库中尚无配置时写入；演示重置走 POST /admin/reset。

旧 SQLite 库（仓库 data/demo.db）在启动时自动迁移到含溢水列的新表结构，
历史流水与更正单保留。
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .db import Database, db_path_from_env
from .schemas import (
    BackfillRequest,
    CorrectionRequest,
    IntakeRequest,
    OverflowRequest,
    ResetRequest,
)
from .service import ServiceError, WaterService


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw is not None else default


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(db_path_from_env())
    capacity = _env_int("POOL_CAPACITY", 1000)
    initial = _env_int("INITIAL_LEVEL", 600)
    if initial > capacity:
        raise RuntimeError("INITIAL_LEVEL 不能大于 POOL_CAPACITY")
    db.ensure_meta(capacity, initial)
    app.state.db = db
    app.state.service = WaterService(db)
    yield
    db.close()


app = FastAPI(
    title="水运馆双闸蓄水池取水放行 API",
    version="1.1.0",
    description=(
        "两座模型船闸共用一个蓄水池。普通补记取/回水按整数升闭区间入账，"
        "可附操作后实测池量；溢水补记录入倒入池口总量（整数升），量过桶可附"
        "本笔溢水量闭区间，池满后余水全进回收桶。核账要求从初始水量起存在"
        "同一条变化过程满足每笔区间与实测且池量始终在 [0, 容量]；累计溢水"
        "最小/最大由全账整数状态 DP 精确求解，两端各有一条完整过程见证，"
        "后续池量实测同样约束早先溢水。船闸取水仅当当前可能的最低池量够用时"
        "放行并同步入账。溢水补记仅支持容量 ≤ 2000 升的模型池。"
    ),
    openapi_tags=[
        {"name": "meta", "description": "配置与演示重置"},
        {"name": "query", "description": "池量、流水、核账与累计溢水盘点"},
        {"name": "write", "description": "普通补记与船闸放行"},
        {"name": "overflow", "description": "溢水补记与本轮累计溢水范围"},
        {"name": "correction", "description": "更正两阶段流程（含溢水笔）"},
    ],
    lifespan=lifespan,
)


def service(request: Request) -> WaterService:
    return request.app.state.service


@app.exception_handler(ServiceError)
async def service_error_handler(request: Request, exc: ServiceError):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                **exc.extra,
            }
        },
    )


@app.get("/", tags=["meta"])
def root(request: Request):
    s = service(request)
    meta = s.pool_range()
    return {
        "service": "waterhall-lock-pool",
        "docs": "/docs",
        **meta,
    }


@app.get("/config", tags=["meta"])
def get_config(request: Request):
    return service(request).pool_range()


@app.post("/admin/reset", tags=["meta"])
def reset(request: Request, body: ResetRequest):
    """演示用：清空全部流水与更正单，重设容量和初始水量（同一 SQLite 库）。"""
    request.app.state.db.reset(body.capacity, body.initial_level)
    return {
        "reset": True,
        "capacity": body.capacity,
        "initial_level": body.initial_level,
    }


@app.get("/pool", tags=["query"])
def get_pool(request: Request):
    """查当前池量范围；只用已生效的账（pending 更正不参与）。"""
    return service(request).pool_range()


@app.get("/ledger", tags=["query"])
def get_ledger(request: Request):
    """已生效流水及每笔之后的可行池量区间。"""
    return service(request).ledger()


@app.get("/reconcile", tags=["query"])
def get_reconcile(request: Request):
    """完整核账报告：逐笔传播过程与（若有）最早冲突。"""
    return service(request).reconcile_report()


@app.get("/overflow", tags=["overflow"])
@app.get("/overflow/summary", tags=["overflow"])
@app.get("/overflow/range", tags=["overflow"])
@app.get("/entries/overflow", tags=["overflow"])
def get_overflow(request: Request):
    """本轮累计溢水的最小/最大整数升数。

    两个端点都由一条满足整条已生效账的变化过程达到（见 min_witness /
    max_witness）；后续池量实测与桶测区间共同参与约束。
    """
    return service(request).overflow_summary()


@app.post("/entries/backfill", tags=["write"], status_code=201)
def post_backfill(request: Request, body: BackfillRequest):
    """补记一笔取水/回水（整数升闭区间，可附实测池量）。

    无解则拒绝入账，并指出最早对不上的一笔，原账照用。
    """
    return service(request).add_backfill(
        body.direction, body.amount_lo, body.amount_hi, body.measured_after
    )


@app.post("/entries/overflow", tags=["overflow"], status_code=201)
@app.post("/entries/overflow-backfill", tags=["overflow"], status_code=201)
@app.post("/overflow/backfill", tags=["overflow"], status_code=201)
@app.post("/overflow/entries", tags=["overflow"], status_code=201)
@app.post("/overflow", tags=["overflow"], status_code=201)
def post_overflow(request: Request, body: OverflowRequest):
    """溢水补记：``poured_total`` 填倒入池口总量；``overflow_lo/hi`` 可附
    量过回收桶的本笔溢水量闭区间（均为整数升）。

    池满后余水全进桶。入账前与普通流水一起全账试算：无解返回 422 与最早
    冲突笔，不写库、原账照用。仅支持容量 ≤ 2000 升的模型池。
    """
    return service(request).add_overflow(body)


@app.post("/locks/intake", tags=["write"])
def post_intake(request: Request, body: IntakeRequest):
    """船闸申请取水：最低池量够用才放行，并同步记一笔确定取水。"""
    return service(request).request_intake(body.lock_id, body.amount)


@app.post("/corrections", tags=["correction"], status_code=201)
def post_correction(request: Request, body: CorrectionRequest,
                    entry_id: int = Query(..., description="要更正的流水 id")):
    """提交更正（pending，不影响现账）；返回预检结果。

    更正普通补记传 direction/amount_lo(/amount_hi)/measured_after；
    更正溢水补记传 poured_total/overflow_lo/overflow_hi（可附 measured_after）。
    """
    return service(request).submit_correction(entry_id, body)


@app.post("/corrections/{correction_id}/apply", tags=["correction"])
def apply_correction(request: Request, correction_id: int):
    """更正生效：按最新已生效账（含先入账的取水/溢水）重算，有解才覆盖原笔；
    无解返回 422，原账照用（更正退回）。"""
    return service(request).apply_correction(correction_id)


@app.post("/corrections/{correction_id}/cancel", tags=["correction"])
def cancel_correction(request: Request, correction_id: int):
    return service(request).cancel_correction(correction_id)


@app.get("/corrections", tags=["correction"])
def get_corrections(
    request: Request,
    status: str | None = Query(
        default=None, pattern="^(pending|applied|cancelled)$"
    ),
):
    return service(request).list_corrections(status)
