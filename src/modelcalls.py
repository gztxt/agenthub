# -*- coding: utf-8 -*-
"""模型调用计量：设置页「模型计量」的**全 agent 用量**报表 + agenthub 自身明细。

数据源口径（2026-12-17 改判，CCR 退役后）：
  * 全 agent 用量 = **magpie 用量账本**（`magpie_client.usage_rows()` → `magpie usage --csv`
    的逐调用明细，经 `magpie_usage` 纯聚合）。原 CCR `usage.sqlite` 已停止更新
    （最后写入 2026-11-17），继续读会静默返回 0。
  * `overview()` / `GET /api/monitor/model-calls/overview` → **全 agent 用量**报表
    （按模型/agent/日聚合，带均耗时、cost_usd、credits）。
  * `GET /api/monitor/model-calls` 明细 → magpie 最近 N 条调用（admin 排查用）。
  * `record()` / `model_call_logs` → agenthub **自身** manager LLM 调用的 append-only 明细
    （status / error / request_id），仍由 `llm._create_message()` 埋点写入，保留不删。

返回结构**保留**旧契约（total_calls / total_tokens / by_model[] / by_scene /
window_days / as_of），另含 `rows`（一行 = UTC 日 × agent × model，前端可排序明细表）。
`by_scene` 沿用旧键名，内容为 magpie `agent` 列（原始来源）；`by_agent` 为 profiles 显示名统计。
判不出的来源一律标「未归属」并保留原始值（`client` / `client_raw`）。

fail-closed：magpie 用量账本不可读 ⇒ `overview()` 回 `note` 让前端显示原因，
**绝不返回 0 冒充「没调用」**。
"""
from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional

import db
import magpie_usage
from magpie_usage import agent_of, attribute_rows  # noqa: F401 —— 对外兼容旧调用方

TABLE = "model_call_logs"

# 场景白名单（仅 record()/model_call_logs 明细用；overview 的分组维度是 CCR 的 client）
# 2026-11-27：新增 decompose / replan —— 这两条是协同的**控制面**，失败会让整个 run 死，
# 以前都记成 "chat"，故障时从台账上分不开「用户在聊」和「编排器在拆任务」。
SCENES = ("agent_chat", "manager", "memory", "kb", "refscout", "chat", "free",
          "decompose", "replan", "plan_review", "other")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_call_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL,            -- 冗余存模型名（LangChat 口径：报表不回表关联模型配置）
    provider TEXT DEFAULT '',       -- 模型名里 "/" 前段（alibaba/qwen3.8 → alibaba）
    scene TEXT NOT NULL DEFAULT 'other',
    status TEXT NOT NULL DEFAULT 'success',  -- success|error
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER,
    request_id TEXT,
    error TEXT,                     -- 仅 status=error 时有值（截断 500 字，**不回显凭据**）
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mcl_created ON model_call_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_mcl_scene ON model_call_logs(scene, created_at);
CREATE INDEX IF NOT EXISTS idx_mcl_model ON model_call_logs(model, created_at);
"""


def ensure_schema() -> None:
    """幂等建表（agenthub 自身 LLM 调用明细表）。由 main.startup() 调用。
    若连接尚未初始化（L0 独立调本模块）则跳过——建表交给调用方的 init_db。"""
    if not db.is_open():
        return
    db.execute_script(_SCHEMA)


def _now() -> str:
    return db._now()


def _split_provider(model: str) -> str:
    """`alibaba/qwen3.8-flash` → `alibaba`；无 "/" → 空串（provider 不可判时不编造）。"""
    m = model or ""
    return m.split("/", 1)[0] if "/" in m else ""


# Agent 归因实现已收口到 `magpie_usage.py`（agent_of / attribute_rows），
# 这里通过顶部导入 re-export 保持旧调用方与测试兼容。

def record(model: str, usage: Optional[dict], scene: str = "other",
           status: str = "success", duration_ms: Optional[int] = None,
           request_id: Optional[str] = None, error: Optional[str] = None) -> None:
    """记一条 **agenthub 自身** LLM 调用明细（LangChat `ModelCallRecorder.record` 等价）。

    ⚠ 这不是「所有 agent 用量」的数据源（见模块 docstring）——只记经
    `llm._create_message()` 的 manager 调用；全 agent 用量看 `overview()` / CCR 账本。

    幂等安全性：记账失败绝不允许带倒真实 LLM 调用——整段 try，失败仅打印一行。
    连接未初始化（L0 未 init_db）则静默跳过，不打断调用方。
    token 三列：上游 usage 缺失时用 0（不丢行——行本身就是「调用发生过」的证据，
    与 asset_audit 的 append-only 纪律同构；「没用量」和「没调用」必须可区分）。
    """
    try:
        if not db.is_open():
            return
        u = usage or {}
        in_t = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
        out_t = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
        total = int(u.get("total_tokens") or 0)
        if not total:
            total = in_t + out_t
        err = (str(error or ""))[:500] if status == "error" else None
        db.execute(
            "INSERT INTO model_call_logs(model, provider, scene, status, input_tokens,"
            " output_tokens, total_tokens, duration_ms, request_id, error, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (model or "unknown", _split_provider(model or ""),
             scene if scene in SCENES else "other",
             "success" if status not in ("error", "success") else status,
             in_t, out_t, total, duration_ms,
             request_id or None, err, _now()))
    except Exception as e:  # noqa: BLE001
        print(f"[modelcalls] 记录失败（不打断调用）：{type(e).__name__}: {str(e)[:120]}")


def overview(window_days: int = 7) -> Dict[str, Any]:
    """**所有 agent** 的模型用量总览（数据源 = magpie 用量账本）。

    返回结构兼容前端 `mclRender()`：total_calls / total_tokens / by_model[] /
    by_scene / window_days / as_of，另加 source / attribution / cost_usd / credits，
    以及 rows / rows_ok / rows_note（按天 × agent × model 明细）。
    账本不可用 ⇒ 带 `note` 的零值结构（前端显示原因），不静默伪装成「没调用」。
    """
    import datetime as _dt
    import magpie_client
    days = max(1, int(window_days))
    as_of = _dt.datetime.now(_dt.timezone.utc).isoformat()
    rows, why = magpie_client.usage_rows(days=days)
    if rows is None:
        msg = "magpie 用量账本不可用：" + (why or "unknown")
        return {"window_days": days, "total_calls": 0, "total_tokens": 0,
                "total_errors": 0, "by_model": [], "by_scene": {},
                "by_agent": {}, "as_of": as_of,
                "source": magpie_usage.SOURCE,
                "attribution": magpie_usage.ATTRIBUTION,
                "cost_usd": 0.0, "credits": 0.0,
                "rows": [], "rows_ok": False, "rows_note": msg,
                "note": msg}
    return magpie_usage.overview(rows, days=days)


class _ApiRouter:
    """极简路由包装：modelcalls 不 import fastapi（保持底层模块无框架依赖，
    与 llm.py 同纪律——它只在 main 里被 `include_router` 挂进去，但自身不引 FastAPI，
    便于 L0 空 HOME 下直接测 record/overview）。"""


router = None


def build_router():
    """main 导入 fastapi 可用时调用，返回挂接了两个端点的 APIRouter。"""
    global router
    from fastapi import APIRouter, Query
    router = APIRouter()

    @router.get("/api/monitor/model-calls/overview")
    async def mcl_overview(window_days: int = Query(default=7, ge=1, le=90)):
        """全 agent 模型用量总览（只读；设置页报表块消费）。"""
        return overview(window_days)

    @router.get("/api/monitor/model-calls")
    async def mcl_list(limit: int = Query(default=50, le=500), scene: str = ""):
        """最近 N 条全 agent 调用明细（admin 排查；数据源 = magpie 用量账本，只读）。
        `scene` 沿用旧参数名，实际按 agent 过滤（保持端点契约兼容）。"""
        import magpie_client
        rows, why = magpie_client.usage_rows(days=7)
        if rows is None:
            return {"rows": [], "count": 0, "source": magpie_usage.SOURCE,
                    "note": "magpie 用量账本不可用：" + (why or "unknown")}
        return magpie_usage.recent(rows, limit=limit, scene=scene or None)

    return router
