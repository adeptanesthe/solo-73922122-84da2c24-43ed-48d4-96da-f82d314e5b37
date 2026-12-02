"""FastAPI 接单入口。

启动（本地）：uvicorn app.main:app --host 0.0.0.0 --port 8000
启动（容器）：docker compose up --build
交互式演示：浏览器打开 http://localhost:8000/docs
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from . import config, db, ledger
from .errors import LedgerError
from .schemas import (
    RedemptionReceipt,
    RedemptionIn,
    SettlementIn,
    SettlementReceipt,
    SubscriptionIn,
    SubscriptionReceipt,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title=config.API_TITLE,
    version=config.API_VERSION,
    description=(
        "## 同一量化策略的分批申赎 · 高水位业绩费回测台账\n\n"
        "- 所有净值均为 **费前、每份、整数分**（100 = 1.00 元/份）。\n"
        "- 每批申购录入**正整数份额**与申购净值，申购净值即该批**初始高水位**。\n"
        "- 申购 / 赎回 / 结费按**入账序号**生效；SQLite 留账。\n"
        "- 期末录入期号与净值：净值高于某水位时，对该水位聚合的剩余份额按\n"
        "  **每份差额 × 20%** 计业绩费（`Fraction` 精确分数），并把水位抬到本期净值。\n"
        "- 同期同值重报返回**原回执**（响应头 `X-Idempotent-Replay: true`）；\n"
        "  同期异值 **409 整笔退回，原账照旧**。\n"
        "- 按批赎回填份额与退出净值；超出余量 **409 整笔退回**。\n"
        "  赎回回执给出**退出份额累计费**与**扣费损益**，退出份额此后不再计费。\n\n"
        "### /docs 演示动线（低位申购 → 结费 → 部分赎回）\n"
        "1. `POST /api/subscriptions`：`{\"batch_id\":\"DEMO-B1\",\"shares\":100,\"nav\":100}`\n"
        "2. `POST /api/settlements`：`{\"period\":\"DEMO-P1\",\"nav\":110}` → 本期总费 200 分\n"
        "3. 再次调用同一期同值 → 原回执；把 nav 改成 112 → 409 退回\n"
        "4. `POST /api/redemptions`：`{\"batch_id\":\"DEMO-B1\",\"shares\":40,\"exit_nav\":115}`\n"
        "   → 累计费 80 分、费前损益 600 分、扣费损益 520 分、剩余 60 份\n"
        "5. `GET /api/summary` 查看扣费前后对比与费账勾稽（差额应为 0）。\n"
    ),
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)


# --------------------------------------------------------------------------- #
# 异常处理
# --------------------------------------------------------------------------- #

@app.exception_handler(LedgerError)
async def ledger_error_handler(_request: Request, exc: LedgerError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


# --------------------------------------------------------------------------- #
# 基础路由
# --------------------------------------------------------------------------- #

@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs", status_code=302)


@app.get(
    "/healthz",
    tags=["基础"],
    summary="健康检查（含 SQLite 连通性）",
    response_model=dict[str, Any],
)
def healthz() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "service": "batch-fee-ledger", "db_path": config.DB_PATH}


# --------------------------------------------------------------------------- #
# 接单：申购 / 结费 / 赎回
# --------------------------------------------------------------------------- #

_SUB_EXAMPLES = {
    "low_subscribe": {
        "summary": "演示：低位 1.00 元/份 申购 100 份",
        "value": {"batch_id": "DEMO-B1", "shares": 100, "nav": 100},
    },
    "auto_batch_id": {
        "summary": "不填批次号，由台账生成 B-000001",
        "value": {"shares": 20, "nav": 98},
    },
}

_SETTLE_EXAMPLES = {
    "settle_up": {
        "summary": "演示：期末净值 1.10 元（110 分），高于初始水位 100",
        "value": {"period": "DEMO-P1", "nav": 110},
    },
    "settle_flat": {
        "summary": "净值未超过任何水位：零费，期号仍入账",
        "value": {"period": "DEMO-P0", "nav": 95},
    },
}

_REDEEM_EXAMPLES = {
    "partial_redeem": {
        "summary": "演示：对 DEMO-B1 部分赎回 40 份，退出净值 1.15 元（115 分）",
        "value": {"batch_id": "DEMO-B1", "shares": 40, "exit_nav": 115},
    },
    "over_reject": {
        "summary": "超出余量：整笔退回（409），账目不变",
        "value": {"batch_id": "DEMO-B1", "shares": 99999, "exit_nav": 115},
    },
}


@app.post(
    "/api/subscriptions",
    response_model=SubscriptionReceipt,
    tags=["接单"],
    summary="录入一批申购（正整数份额 + 申购净值，申购净值即初始高水位）",
    response_description="申购回执",
)
def create_subscription(
    payload: SubscriptionIn = Body(..., openapi_examples=_SUB_EXAMPLES),
) -> SubscriptionReceipt:
    with db.write_tx() as conn:
        receipt = ledger.subscribe(conn, payload.batch_id, payload.shares, payload.nav)
    return SubscriptionReceipt(**receipt)


@app.post(
    "/api/settlements",
    response_model=SettlementReceipt,
    tags=["接单"],
    summary="期末录入期号与净值并结费（同期同值取原回执，改报 409 退回）",
    response_description="本期结费回执（含本期总费精确分数）",
)
def create_settlement(
    response: Response,
    payload: SettlementIn = Body(..., openapi_examples=_SETTLE_EXAMPLES),
) -> SettlementReceipt:
    with db.write_tx() as conn:
        receipt, replayed = ledger.settle(conn, payload.period, payload.nav)
    if replayed:
        # 回执本体是首次原回执；用响应头标明这是幂等重放。
        response.headers["X-Idempotent-Replay"] = "true"
    return SettlementReceipt(**receipt)


@app.post(
    "/api/redemptions",
    response_model=RedemptionReceipt,
    tags=["接单"],
    summary="按批赎回（份额 + 退出净值；超余量整笔退回）",
    response_description="赎回回执：退出份额累计费 + 扣费损益",
)
def create_redemption(
    payload: RedemptionIn = Body(..., openapi_examples=_REDEEM_EXAMPLES),
) -> RedemptionReceipt:
    with db.write_tx() as conn:
        receipt = ledger.redeem(conn, payload.batch_id, payload.shares, payload.exit_nav)
    return RedemptionReceipt(**receipt)


# --------------------------------------------------------------------------- #
# 账目查询与扣费前后对比
# --------------------------------------------------------------------------- #

@app.get(
    "/api/batches",
    tags=["账目"],
    summary="批次台账：余量、当前水位、每份累计费、已赎回费与已实现扣费损益",
)
def get_batches() -> dict[str, Any]:
    with db.read_tx() as conn:
        return {"batches": ledger.list_batches(conn)}


@app.get(
    "/api/periods",
    tags=["账目"],
    summary="已结期回执列表（按入账顺序）",
)
def get_periods() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        return {"periods": ledger.list_periods(conn)}
    finally:
        conn.close()


@app.get(
    "/api/redemptions",
    tags=["账目"],
    summary="赎回回执列表（按入账顺序）",
)
def get_redemptions() -> dict[str, Any]:
    conn = db.read_conn()
    try:
        return {"redemptions": ledger.list_redemptions(conn)}
    finally:
        conn.close()


@app.get(
    "/api/events",
    tags=["账目"],
    summary="全局入账事件流（seq 即入账顺序，默认最近 200 条）",
)
def get_events(limit: int = 200) -> dict[str, Any]:
    limit = max(1, min(int(limit), 2000))
    conn = db.read_conn()
    try:
        return {"events": ledger.list_events(conn, limit=limit)}
    finally:
        conn.close()


@app.get(
    "/api/summary",
    tags=["账目"],
    summary="扣费前后损益对比 + 费账勾稽（单快照线性扫账，勾稽差额应为 0）",
)
def get_summary() -> dict[str, Any]:
    # 同一读事务 = 同一份已提交账面；WAL 下查账不阻塞申购/结费/赎回归账。
    # 扫账行数随 批数+已结期数+赎回笔数 线性增长（见 ledger._stream_book）。
    with db.read_tx() as conn:
        return ledger.summary(conn)
