#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T6-04 质量指标（质量汇总 SQL + 只读 API，2026-12-21）。

把「任务做得怎么样」收敛到一份只读指标（数据源全是本地 SQLite）：

  1. 任务侧（`tasks` 表，SQL 聚合；可按 created_at 窗口与 run_id 过滤）：
     · 首次通过率 `first_pass_rate` = status='success' 且 attempts=0 的任务 / 任务总数；
     · 最终通过率 `final_pass_rate` = status='success' / 任务总数；
     · 平均耗时 `avg_duration_ms` = AVG(duration_ms)（NULL 忽略）；
     · 自动重试率 `auto_retry_rate` = attempts>0 的任务 / 任务总数（另给 retry_count）；
     · 人工干预率 `manual_intervention_rate` = accepted_by 非空且非 'auto' 的任务 / 任务总数；
     · 任务成本 `cost_usd`（账本回填 cost_confidence ∈ exact/approx）、
       `cost_unmatched_tasks`、`avg_cost_per_task_usd`、`cost_per_success_usd`；
     · `by_agent[]`：每个 agent 的同一套率（agent 成功率）。
  2. 记忆命中质量（`profile_events` source='rest' subject∈(mem.search, mem.context)）：
     · `hit_rate` = 成功检索里 detail.count>0 的占比；`zero_hit_rate`、`avg_hits`；
     · `degraded_rate` = detail.degraded 非空的调用占比（召回有源降级）；
     · `success_rate`、`avg_duration_ms`、`bad_detail`（detail 非 JSON 的坏行数）。
3. 计划审查问题率（`profile_events` source='task_plan' status='plan_review'，subject=agent；
   由 `tasks_dag._log_plan_review` 落库）：
     · `issue_rate` = 评审出 ≥1 个问题的计划 / 有效评审计划数（不含 skipped）；
     · `avg_issues`、`incomplete_rate`（评审未完成 ok=false）、`skipped`。

口径纪律：分母为 0 一律返回 `None`（不是 0%）；`detail` 在 Python 侧逐行 try 解析，
坏行计入 `bad_detail` 并跳过，绝不因一行脏数据打挂整份指标（与 skill.py 调用流水同纪律）。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query

import db

router = APIRouter()

SCHEMA = "quality-metrics/1"
_RATE_DIGITS = 4

DEFINITIONS = {
    "first_pass_rate": "一次通过（status=success 且 attempts=0）/ 任务总数",
    "final_pass_rate": "最终通过（status=success）/ 任务总数",
    "auto_retry_rate": "自动重试过的任务（attempts>0）/ 任务总数",
    "manual_intervention_rate": "人工接受/结项（accepted_by 非空且非 auto）/ 任务总数",
    "avg_duration_ms": "tasks.duration_ms 均值（NULL 忽略）",
    "cost_usd": "账本实际回填成本（cost_confidence ∈ exact/approx）",
    "memory.hit_rate": "成功检索中命中数>0（detail.count）的占比",
    "memory.degraded_rate": "召回存在降级源（detail.degraded 非空）的调用占比",
    "plan_review.issue_rate": "评审出 >=1 个问题的计划 / 有效评审计划数（不含 skipped）",
    "plan_review.incomplete_rate": "评审未完成（ok=false）/ 有效评审计划数",
}


def _rate(num: Any, den: Any) -> Optional[float]:
    try:
        n, d = float(num or 0), float(den or 0)
    except (TypeError, ValueError):
        return None
    return round(n / d, _RATE_DIGITS) if d else None


def _int(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _parse_detail(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if raw in (None, ""):
        return {}
    try:
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    return d if isinstance(d, dict) else None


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


def _event_where(since: Optional[str], until: Optional[str]) -> tuple:
    conds, args = ["1=1"], []
    if since:
        conds.append("created_at>=?")
        args.append(since)
    if until:
        conds.append("created_at<?")
        args.append(until)
    return " AND ".join(conds), args


def _task_agg(where: str, args: List[Any], group_by_agent: bool):
    sel = "COALESCE(NULLIF(t.agent_id,''),'(未指定)') AS agent," if group_by_agent else ""
    sql = (
        "SELECT " + sel +
        " COUNT(*) AS total,"
        " SUM(CASE WHEN t.status='success' THEN 1 ELSE 0 END) AS success,"
        " SUM(CASE WHEN t.status='success' AND COALESCE(t.attempts,0)=0 THEN 1 ELSE 0 END)"
        "   AS first_pass_tasks,"
        " SUM(CASE WHEN t.status='failed' THEN 1 ELSE 0 END) AS failed,"
        " SUM(CASE WHEN t.status='blocked' THEN 1 ELSE 0 END) AS blocked,"
        " SUM(CASE WHEN t.status='cancelled' THEN 1 ELSE 0 END) AS cancelled,"
        " SUM(CASE WHEN COALESCE(t.attempts,0)>0 THEN 1 ELSE 0 END) AS retried_tasks,"
        " COALESCE(SUM(COALESCE(t.attempts,0)),0) AS retry_count,"
        " SUM(CASE WHEN COALESCE(t.accepted_by,'') NOT IN ('','auto') THEN 1 ELSE 0 END)"
        "   AS manual_interventions,"
        " COALESCE(SUM(CASE WHEN t.cost_confidence IN ('exact','approx')"
        "                   THEN COALESCE(t.cost_usd,0) ELSE 0 END),0) AS cost_usd,"
        " SUM(CASE WHEN COALESCE(t.cost_confidence,'') NOT IN ('exact','approx')"
        "          THEN 1 ELSE 0 END) AS cost_unmatched_tasks,"
        " AVG(t.duration_ms) AS avg_duration_ms"
        " FROM tasks t WHERE " + where +
        (" GROUP BY 1 ORDER BY total DESC, agent ASC" if group_by_agent else "")
    )
    out: List[Dict[str, Any]] = []
    for r in db.query(sql, tuple(args)):
        d = dict(r)
        d["total"] = _int(d.get("total"))
        for k in ("success", "first_pass_tasks", "failed", "blocked", "cancelled",
                  "retried_tasks", "retry_count", "manual_interventions",
                  "cost_unmatched_tasks"):
            d[k] = _int(d.get(k))
        d["cost_usd"] = round(float(d.get("cost_usd") or 0.0), 6)
        avg = d.get("avg_duration_ms")
        d["avg_duration_ms"] = round(float(avg), 1) if avg is not None else None
        total, success = d["total"], d["success"]
        d["final_pass_rate"] = _rate(success, total)
        d["first_pass_rate"] = _rate(d["first_pass_tasks"], total)
        d["auto_retry_rate"] = _rate(d["retried_tasks"], total)
        d["manual_intervention_rate"] = _rate(d["manual_interventions"], total)
        d["avg_cost_per_task_usd"] = (round(d["cost_usd"] / total, 6)
                                      if total else None)
        d["cost_per_success_usd"] = (round(d["cost_usd"] / success, 6)
                                     if success else None)
        out.append(d)
    return out


def _mem_bucket() -> Dict[str, int]:
    return {"calls": 0, "success": 0, "fail": 0, "bad_detail": 0,
            "hit_calls": 0, "zero_hit_calls": 0, "hits_sum": 0,
            "degraded_calls": 0, "duration_ms": 0}


def _mem_finalize(b: Dict[str, int]) -> Dict[str, Any]:
    calls, success = b["calls"], b["success"]
    return {
        "calls": calls, "success": success, "fail": b["fail"],
        "bad_detail": b["bad_detail"],
        "success_rate": _rate(success, calls),
        "hit_calls": b["hit_calls"], "zero_hit_calls": b["zero_hit_calls"],
        "hit_rate": _rate(b["hit_calls"], success),
        "zero_hit_rate": _rate(b["zero_hit_calls"], success),
        "avg_hits": round(b["hits_sum"] / success, 2) if success else None,
        "degraded_calls": b["degraded_calls"],
        "degraded_rate": _rate(b["degraded_calls"], calls),
        "avg_duration_ms": round(b["duration_ms"] / calls, 1) if calls else None,
    }


def _memory_metrics(since: Optional[str], until: Optional[str]) -> Dict[str, Any]:
    where, args = _event_where(since, until)
    try:
        rows = db.query(
            "SELECT id, subject, status, duration_ms, detail FROM profile_events"
            " WHERE source='rest' AND subject IN ('mem.search','mem.context')"
            " AND " + where, tuple(args))
    except Exception:  # noqa: BLE001 — 缺表（裁剪库）按无数据处理并标注
        empty = _mem_finalize(_mem_bucket())
        return {"available": False, "calls": 0, "success": 0, "fail": 0,
                "bad_detail": 0, "success_rate": None, "hit_calls": 0,
                "zero_hit_calls": 0, "hit_rate": None, "zero_hit_rate": None,
                "avg_hits": None, "degraded_calls": 0, "degraded_rate": None,
                "avg_duration_ms": None,
                "by_subject": {"mem.search": dict(empty), "mem.context": dict(empty)}}

    buckets = {"mem.search": _mem_bucket(), "mem.context": _mem_bucket()}
    for r in rows:
        b = buckets.get(r.get("subject"))
        if b is None:
            continue
        detail = _parse_detail(r.get("detail"))
        if detail is None:
            b["bad_detail"] += 1
            continue
        b["calls"] += 1
        b["duration_ms"] += _int(r.get("duration_ms"))
        if str(r.get("status") or "") == "success":
            b["success"] += 1
            cnt = _int(detail.get("count"))
            b["hits_sum"] += cnt
            if cnt > 0:
                b["hit_calls"] += 1
            else:
                b["zero_hit_calls"] += 1
        else:
            b["fail"] += 1
        if detail.get("degraded"):
            b["degraded_calls"] += 1

    by_subject = {k: _mem_finalize(v) for k, v in buckets.items()}
    merged = _mem_bucket()
    for b in buckets.values():
        for k in merged:
            merged[k] += b[k]
    out = _mem_finalize(merged)
    out["available"] = True
    out["by_subject"] = by_subject
    return out


def _plan_review_metrics(since: Optional[str], until: Optional[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"available": True, "total_events": 0, "reviewed": 0,
                           "skipped": 0, "with_issues": 0, "issues_total": 0,
                           "incomplete": 0, "bad_detail": 0, "issue_rate": None,
                           "avg_issues": None, "incomplete_rate": None}
    where, args = _event_where(since, until)
    try:
        rows = db.query(
            "SELECT id, detail FROM profile_events WHERE source='task_plan'"
            " AND status='plan_review' AND " + where, tuple(args))
    except Exception:  # noqa: BLE001
        out["available"] = False
        return out
    for r in rows:
        detail = _parse_detail(r.get("detail"))
        if detail is None:
            out["bad_detail"] += 1
            continue
        out["total_events"] += 1
        if detail.get("skipped"):
            out["skipped"] += 1
            continue
        out["reviewed"] += 1
        n = _int(detail.get("issues_count"))
        if n > 0:
            out["with_issues"] += 1
        out["issues_total"] += n
        if detail.get("ok") is False:
            out["incomplete"] += 1
    reviewed = out["reviewed"]
    out["issue_rate"] = _rate(out["with_issues"], reviewed)
    out["avg_issues"] = round(out["issues_total"] / reviewed, 2) if reviewed else None
    out["incomplete_rate"] = _rate(out["incomplete"], reviewed)
    return out


def collect(since: Optional[str] = None, until: Optional[str] = None,
            run_id: Optional[str] = None) -> Dict[str, Any]:
    """质量指标总入口（只读）。task 窗口用 created_at；events 窗口用 created_at。"""
    where, args = _where(since, until, run_id)
    overall = _task_agg(where, args, group_by_agent=False)
    tasks = dict(overall[0]) if overall else {}
    by_agent = _task_agg(where, args, group_by_agent=True)
    return {
        "ok": True,
        "schema": SCHEMA,
        "filters": {
            "since": since, "until": until, "run_id": run_id,
            "events_scope": "since/until 同时作用于 profile_events；run_id 只作用于 tasks",
        },
        "tasks": tasks,
        "by_agent": by_agent,
        "memory": _memory_metrics(since, until),
        "plan_review": _plan_review_metrics(since, until),
        "definitions": dict(DEFINITIONS),
    }


@router.get("/api/quality/metrics")
async def quality_metrics_api(since: Optional[str] = Query(default=None, max_length=40),
                              until: Optional[str] = Query(default=None, max_length=40),
                              run_id: Optional[str] = Query(default=None, max_length=120)):
    """质量指标（只读）：任务通过率/耗时/重试/人工干预/成本 + 记忆命中质量 + 计划审查问题率。"""
    return collect(since=since, until=until, run_id=run_id)
