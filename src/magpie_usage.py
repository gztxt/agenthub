# -*- coding: utf-8 -*-
"""magpie 用量账本聚合（模型计量 / 成本报表，2026-12-17）。

数据源：`magpie_client.usage_rows()` —— 即 `magpie usage --csv --days N` 的逐调用明细。
magpie 是模型网关与用量账本的唯一真源；本模块只做纯聚合（可 L0 离线测试）：
  * `overview()` 供 `/api/monitor/model-calls/overview`（设置 · 模型计量）
  * `recent()`   供 `/api/monitor/model-calls` 明细
  * `group_summary()` 供 `/api/runlog/cost`（成本聚合）

为什么不读 CCR `usage.sqlite`：CCR 已于 2026-11-17 下线，账本最后更新停在当天，
继续读会静默返回 0（旧模块 `usage_ledger.py` 仅保留作历史归档/兼容测试）。

字段口径：
  * 模型键：优先 `requested_model`（含 provider 前缀），缺失时用 `provider/model`。
  * 成功判据：HTTP 2xx 且非 error；`status` 列是字符串（"200"/"429"/"0"/...）。
  * 总 token：input + output（与历史报表口径一致；cache_read 单列）。
  * 成本：`cost_usd` / `credits` 缺失记 `_cost_missing`（空值不是 0，null_cost 计数）。
"""
from __future__ import annotations

import datetime as _dt
import time
from typing import Any, Dict, List, Optional, Tuple

SOURCE = "magpie_usage"
ATTRIBUTION = "magpie_agent"

_AGENT_ALIAS: Optional[Dict[str, tuple]] = None
_NAME_SUFFIXES = (" cli", " code", " agent")


def _norm_agent(s: str) -> str:
    """把 profile 名 / client 名归一成可比较的短名。"""
    t = (s or "").strip().lower()
    if t.startswith("profile:"):
        t = t[len("profile:"):].strip()
    t = t.split("(", 1)[0].strip()
    for suf in _NAME_SUFFIXES:
        if t.endswith(suf) and len(t) > len(suf):
            t = t[: -len(suf)].strip()
            break
    return " ".join(t.split())


def _agent_alias_map() -> Dict[str, tuple]:
    """`归一短名 → (agent_id, agent_name)`，只收 kind=agent 的画像（不触 /proc）。"""
    global _AGENT_ALIAS
    if _AGENT_ALIAS is not None:
        return _AGENT_ALIAS
    m: Dict[str, tuple] = {}
    try:
        import profiles
        for p in getattr(profiles, "PROFILES", []) or []:
            if (p.get("kind") or "") != "agent":
                continue
            pid = (p.get("id") or "").strip()
            name = (p.get("name") or "").strip() or pid
            if not pid:
                continue
            cands = {_norm_agent(pid), _norm_agent(name)}
            first = _norm_agent(name).split(" ")[0]
            if first:
                cands.add(first)
            for a in cands:
                if a and a not in m:
                    m[a] = (pid, name)
    except Exception as e:  # noqa: BLE001
        print(f"[magpie_usage] agent 别名表构建失败（按未归属处理）：{type(e).__name__}: {e}")
    _AGENT_ALIAS = m
    return m


def agent_of(client: str):
    """magpie `agent` 列 / 历史 CCR client → `(agent_id, agent_name)`；判不出 `(None, None)`。"""
    return _agent_alias_map().get(_norm_agent(client), (None, None))


def attribute_rows(rows) -> list:
    """给按天明细行补 `agent_id` / `agent_name` / `client_raw` / `agent_known`。"""
    for r in rows or []:
        c = (r.get("client") or "").strip()
        aid, aname = agent_of(c)
        r["client_raw"] = c
        r["agent_id"] = aid
        r["agent_name"] = aname or "未归属"
        r["agent_known"] = bool(aid)
    return rows


def _num(row: dict, key: str) -> float:
    v = row.get(key)
    if v is None or v == "":
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _row_ts(row: dict) -> Optional[float]:
    t = row.get("_t")
    if t is not None:
        try:
            return float(t)
        except (TypeError, ValueError):
            pass
    raw = row.get("time")
    if not raw:
        return None
    try:
        d = _dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d.timestamp()
    except ValueError:
        return None


def _raw_status(row: dict) -> str:
    return str(row.get("status") or "").strip()


def _err_flag(row: dict) -> bool:
    e = str(row.get("error") or "").strip().lower()
    return e in ("true", "1", "yes")


def _is_success(row: dict) -> bool:
    st = _raw_status(row)
    if _err_flag(row):
        return False
    return st in ("200", "201", "202", "204", "0", "")


def _model_key(row: dict) -> str:
    req = str(row.get("requested_model") or "").strip()
    if req:
        return req
    model = str(row.get("model") or row.get("served_model") or "").strip()
    prov = str(row.get("provider") or "").strip()
    if model and prov and "/" not in model:
        return f"{prov}/{model}"
    return model or "unknown"


def _provider_of(row: dict, model_key: str) -> str:
    p = str(row.get("provider") or "").strip()
    if p:
        return p
    return model_key.split("/", 1)[0] if "/" in model_key else ""


def _row_agent(row: dict) -> str:
    a = str(row.get("agent") or "").strip()
    return a or "未归属"


def _iso_utc(ts: float) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc)


def overview(rows: List[dict], days: int = 7, now: Optional[float] = None) -> Dict[str, Any]:
    """把 magpie usage 行聚合成前端 `mclRender()` 契约。"""
    days = max(1, int(days))
    now = time.time() if now is None else float(now)
    since = now - days * 86400
    as_of = _dt.datetime.now(tz=_dt.timezone.utc).isoformat()

    total_calls = 0
    total_tokens = 0
    total_cost = 0.0
    total_credits = 0.0
    total_errors = 0
    by_model: Dict[str, Dict[str, Any]] = {}
    by_scene: Dict[str, int] = {}
    by_agent: Dict[str, int] = {}
    daily: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    for r in rows or []:
        ts = _row_ts(r)
        if ts is None or ts < since:
            continue
        agent_raw = _row_agent(r)
        aid, aname = agent_of(agent_raw)
        agent_name = aname or "未归属"
        mk = _model_key(r)
        prov = _provider_of(r, mk)
        tin = int(_num(r, "input_tokens"))
        tout = int(_num(r, "output_tokens"))
        tcache = int(_num(r, "cache_read_tokens"))
        tt = tin + tout
        ms = _num(r, "duration_ms")
        cost = _num(r, "cost_usd")
        credits = _num(r, "credits")
        is_err = not _is_success(r)
        cost_missing = bool(r.get("_cost_missing"))

        total_calls += 1
        total_tokens += tt
        total_cost += cost
        total_credits += credits
        total_errors += 1 if is_err else 0
        by_scene[agent_raw] = by_scene.get(agent_raw, 0) + 1
        by_agent[agent_name] = by_agent.get(agent_name, 0) + 1

        m = by_model.setdefault(mk, {
            "model": mk, "provider": prov, "calls": 0, "total_tokens": 0,
            "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
            "cost_usd": 0.0, "credits": 0.0, "errors": 0, "_ms_total": 0.0,
        })
        m["calls"] += 1
        m["total_tokens"] += tt
        m["input_tokens"] += tin
        m["output_tokens"] += tout
        m["cache_read_tokens"] += tcache
        m["cost_usd"] += cost
        m["credits"] += credits
        m["errors"] += 1 if is_err else 0
        m["_ms_total"] += ms

        date = _iso_utc(ts).strftime("%Y-%m-%d")
        dk = (date, agent_raw, mk)
        d = daily.setdefault(dk, {
            "date": date, "client": agent_raw, "client_raw": agent_raw,
            "agent_id": aid, "agent_name": agent_name, "agent_known": bool(aid),
            "model": mk, "provider": prov, "requests": 0,
            "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "total_tokens": 0,
            "cost_usd": 0.0, "credits": 0.0, "total_ms": 0.0,
            "errors": 0, "null_cost": 0,
        })
        d["requests"] += 1
        d["input_tokens"] += tin
        d["output_tokens"] += tout
        d["cache_read_tokens"] += tcache
        d["cache_write_tokens"] += int(_num(r, "cache_write_tokens"))
        d["total_tokens"] += tt
        d["cost_usd"] += cost
        d["credits"] += credits
        d["total_ms"] += ms
        d["errors"] += 1 if is_err else 0
        d["null_cost"] += 1 if cost_missing else 0

    for m in by_model.values():
        calls = m["calls"]
        m["avg_ms"] = round(m.pop("_ms_total") / calls, 1) if calls else 0.0
    for d in daily.values():
        n = d["requests"]
        d["avg_ms"] = round(d["total_ms"] / n, 1) if n else 0.0
        d["total_ms"] = round(d["total_ms"], 1)

    rows_out = sorted(daily.values(),
                      key=lambda x: (x["date"], x["total_tokens"], x["client"], x["model"]),
                      reverse=True)
    return {
        "window_days": days,
        "total_calls": total_calls,
        "total_tokens": total_tokens,
        "total_errors": total_errors,
        "by_model": sorted(by_model.values(), key=lambda x: -x["total_tokens"]),
        "by_scene": by_scene,
        "by_agent": by_agent,
        "as_of": as_of,
        "source": SOURCE,
        "attribution": ATTRIBUTION,
        "cost_usd": round(total_cost, 6),
        "credits": round(total_credits, 4),
        "rows": rows_out,
        "rows_ok": True,
        "rows_note": None,
    }


def recent(rows: List[dict], limit: int = 50, scene: Optional[str] = None) -> Dict[str, Any]:
    """最近 N 条调用明细（按时间倒序；`scene` 兼容旧参数，匹配 agent 原值/显示名/id）。"""
    items = []
    want = (scene or "").strip().lower()
    for r in rows or []:
        ts = _row_ts(r)
        if ts is None:
            continue
        agent_raw = _row_agent(r)
        aid, aname = agent_of(agent_raw)
        if want:
            cands = {agent_raw.lower(), (aname or "").lower(), (aid or "").lower()}
            if want not in cands:
                continue
        st_ok = _is_success(r)
        mk = _model_key(r)
        items.append({
            "_t": ts,
            "time": str(r.get("time") or ""),
            "scene": agent_raw,
            "client": agent_raw,
            "client_raw": agent_raw,
            "agent_id": aid,
            "agent_name": aname or "未归属",
            "agent_known": bool(aid),
            "model": mk,
            "provider": _provider_of(r, mk),
            "input_tokens": int(_num(r, "input_tokens")),
            "output_tokens": int(_num(r, "output_tokens")),
            "cache_read_tokens": int(_num(r, "cache_read_tokens")),
            "total_tokens": int(_num(r, "input_tokens") + _num(r, "output_tokens")),
            "duration_ms": _num(r, "duration_ms"),
            "ttft_ms": _num(r, "ttft_ms"),
            "cost_usd": _num(r, "cost_usd"),
            "credits": _num(r, "credits"),
            "status": "success" if st_ok else "error",
            "raw_status": _raw_status(r),
            "error": str(r.get("error_message") or r.get("error_type") or ""),
        })
    items.sort(key=lambda x: x["_t"], reverse=True)
    out = []
    for it in items[: max(1, min(int(limit or 50), 500))]:
        it.pop("_t", None)
        out.append(it)
    return {"rows": out, "count": len(out), "source": SOURCE}


_GROUP_ALIASES = {
    "client": "client",
    "model": "model",
    "provider": "provider",
    "credential_id": "credential_id",
}


def _group_val(row: dict, col: str) -> str:
    if col == "client":
        return _row_agent(row)
    if col == "model":
        return _model_key(row)
    if col == "provider":
        return _provider_of(row, _model_key(row)) or "unknown"
    if col == "credential_id":
        return (str(row.get("caller_key_name") or "").strip()
                or str(row.get("provider_account") or "").strip()
                or "(local)")
    return "unknown"


def group_summary(rows: List[dict], group_by: Tuple[str, ...], limit: int = 100,
                  since_ts: Optional[float] = None,
                  until_ts: Optional[float] = None) -> Dict[str, Any]:
    """按 `client/model/provider/credential_id` 聚合（供 runlog cost 端点）。"""
    cols = [_GROUP_ALIASES[c] for c in group_by if c in _GROUP_ALIASES]
    lim = max(1, min(int(limit or 100), 500))
    groups: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    total = {"requests": 0, "input_tokens": 0, "output_tokens": 0,
             "cache_read_tokens": 0, "cache_write_tokens": 0,
             "total_tokens": 0, "cost_usd": 0.0, "null_cost": 0}
    for r in rows or []:
        ts = _row_ts(r)
        if ts is None:
            continue
        if since_ts is not None and ts < since_ts:
            continue
        if until_ts is not None and ts >= until_ts:
            continue
        key = tuple(_group_val(r, c) for c in cols)
        tin = int(_num(r, "input_tokens"))
        tout = int(_num(r, "output_tokens"))
        tt = tin + tout
        cost = _num(r, "cost_usd")
        missing = bool(r.get("_cost_missing"))
        g = groups.setdefault(key, {
            **{c: v for c, v in zip(cols, key)},
            "requests": 0, "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "total_tokens": 0, "cost_usd": 0.0, "avg_ms": 0.0,
            "total_ms": 0.0, "null_cost": 0, "_ms_sum": 0.0,
        })
        g["requests"] += 1
        g["input_tokens"] += tin
        g["output_tokens"] += tout
        g["cache_read_tokens"] += int(_num(r, "cache_read_tokens"))
        g["cache_write_tokens"] += int(_num(r, "cache_write_tokens"))
        g["total_tokens"] += tt
        g["cost_usd"] += cost
        g["total_ms"] += _num(r, "duration_ms")
        g["_ms_sum"] += _num(r, "duration_ms")
        g["null_cost"] += 1 if missing else 0
        total["requests"] += 1
        total["input_tokens"] += tin
        total["output_tokens"] += tout
        total["cache_read_tokens"] += int(_num(r, "cache_read_tokens"))
        total["cache_write_tokens"] += int(_num(r, "cache_write_tokens"))
        total["total_tokens"] += tt
        total["cost_usd"] += cost
        total["null_cost"] += 1 if missing else 0

    out = []
    for g in groups.values():
        n = g["requests"]
        g["avg_ms"] = round(g.pop("_ms_sum") / n, 1) if n else 0.0
        g["total_ms"] = round(g["total_ms"], 1)
        g["cost_usd"] = round(g["cost_usd"], 6)
        out.append(g)
    out.sort(key=lambda x: (-x["total_tokens"], -x["requests"]))
    total["cost_usd"] = round(total["cost_usd"], 6)
    return {
        "ok": True, "mode": "magpie_usage", "source": SOURCE,
        "attribution": ATTRIBUTION, "group_by": cols,
        "rows": out[:lim], "count": min(len(out), lim), "total": total,
        "total_groups": len(out),
    }
