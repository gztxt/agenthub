#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T6-05 自动告警（只读检测 + 每条可查原因，2026-12-21）。

10 条规则（`RULES`），全部只读本地 SQLite / 进程内健康快照，不改任何状态：

  | id | 含义 | 触发判据 |
  |---|---|---|
  | task_stalled              | 无进展任务       | running/verifying 且 COALESCE(heartbeat_at, updated_at, started_at, created_at) 早于 ALERT_STALL_MIN 分钟 |
  | agent_repeated_failure    | agent 反复失败   | 窗口 ALERT_AGENT_FAIL_WINDOW_H 小时内同一 agent 的 failed 任务数 >= ALERT_AGENT_FAIL_N |
  | memory_backend_unavailable| 记忆后端不可用   | /health.memory_backend.state ∈ (degraded, down) 或 (ok 且 stale) |
  | db_locked                 | DB 锁            | 写锁探测 `BEGIN IMMEDIATE` 遇 locked/busy |
  | task_backlog              | 积压             | status='pending' 任务数 > ALERT_BACKLOG_MAX |
  | authz_anomaly             | authz 异常       | /health.authz.state ∈ (degraded, insufficient) |
  | budget_exceeded           | 预算超支         | spent_tokens > budget_tokens（>0）或 spent_ms > budget_ms（>0）的任务存在 |
  | backup_failed             | 备份失败         | backup_state.json status=failed，或最近成功时间超过 ALERT_BACKUP_MAX_H 小时 |
  | version_drift             | 运行版本≠git HEAD| /health 的 running_matches_head=false 或 code_stale=true 或 needs_restart=true |
  | model_health_degraded     | 模型健康异常     | /health.model_health.verdict=degraded（在册缺失 / 调不通 / L4 被拒，逐层给原因） |

设计纪律：
  · **每条规则无论是否触发都返回 reason + details**（"没告警"也要说清为什么，例如
    「无超过 30 分钟无进展任务」「无备份状态证据（未知，不判失败）」）；
  · 分母/证据缺失时给 `未评估：…`，**不伪装成正常**，也不乱报；
  · `evaluate(signals)` 是纯函数（输入=信号快照），L0 可逐条红绿对照；
  · `collect(...)` 负责采集真实信号（DB SQL + 写锁探测 + /health 快照 + 备份状态文件）；
  · `GET /api/alerts` 只读返回全部 10 条规则结果；main 注册 health provider 后复用
    `/health` 同口径快照（memory_backend / authz / 自证字段），未注册时用轻量默认快照。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Request

router = APIRouter()

SCHEMA = "alerts/1"

_HEALTH_PROVIDER: Optional[Callable[[Any], Dict[str, Any]]] = None


def set_health_provider(fn: Optional[Callable[[Any], Dict[str, Any]]]) -> None:
    """main 注册 /health 同口径快照提供方（签名 (request) -> dict）。"""
    global _HEALTH_PROVIDER
    _HEALTH_PROVIDER = fn


def _now_dt(value: Any = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        s = str(value)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return datetime.now(timezone.utc)


def default_thresholds(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ov = overrides or {}
    def _f(key: str, env_key: str, default: float) -> float:
        v = ov.get(key)
        if v is None:
            v = os.getenv(env_key, str(default))
        try:
            return float(v)
        except (TypeError, ValueError):
            return float(default)
    def _i(key: str, env_key: str, default: int) -> int:
        return int(_f(key, env_key, default))
    return {
        "stall_min": _f("stall_min", "ALERT_STALL_MIN", 30),
        "agent_fail_n": _i("agent_fail_n", "ALERT_AGENT_FAIL_N", 3),
        "agent_fail_window_h": _f("agent_fail_window_h", "ALERT_AGENT_FAIL_WINDOW_H", 24),
        "backlog_max": _i("backlog_max", "ALERT_BACKLOG_MAX", 20),
        "backup_max_h": _f("backup_max_h", "ALERT_BACKUP_MAX_H", 48),
    }


# ── 采集（真实信号） ──────────────────────────────────────────────────────

def _last_seen_expr() -> str:
    """任务最近进展时刻：优先 heartbeat_at（旧库/未补列时自动退回 updated_at/started_at/created_at）。"""
    try:
        import db
        cols = {r["name"] for r in db.query("PRAGMA table_info(tasks)")}
    except Exception:  # noqa: BLE001
        cols = set()
    parts = []
    if "heartbeat_at" in cols:
        parts.append("NULLIF(heartbeat_at,'')")
    parts += ["NULLIF(updated_at,'')", "NULLIF(started_at,'')", "created_at"]
    return "COALESCE(" + ", ".join(parts) + ")"


def _collect_db_signals(now_dt: datetime, cfg: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"available": True}
    try:
        import db
        last_seen = _last_seen_expr()
        cutoff_stall = (now_dt - timedelta(minutes=cfg["stall_min"])).isoformat()
        rows = db.query(
            "SELECT run_id, task_id, agent_id, status, " + last_seen + " AS last_seen"
            " FROM tasks WHERE status IN ('running','verifying')"
            " AND " + last_seen + " < ? ORDER BY last_seen ASC LIMIT 10",
            (cutoff_stall,))
        tot = db.query(
            "SELECT COUNT(*) AS n FROM tasks WHERE status IN ('running','verifying')"
            " AND " + last_seen + " < ?", (cutoff_stall,))[0]["n"]
        out["stalled"] = [dict(r) for r in rows]
        out["stalled_total"] = int(tot or 0)

        cutoff_fail = (now_dt - timedelta(hours=cfg["agent_fail_window_h"])).isoformat()
        rows = db.query(
            "SELECT COALESCE(NULLIF(agent_id,''),'(未指定)') AS agent,"
            " COUNT(*) AS n, MAX(COALESCE(updated_at, created_at)) AS last_at"
            " FROM tasks WHERE status='failed' AND COALESCE(updated_at, created_at) >= ?"
            " GROUP BY 1 HAVING COUNT(*) >= ? ORDER BY n DESC, agent ASC",
            (cutoff_fail, int(cfg["agent_fail_n"])))
        out["agent_fail"] = [dict(r) for r in rows]

        pr = db.query(
            "SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM tasks"
            " WHERE status='pending'")[0]
        out["backlog"] = {"pending": int(pr["n"] or 0),
                          "oldest_created_at": pr["oldest"]}

        cond = ("((COALESCE(budget_tokens,0)>0 AND COALESCE(spent_tokens,0)>budget_tokens)"
                " OR (COALESCE(budget_ms,0)>0 AND COALESCE(spent_ms,0)>budget_ms))")
        rows = db.query(
            "SELECT run_id, task_id, agent_id, budget_tokens, spent_tokens,"
            " budget_ms, spent_ms FROM tasks WHERE " + cond +
            " ORDER BY COALESCE(updated_at, created_at) DESC LIMIT 10")
        tot = db.query("SELECT COUNT(*) AS n FROM tasks WHERE " + cond)[0]["n"]
        out["budget_exceeded"] = [dict(r) for r in rows]
        out["budget_exceeded_total"] = int(tot or 0)
    except Exception as e:  # noqa: BLE001 — DB 读不到：标注不可用，由规则写明未评估
        out = {"available": False, "error": "%s: %s" % (type(e).__name__, str(e)[:160])}
    return out


def _probe_db_lock() -> Dict[str, Any]:
    """写锁探测：在既有连接上短暂 `BEGIN IMMEDIATE` → ROLLBACK（busy_timeout 200ms）。"""
    try:
        import db
        conn = getattr(db, "_conn", None)
        if conn is None:
            return {"locked": None, "note": "db_not_open"}
        lock = getattr(db, "_lock", None)

        def _do() -> Dict[str, Any]:
            prev = None
            try:
                prev = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            except Exception:  # noqa: BLE001
                pass
            try:
                conn.execute("PRAGMA busy_timeout=200")
                t0 = time.monotonic()
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
                return {"locked": False, "ms": round((time.monotonic() - t0) * 1000, 2)}
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                locked = ("locked" in msg.lower()) or ("busy" in msg.lower())
                return {"locked": bool(locked),
                        "error": "%s: %s" % (type(e).__name__, msg[:160])}
            finally:
                if prev is not None:
                    try:
                        conn.execute("PRAGMA busy_timeout=%d" % int(prev))
                    except Exception:  # noqa: BLE001
                        pass

        if lock is not None:
            with lock:
                return _do()
        return _do()
    except Exception as e:  # noqa: BLE001
        return {"locked": None, "error": "%s: %s" % (type(e).__name__, str(e)[:120])}


def backup_state_path() -> Path:
    env_p = os.getenv("ALERT_BACKUP_STATE")
    if env_p:
        return Path(env_p)
    dd = os.getenv("DATA_DIR")
    if dd:
        return Path(dd) / "backup_state.json"
    try:
        import config
        return Path(config.data_dir) / "backup_state.json"
    except Exception:  # noqa: BLE001
        return Path(".") / "backup_state.json"


def _read_backup_state() -> Dict[str, Any]:
    p = backup_state_path()
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {"status": "unknown"}
    except Exception as e:  # noqa: BLE001
        return {"status": "unknown", "error": "读取失败 %s: %s" % (type(e).__name__, str(e)[:120])}


def _default_health() -> Dict[str, Any]:
    """轻量 /health 快照（main 未注册 provider 时用）：只取告警需要的三块。"""
    out: Dict[str, Any] = {}
    try:
        import selfattest
        snap = selfattest.snapshot(probe_dirty=False)
        if isinstance(snap, dict):
            out.update(snap)
    except Exception as e:  # noqa: BLE001
        out["_selfattest_error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
    try:
        import tdai_client
        out["memory_backend"] = tdai_client.backend_status()
    except Exception as e:  # noqa: BLE001
        out["_memory_backend_error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
    try:
        import writeauth
        errs = writeauth.enforce_error_count()
        n = int(errs or 0)
        out["authz"] = {
            "state": "ok" if n == 0 else "degraded",
            "unscoped": None,
            "enforce_errors": n,
            "reason": ("enforce 判定异常 %d 次" % n) if n else None,
        }
    except Exception as e:  # noqa: BLE001
        out["authz"] = {"state": "insufficient", "unscoped": None,
                        "enforce_errors": 0,
                        "reason": "authz 错误计数不可读：%s" % type(e).__name__}
    return out


# ── 10 条规则（纯函数：signals → (triggered, reason, details)） ────────────

def _db_of(sig: Dict[str, Any]) -> Dict[str, Any]:
    d = sig.get("db")
    if not isinstance(d, dict) or not d.get("available", False):
        return {}
    return d


def _r_stalled(sig, cfg):
    d = _db_of(sig)
    if not d:
        return False, "未评估：DB 信号不可用（%s）" % ((sig.get("db") or {}).get("error") or "unknown"), {}
    n = int(d.get("stalled_total") or 0)
    det = {"count": n, "threshold_min": cfg["stall_min"], "sample": (d.get("stalled") or [])[:5]}
    if n > 0:
        return True, "%d 个 running/verifying 任务超过 %g 分钟无进展（无心跳/更新）" % (n, cfg["stall_min"]), det
    return False, "无超过 %g 分钟无进展的 running/verifying 任务" % cfg["stall_min"], det


def _r_agent_fail(sig, cfg):
    d = _db_of(sig)
    if not d:
        return False, "未评估：DB 信号不可用", {}
    rows = [dict(r) for r in (d.get("agent_fail") or [])]
    det = {"agents": rows, "threshold_n": cfg["agent_fail_n"],
           "window_h": cfg["agent_fail_window_h"]}
    if rows:
        who = "、".join("%s(%d)" % (r.get("agent"), int(r.get("n") or 0)) for r in rows[:5])
        return True, ("近 %g 小时内失败任务数 >= %d 的 agent：%s"
                      % (cfg["agent_fail_window_h"], cfg["agent_fail_n"], who)), det
    return False, "无 agent 在近 %g 小时内失败 >= %d 次" % (
        cfg["agent_fail_window_h"], cfg["agent_fail_n"]), det


def _r_memory(sig, cfg):
    h = sig.get("health") or {}
    mb = h.get("memory_backend")
    if not isinstance(mb, dict):
        return False, "未评估：缺少 health.memory_backend", {}
    state = str(mb.get("state") or "").lower()
    stale = bool(mb.get("stale"))
    det = {"state": state, "stale": stale, "age_s": mb.get("age_s"),
           "error": mb.get("error"), "reason": mb.get("reason")}
    if state == "ok" and not stale:
        return False, "记忆后端 state=ok（age=%ss）" % mb.get("age_s"), det
    if state == "unknown":
        return False, "记忆后端尚未完成首探（state=unknown，不判不可用）", det
    if state == "ok" and stale:
        return True, "记忆后端探针结果已过期（state=ok 但 stale=true，age=%ss）" % mb.get("age_s"), det
    why = mb.get("error") or mb.get("reason") or ""
    return True, "记忆后端不可用：state=%s%s" % (state or "?", ("；%s" % why) if why else ""), det


def _r_db_lock(sig, cfg):
    lk = sig.get("db_lock") or {}
    if lk.get("locked") is True:
        return True, "SQLite 写锁探测失败：%s" % (lk.get("error") or "database is locked"), dict(lk)
    if lk.get("locked") is False:
        return False, "SQLite 写锁探测正常（%sms）" % lk.get("ms"), dict(lk)
    return False, "未评估：DB 写锁探测不可用（%s）" % (lk.get("note") or lk.get("error") or "unknown"), dict(lk)


def _r_backlog(sig, cfg):
    d = _db_of(sig)
    if not d:
        return False, "未评估：DB 信号不可用", {}
    b = d.get("backlog") or {}
    n = int(b.get("pending") or 0)
    det = {"pending": n, "threshold_max": cfg["backlog_max"],
           "oldest_created_at": b.get("oldest_created_at")}
    if n > cfg["backlog_max"]:
        return True, "pending 积压 %d 个任务，超过阈值 %d" % (n, cfg["backlog_max"]), det
    return False, "pending 任务 %d 个（阈值 %d）" % (n, cfg["backlog_max"]), det


def _r_authz(sig, cfg):
    h = sig.get("health") or {}
    az = h.get("authz")
    if not isinstance(az, dict):
        return False, "未评估：缺少 health.authz", {}
    state = str(az.get("state") or "").lower()
    det = {"state": state, "unscoped": az.get("unscoped"),
           "enforce_errors": az.get("enforce_errors"), "reason": az.get("reason")}
    if state == "degraded":
        return True, "authz 降级：%s" % (az.get("reason") or "未声明写端点或 enforce 异常 >0"), det
    if state == "insufficient":
        return True, "authz 自检数据不足：%s" % (az.get("reason") or "缺数据不默认 ok"), det
    return False, "authz 自检 ok（未声明写端点 0、enforce 异常 0）", det


def _r_budget(sig, cfg):
    d = _db_of(sig)
    if not d:
        return False, "未评估：DB 信号不可用", {}
    n = int(d.get("budget_exceeded_total") or 0)
    det = {"count": n, "sample": (d.get("budget_exceeded") or [])[:5]}
    if n > 0:
        return True, "%d 个任务超出预算（tokens 或耗时）" % n, det
    return False, "无任务超出预算（tokens/耗时）", det


def _r_backup(sig, cfg):
    bk = sig.get("backup")
    if not isinstance(bk, dict) or not bk:
        return False, "无备份状态证据（未知，不判失败）", {}
    st = str(bk.get("status") or "").lower()
    if st == "failed":
        return True, "最近一次备份失败：%s" % (bk.get("error") or "unknown"), {"backup": bk}
    if st == "ok":
        age_h = None
        at = bk.get("at")
        if at:
            now_dt = _now_dt(sig.get("now"))
            try:
                age_h = round((now_dt - _now_dt(at)).total_seconds() / 3600.0, 2)
            except Exception:  # noqa: BLE001
                age_h = None
        det = {"at": at, "age_h": age_h, "threshold_h": cfg["backup_max_h"],
               "dest": bk.get("dest")}
        if age_h is not None and age_h > cfg["backup_max_h"]:
            return True, "备份已过期 %.2f 小时（阈值 %g 小时）" % (age_h, cfg["backup_max_h"]), det
        return False, "最近备份成功（at=%s）" % at, det
    return False, "备份状态无法识别：%r" % (st or bk,), {"backup": bk}


def _r_version(sig, cfg):
    h = sig.get("health") or {}
    keys = ("running_matches_head", "code_stale", "needs_restart")
    if not any(k in h for k in keys):
        return False, "未评估：缺少 /health 自证字段（running_matches_head/code_stale/needs_restart）", {}
    rmh = h.get("running_matches_head")
    cs = h.get("code_stale")
    nr = h.get("needs_restart")
    det = {"running_matches_head": rmh, "code_stale": cs, "needs_restart": nr,
           "git_sha_boot": h.get("git_sha_boot"), "git_sha_now": h.get("git_sha_now"),
           "code_stale_reason": h.get("code_stale_reason"),
           "version": h.get("version")}
    if (rmh is False) or bool(cs) or bool(nr):
        return True, ("运行代码与 git HEAD 不一致（running_matches_head=%s, code_stale=%s,"
                      " needs_restart=%s）%s"
                      % (rmh, cs, nr,
                         ("；" + str(h.get("code_stale_reason"))) if h.get("code_stale_reason") else "")), det
    return False, "运行代码与 git HEAD 一致（running_matches_head=%s）" % rmh, det


def _r_model_health(sig, cfg):
    """模型健康（watch × canary × L4）：把 /health.model_health.problems 转成一条可查原因的告警。

    为什么合成一条而不是每个模型一条：canary 一轮可能有近 20 个模型同时红（额度/鉴权），
    逐条会刷屏；这里按层汇总计数 + 前 5 条明细进 details，完整清单仍在
    /health.model_health.problems。severity 固定 warning：模型不可用不等于 hub 坏了
    （同 memory_backend 与 version_drift 的分级口径）。
    """
    h = sig.get("health") or {}
    mh = h.get("model_health")
    if not isinstance(mh, dict):
        return False, "未评估：缺少 health.model_health（/health 未提供或进程版本过旧）", {}
    verdict = str(mh.get("verdict") or "unknown").lower()
    probs = [p for p in (mh.get("problems") or []) if isinstance(p, dict)]
    layers = mh.get("layers") or {}
    counts = mh.get("counts") or {}
    by = {"registry": [], "canary": [], "l4": []}
    for p in probs:
        by.setdefault(str(p.get("layer") or "?"), []).append({
            "model": p.get("model"), "agent": p.get("agent"),
            "detail": str(p.get("detail") or "")[:120]})
    det = {"verdict": verdict, "layers": layers, "counts": counts,
           "registry_missing": by["registry"][:5],
           "canary_failed": by["canary"][:5],
           "l4_rejected": by["l4"][:5],
           "problems_total": len(probs)}
    if verdict == "unknown":
        return False, "未评估：watch / canary / L4 三层都没有可用信号", det
    if not probs:
        return False, ("模型健康无异常（registry=%s / canary=%s / l4=%s）"
                       % (layers.get("registry"), layers.get("canary"), layers.get("l4"))), det
    segs = []
    if by["registry"]:
        segs.append("在册缺失 %d 个（%s）" % (
            len(by["registry"]), "、".join(str(x["model"]) for x in by["registry"][:3])))
    if by["canary"]:
        segs.append("调不通 %d 个（%s）" % (
            len(by["canary"]), "、".join(str(x["model"]) for x in by["canary"][:3])))
    if by["l4"]:
        segs.append("L4 被拒 %d 个 agent（%s）" % (
            len(by["l4"]), "、".join(str(x.get("agent")) for x in by["l4"][:3])))
    return True, ("模型健康异常：" + "；".join(segs)
                  + "。明细见 /health.model_health.problems（canary TTL 24h，可 HUB_MODEL_CANARY=0 关）"), det


RULES = (
    ("task_stalled", "无进展任务", "warning", _r_stalled),
    ("agent_repeated_failure", "agent 反复失败", "warning", _r_agent_fail),
    ("memory_backend_unavailable", "记忆后端不可用", "critical", _r_memory),
    ("db_locked", "DB 锁", "critical", _r_db_lock),
    ("task_backlog", "任务积压", "warning", _r_backlog),
    ("authz_anomaly", "authz 异常", "warning", _r_authz),
    ("budget_exceeded", "预算超支", "warning", _r_budget),
    ("backup_failed", "备份失败", "critical", _r_backup),
    ("version_drift", "运行版本≠git HEAD", "warning", _r_version),
    ("model_health_degraded", "模型健康异常", "warning", _r_model_health),
)


def evaluate(signals: Dict[str, Any],
             thresholds: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """纯函数：信号快照 → 10 条规则结果（每条都有 triggered/reason/details）。"""
    cfg = default_thresholds(thresholds)
    alerts: List[Dict[str, Any]] = []
    for rid, title, sev, fn in RULES:
        try:
            trig, reason, details = fn(signals or {}, cfg)
        except Exception as e:  # noqa: BLE001 — 单条规则异常不得带倒整份告警
            trig, reason, details = False, "规则执行异常：%s: %s" % (type(e).__name__, str(e)[:120]), {}
        alerts.append({"id": rid, "title": title, "severity": sev,
                       "triggered": bool(trig), "reason": reason, "details": details})
    active = [a["id"] for a in alerts if a["triggered"]]
    return {
        "ok": True,
        "schema": SCHEMA,
        "checked_at": _now_dt((signals or {}).get("now")).isoformat(),
        "thresholds": cfg,
        "active_count": len(active),
        "active": active,
        "alerts": alerts,
    }


def collect(health: Optional[Dict[str, Any]] = None, *, now: Any = None,
            backup: Optional[Dict[str, Any]] = None,
            db_lock: Optional[Dict[str, Any]] = None,
            thresholds: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """采集真实信号并评估（health/backup/db_lock 可注入以便测试）。"""
    cfg = default_thresholds(thresholds)
    now_dt = _now_dt(now)
    sig = {
        "now": now_dt.isoformat(),
        "health": health if isinstance(health, dict) else _default_health(),
        "db": _collect_db_signals(now_dt, cfg),
        "db_lock": db_lock if isinstance(db_lock, dict) else _probe_db_lock(),
        "backup": backup if isinstance(backup, dict) else _read_backup_state(),
    }
    return evaluate(sig, thresholds)


@router.get("/api/alerts")
async def alerts_api(request: Request):
    """自动告警（只读）：返回 10 条规则是否触发、原因与证据；不修改任何状态。"""
    health = None
    if _HEALTH_PROVIDER is not None:
        try:
            health = await asyncio.to_thread(_HEALTH_PROVIDER, request)
        except Exception:  # noqa: BLE001 — /health 快照取不到时退回轻量默认快照
            health = None
    return await asyncio.to_thread(collect, health)
