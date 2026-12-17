"""magpie bridge API: hub 前端/外部的 magpie 统一入口。

Why this exists (2026-11-20):
- magpie owns the model gateway, quotas, usage, memory and Library distribution.
- The hub keeps its own process-side orchestration (skills registry/MCP gateway/
  memory federation) but should be able to hand readers to magpie's own pages
  through one authenticated bridge instead of duplicating the page key in UI.

Endpoints:
  GET /api/magpie/ui?view=memory|sessions|library|usage|agents|providers&tab=...
      -> {"url": "http://<host>:3430/?k=...&view=...", "view": "..."}
  GET /api/magpie/status   -> 只读互调状态（模型/额度/写者/路由组）

2026-12-17：删除无调用方的 `/api/magpie/summary`（死 API，且与 magpie
`/api/memory` `/api/library` 重复）；`/api/magpie/ui` 保留为唯一 UI 跳转入口
（凭据只发回环或已登录用户）。
"""
from __future__ import annotations

import ipaddress
import os
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request

import users as users_mod

router = APIRouter(tags=["magpie"])

VIEWS = {
    "memory": ("library", "memory"),
    "sessions": ("sessions", ""),
    "library": ("library", ""),
    "skills": ("library", "skills"),
    "mcp": ("library", "mcp"),
    "usage": ("usage", ""),
    "agents": ("agents", ""),
    "providers": ("providers", ""),
}


def _loopback(host: str) -> bool:
    """回环来源判定。

    dual-stack 监听（run_dualstack.py）下 IPv4 客户端在 `request.client.host` 里是
    **IPv4-mapped IPv6**（`::ffff:127.0.0.1`），而 `ip_address(...).is_loopback` 对它
    返回 False ⇒ 本机浏览器/脚本会被误判成非本机（403）。先解映射再判。
    2026-12-17 重启后实测：urllib 打 127.0.0.1 到达服务端即 `::ffff:127.0.0.1`。
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host in ("localhost",)
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_loopback


def _web_base(request: Request) -> str:
    """magpie web 访问基址。

    2026-12-17：magpie web 已收口为 127.0.0.1:3430（仅回环）；LAN/外网经 hub 桥
    访问，不再把 loopback 改写成请求 Host（那会指向未监听的网卡地址）。
    需要别的基址显式设 MAGPIE_WEB_URL。
    """
    return os.getenv("MAGPIE_WEB_URL", "http://127.0.0.1:3430").strip().rstrip("/")


def _key() -> str:
    """magpie web 页面 key：只从环境变量来，源码不携带默认凭据。"""
    return os.getenv("MAGPIE_WEB_KEY", "").strip()


@router.get("/api/magpie/ui")
def magpie_ui(request: Request,
              view: str = Query("memory"),
              tab: Optional[str] = Query(None)):
    if view not in VIEWS:
        raise HTTPException(status_code=400, detail=f"unknown view {view!r}")
    host = request.client.host if request.client else ""
    user = None
    try:
        u, _perms, _how = users_mod.identity_of(request)
        user = u.get("username") if u else None
    except Exception:  # noqa: BLE001 — anonymous is the safe answer
        user = None
    if not _loopback(host) and not user:
        raise HTTPException(status_code=403, detail="sign in to the hub first")
    key = _key()
    if not key:
        raise HTTPException(status_code=503,
                            detail="MAGPIE_WEB_KEY 未配置（agenthub.service / 环境变量）")

    magpie_view, default_tab = VIEWS[view]
    q = [("k", key), ("view", magpie_view)]
    t = tab or default_tab
    if t:
        q.append(("tab", t))
    url = _web_base(request) + "/?" + urlencode(q)
    return {"url": url, "view": magpie_view, "tab": t or "", "signed_in": bool(user)}


@router.get("/api/magpie/status")
def magpie_status():
    """magpie 只读互调状态（模型数 / 各 provider 额度 / 被挡原因 / 档位来源）。

    2026-11-27（T4）从 `tasks.py` 迁来：magpie 相关出口只留一个模块，
    避免同一份状态有两个实现各自漂移。
    """
    import magpie_client
    import tiercfg
    out = magpie_client.status()
    out["tiers_source"] = tiercfg.tiers_source()
    # 2026-11-27（波3 S2）：当前谁在写 agent 模型配置。双写者消除的可见面 ——
    # 不显示这个值，「写者到底是 hub 还是 magpie」只能靠读 .env 猜。
    try:
        import modelcfg
        out["model_writer"] = modelcfg.writer_mode()
        out["model_writer_agents"] = sorted(modelcfg.MAGPIE_WRITABLE)
    except Exception as e:  # noqa: BLE001
        out["model_writer"] = "unknown"
        out["model_writer_error"] = "%s: %s" % (type(e).__name__, e)
    # 2026-11-29（A1/B1）：路由组与写者例外必须可见，否则「切了组/切了写者」
    # 只能靠读 .env 猜。
    try:
        ids = {str(m.get("id")) for m in (magpie_client.models()[0] or [])}
        out["groups"] = {"enabled": tiercfg.routing_groups_enabled(),
                         "map": dict(tiercfg.GROUP_TIERS),
                         "available": sorted(g for g in ids if g.startswith("group/"))}
    except Exception as e:  # noqa: BLE001
        out["groups"] = {"error": "%s: %s" % (type(e).__name__, e)}
    out["writer_exceptions"] = {"jcode": "[providers.ccr] 由 hub 补写；[provider] 由 magpie 写"}
    return out