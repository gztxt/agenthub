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
from datetime import datetime, timezone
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
MAX_ROWS = 80
MAX_LIMITS = 40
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


def _rows_from_periods(periods: Dict[str, dict], field: str) -> List[Dict[str, Any]]:
    """把 today/month/allTime 三张 {name: tokens} 表折成行。"""
    rows: Dict[str, Dict[str, Any]] = {}
    for key, p in periods.items():
        m = p.get(field)
        if not isinstance(m, dict):
            continue
        for name, val in m.items():
            row = rows.setdefault(str(name), {"name": str(name), "today": 0.0, "month": 0.0,
                                              "allTime": 0.0, "cost_today": 0.0,
                                              "cost_month": 0.0, "cost_allTime": 0.0})
            row[key] = _num(val)
    return list(rows.values())


def _attach_costs(rows: List[Dict[str, Any]], periods: Dict[str, dict], field: str) -> None:
    by = {r["name"]: r for r in rows}
    for key, p in periods.items():
        m = p.get(field)
        if not isinstance(m, dict):
            continue
        for name, val in m.items():
            row = by.get(str(name))
            if row is None:
                row = {"name": str(name), "today": 0.0, "month": 0.0, "allTime": 0.0,
                       "cost_today": 0.0, "cost_month": 0.0, "cost_allTime": 0.0}
                rows.append(row)
                by[str(name)] = row
            row["cost_" + key] = _num(val)


def _sorted(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(rows, key=lambda r: (-r["allTime"], -r["today"], r["name"]))[:MAX_ROWS]


def parse_export(doc: Any) -> Dict[str, Any]:
    """纯函数：token-monitor-export.json → 统一形状（无 IO，L0 直接测）。"""
    doc = doc if isinstance(doc, dict) else {}
    snap = doc.get("snapshot") if isinstance(doc.get("snapshot"), dict) else {}
    periods = {k: (snap.get(k) if isinstance(snap.get(k), dict) else {})
               for k in ("today", "month", "allTime")}
    app = doc.get("app") if isinstance(doc.get("app"), dict) else {}
    tools = _rows_from_periods(periods, "clients")
    _attach_costs(tools, periods, "clientCosts")
    models = _rows_from_periods(periods, "models")
    _attach_costs(models, periods, "modelCosts")
    daily: List[Dict[str, Any]] = []
    for row in doc.get("daily") or []:
        if not isinstance(row, dict) or not row.get("date"):
            continue
        daily.append({"date": str(row["date"]), "tokens": _num(row.get("tokens")),
                      "cost": _num(row.get("cost"))})
    daily.sort(key=lambda r: r["date"])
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
        "totals": {k: _period(v) for k, v in periods.items()},
        "tools": _sorted(tools),
        "models": _sorted(models),
        "daily": daily[-MAX_DAILY:],
        "monthly": monthly[-36:],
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
    totals = {k: {"tokens": 0.0, "cost": 0.0} for k in ("today", "month", "allTime")}
    if any(isinstance(periods.get(k), dict) for k in totals):
        for key in totals:
            totals[key] = _period(periods.get(key))
        tools = _sorted(_rows_from_maps(periods, "clients", "clientCosts"))
        models = _sorted(_rows_from_maps(periods, "models", "modelCosts"))
    else:
        for dev in devices:
            for key in totals:
                tp = _period(dev.get(key))
                totals[key]["tokens"] += tp["tokens"]
                totals[key]["cost"] += tp["cost"]
        tools = _sorted(_hub_rows(devices, "clients"))
        models = _sorted(_hub_rows(devices, "models"))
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
                            "daily": [], "monthly": [], "limits": [], "device_count": 0}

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
    hub_history: List[Dict[str, Any]] = []
    hub_monthly: List[Dict[str, Any]] = []
    if url:
        try:
            hub_stats = aggregate_hub_stats(_hub_get("/api/stats"))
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

    if hub_stats:
        data["totals"] = hub_stats["totals"]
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
        data["totals"] = export_parsed.get("totals")
        data["tools"] = export_parsed.get("tools") or []
        data["models"] = export_parsed.get("models") or []
        data["daily"] = export_parsed.get("daily") or []
        data["monthly"] = export_parsed.get("monthly") or []
        data["generated_at"] = export_parsed.get("generated_at") or data["generated_at"]
        data["used"].append("export")
    else:
        if not url:
            warnings.append("未接入：请把 token-monitor 导出写到 %s，或配置 AH_TOKENMON_HUB_URL" % d)
    if data["totals"] is not None:
        data["configured"] = True
    data["tools"] = (data["tools"] or [])[:MAX_ROWS]
    data["models"] = (data["models"] or [])[:MAX_ROWS]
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