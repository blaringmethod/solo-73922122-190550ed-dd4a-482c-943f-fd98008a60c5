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
    NeedleIn,
    NeedleOut,
    ReportIn,
    ReportOut,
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
        "流程：登记新针 → 创建工单 → 只领当前清单首段（领出扣一次穿线并按首尾都算"
        "的整段针数占用当前针额度）→ 报工（按实走针数扣原针额度，未走的退回）。"
        "未收尾的报工会停机并按剩余穿线次数重排；重排无解也照收报工并退款。"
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


@app.post("/needles", response_model=NeedleOut, status_code=201, tags=["针与额度"])
def register_needle(payload: NeedleIn):
    """登记一根新针：唯一针号 + 可走针数。针号全局只能登记一次，新针即当前针。"""
    try:
        return service.register_needle(payload)
    except service.ServiceError as exc:
        return _error(exc)


@app.get("/needles", response_model=list[NeedleOut], tags=["针与额度"])
def list_needles():
    """列出所有针的额度余额：可走针数、在领占用、已走针数、已退回针数。"""
    return service.list_needles()


@app.get("/needles/{needle_no}", response_model=NeedleOut, tags=["针与额度"])
def get_needle(needle_no: str):
    """查单根针的余额。"""
    try:
        return service.get_needle(needle_no)
    except service.ServiceError as exc:
        return _error(exc)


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
    """查看工单当前清单、进度、未报工的领取记录和当前针。"""
    try:
        return service.get_order(order_id)
    except service.ServiceError as exc:
        return _error(exc)


@app.get("/orders/{order_id}/events", tags=["工单"])
def get_events(order_id: str) -> list[dict]:
    """查看工单操作流水（创建、领工、报工、重排、停工）。"""
    try:
        return service.get_order_events(order_id)
    except service.ServiceError as exc:
        return _error(exc)


@app.post("/orders/{order_id}/claim", response_model=ClaimOut, tags=["领工与报工"])
def claim(order_id: str, payload: ClaimIn | None = None):
    """领取当前清单首段。领出即扣一次穿线机会；有未报工段时拒绝再领。"""
    try:
        return service.claim_first_pass(order_id, None if payload is None else payload.request_id)
    except service.ServiceError as exc:
        return _error(exc)


@app.post("/orders/{order_id}/report", response_model=ReportOut, tags=["领工与报工"])
def report(order_id: str, payload: ReportIn):
    """报工。completed=true 按全段扣账；false 表示停机未收尾，须填实走针数，
    照常收报工、按实走扣原针额度并重排。"""
    try:
        return service.report_pass(order_id, payload.claim_id, payload.completed,
                                   payload.walked_needles, payload.request_id)
    except service.ServiceError as exc:
        return _error(exc)
