"""FastAPI entry point for the embroidery repair work-order service."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from . import db, service
from .schemas import (
    ClaimIn,
    ClaimOut,
    ReportIn,
    WorkOrderIn,
    WorkOrderOut,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="补绣工单服务",
    version="1.1.0",
    description=(
        "绣机断线后按「少扎完好针」生成补绣清单，SQLite 记录进度。\n\n"
        "流程：创建工单 → 只领当前清单首段（领出扣一次穿线）→ 报工；"
        "未收尾的报工会停机并按剩余穿线次数重排。\n\n"
        "报工只划去领取记录所指剪线段内已确认补完的针位；旧 SQLite 库首次查单时"
        "按建单脱线记录与同段已完工领段自动恢复跨段误销的针位（见 "
        "`scripts/seed_legacy_recovery.py` 与 README「旧单恢复」演示）。"
    ),
    lifespan=lifespan,
)


def _error(exc: service.ServiceError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": exc.message},
    )


@app.get("/health", tags=["运维"])
def health() -> dict:
    """容器健康检查。"""
    with db.reader() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/orders", response_model=WorkOrderOut, status_code=201, tags=["工单"])
def create_order(payload: WorkOrderIn):
    """创建补绣工单并立即生成首份清单（无解时直接提示停工）。"""
    try:
        return service.create_order(payload)
    except service.ServiceError as exc:
        return _error(exc)


@app.get("/orders", tags=["工单"])
def list_orders() -> list[dict]:
    """列出所有工单。"""
    return service.list_orders()


@app.get("/orders/{order_id}", response_model=WorkOrderOut, tags=["工单"])
def get_order(order_id: str):
    """查看工单当前清单、进度和未报工的领取记录。"""
    try:
        return service.get_order(order_id)
    except service.ServiceError as exc:
        return _error(exc)


@app.get("/orders/{order_id}/events", tags=["工单"])
def get_events(order_id: str) -> list[dict]:
    """查看工单操作流水（创建、领工、报工、重排、停工、旧单恢复）。"""
    try:
        return service.get_order_events(order_id)
    except service.ServiceError as exc:
        return _error(exc)


@app.get("/orders/{order_id}/recovery", tags=["工单"])
def get_recovery(order_id: str) -> dict:
    """查看旧 SQLite 库的恢复状态（clean/recovered/held/failed）与恢复明细。

    查单（``GET /orders/{id}``）时已自动完成一次性恢复；本接口用于在 /docs
    里单独核对恢复标记、被恢复的针位差异和切换后的清单版本。
    """
    try:
        return service.get_recovery_status(order_id)
    except service.ServiceError as exc:
        return _error(exc)


@app.post("/orders/{order_id}/claim", response_model=ClaimOut, tags=["领工与报工"])
def claim(order_id: str, payload: ClaimIn | None = None):
    """领取当前清单首段。领出即扣一次穿线机会；有未报工段时拒绝再领。"""
    try:
        return service.claim_first_pass(order_id, None if payload is None else payload.request_id)
    except service.ServiceError as exc:
        return _error(exc)


@app.post("/orders/{order_id}/report", tags=["领工与报工"])
def report(order_id: str, payload: ReportIn):
    """报工。completed=true 才划去本段脱线；false 表示停机未收尾，照常收报工并重排。"""
    try:
        return service.report_pass(order_id, payload.claim_id, payload.completed,
                                   payload.request_id)
    except service.ServiceError as exc:
        return _error(exc)
