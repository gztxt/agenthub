#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T6-01 统一事件模型（unified event model）。

把分散在 `profile_events` / `task_attempts` / `tasks` / `telemetry_events` /
`asset_audit` 以及流式 `events.py` 的事件，收敛到一张只追加的 `unified_events`
表 + 一套 13 字段规范：

    event_id, trace_id, project_id, run_id, task_id, attempt_id,
    agent_id, event_type, timestamp, duration, status, cost, detail

约束：
  · 只追加（INSERT OR IGNORE），`event_id` 唯一 ⇒ 幂等回填/重放不会翻倍。
  · 缺值留 NULL（如某事件没有 project_id/attempt_id），**不编造**。
  · 写入面（db.log_profile_event / tasks_runner 的 attempt 钩子）是 best-effort：
    统一事件写失败绝不影响业务本身。
  · 验收口径：给定 trace_id，只读 `unified_events` 即可按时间还原任务执行链路。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import db

log = logging.getLogger("agenthub.event_model")

SCHEMA_VERSION = "unified-event/1"

EVENT_FIELDS = (
    "event_id", "trace_id", "project_id", "run_id", "task_id", "attempt_id",
    "agent_id", "event_type", "timestamp", "duration", "status", "cost", "detail",
)

TABLE = "unified_events"

# 与 EVENT_FIELDS 一一对应（seq 是内部自增排序键，不属于规范字段）
_COLS = EVENT_FIELDS

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        s = str(value)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:  # noqa: BLE001
        return None


def _ms_between(start: Any, end: Any) -> Optional[int]:
    a, b = _parse_ts(start), _parse_ts(end)
    if a is None or b is None:
        return None
    return max(0, int((b - a).total_seconds() * 1000))


def _as_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:  # noqa: BLE001
            pass
    return {}


def _num(value: Any, kind):
    if value is None or isinstance(value, bool):
        return None
    try:
        return kind(value)
    except Exception:  # noqa: BLE001
        return None


def new_event_id() -> str:
    return "ev-" + uuid.uuid4().hex


def make_event(event_type: str, **fields) -> dict:
    """构造规范事件（13 字段齐全；缺的填 None，event_id/timestamp 自动补）。"""
    if not event_type or not isinstance(event_type, str):
        raise ValueError("event_type is required")
    detail = fields.get("detail")
    if isinstance(detail, str):
        try:
            parsed = json.loads(detail)
        except Exception:  # noqa: BLE001
            parsed = None
        detail = parsed if isinstance(parsed, dict) else {"value": detail}
    elif detail is not None and not isinstance(detail, dict):
        detail = {"value": detail}
    ev = {
        "event_id": fields.get("event_id") or new_event_id(),
        "trace_id": fields.get("trace_id"),
        "project_id": fields.get("project_id"),
        "run_id": fields.get("run_id"),
        "task_id": fields.get("task_id"),
        "attempt_id": fields.get("attempt_id"),
        "agent_id": fields.get("agent_id"),
        "event_type": event_type,
        "timestamp": fields.get("timestamp") or _now(),
        "duration": _num(fields.get("duration"), int),
        "status": fields.get("status"),
        "cost": _num(fields.get("cost"), float),
        "detail": detail if detail else None,
    }
    return ev


# ── 适配器：各来源行 → 规范事件 ─────────────────────────────────────────

def from_profile_event(row_id: Any, source: str, subject: str, status: str,
                       duration_ms: Optional[int], trace_id: Optional[str] = None,
                       detail: Optional[dict] = None,
                       created_at: Optional[str] = None) -> dict:
    d = _as_dict(detail)
    d.setdefault("source", source)
    if subject is not None:
        d.setdefault("subject", subject)
    agent_id = subject if source == "task_exec" else None
    run_id = d.get("run_id") or trace_id
    return make_event(
        event_type="%s.%s" % (source, status),
        event_id="profile:%s" % row_id,
        trace_id=trace_id,
        project_id=d.get("project_id"),
        run_id=run_id,
        task_id=d.get("task") or d.get("task_id"),
        attempt_id=d.get("attempt_id"),
        agent_id=agent_id,
        timestamp=created_at,
        duration=duration_ms,
        status=status,
        cost=d.get("cost"),
        detail=d,
    )


def from_attempt_row(row: dict, trace_id: Optional[str] = None) -> list:
    """一次 attempt → started /（已结算时）finished 两个事件（确定性 event_id）。"""
    aid = row.get("attempt_id")
    rid = row.get("run_id")
    tid = row.get("task_id")
    if not aid:
        return []
    common = dict(trace_id=trace_id, run_id=rid, task_id=tid, attempt_id=aid,
                  agent_id=row.get("agent_id"), project_id=row.get("project_id"))
    started = make_event(
        event_type="task_attempt.started",
        event_id="attempt:%s:started" % aid,
        timestamp=row.get("started_at") or row.get("created_at") or _now(),
        status="running",
        detail={"model": row.get("model"), "prompt_hash": row.get("prompt_hash")},
        **common,
    )
    out = [started]
    finished_at = row.get("finished_at")
    st = row.get("status")
    if finished_at or (st and st != "running"):
        duration = row.get("duration_ms")
        if duration is None:
            duration = _ms_between(row.get("started_at"), finished_at)
        detail = {
            "model": row.get("model"),
            "tokens": row.get("tokens"),
            "error": row.get("error"),
            "retry_reason": row.get("retry_reason"),
            "execution_result": row.get("execution_result"),
            "verification_result": row.get("verification_result"),
            "artifact_refs": row.get("artifact_refs"),
            "external_run_id": row.get("external_run_id"),
        }
        out.append(make_event(
            event_type="task_attempt.finished",
            event_id="attempt:%s:finished" % aid,
            timestamp=finished_at or row.get("started_at") or _now(),
            duration=duration,
            status=st or "unknown",
            cost=row.get("cost"),
            detail=detail,
            **common,
        ))
    return out


def from_task_row(row: dict) -> list:
    """任务状态快照 → 一条 task.<phase> 事件（一个任务一条，幂等）。"""
    rid, tid = row.get("run_id"), row.get("task_id")
    if not rid or not tid:
        return []
    if row.get("finished_at"):
        phase, ts = "finished", row.get("finished_at")
    elif row.get("started_at"):
        phase, ts = "started", row.get("started_at")
    else:
        phase, ts = "created", row.get("created_at") or _now()
    detail = {k: row.get(k) for k in (
        "goal", "deps", "verify_kind", "model", "verdict", "verify_reason",
        "error", "started_at", "finished_at", "created_at", "updated_at",
    ) if row.get(k) is not None}
    return [make_event(
        event_type="task.%s" % phase,
        event_id="task:%s:%s" % (rid, tid),
        trace_id=row.get("trace_id"),
        project_id=row.get("project_id"),
        run_id=rid, task_id=tid, agent_id=row.get("agent_id"),
        timestamp=ts,
        duration=row.get("duration_ms"),
        status=row.get("status"),
        cost=row.get("cost"),
        detail=detail,
    )]


def from_telemetry_row(row: dict) -> list:
    src, sid, ev = row.get("source"), row.get("session_id"), row.get("event")
    if not ev:
        return []
    payload = _as_dict(row.get("payload"))
    detail = {"source": src, "session_id": sid, "cwd": row.get("cwd"),
              "usage_scope": row.get("usage_scope"), "payload": payload}
    return [make_event(
        event_type="telemetry.%s" % ev,
        event_id="telemetry:%s" % row.get("id"),
        trace_id=row.get("trace_id"),
        project_id=payload.get("project_id"),
        run_id=payload.get("run_id"),
        task_id=payload.get("task_id"),
        agent_id=payload.get("agent_id"),
        timestamp=row.get("created_at"),
        duration=row.get("duration_ms"),
        status=row.get("status"),
        cost=payload.get("cost"),
        detail=detail,
    )]


def from_audit_row(row: dict) -> list:
    if row.get("id") is None:
        return []
    detail = {"asset_type": row.get("asset_type"), "asset_slug": row.get("asset_slug"),
              "actor": row.get("actor"), "detail": _as_dict(row.get("detail")),
              "verdict": row.get("verdict"), "severity": row.get("severity"),
              "confidence": row.get("confidence")}
    return [make_event(
        event_type="audit.%s.%s" % (row.get("asset_type"), row.get("action")),
        event_id="audit:%s" % row.get("id"),
        trace_id=row.get("trace_id"),
        timestamp=row.get("created_at"),
        status=row.get("verdict"),
        detail=detail,
    )]


def from_stream_event(envelope: dict, trace_id: Optional[str] = None,
                      run_id: Optional[str] = None,
                      task_id: Optional[str] = None,
                      project_id: Optional[str] = None) -> Optional[dict]:
    """P3 流式事件信封（events.py：v/seq/ts/sid/turn_id/agent_id/type）→ 规范事件。"""
    if not isinstance(envelope, dict) or not envelope.get("type"):
        return None
    sid = envelope.get("sid") or ""
    detail = {k: v for k, v in envelope.items()
              if k not in ("v", "seq", "ts", "sid", "turn_id", "agent_id", "type")}
    if sid:
        detail.setdefault("sid", sid)
    if envelope.get("turn_id") is not None:
        detail.setdefault("turn_id", envelope.get("turn_id"))
    return make_event(
        event_type="stream.%s" % envelope.get("type"),
        event_id="stream:%s:%s:%s" % (sid, envelope.get("turn_id") or "-",
                                       envelope.get("seq")),
        trace_id=trace_id, project_id=project_id, run_id=run_id, task_id=task_id,
        agent_id=envelope.get("agent_id"),
        timestamp=envelope.get("ts"),
        status=envelope.get("type"),
        detail=detail,
    )


# ── 存储面 ──────────────────────────────────────────────────────────────

def ensure_schema() -> None:
    # DDL 唯一真相源在 db.UNIFIED_EVENTS_DDL（db.SCHEMA 也由它拼入）
    db.execute_script(db.UNIFIED_EVENTS_DDL)


def _to_params(ev: dict) -> tuple:
    detail = ev.get("detail")
    return (
        ev["event_id"], ev.get("trace_id"), ev.get("project_id"), ev.get("run_id"),
        ev.get("task_id"), ev.get("attempt_id"), ev.get("agent_id"),
        ev["event_type"], ev["timestamp"], ev.get("duration"), ev.get("status"),
        ev.get("cost"),
        json.dumps(detail, ensure_ascii=False) if detail else None,
    )


_INSERT_SQL = (
    "INSERT OR IGNORE INTO unified_events(%s) VALUES(%s)"
    % (",".join(_COLS), ",".join("?" * len(_COLS)))
)


def record(event: dict) -> bool:
    """写入单条规范事件；`event_id` 已存在则忽略。返回是否新插入。"""
    return db.execute(_INSERT_SQL, _to_params(event)) > 0


def record_many(events: Iterable[dict]) -> int:
    rows, seen = [], set()
    for ev in events:
        if not ev or ev["event_id"] in seen:
            continue
        seen.add(ev["event_id"])
        rows.append(_to_params(ev))
    if not rows:
        return 0
    before = db.query("SELECT COUNT(*) AS n FROM unified_events")[0]["n"]
    db.executemany(_INSERT_SQL, rows)
    after = db.query("SELECT COUNT(*) AS n FROM unified_events")[0]["n"]
    return int(after) - int(before)


def _row_to_event(row: dict) -> dict:
    detail = _as_dict(row.get("detail"))
    return {
        "event_id": row.get("event_id"),
        "trace_id": row.get("trace_id"),
        "project_id": row.get("project_id"),
        "run_id": row.get("run_id"),
        "task_id": row.get("task_id"),
        "attempt_id": row.get("attempt_id"),
        "agent_id": row.get("agent_id"),
        "event_type": row.get("event_type"),
        "timestamp": row.get("timestamp"),
        "duration": row.get("duration"),
        "status": row.get("status"),
        "cost": row.get("cost"),
        "detail": detail if row.get("detail") else None,
    }


def query(trace_id: Optional[str] = None, *, run_id: Optional[str] = None,
          task_id: Optional[str] = None, attempt_id: Optional[str] = None,
          event_type: Optional[str] = None, since: Optional[str] = None,
          until: Optional[str] = None, limit: int = 1000) -> list:
    """按条件查询规范事件，按 (timestamp, seq) 升序返回（只读 unified_events）。"""
    where, params = [], []
    for col, val in (("trace_id", trace_id), ("run_id", run_id),
                     ("task_id", task_id), ("attempt_id", attempt_id),
                     ("event_type", event_type)):
        if val is not None:
            where.append("%s=?" % col)
            params.append(val)
    if since is not None:
        where.append("timestamp>=?")
        params.append(since)
    if until is not None:
        where.append("timestamp<?")
        params.append(until)
    sql = "SELECT %s FROM unified_events" % ",".join(_COLS)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY timestamp ASC, seq ASC LIMIT ?"
    params.append(max(1, int(limit)))
    return [_row_to_event(r) for r in db.query(sql, tuple(params))]


def timeline(trace_id: str, limit: int = 2000) -> dict:
    """给定 trace_id，只经 `unified_events` 还原完整时间线（T6-02）。

    返回 `{schema, trace_id, count, complete, started_at, ended_at, span_ms,
    by_type, events}`：
      · `events` 按 (timestamp, seq) 升序 —— 即执行轨迹事件序列，元素仍是 13 字段；
      · `complete=False` 仅表示「条数超过 limit 被截断」，不表示成功/失败；
      · 空 trace ⇒ count=0/complete=True/events=[]（如实为空，不编造）。
    """
    events = query(trace_id=trace_id, limit=limit + 1)
    complete = len(events) <= limit
    events = events[:limit]
    by_type: dict = {}
    for e in events:
        t = e.get("event_type") or ""
        by_type[t] = by_type.get(t, 0) + 1
    started_at = events[0]["timestamp"] if events else None
    ended_at = events[-1]["timestamp"] if events else None
    return {
        "schema": SCHEMA_VERSION,
        "trace_id": trace_id,
        "count": len(events),
        "complete": complete,
        "started_at": started_at,
        "ended_at": ended_at,
        "span_ms": _ms_between(started_at, ended_at) if events else None,
        "by_type": by_type,
        "events": events,
    }


# ── 实时桥接（best-effort） ─────────────────────────────────────────────

def record_profile_event(row_id: Any, source: str, subject: str, status: str,
                         duration_ms: Optional[int],
                         trace_id: Optional[str] = None,
                         detail: Optional[dict] = None,
                         created_at: Optional[str] = None) -> bool:
    ev = from_profile_event(row_id, source, subject, status, duration_ms,
                            trace_id=trace_id, detail=detail, created_at=created_at)
    return record(ev)


def sync_attempt(attempt_id: str) -> int:
    """把一次 attempt 的当前状态同步进 unified_events（幂等，重放安全）。"""
    if not attempt_id:
        return 0
    rows = db.query(
        "SELECT a.*, t.trace_id AS task_trace_id FROM task_attempts a"
        " LEFT JOIN tasks t ON t.run_id=a.run_id AND t.task_id=a.task_id"
        " WHERE a.attempt_id=?", (attempt_id,))
    if not rows:
        return 0
    row = dict(rows[0])
    events = from_attempt_row(row, trace_id=row.get("task_trace_id"))
    return record_many(events)


# ── 定向回填（T6-02：按 trace_id 只补该链） ─────────────────────────────

def _audit_has_trace_col() -> bool:
    """存量库的 asset_audit 是否已补 trace_id 列（迁移前没有，按 0 计不抛）。"""
    try:
        cols = {r["name"] for r in db.query("PRAGMA table_info(asset_audit)")}
    except Exception:  # noqa: BLE001
        return False
    return "trace_id" in cols


def _sync_trace_profile(trace_id: str) -> int:
    rows = db.query("SELECT * FROM profile_events WHERE trace_id=? ORDER BY id ASC",
                    (trace_id,))
    return record_many(
        from_profile_event(r["id"], r.get("source"), r.get("subject"), r.get("status"),
                           r.get("duration_ms"), trace_id=r.get("trace_id"),
                           detail=r.get("detail"), created_at=r.get("created_at"))
        for r in rows)


def _sync_trace_attempts(trace_id: str) -> int:
    rows = db.query(
        "SELECT a.*, t.trace_id AS task_trace_id FROM task_attempts a"
        " LEFT JOIN tasks t ON t.run_id=a.run_id AND t.task_id=a.task_id"
        " WHERE t.trace_id=?", (trace_id,))
    events = []
    for r in rows:
        events.extend(from_attempt_row(r, trace_id=r.get("task_trace_id")))
    return record_many(events)


def _sync_trace_tasks(trace_id: str) -> int:
    rows = db.query("SELECT * FROM tasks WHERE trace_id=?", (trace_id,))
    events = []
    for r in rows:
        events.extend(from_task_row(r))
    return record_many(events)


def _sync_trace_telemetry(trace_id: str) -> int:
    rows = db.query("SELECT * FROM telemetry_events WHERE trace_id=? ORDER BY id ASC",
                    (trace_id,))
    events = []
    for r in rows:
        events.extend(from_telemetry_row(r))
    return record_many(events)


def _sync_trace_audit(trace_id: str) -> int:
    if not _audit_has_trace_col():
        return 0
    rows = db.query("SELECT * FROM asset_audit WHERE trace_id=? ORDER BY id ASC",
                    (trace_id,))
    events = []
    for r in rows:
        events.extend(from_audit_row(r))
    return record_many(events)


_TRACE_SYNCS = (
    ("profile", _sync_trace_profile),
    ("attempts", _sync_trace_attempts),
    ("tasks", _sync_trace_tasks),
    ("telemetry", _sync_trace_telemetry),
    ("audit", _sync_trace_audit),
)


def sync_trace(trace_id: str) -> dict:
    """定向回填：只拉该 trace_id 在源表里的行 → 规范事件 → unified_events。

    与 `ingest()`（全表回填）互补：读路径按需补齐单条链，幂等（event_id 确定）；
    缺表/缺列/空 trace 的源按 0 计，不抛、不编造。
    """
    if not trace_id or not isinstance(trace_id, str):
        return {}
    out = {}
    for name, fn in _TRACE_SYNCS:
        try:
            out[name] = fn(trace_id)
        except Exception as e:  # noqa: BLE001
            log.debug("[event_model] sync_trace %s skipped: %s: %s",
                      name, type(e).__name__, e)
            out[name] = 0
    return out


# ── 存量回填（幂等） ────────────────────────────────────────────────────

def _ingest_profile() -> int:
    rows = db.query("SELECT * FROM profile_events ORDER BY id ASC")
    return record_many(
        from_profile_event(r["id"], r.get("source"), r.get("subject"), r.get("status"),
                           r.get("duration_ms"), trace_id=r.get("trace_id"),
                           detail=r.get("detail"), created_at=r.get("created_at"))
        for r in rows)


def _ingest_attempts() -> int:
    rows = db.query(
        "SELECT a.*, t.trace_id AS task_trace_id FROM task_attempts a"
        " LEFT JOIN tasks t ON t.run_id=a.run_id AND t.task_id=a.task_id")
    events = []
    for r in rows:
        events.extend(from_attempt_row(r, trace_id=r.get("task_trace_id")))
    return record_many(events)


def _ingest_tasks() -> int:
    rows = db.query("SELECT * FROM tasks")
    events = []
    for r in rows:
        events.extend(from_task_row(r))
    return record_many(events)


def _ingest_telemetry() -> int:
    rows = db.query("SELECT * FROM telemetry_events ORDER BY id ASC")
    events = []
    for r in rows:
        events.extend(from_telemetry_row(r))
    return record_many(events)


def _ingest_audit() -> int:
    rows = db.query("SELECT * FROM asset_audit ORDER BY id ASC")
    events = []
    for r in rows:
        events.extend(from_audit_row(r))
    return record_many(events)


_INGESTORS = (
    ("profile", _ingest_profile),
    ("attempts", _ingest_attempts),
    ("tasks", _ingest_tasks),
    ("telemetry", _ingest_telemetry),
    ("audit", _ingest_audit),
)


def ingest(sources: Optional[Iterable[str]] = None) -> dict:
    """把既有表里的历史事件回填进 unified_events；重复执行新增数为 0。"""
    wanted = set(sources) if sources is not None else None
    out = {}
    for name, fn in _INGESTORS:
        if wanted is not None and name not in wanted:
            continue
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001 — 缺表（旧库/裁剪库）不算致命
            log.debug("[event_model] ingest %s skipped: %s: %s",
                      name, type(e).__name__, e)
            out[name] = 0
    return out
