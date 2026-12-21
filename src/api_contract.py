#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T7-02 统一 API 契约（只读门面 + 可复用纯函数；**additive**：不改任何存量端点行为）。

`GET /api/contract` 返回与 `contract_document()` 同一份文档：
  · version      契约版本（`CONTRACT_VERSION=1`，与 `/api/meta` 的 `protocol` 同源）
                 + 服务端版本（`request.app.version`）
  · schema/docs  自动文档：`/openapi.json`（FastAPI 自动生成 OpenAPI）、`/docs`（Swagger UI）、`/redoc`
  · error_format 统一错误体 `{ok:False, error, message, detail}`（`error_body` / `error_response`）
  · pagination   统一分页 `limit`(默认 50，上限 500) + `offset`(>=0)；`paginate()` 回
                 `{items,total,limit,offset,count,has_more}`；`page_window()` 负责夹逼
  · auth         鉴权方式：Cookie 会话（人）/ HTTP Basic（机器）/ 高危写一次性审批票
                 `x-hub-approval: <aid>:<ticket>`；读写路由分别声明 `authz` 读/写 scope 表
  · enforcement  additive：仅新端点采用本契约；存量端点保持 FastAPI `{detail:...}` 与
                 各模块既有回包形状（改全局格式会破坏既有前端/测试断言）
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["contract"])

CONTRACT_VERSION = 1
DEFAULT_LIMIT = 50
MAX_LIMIT = 500

ERROR_CODES: Dict[str, int] = {
    "bad_request": 400,
    "unauthorized": 401,
    "forbidden": 403,
    "not_found": 404,
    "conflict": 409,
    "unprocessable": 422,
    "rate_limited": 429,
    "unavailable": 503,
    "internal": 500,
}


def page_window(limit: Any = DEFAULT_LIMIT, offset: Any = 0,
                max_limit: int = MAX_LIMIT) -> tuple:
    """把请求里的 limit/offset 归一成合法整数：limit∈[1,max_limit]，offset>=0；非法回落默认。"""
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = DEFAULT_LIMIT
    if lim < 1:
        lim = DEFAULT_LIMIT
    lim = min(lim, int(max_limit))
    try:
        off = int(offset)
    except (TypeError, ValueError):
        off = 0
    return lim, max(0, off)


def paginate(items: Any, limit: Any = DEFAULT_LIMIT, offset: Any = 0,
             max_limit: int = MAX_LIMIT) -> Dict[str, Any]:
    """通用分页回包：`{items, total, count, limit, offset, has_more}`。"""
    seq: List[Any] = list(items or [])
    lim, off = page_window(limit, offset, max_limit)
    total = len(seq)
    chunk = seq[off:off + lim]
    return {"items": chunk, "total": total, "count": len(chunk),
            "limit": lim, "offset": off, "has_more": (off + len(chunk)) < total}


def error_body(code: str, message: str, detail: Any = None) -> Dict[str, Any]:
    """统一错误体：`{ok:False, error:code, message, detail}`（code 建议取 ERROR_CODES 键）。"""
    return {"ok": False, "error": str(code or "internal"),
            "message": str(message or ""), "detail": detail}


def error_response(status_code: int, code: str, message: str,
                   detail: Any = None) -> JSONResponse:
    """统一错误响应（JSONResponse，HTTP 状态码按 status_code）。"""
    return JSONResponse(status_code=int(status_code),
                        content=error_body(code, message, detail))


def _protocol_version() -> int:
    try:
        import meta
        return int(getattr(meta, "PROTOCOL_VERSION", CONTRACT_VERSION))
    except Exception:  # noqa: BLE001
        return CONTRACT_VERSION


def contract_document(request: Any = None,
                      app_version: Optional[str] = None) -> Dict[str, Any]:
    """统一契约文档（纯构造；version 优先取显式入参，其次 request.app.version）。"""
    ver = app_version
    if ver is None and request is not None:
        ver = getattr(getattr(request, "app", None), "version", None)
    return {
        "ok": True,
        "contract": CONTRACT_VERSION,
        "protocol": _protocol_version(),
        "version": ver,
        "docs": {"openapi": "/openapi.json", "swagger": "/docs", "redoc": "/redoc"},
        "schema": {"format": "OpenAPI（FastAPI 自动生成）", "url": "/openapi.json"},
        "error_format": {
            "shape": {"ok": False, "error": "bad_request", "message": "...", "detail": None},
            "codes": dict(ERROR_CODES),
            "legacy": "存量端点保持 FastAPI {detail: ...} 与各模块既有回包，未强制改造",
        },
        "pagination": {
            "params": ["limit", "offset"],
            "default_limit": DEFAULT_LIMIT,
            "max_limit": MAX_LIMIT,
            "shape": ["items", "total", "count", "limit", "offset", "has_more"],
            "helper": "api_contract.paginate(items, limit, offset)",
        },
        "auth": {
            "human": "Cookie 会话（登录后下发 HttpOnly + SameSite=Lax 会话 Cookie）",
            "machine": "HTTP Basic（Authorization: Basic ...）",
            "approval": "高危写操作一次性审批票：x-hub-approval: <aid>:<ticket>",
            "scopes": "写路由必须声明 authz.WRITE_ROUTE_SCOPES；读路由声明 authz.READ_ROUTE_SCOPES",
            "public_read": "非回环匿名读被 read_gate 拦截（401），回环匿名按 legacy 放行",
        },
        "correlation": {
            "trace": "unified_events.trace_id；GET /api/events/timeline?trace_id=<id>",
        },
        "enforcement": "additive：仅新端点采用本契约，存量端点行为不变",
    }


@router.get("/api/contract")
async def get_contract(request: Request):
    """统一 API 契约文档（只读）。"""
    return contract_document(request)
