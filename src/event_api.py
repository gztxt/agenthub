#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T6-02 完整执行轨迹时间线（只读 API，2026-12-21）。

给 `unified_events`（T6-01）一个只读 HTTP 门面：给定 `trace_id` 返回完整事件序列。

  GET /api/events/timeline?trace_id=<id>&limit=<n>&sync=<0|1>

  · `sync=1`（默认）：先从源表对该 trace 做定向回填（`event_model.sync_trace`），
    桥接上线前的历史链路也能查到；回填幂等（event_id 确定），重复调用不新增。
  · `sync=0`：只读 `unified_events`，完全不碰源表。
  · 缺 `trace_id` / 空串 / 超长 → FastAPI 422；无事件 → count=0, complete=true, events=[]。
  · `complete=false` 只表示条数超过 `limit` 被截断，**不表示成功或失败**。
  · 回填是 best-effort：失败只在 `sync_error` 里带异常类型名，绝不把只读查询打成 500。
"""
from typing import Optional

from fastapi import APIRouter, Query

import event_model

router = APIRouter()


@router.get("/api/events/timeline")
async def event_timeline(trace_id: str = Query(..., min_length=1, max_length=200),
                         limit: int = Query(default=2000, ge=1, le=5000),
                         sync: int = Query(default=1, ge=0, le=1)):
    synced: Optional[dict] = None
    sync_error: Optional[str] = None
    if sync:
        try:
            synced = event_model.sync_trace(trace_id)
        except Exception as e:  # noqa: BLE001 — 回填失败不影响只读时间线
            sync_error = type(e).__name__
    tl = event_model.timeline(trace_id, limit=limit)
    return {**tl, "source": "unified_events", "synced": synced,
            "sync_error": sync_error}
