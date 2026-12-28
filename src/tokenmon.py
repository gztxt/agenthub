# -*- coding: utf-8 -*-
"""Token 监控（token-monitor 只读桥）：把 Javis603/token-monitor 的用量数据接进 hub。

【为什么是"桥"而不是"再写一份监测"】
`token-monitor` 是本地优先的桌面应用（57+ AI 编码工具的 token/成本/限额，
Electron + Node Hub + Cloudflare Worker），它的价值在**采集面**（直接读各家本地
会话文件/数据库）。hub 自己重算一份必然与它口径漂移，所以这里只做两件事：
  ① 读它已经产出的数据；② 用 hub 的页面/权限体系呈现。

【两种数据源，都只读】
- 导出文件：桌面版 Settings → Collection → Data export 自动写出的
  `token-monitor-export.json`（snapshot/daily/monthly）。默认目录
  `data/token-monitor/`，可用 `AH_TOKENMON_EXPORT_DIR` 覆盖。
- Hub API：自建 Node Hub / Cloudflare Worker 的 `GET /api/stats`、`GET /api/history`，
  用 `AH_TOKENMON_HUB_URL` + `AH_TOKENMON_HUB_SECRET` 启用（Bearer 头，不发 URL 参数）。

【口径】
- Hub 在线 ⇒ 以 Hub 为准（多设备聚合 + 限额），导出文件补每日趋势；两者皆无 ⇒
  `configured=false` + 空态，不把"没接入"读成"零用量"。
- 本模块没有任何写 token-monitor 的代码；出站只发 GET，且过 `outbound` 准入
  （允许内网——自建 Hub 常在本机/局域网，元数据端点仍拒）。
- 隐私：Hub 记录里的 accountKey / 邮箱 / 设备名等身份字段**一律不返回**，
  只留 provider / 窗口 / 百分比 / 重置时间。

【页面】系统菜单「Token 监控」子菜单（`#page-tokenmon` + `26-tokenmon.js`）。
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Query

import outbound
from config import config

log = logging.getLogger("agenthub.tokenmon")
#: 与 borrow 同写法：路由表不用 prefix（authz 闸门按装饰器字面量对账）。
router = APIRouter(tags=["tokenmon"])

SCHEMA = "tokenmon/1"
DEFAULT_EXPORT_DIRNAME = "token-monitor"
EXPORT_FILE = "token-monitor-export.json"
CACHE_TTL = 60.0
MAX_DAILY = 370
#: 实测 clientModels 累计 247 个 agent×model 对；200 会截断 47 对（约 128 万 tokens，
#: 导致 agents 与 tools 同源总量对不上）。放宽到 400 留余量，同时仍保硬上限。
MAX_ROWS = 400
MAX_LIMITS = 40
_PERIOD_KEYS = ("today", "week", "month", "allTime")
HUB_TIMEOUT = 6.0
MAX_BODY = 4 * 1024 * 1024


def _num(v: Any) -> float:
    """容错取数：坏值不装成好值，但也不让整页崩 —— 归零并在调用侧按来源标注。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    if f != f or f in (float("inf"), float("-inf")):
        return 0.0
    return f


def export_dir() -> Path:
    raw = (os.getenv("AH_TOKENMON_EXPORT_DIR") or "").strip()
    if raw:
        p = Path(raw).expanduser()
    else:
        p = Path(config.data_dir) / DEFAULT_EXPORT_DIRNAME
    try:
        return p.resolve()
    except OSError:
        return p


def hub_conf() -> Tuple[str, str]:
    url = (os.getenv("AH_TOKENMON_HUB_URL") or "").strip().rstrip("/")
    secret = (os.getenv("AH_TOKENMON_HUB_SECRET") or "").strip()
    return url, secret


def _period(p: Any) -> Dict[str, float]:
    p = p if isinstance(p, dict) else {}
    tokens = p.get("totalTokens", p.get("tokens", p.get("total_tokens", 0)))
    cost = p.get("costUsd", p.get("cost", p.get("cost_usd", 0)))
    return {"tokens": _num(tokens), "cost": _num(cost)}


def _period_maps(periods: Dict[str, Any]) -> List[Tuple[str, dict]]:
    """只取四个合法时段，忽略 clientModels / _daily 等非时段键。"""
    return [(k, periods[k]) for k in _PERIOD_KEYS if isinstance(periods.get(k), dict)]


def _rows_from_periods(periods: Dict[str, dict], field: str) -> List[Dict[str, Any]]:
    """把 today/week/month/allTime 各张 {name: tokens} 表折成行（单遍，不重复计）。"""
    rows: Dict[str, Dict[str, Any]] = {}
    for key, p in _period_maps(periods):
        m = p.get(field)
        if not isinstance(m, dict):
            continue
        for name, val in m.items():
            row = rows.setdefault(str(name), {"name": str(name),
                                              **{k: 0.0 for k in _PERIOD_KEYS},
                                              **{"cost_" + k: 0.0 for k in _PERIOD_KEYS}})
            row[key] = _num(val)
    return list(rows.values())


def _attach_costs(rows: List[Dict[str, Any]], periods: Dict[str, dict], field: str) -> None:
    by = {r["name"]: r for r in rows}
    for key, p in _period_maps(periods):
        m = p.get(field)
        if not isinstance(m, dict):
            continue
        for name, val in m.items():
            row = by.get(str(name))
            if row is None:
                row = {"name": str(name), **{k: 0.0 for k in _PERIOD_KEYS},
                       **{"cost_" + k: 0.0 for k in _PERIOD_KEYS}}
                rows.append(row)
                by[str(name)] = row
            row["cost_" + key] = _num(val)


def _sorted(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按当前累计降序排名，并保留截断标记供前端按 totals 算份额。"""
    out = sorted(rows, key=lambda r: (-r["allTime"], -r["today"], r["name"]))
    if len(out) > MAX_ROWS:
        out = out[:MAX_ROWS]
        for r in out:
            r["truncated"] = True
    return out


def _last_7_dates(daily: List[Dict[str, Any]]) -> set:
    """按每日历史最后一天往前取 7 个自然日（含最后一天；稀疏日期不拉长窗口）。"""
    dates = sorted({r["date"] for r in daily if r.get("date")})
    if not dates:
        return set()
    try:
        end = datetime.strptime(dates[-1][:10], "%Y-%m-%d").date()
    except ValueError:
        return set(dates[-7:])
    start = end - timedelta(days=6)
    out = set()
    for d in dates:
        try:
            dt = datetime.strptime(d[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        if start <= dt <= end:
            out.add(d)
    return out or set(dates[-1:])


def aggregate_magpie_overview(ov: Dict[str, Any], days: int = 30) -> Dict[str, Any]:
    """纯函数：magpie_usage.overview() → Token 监控看板的 magpie 分块（保持独立口径）。

    token-monitor 的 totalTokens 含 cacheRead；magpie 账本的 total_tokens = input+output，
    cache_read 单列 —— 两者**不可相加**，所以独立成 `magpie` 字段并列展示。
    单遍累加：先按 `days` 截日期窗，再累加 daily / by_agent / by_model，杜绝重复计数。
    """
    ov = ov if isinstance(ov, dict) else {}
    rows = [r for r in (ov.get("rows") if isinstance(ov.get("rows"), list) else [])
            if isinstance(r, dict) and r.get("date")]
    all_dates = sorted({str(r["date"]) for r in rows})
    days = max(1, int(days))
    keep = set(all_dates[-days:])
    today_key = all_dates[-1] if all_dates else ""
    week_keys = _last_7_dates([{"date": d} for d in all_dates])
    # 自然月按窗口最后一天所在月份取（不是整个 30 天窗）；allTime 明确是窗口内合计，
    # 不是生涯累计 —— magpie CSV 只有 --days 窗，不能冒充 allTime。
    real_today = datetime.now(timezone.utc).date().isoformat()
    today_stale = bool(today_key and today_key < real_today)
    month_key = today_key[:7]
    month_keys = {d for d in keep if d.startswith(month_key)}

    daily: Dict[str, Dict[str, float]] = {}
    by_agent: Dict[str, Dict[str, Any]] = {}
    by_model: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        date = str(r["date"])
        if date not in keep:
            continue
        tk, cs, calls = _num(r.get("total_tokens")), _num(r.get("cost_usd")), _num(r.get("requests"))
        drow = daily.setdefault(date, {"date": date, "tokens": 0.0, "cost": 0.0, "calls": 0.0})
        drow["tokens"] += tk
        drow["cost"] += cs
        drow["calls"] += calls
        agent = str(r.get("agent_name") or r.get("client") or "未归属")
        model = str(r.get("model") or "unknown")
        blank = {"today": 0.0, "week": 0.0, "month": 0.0, "allTime": 0.0,
                 "cost_today": 0.0, "cost_week": 0.0, "cost_month": 0.0,
                 "cost_allTime": 0.0, "calls": 0.0}
        arow = by_agent.setdefault(agent, dict(name=agent, **blank))
        mrow = by_model.setdefault(model, dict(name=model, **blank))
        for target in (arow, mrow):
            target["allTime"] += tk
            target["cost_allTime"] += cs
            target["calls"] += calls
            if date == today_key:
                target["today"] += tk
                target["cost_today"] += cs
            if date in week_keys:
                target["week"] += tk
                target["cost_week"] += cs
            if date in month_keys:
                target["month"] += tk
                target["cost_month"] += cs

    def _sum(keys: set, field: str) -> float:
        return sum(daily[k][field] for k in keys if k in daily)

    return {
        "source": ov.get("source") or "magpie_usage",
        "attribution": ov.get("attribution") or "magpie_agent",
        "available": bool(ov.get("rows_ok", bool(rows))),
        "note": ov.get("rows_note") or ov.get("note"),
        "window_days": days,
        "window_start": sorted(keep)[0] if keep else None,
        "window_end": today_key or None,
        "today_date": today_key or None,
        "today_stale": today_stale,
        "month_key": month_key or None,
        "scope_note": ("magpie 网关逐调用账本（input+output，不含 cache_read）；"
                       "today 取最新数据日 %s，month 取自然月 %s，allTime 仅表示近 %d 天窗口内合计，"
                       "非生涯累计。" % (today_key or "—",
                                        ("近 %d 天" % days) if today_stale else (month_key or "—"), days)),
        "totals": {
            "today": {"tokens": _sum({today_key}, "tokens"), "cost": _sum({today_key}, "cost")},
            "week": {"tokens": _sum(week_keys, "tokens"), "cost": _sum(week_keys, "cost")},
            "month": {"tokens": _sum(month_keys, "tokens"), "cost": _sum(month_keys, "cost")},
            "allTime": {"tokens": _sum(keep, "tokens"), "cost": _sum(keep, "cost")},
        },
        "total_calls": sum(r["calls"] for r in daily.values()),
        "total_errors": ov.get("total_errors") or 0,
        "daily": [daily[k] for k in sorted(keep)[-MAX_DAILY:]],
        "agents": sorted(by_agent.values(), key=lambda r: (-r["allTime"], r["name"]))[:MAX_ROWS],
        "models": sorted(by_model.values(), key=lambda r: (-r["allTime"], r["name"]))[:MAX_ROWS],
    }


def _sum_map(target: Dict[str, Dict[str, float]], src: Any,
             token_field: str = "tokens", cost_field: str = "cost") -> None:
    """把 {name: tokens|{tokens,cost}} 累加进 target（日期过滤由调用方完成）。"""
    if not isinstance(src, dict):
        return
    for name, val in src.items():
        if isinstance(val, dict):
            # src 的 token 与 cost 是并列字段（如 daily.perClient={codex:{tokens,cost}}），
            # 不能拿 token_field="tokens" 去读 cost_field="cost" 再把两者同时置为 tokens。
            tk = _num(val.get(token_field, val.get("tokens")))
            cs = _num(val.get(cost_field, val.get("cost")))
        else:
            tk, cs = _num(val), 0.0
        row = target.setdefault(str(name), {"tokens": 0.0, "cost": 0.0})
        row["tokens"] += tk
        row["cost"] += cs


def week_from_daily(daily: List[Dict[str, Any]]) -> Dict[str, Any]:
    """纯函数：从每日历史汇总近 7 天总量 + perClient / perModel（口径与 today/month 一致）。"""
    dates = _last_7_dates(daily)
    rows = [r for r in daily if r.get("date") in dates]
    clients: Dict[str, Dict[str, float]] = {}
    models: Dict[str, Dict[str, float]] = {}
    for r in rows:
        _sum_map(clients, r.get("perClient"))
        _sum_map(models, r.get("perModel"))
    return {
        "tokens": sum(_num(r.get("tokens")) for r in rows),
        "cost": sum(_num(r.get("cost")) for r in rows),
        "days": len(dates),
        "clients": {k: round(v["tokens"]) for k, v in clients.items()},
        "clientCosts": {k: round(v["cost"], 6) for k, v in clients.items()},
        "models": {k: round(v["tokens"]) for k, v in models.items()},
        "modelCosts": {k: round(v["cost"], 6) for k, v in models.items()},
    }


def attach_week(rows: List[Dict[str, Any]], periods: Dict[str, dict], field: str,
                cost_field: str) -> None:
    """给工具/模型行补 week / cost_week；无周数据时不伪造（保持 0）。"""
    week = periods.get("week")
    if not isinstance(week, dict):
        for r in rows:
            r["week"] = 0.0
            r["cost_week"] = 0.0
        return
    m = week.get(field) if isinstance(week.get(field), dict) else {}
    cm = week.get(cost_field) if isinstance(week.get(cost_field), dict) else {}
    by = {r["name"]: r for r in rows}
    for name, val in m.items():
        row = by.get(str(name))
        if row is None:
            row = {"name": str(name), **{k: 0.0 for k in _PERIOD_KEYS},
                   **{"cost_" + k: 0.0 for k in _PERIOD_KEYS}}
            rows.append(row)
            by[str(name)] = row
        row["week"] = _num(val)
    for name, val in cm.items():
        row = by.get(str(name))
        if row is not None:
            row["cost_week"] = _num(val)


def _agent_pairs(periods: Dict[str, dict]) -> List[Dict[str, Any]]:
    """agent × 模型明细（clientModels / clientModelCosts），单遍累加、按累计降序。

    四时段各自独立累计，禁止把顶层 `clientModels` 与 `periods.allTime.clientModels` 叠加
    （Hub v0.111 两者同源，叠加会把 allTime 与 cost 翻倍）。
    导出文件无 clientModels 时返回空列表：perClient 只有 `{tokens,cost,...}` 汇总对象、
    与 perModel 无交叉映射，不伪造 agent×model 交叉表。
    """
    by: Dict[tuple, Dict[str, Any]] = {}

    def _row(agent: str, model: str) -> Dict[str, Any]:
        return by.setdefault((agent, model), {
            "agent": agent, "model": model, "tokens": 0.0,
            **{k: 0.0 for k in _PERIOD_KEYS},
            **{"cost_" + k: 0.0 for k in _PERIOD_KEYS},
        })

    for key, p in _period_maps(periods):
        m = p.get("clientModels")
        if not isinstance(m, dict):
            continue
        cm = p.get("clientModelCosts") if isinstance(p.get("clientModelCosts"), dict) else {}
        for agent, models in m.items():
            if not isinstance(models, dict):
                continue
            costs = cm.get(agent) if isinstance(cm.get(agent), dict) else {}
            for model, val in models.items():
                r = _row(str(agent), str(model))
                r[key] += _num(val)
                # 各时段都有 clientModelCosts，按同名 clientModelCosts[agent][model] 逐段取，
                # 不回退其它时段（cost_<scope> 缺失就是 0，避免把 allTime 成本摊到今日）。
                r["cost_" + key] += _num(costs.get(model))
    # 无 clientModels 时不伪造 agent×model 交叉表（perClient 只有 {tokens,cost,...} 汇总，
    # 与 perModel 无交叉映射；强行笛卡尔或把字段名当模型名都会造出假数据）。
    out = list(by.values())
    for r in out:
        # 默认排序列 tokens 与累计口径一致；否则 agents 行 tokens 恒 0，按用量排序失效。
        r["tokens"] = r["allTime"]
        r["cost"] = r["cost_allTime"]
    out.sort(key=lambda r: (-r["allTime"], -r["week"], -r["month"], r["agent"], r["model"]))
    if len(out) > MAX_ROWS:
        out = out[:MAX_ROWS]
        for r in out:
            r["truncated"] = True
    return out


def parse_export(doc: Any) -> Dict[str, Any]:
    """纯函数：token-monitor-export.json → 统一形状（无 IO，L0 直接测）。"""
    doc = doc if isinstance(doc, dict) else {}
    snap = doc.get("snapshot") if isinstance(doc.get("snapshot"), dict) else {}
    periods = {k: (snap.get(k) if isinstance(snap.get(k), dict) else {})
               for k in ("today", "month", "allTime")}
    app = doc.get("app") if isinstance(doc.get("app"), dict) else {}
    daily_raw = [r for r in (doc.get("daily") or [])
                 if isinstance(r, dict) and r.get("date")][-MAX_DAILY:]
    daily: List[Dict[str, Any]] = []
    for row in doc.get("daily") or []:
        if not isinstance(row, dict) or not row.get("date"):
            continue
        daily.append({"date": str(row["date"]), "tokens": _num(row.get("tokens")),
                      "cost": _num(row.get("cost"))})
    daily.sort(key=lambda r: r["date"])
    # week_from_daily 已产出 clients / clientCosts / models / modelCosts，
    # 与 today/month/allTime 同构，使周维度 tools / models 与总量同源。
    periods["week"] = week_from_daily(daily_raw)
    tools = _rows_from_periods(periods, "clients")
    _attach_costs(tools, periods, "clientCosts")
    attach_week(tools, periods, "clients", "clientCosts")
    models = _rows_from_periods(periods, "models")
    _attach_costs(models, periods, "modelCosts")
    attach_week(models, periods, "models", "modelCosts")
    monthly: List[Dict[str, Any]] = []
    for row in doc.get("monthly") or []:
        if not isinstance(row, dict) or not row.get("month"):
            continue
        monthly.append({"month": str(row["month"]), "tokens": _num(row.get("tokens")),
                        "cost": _num(row.get("cost"))})
    monthly.sort(key=lambda r: r["month"])
    return {
        "generated_at": doc.get("generatedAt") or None,
        "app": {"name": app.get("name") or "token-monitor",
                "version": app.get("version") or None},
        "totals": {k: _period(v) for k, v in periods.items() if k in _PERIOD_KEYS},
        "tools": _sorted(tools),
        "models": _sorted(models),
        "agents": _agent_pairs(periods),
        "daily": daily[-MAX_DAILY:],
        "daily_raw": daily_raw,
        "monthly": monthly[-36:],
        "snapshot": periods,  # 供 _build_summary 的 agent_periods 单源回退使用
    }


def _hub_rows(devices: List[dict], field: str) -> List[Dict[str, Any]]:
    rows: Dict[str, Dict[str, Any]] = {}
    for dev in devices:
        for key in ("today", "month", "allTime"):
            p = dev.get(key) if isinstance(dev.get(key), dict) else {}
            m = p.get(field)
            if not isinstance(m, dict):
                continue
            for name, val in m.items():
                row = rows.setdefault(str(name), {"name": str(name), "today": 0.0,
                                                  "month": 0.0, "allTime": 0.0,
                                                  "cost_today": 0.0, "cost_month": 0.0,
                                                  "cost_allTime": 0.0})
                row[key] += _num(val)
    return list(rows.values())


def _limits_from(src: Any) -> List[Dict[str, Any]]:
    """从 limits（{providers:[...]}）抽展示信息：provider + 窗口 + 百分比 + 重置时间。

    notConfigured / unavailable 的 provider（windows 为空）不进页面 —— 它们不是
    「限额为 0」，而是「这条限额源没配/不可用」，混进来会把空态读成满额。
    身份字段（accountKey/accountName/accountEmail/accountLabel/workspaceKind）一律丢弃。
    """
    src = src if isinstance(src, dict) else {}
    lim = src.get("limits") if isinstance(src.get("limits"), dict) else src
    out: List[Dict[str, Any]] = []
    seen = set()
    providers = lim.get("providers") if isinstance(lim, dict) else None
    for prov in providers or []:
        if not isinstance(prov, dict) or not prov.get("provider"):
            continue
        if str(prov.get("status") or "").lower() in ("notconfigured", "unavailable", "error"):
            continue
        windows = []
        for w in prov.get("windows") or []:
            if not isinstance(w, dict):
                continue
            windows.append({"kind": str(w.get("kind") or ""),
                            "used_percent": round(_num(w.get("usedPercent")), 1),
                            "remaining_percent": round(_num(w.get("remainingPercent")), 1),
                            "resets_at": w.get("resetsAt") or None})
        if not windows:
            continue
        key = (str(prov["provider"]), tuple((w["kind"], w["resets_at"]) for w in windows))
        if key in seen:
            continue
        seen.add(key)
        out.append({"provider": str(prov["provider"]), "windows": windows[:6]})
    return sorted(out, key=lambda r: r["provider"])[:MAX_LIMITS]


def _attach_week_rows(rows: List[Dict[str, Any]], week: Dict[str, Any],
                      field: str, cost_field: str) -> None:
    """把历史日聚合出的周维度拆进 tools / models 行（新增行补齐全时段字段）。"""
    m = week.get(field) or {}
    cm = week.get(cost_field) or {}
    by = {r["name"]: r for r in rows}
    for name, val in m.items():
        row = by.get(str(name))
        if row is None:
            row = {"name": str(name), **{k: 0.0 for k in _PERIOD_KEYS},
                   **{"cost_" + k: 0.0 for k in _PERIOD_KEYS}}
            rows.append(row)
            by[str(name)] = row
        row["week"] = _num(val)
        row["cost_week"] = _num(cm.get(name)) if isinstance(cm, dict) else 0.0
    for name, val in cm.items() if isinstance(cm, dict) else []:
        row = by.get(str(name))
        if row is not None and row["cost_week"] == 0.0:
            row["cost_week"] = _num(val)


def _rows_from_maps(periods: Dict[str, dict], field: str, cost_field: str) -> List[Dict[str, Any]]:
    rows = _rows_from_periods(periods, field)
    _attach_costs(rows, periods, cost_field)
    return rows


def aggregate_hub_stats(doc: Any) -> Dict[str, Any]:
    """纯函数：Hub `/api/stats` → 展示用汇总（总量 / 工具 / 模型 / 限额）。

    真实形状（2026-12-22 对本机 node-hub v0.111 实测）：
      {updatedAt, periods:{today|month|allTime:{totalTokens,costUsd,clients,clientCosts,
       models,modelCosts,...}}, devices:[{deviceId,hostname,...}],
       limits:{providers:[{provider,status,windows:[{kind,usedPercent,remainingPercent,resetsAt}]}]}}
    注意：**限额在顶层 limits**，不是挂在每台设备上；periods 已是跨设备聚合值，
    再按 devices 求和会重复计数。旧形状（每设备带 today/month/allTime）仅作回退。
    """
    doc = doc if isinstance(doc, dict) else {}
    periods = doc.get("periods") if isinstance(doc.get("periods"), dict) else {}
    devices = [d for d in (doc.get("devices") or []) if isinstance(d, dict)]
    summary: Dict[str, Any] = {}
    if isinstance(doc.get("summary"), dict):
        summary = doc["summary"]
    totals = {k: {"tokens": 0.0, "cost": 0.0} for k in ("today", "week", "month", "allTime")}
    if any(isinstance(periods.get(k), dict) for k in totals):
        for key in totals:
            if isinstance(periods.get(key), dict):
                totals[key] = _period(periods.get(key))
        tools = _rows_from_maps(periods, "clients", "clientCosts")
        models = _rows_from_maps(periods, "models", "modelCosts")
    else:
        for dev in devices:
            for key in totals:
                tp = _period(dev.get(key))
                totals[key]["tokens"] += tp["tokens"]
                totals[key]["cost"] += tp["cost"]
        tools = _hub_rows(devices, "clients")
        models = _hub_rows(devices, "models")
    # 周维度：Hub periods 若自带 week 用它；否则从 /api/history 的 daily 真实汇总。
    if not isinstance(periods.get("week"), dict) and isinstance(doc.get("daily"), list):
        periods = dict(periods)
        periods["week"] = week_from_daily(doc["daily"])
    if isinstance(periods.get("week"), dict):
        totals["week"] = _period(periods["week"])
    attach_week(tools, periods, "clients", "clientCosts")
    attach_week(models, periods, "models", "modelCosts")
    tools = _sorted(tools)
    models = _sorted(models)
    limits = _limits_from(doc)
    if not limits and devices:
        limits = _limits_from({"providers": [p for dev in devices
                                             for p in ((dev.get("limits") or {}).get("providers") or [])]})
    updated = doc.get("updatedAt")
    return {
        "device_count": len(devices),
        "updated_at": updated if isinstance(updated, str) else None,
        "totals": totals,
        "tools": tools,
        "models": models,
        "agents": _agent_pairs(periods),
        "limits": limits,
    }


def aggregate_hub_history(doc: Any) -> List[Dict[str, Any]]:
    """纯函数：Hub `/api/history` → 每日汇总（只认 daily 行；daily 缺时回退 dailyTotals）。"""
    doc = doc if isinstance(doc, dict) else {}
    rows = doc.get("daily") if isinstance(doc.get("daily"), list) else doc.get("dailyTotals")
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("date"):
            continue
        out.append({"date": str(row["date"]), "tokens": _num(row.get("tokens")),
                    "cost": _num(row.get("cost"))})
    out.sort(key=lambda r: r["date"])
    return out[-MAX_DAILY:]


def aggregate_hub_monthly(doc: Any) -> List[Dict[str, Any]]:
    """纯函数：Hub `/api/history` → 月度汇总。"""
    doc = doc if isinstance(doc, dict) else {}
    out: List[Dict[str, Any]] = []
    for row in doc.get("monthly") or []:
        if not isinstance(row, dict) or not row.get("month"):
            continue
        out.append({"month": str(row["month"]), "tokens": _num(row.get("tokens")),
                    "cost": _num(row.get("cost"))})
    out.sort(key=lambda r: r["month"])
    return out[-36:]


def _hub_get(path: str) -> Dict[str, Any]:
    url, secret = hub_conf()
    if not url:
        raise ValueError("未配置 AH_TOKENMON_HUB_URL")
    full = url + path
    sp = urllib.parse.urlsplit(full)
    if sp.scheme not in ("http", "https") or not sp.hostname:
        raise ValueError("Hub 地址不是合法 http(s) URL")
    reason = outbound.blocked_reason(sp.hostname, allow_private=True)
    if reason:
        raise ValueError("Hub 地址被出站准入拒绝：" + reason)
    req = urllib.request.Request(full, method="GET")
    req.add_header("Accept", "application/json")
    if secret:
        req.add_header("Authorization", "Bearer " + secret)
    with urllib.request.urlopen(req, timeout=HUB_TIMEOUT) as r:
        raw = r.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError("Hub 响应超过 4MB 上限")
    return json.loads(raw.decode("utf-8", "replace"))


_CACHE: Dict[str, Any] = {"at": 0.0, "key": "", "data": None}


@router.get("/api/tokenmon/health")
def tokenmon_health():
    """数据源体检：导出目录 / Hub 配置与可达性（只读，不含任何密钥回显）。"""
    d = export_dir()
    f = d / EXPORT_FILE
    export: Dict[str, Any] = {"dir": str(d), "present": False, "files": [],
                              "generated_at": None, "app": None, "error": None}
    if d.is_dir():
        try:
            export["files"] = sorted(p.name for p in d.iterdir() if p.is_file())[:8]
        except OSError as e:
            export["error"] = str(e)
    if f.is_file():
        export["present"] = True
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
            export["generated_at"] = doc.get("generatedAt")
            app = doc.get("app") if isinstance(doc.get("app"), dict) else {}
            export["app"] = {"name": app.get("name"), "version": app.get("version")}
        except (OSError, ValueError) as e:
            export["error"] = str(e)

    url, secret = hub_conf()
    hub: Dict[str, Any] = {"configured": bool(url), "secret_set": bool(secret),
                           "reachable": False, "role": None, "version": None,
                           "error": None}
    if url:
        try:
            h = _hub_get("/api/health")
            hub["reachable"] = bool(h.get("ok"))
            hub["role"] = h.get("role")
            hub["version"] = h.get("version")
        except Exception as e:  # noqa: BLE001 —— 体检要把失败原因如实带出
            hub["error"] = str(e)
    return {"ok": True, "schema": SCHEMA, "read_only": True,
            "export": export, "hub": hub}


def _build_summary() -> Dict[str, Any]:
    warnings: List[str] = []
    data: Dict[str, Any] = {"ok": True, "schema": SCHEMA, "read_only": True,
                            "generated_at": datetime.now(timezone.utc).isoformat(),
                            "configured": False, "used": [], "warnings": warnings,
                            "sources": {}, "totals": None, "tools": [], "models": [],
                            "agents": [], "daily": [], "monthly": [], "limits": [],
                            "magpie": None, "device_count": 0}

    d = export_dir()
    f = d / EXPORT_FILE
    export_parsed: Optional[Dict[str, Any]] = None
    if f.is_file():
        try:
            export_parsed = parse_export(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError) as e:
            warnings.append("导出文件解析失败：%s" % e)
    data["sources"]["export"] = {
        "dir": str(d), "present": f.is_file(),
        "generated_at": (export_parsed or {}).get("generated_at"),
        "app": (export_parsed or {}).get("app"),
    }

    url, secret = hub_conf()
    hub_stats: Optional[Dict[str, Any]] = None
    hub_stats_raw: Dict[str, Any] = {}
    hub_history: List[Dict[str, Any]] = []
    hub_monthly: List[Dict[str, Any]] = []
    if url:
        try:
            hub_stats_raw = _hub_get("/api/stats")
            hub_stats = aggregate_hub_stats(hub_stats_raw)
            data["used"].append("hub")
            try:
                hist_doc = _hub_get("/api/history")
                hub_history = aggregate_hub_history(hist_doc)
                hub_monthly = aggregate_hub_monthly(hist_doc)
            except Exception as e:  # noqa: BLE001 —— 历史是增强项，失败只记警告
                warnings.append("Hub 历史不可用：%s" % e)
            hh: Optional[Dict[str, Any]] = None
            try:
                hh = _hub_get("/api/health")
            except Exception:  # noqa: BLE001
                hh = None
            data["sources"]["hub"] = {"configured": True, "reachable": True,
                                      "role": (hh or {}).get("role"),
                                      "version": (hh or {}).get("version")}
        except Exception as e:  # noqa: BLE001 —— Hub 挂了要退回导出文件，不是整页失败
            warnings.append("Hub 不可达：%s" % e)
            data["sources"]["hub"] = {"configured": True, "reachable": False, "error": str(e)}
    else:
        data["sources"]["hub"] = {"configured": False, "reachable": False}

    # 周维度来自 /api/history.daily（或导出文件 daily），Hub 自带 week 优先
    hist_doc = locals().get("hist_doc") or {}
    raw_daily = hist_doc.get("daily") if isinstance(hist_doc, dict) else None
    if not raw_daily and export_parsed:
        raw_daily = export_parsed.get("daily_raw")
    hist_for_week = raw_daily or hub_history or (export_parsed.get("daily") if export_parsed else None)
    week_period = week_from_daily(hist_for_week or []) if hist_for_week else None
    hub_periods = hub_stats_raw.get("periods") if isinstance(hub_stats_raw.get("periods"), dict) else {}
    hw = hub_periods.get("week")
    if isinstance(hw, dict):
        w = week_period or {}
        hw = dict(hw)
        for k in ("clients", "clientCosts", "models", "modelCosts"):
            if not hw.get(k):
                hw[k] = w.get(k) or {}
        week_period = hw

    if hub_stats:
        data["totals"] = dict(hub_stats["totals"])
        data["limits"] = hub_stats["limits"]
        data["device_count"] = hub_stats["device_count"]
        data["tools"] = hub_stats["tools"]
        data["models"] = hub_stats.get("models") or []
        data["generated_at"] = hub_stats.get("updated_at") or data["generated_at"]
        if export_parsed:
            data["daily"] = export_parsed.get("daily") or []
            data["monthly"] = export_parsed.get("monthly") or []
            if not data["daily"] and hub_history:
                data["daily"] = hub_history
            data["used"].append("export(daily)")
        elif hub_history:
            data["daily"] = hub_history
            data["monthly"] = hub_monthly
            data["used"].append("hub(history)")
    elif export_parsed:
        data["totals"] = dict(export_parsed.get("totals") or {})
        data["tools"] = export_parsed.get("tools") or []
        data["models"] = export_parsed.get("models") or []
        data["daily"] = export_parsed.get("daily") or []
        data["monthly"] = export_parsed.get("monthly") or []
        data["generated_at"] = export_parsed.get("generated_at") or data["generated_at"]
        data["used"].append("export")

    if week_period and data["totals"] is not None:
        data["totals"]["week"] = {"tokens": week_period["tokens"], "cost": week_period["cost"]}
        if isinstance(week_period.get("clients"), dict):
            _attach_week_rows(data["tools"], week_period, "clients", "clientCosts")
            _attach_week_rows(data["models"], week_period, "models", "modelCosts")
    if data["totals"] is not None:
        snap = (export_parsed or {}).get("snapshot") or {}
        agent_periods: Dict[str, Any] = {}
        for k in _PERIOD_KEYS:
            p = hub_periods.get(k)
            if not isinstance(p, dict):
                p = snap.get(k) if isinstance(snap.get(k), dict) else {}
            agent_periods[k] = p
        # Hub v0.111 无 periods.week.clientModels；历史 daily 也无 agent×model 交叉，
        # 因此周维度只有 CLI 汇总（data.tools），不伪造交叉表。
        data["agents"] = _agent_pairs(agent_periods)
        data["agents_week_scope"] = ("clientModels" if isinstance(
            (agent_periods.get("week") or {}).get("clientModels"), dict) else "cli_only")
    else:
        if not url:
            warnings.append("未接入：请把 token-monitor 导出写到 %s，或配置 AH_TOKENMON_HUB_URL" % d)
    # magpie 用量账本作为独立并列来源（口径不同：total_tokens=in+out，cache_read 单列）
    try:
        import magpie_client
        import magpie_usage
        mrows, mwhy = magpie_client.usage_rows(days=30)
        if mrows is not None:
            data["magpie"] = aggregate_magpie_overview(
                magpie_usage.overview(mrows, days=30), days=30)
        else:
            data["magpie"] = {"available": False, "note": "magpie 用量账本不可用：" + (mwhy or "unknown"),
                              "totals": {}, "daily": [], "agents": [], "models": []}
    except Exception as e:  # noqa: BLE001 —— magpie 是增强面，失败不影响 token-monitor 主数据
        warnings.append("magpie 账本不可用：%s" % e)
        data["magpie"] = {"available": False, "note": str(e),
                          "totals": {}, "daily": [], "agents": [], "models": []}

    if data["totals"] is not None or (data["magpie"] or {}).get("available"):
        data["configured"] = True

    # 两源去重对比结论：token-monitor（会话全量，含 cacheRead）与 magpie（网关逐调用，
    # input+output、cache_read 单列）计量口径不同且记录有重叠，禁止相加。
    # truth = token-monitor 主账 + magpie 中未被 token-monitor 覆盖的网关调用（仅 in+out）。
    # 重叠上界用同一 agent/工具名对齐估算，保守扣除，避免把同一调用算两遍。
    tm_t = data["totals"]
    mg = data.get("magpie") or {}
    mg_t = mg.get("totals") or {}
    if tm_t and mg.get("available"):
        # 同名交集很难代表真实重叠（token-monitor 的 client 名是 CLI，magpie 是画像名），
        # 因此只给出「对比结论」：主账与网关账分别列示，不造一个假的合并总数。
        data["comparison"] = {
            "policy": "no_double_count",
            "primary_source": "token-monitor" if tm_t else "magpie",
            "deduped": False,
            "note": ("两源口径不同且记录重叠：token-monitor 统计会话全量（含 cacheRead），"
                     "magpie 统计网关逐调用（input+output，cache_read 单列）。"
                     "看板并列对比，不相加，也不把重叠部分重复计入真实消耗。"),
            "periods": {k: {
                "primary_tokens": _period(tm_t.get(k)).get("tokens", 0.0) if tm_t else 0.0,
                "gateway_tokens": _period(mg_t.get(k)).get("tokens", 0.0),
                "primary_cost": _period(tm_t.get(k)).get("cost", 0.0) if tm_t else 0.0,
                "gateway_cost": _period(mg_t.get(k)).get("cost", 0.0),
                "ratio": (round(_period(mg_t.get(k)).get("tokens", 0.0) /
                                _period(tm_t.get(k)).get("tokens", 1.0), 4)
                          if tm_t and _period(tm_t.get(k)).get("tokens", 0.0) else None),
            } for k in ("today", "week", "month", "allTime")},
        }
    else:
        data["comparison"] = {"policy": "single_source", "deduped": True,
                              "primary_source": ("token-monitor" if tm_t else
                                                 ("magpie" if mg.get("available") else None)),
                              "periods": {}}
    # 对账元数据：前端按 totals 算份额，不拿已截断的行列表求和当分母。
    data["totals_breakdown"] = {
        scope: {
            "tools_tokens": round(sum(_num(r.get(scope)) for r in (data["tools"] or [])), 2),
            "models_tokens": round(sum(_num(r.get(scope)) for r in (data["models"] or [])), 2),
            "agents_tokens": round(sum(_num(r.get(scope)) for r in (data["agents"] or [])), 2),
        }
        for scope in _PERIOD_KEYS
    }
    if hub_stats:
        data["totals_source"] = {
            "today": "hub.periods.today（滚动窗口）",
            "week": "hub.history.daily 近 7 个自然日" if not isinstance(
                (hub_periods.get("week") or {}), dict) else "hub.periods.week",
            "month": "hub.periods.month",
            "allTime": "hub.periods.allTime",
        }
        data["scope_note"] = ("主账 token-monitor 会话全量（含 cacheRead）；today 为滚动窗口，"
                              "week 为近 7 个自然日；与 magpie 网关账记录重叠，禁止相加。")
    elif export_parsed:
        data["totals_source"] = {
            "today": "export.snapshot.today",
            "week": "export.daily 近 7 个自然日",
            "month": "export.snapshot.month",
            "allTime": "export.snapshot.allTime",
        }
        data["scope_note"] = "主账 token-monitor 导出文件（含 cacheRead）；week 由每日历史汇总。"
    else:
        data["totals_source"] = {}
        data["scope_note"] = ((data.get("magpie") or {}).get("scope_note") or
                              "未接入任何数据源。")
    return data


@router.get("/api/tokenmon/summary")
def tokenmon_summary(force: int = Query(0, ge=0, le=1)):
    """用量汇总（60s 进程内缓存；force=1 = 页面「刷新」跳过缓存）。"""
    url, secret = hub_conf()
    key = "%s|%s|%s" % (export_dir(), url, secret)
    now = time.time()
    if not force and _CACHE["data"] is not None and _CACHE["key"] == key \
            and now - _CACHE["at"] < CACHE_TTL:
        return _CACHE["data"]
    data = _build_summary()
    _CACHE.update({"at": now, "key": key, "data": data})
    return data