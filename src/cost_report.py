#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T6-03 成本管理（成本汇总 SQL + 只读 API，2026-12-21）。

把任务成本从「单看已回填账本」扩成可管理的汇总口径（只读本地 SQLite）：

  · 维度（`DIMS`）：agent / model / project / task / status / retry；
  · 每组同时给出：任务数、成功 / 失败 / 阻塞 / 取消、重试任务数与重试次数、
    尝试数 / 尝试失败 / 尝试重试（来自 `task_attempts`）、耗时、tokens、成本；
  · **估算 vs 实际**：`est_cost_usd` = 该组 tokens × 同模型已回填任务的混合实测单价
    （`price` CTE：SUM(cost_usd) / SUM(spent_tokens)，只取 cost_confidence ∈ exact/approx
    且 tokens>0 的任务）；`cost_usd` = 账本实际回填成本（exact + approx）；
    `cost_gap_usd / cost_gap_pct` = 估算 − 实际。没有同模型可定价样本 ⇒ `est_cost_usd=None`
    （并计 `est_priced_tasks / est_unpriced_tasks`），**不把「没有单价」写成 0**；
  · **精确 vs 估算 token 区分**：`tokens_exact` / `tokens_estimated` /
    `tokens_unknown_tasks` 三个桶分开，不混加；旧行（`tokens_source=''`）按
    `tokens_estimated` 列回落口径归类，与 `tasks.task_stats` 一致；
  · **成本置信度三态原样带出**：`cost_exact_usd` / `cost_approx_usd` /
    `cost_unmatched_tasks`（没匹配上账本的任务数，绝不写成 0 成本）；
  · 已知边界：`project` 维度按 `project_run_links` 取该 run 字典序最小的 project_id
    （一个 run 挂多个项目只归一个，合计不重复计数）；未关联项目的 run 归 `(未关联项目)`。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query

import db

router = APIRouter()

_MODEL_EFF = ("COALESCE(NULLIF(t.model,''), NULLIF(t.model_planned,''),"
              " NULLIF(t.model_choice,''), '')")
_MODEL_EFF_BARE = ("COALESCE(NULLIF(model,''), NULLIF(model_planned,''),"
                   " NULLIF(model_choice,''), '')")

DIMS = ("agent", "model", "project", "task", "status", "retry")

_DIM_EXPR = {
    "agent": "COALESCE(NULLIF(t.agent_id,''), '(未指定)')",
    "model": "COALESCE(NULLIF(" + _MODEL_EFF + ",''), '(未指定)')",
    "project": ("COALESCE((SELECT l.project_id FROM project_run_links l"
                " WHERE l.run_id=t.run_id ORDER BY l.project_id LIMIT 1), '(未关联项目)')"),
    "task": "t.run_id || '/' || t.task_id",
    "status": "COALESCE(NULLIF(t.status,''), '(未知)')",
    "retry": ("CASE WHEN COALESCE(t.attempts,0)<=0 THEN '0'"
              " WHEN COALESCE(t.attempts,0)=1 THEN '1' ELSE '2+' END"),
}

DEFINITIONS = {
    "cost_usd": "账本实际回填成本（cost_confidence ∈ exact/approx）",
    "cost_exact_usd": "账本精确匹配成本（cost_confidence=exact，唯一同模型调用/逐任务 key）",
    "cost_approx_usd": "账本近似匹配成本（cost_confidence=approx，多条候选或后缀匹配）",
    "cost_unmatched_tasks": "未匹配到账本的任务数（成本未知，不是 0 成本）",
    "est_cost_usd": "估算成本 = 组内 tokens × 同模型已回填任务的混合实测单价；无定价样本为 null",
    "tokens_exact": "usage 回包真值 token（tokens_source=exact 或旧行 tokens_estimated=0）",
    "tokens_estimated": "按文本长度估算的 token（tokens_source=estimated 或旧行 tokens_estimated=1）",
    "tokens_unknown_tasks": "无回包、token 未知的任务数（tokens_source=unknown）",
    "retry_count": "tasks.attempts 之和（自动重试计数）",
    "attempts": "task_attempts 表里的派发行数",
}


def _where(since: Optional[str], until: Optional[str],
           run_id: Optional[str]) -> tuple:
    conds, args = ["1=1"], []
    if since:
        conds.append("t.created_at>=?")
        args.append(since)
    if until:
        conds.append("t.created_at<?")
        args.append(until)
    if run_id:
        conds.append("t.run_id=?")
        args.append(run_id)
    return " AND ".join(conds), args


def _finalize_row(d: Dict[str, Any]) -> Dict[str, Any]:
    """补齐派生比值与 null 语义（估算无定价样本 ⇒ None，不是 0）。"""
    tasks = int(d.get("tasks") or 0)
    success = int(d.get("success") or 0)
    cost_usd = round(float(d.get("cost_usd") or 0.0), 6)
    d["tasks"] = tasks
    d["success"] = success
    d["failed"] = int(d.get("failed") or 0)
    d["blocked"] = int(d.get("blocked") or 0)
    d["cancelled"] = int(d.get("cancelled") or 0)
    d["retried_tasks"] = int(d.get("retried_tasks") or 0)
    d["retry_count"] = int(d.get("retry_count") or 0)
    d["duration_ms"] = int(d.get("duration_ms") or 0)
    d["tokens_total"] = int(d.get("tokens_total") or 0)
    d["tokens_exact"] = int(d.get("tokens_exact") or 0)
    d["tokens_estimated"] = int(d.get("tokens_estimated") or 0)
    d["tokens_unknown_tasks"] = int(d.get("tokens_unknown_tasks") or 0)
    d["cost_exact_usd"] = round(float(d.get("cost_exact_usd") or 0.0), 6)
    d["cost_approx_usd"] = round(float(d.get("cost_approx_usd") or 0.0), 6)
    d["cost_usd"] = cost_usd
    d["credits"] = round(float(d.get("credits") or 0.0), 6)
    d["cost_exact_tasks"] = int(d.get("cost_exact_tasks") or 0)
    d["cost_approx_tasks"] = int(d.get("cost_approx_tasks") or 0)
    d["cost_unmatched_tasks"] = int(d.get("cost_unmatched_tasks") or 0)
    costed = d["cost_exact_tasks"] + d["cost_approx_tasks"]
    d["cost_covered_tasks"] = costed
    d["cost_coverage"] = round(costed / tasks, 4) if tasks else None
    d["cost_per_success_usd"] = round(cost_usd / success, 6) if success else None
    priced = int(d.pop("est_priced_tasks", 0) or 0)
    est_sum = float(d.pop("est_sum", 0.0) or 0.0)
    d["est_priced_tasks"] = priced
    d["est_unpriced_tasks"] = int(d.get("est_unpriced_tasks") or 0)
    if priced > 0:
        est = round(est_sum, 6)
        d["est_cost_usd"] = est
        d["cost_gap_usd"] = round(est - cost_usd, 6)
        d["cost_gap_pct"] = (round((est - cost_usd) / cost_usd * 100.0, 2)
                             if cost_usd > 0 else None)
    else:
        d["est_cost_usd"] = None
        d["cost_gap_usd"] = None
        d["cost_gap_pct"] = None
    for k, v in (
        ("attempts", 0), ("attempt_success", 0), ("attempt_failed", 0),
        ("attempt_retried", 0), ("attempt_tokens", 0),
        ("attempt_cost_reported", 0),
    ):
        d[k] = int(d.get(k) or 0)
    d["attempt_cost"] = round(float(d.get("attempt_cost") or 0.0), 6)
    return d


def _aggregate(dim_expr: str, where: str, args: List[Any],
               limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """任务级 + 尝试级两份汇总 SQL，按组键合并后返回（已 finalize）。"""
    exact_w = ("(COALESCE(base.tokens_source,'')='exact'"
               " OR (COALESCE(base.tokens_source,'')=''"
               "     AND COALESCE(base.tokens_estimated,0)=0))")
    est_w = ("(COALESCE(base.tokens_source,'')='estimated'"
             " OR (COALESCE(base.tokens_source,'')=''"
             "     AND COALESCE(base.tokens_estimated,0)=1))")
    task_sql = (
        "WITH matched AS ("
        " SELECT " + _MODEL_EFF + " AS model,"
        "        SUM(COALESCE(t.cost_usd,0)) AS usd_sum,"
        "        SUM(COALESCE(t.spent_tokens,0)) AS tok_sum"
        " FROM tasks t"
        " WHERE t.cost_confidence IN ('exact','approx')"
        "   AND COALESCE(t.spent_tokens,0) > 0"
        "   AND " + where +
        " GROUP BY 1),"
        " price AS (SELECT model, usd_sum / tok_sum AS usd_per_token"
        "           FROM matched WHERE tok_sum > 0),"
        " base AS (SELECT " + dim_expr + " AS k, t.*," + _MODEL_EFF + " AS model_eff"
        " FROM tasks t WHERE " + where + ")"
        " SELECT base.k AS k,"
        "  COUNT(*) AS tasks,"
        "  SUM(CASE WHEN base.status='success' THEN 1 ELSE 0 END) AS success,"
        "  SUM(CASE WHEN base.status='failed' THEN 1 ELSE 0 END) AS failed,"
        "  SUM(CASE WHEN base.status='blocked' THEN 1 ELSE 0 END) AS blocked,"
        "  SUM(CASE WHEN base.status='cancelled' THEN 1 ELSE 0 END) AS cancelled,"
        "  SUM(CASE WHEN COALESCE(base.attempts,0)>0 THEN 1 ELSE 0 END) AS retried_tasks,"
        "  COALESCE(SUM(COALESCE(base.attempts,0)),0) AS retry_count,"
        "  COALESCE(SUM(COALESCE(base.duration_ms,0)),0) AS duration_ms,"
        "  COALESCE(SUM(COALESCE(base.spent_tokens,0)),0) AS tokens_total,"
        "  COALESCE(SUM(CASE WHEN " + exact_w + " THEN COALESCE(base.spent_tokens,0)"
        "                    ELSE 0 END),0) AS tokens_exact,"
        "  COALESCE(SUM(CASE WHEN " + est_w + " THEN COALESCE(base.spent_tokens,0)"
        "                    ELSE 0 END),0) AS tokens_estimated,"
        "  SUM(CASE WHEN COALESCE(base.tokens_source,'')='unknown' THEN 1 ELSE 0 END)"
        "    AS tokens_unknown_tasks,"
        "  COALESCE(SUM(CASE WHEN base.cost_confidence='exact'"
        "                    THEN COALESCE(base.cost_usd,0) ELSE 0 END),0) AS cost_exact_usd,"
        "  COALESCE(SUM(CASE WHEN base.cost_confidence='approx'"
        "                    THEN COALESCE(base.cost_usd,0) ELSE 0 END),0) AS cost_approx_usd,"
        "  COALESCE(SUM(CASE WHEN base.cost_confidence IN ('exact','approx')"
        "                    THEN COALESCE(base.cost_usd,0) ELSE 0 END),0) AS cost_usd,"
        "  COALESCE(SUM(CASE WHEN base.cost_confidence IN ('exact','approx')"
        "                    THEN COALESCE(base.credits,0) ELSE 0 END),0) AS credits,"
        "  SUM(CASE WHEN base.cost_confidence='exact' THEN 1 ELSE 0 END) AS cost_exact_tasks,"
        "  SUM(CASE WHEN base.cost_confidence='approx' THEN 1 ELSE 0 END) AS cost_approx_tasks,"
        "  SUM(CASE WHEN COALESCE(base.cost_confidence,'') NOT IN ('exact','approx')"
        "           THEN 1 ELSE 0 END) AS cost_unmatched_tasks,"
        "  COALESCE(SUM(CASE WHEN p.usd_per_token IS NOT NULL"
        "                    THEN COALESCE(base.spent_tokens,0) * p.usd_per_token END),0)"
        "    AS est_sum,"
        "  SUM(CASE WHEN p.usd_per_token IS NOT NULL THEN 1 ELSE 0 END) AS est_priced_tasks,"
        "  SUM(CASE WHEN p.usd_per_token IS NULL THEN 1 ELSE 0 END) AS est_unpriced_tasks"
        " FROM base LEFT JOIN price p ON p.model = base.model_eff"
        " GROUP BY base.k ORDER BY tasks DESC, base.k ASC"
    )
    params: List[Any] = list(args) + list(args)
    if limit is not None:
        task_sql += " LIMIT ?"
        params.append(int(limit))
    task_rows = db.query(task_sql, tuple(params))

    att_sql = (
        "SELECT " + dim_expr + " AS k,"
        "  COUNT(*) AS attempts,"
        "  SUM(CASE WHEN a.status='success' THEN 1 ELSE 0 END) AS attempt_success,"
        "  SUM(CASE WHEN a.status IN ('failed','retry','cancelled') THEN 1 ELSE 0 END)"
        "    AS attempt_failed,"
        "  SUM(CASE WHEN COALESCE(a.retry_reason,'')<>'' THEN 1 ELSE 0 END)"
        "    AS attempt_retried,"
        "  COALESCE(SUM(COALESCE(a.tokens,0)),0) AS attempt_tokens,"
        "  COALESCE(SUM(CASE WHEN a.cost IS NOT NULL THEN a.cost ELSE 0 END),0)"
        "    AS attempt_cost,"
        "  SUM(CASE WHEN a.cost IS NOT NULL THEN 1 ELSE 0 END) AS attempt_cost_reported"
        " FROM task_attempts a"
        " JOIN tasks t ON t.run_id=a.run_id AND t.task_id=a.task_id"
        " WHERE " + where +
        " GROUP BY 1"
    )
    att_by = {r["k"]: r for r in db.query(att_sql, tuple(args))}

    out: List[Dict[str, Any]] = []
    for r in task_rows:
        d = dict(r)
        a = att_by.get(d.get("k")) or {}
        for k in ("attempts", "attempt_success", "attempt_failed", "attempt_retried",
                  "attempt_tokens", "attempt_cost", "attempt_cost_reported"):
            if k in a and a[k] is not None:
                d[k] = a[k]
        out.append(_finalize_row(d))
    return out


def _empty_totals() -> Dict[str, Any]:
    return _finalize_row({"k": "(all)"})


def cost_summary(dim: str = "agent", *, since: Optional[str] = None,
                 until: Optional[str] = None, run_id: Optional[str] = None,
                 limit: int = 200) -> Dict[str, Any]:
    """按维度汇总任务成本（SQL GROUP BY），并给出全量 totals 与口径说明。"""
    key = (dim or "agent").strip().lower()
    if key not in DIMS:
        raise ValueError("dim 只支持 %s，收到 %r" % ("/".join(DIMS), dim))
    limit = max(1, min(int(limit or 200), 1000))
    where, args = _where(since, until, run_id)

    got = _aggregate(_DIM_EXPR[key], where, args, limit=limit + 1)
    truncated = len(got) > limit
    rows = got[:limit]

    tot = _aggregate("'(all)'", where, args, limit=None)
    totals = tot[0] if tot else _empty_totals()
    totals.pop("k", None)

    return {
        "ok": True,
        "dim": key,
        "dims": list(DIMS),
        "filters": {"since": since, "until": until, "run_id": run_id},
        "rows": rows,
        "count": len(rows),
        "truncated": truncated,
        "totals": totals,
        "definitions": dict(DEFINITIONS),
    }


@router.get("/api/costs/summary")
async def costs_summary(dim: str = Query(default="agent", max_length=20),
                        since: Optional[str] = Query(default=None, max_length=40),
                        until: Optional[str] = Query(default=None, max_length=40),
                        run_id: Optional[str] = Query(default=None, max_length=120),
                        limit: int = Query(default=200, ge=1, le=1000)):
    """成本汇总（只读）：dim=agent|model|project|task|status|retry。"""
    try:
        return cost_summary(dim=dim, since=since, until=until,
                            run_id=run_id, limit=limit)
    except ValueError as e:
        raise HTTPException(400, str(e))
