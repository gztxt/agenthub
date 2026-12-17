"""MCP 聚合网关（部署方案 S4：统一工具路由 + ACL + 限流）

用官方 mcp Python SDK 做客户端（不手搓协议）。聚合本机 MCP servers，
Agent 只连 hub 一个端点即可看到全部工具；敏感凭证留在 server 配置内。
- 每次调用短连接（stdio 子进程按需拉起，60s 上限）；tools 列表缓存 60s
- ACL：**deny 优先**且与规则插入顺序无关（判定口径唯一真相在 `_resolve_acl`）。
  只要该 agent 命中任意规则行（**含 `*` 通配行**）即进入白名单语义；一行都不命中才默认放行。
  ⚠ 旧措辞「一旦有 allow 规则则白名单、无规则默认放行」与实际不符：库里存在 `*` 的 deny 行时，
  所有 agent（含匿名）都已是白名单语义。09-24 按生产 4 行实测判决表核对后改成现在的写法。
- 限流：每主体滑动窗口计数（MCP_RATE_PER_MIN，默认 60/min）
"""
import asyncio
import fnmatch
import json
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from contextlib import AsyncExitStack
from fastapi import APIRouter, HTTPException, Request
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import outbound    # P2 C5：出站地址准入（与 ghsettings 共用同一份判据）
import resilience   # P1-6 接线②：逻辑调用的 call_id / 幂等键 + 熔断
import tooldesc     # P2 C17：工具描述质量（模板归一 + 完备性三态 + 按任务裁剪）
import mcpregistry  # PT-20261110-01：源 / 目录 / server.json 映射（纯逻辑层，无路由）

#: MCP server 是否允许指向本机/内网。**默认允许** —— MCP server 本来就常在 127.0.0.1
#: （本机 stdio/http 桥），一刀切会把最正常的用法挡死（把安全做成可用性事故）。
#: 但**云元数据端点任何场景都拒**（`outbound` 里硬编码，不受本开关影响）。
MCP_ALLOW_PRIVATE = os.getenv("HUB_MCP_ALLOW_PRIVATE", "1").strip().lower() not in (
    "0", "false", "no", "off")

def _acl_global_mode(raw=None) -> str:
    """T-16：全局 ACL 模式（区别于逐规则 `effect`，见 `_acl_effect`）。

    * `shadow`（**默认**，第一阶段）：现行放行/拒绝决定不变，只多记一条盘点事件；
    * `enforce`（第二阶段预留，本单不启用为默认）：零命中改为默认拒绝；
    * `allow`：旧行为（不盘点、不改决定），留作显式回退位。
    未设/空/无法识别一律折算 `shadow` —— 默认值必须与第一阶段口径一致，
    不能因为手滑写错一个词就静默翻转成 enforce 或退回无盘点。
    """
    v = (os.getenv("MCP_ACL_MODE", "shadow") if raw is None else raw)
    v = str(v or "shadow").strip().lower()
    return v if v in ("shadow", "enforce", "allow") else "shadow"


#: T-16 第一阶段开关。导入时读一次（与 `MCP_ALLOW_PRIVATE` 同风格）；
#: 运行时以 `_current_acl_mode()` 归一化后再用，测试可直接改本模块变量。
MCP_ACL_MODE = _acl_global_mode()
ACL_MODES = ("shadow", "enforce", "allow")
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel

import db
import config
import writeauth

router = APIRouter()

RATE_PER_MIN = int(os.getenv("MCP_RATE_PER_MIN", "60"))
CALL_TIMEOUT_S = int(os.getenv("MCP_CALL_TIMEOUT_S", "60"))


def _record_attempt(rec: Dict[str, Any]) -> None:
    """每次尝试落 `profile_events`（source=resilience）。**记账绝不允许带倒一次真实调用**。"""
    try:
        db.log_profile_event("resilience", "mcp_call",
                             "ok" if rec.get("ok") else (rec.get("kind") or "fail"),
                             rec.get("elapsed_ms"), trace_id=rec.get("call_id"), detail=rec)
    except Exception:  # noqa: BLE001
        pass
LIST_TTL_S = 60
DOC_CHARS_MAX = 160   # description 展示截断；**必须与 description_truncated 同时出现**

SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_servers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL,
    transport TEXT NOT NULL DEFAULT 'stdio',   -- stdio|http
    command TEXT, args TEXT DEFAULT '[]', env TEXT DEFAULT '{}',
    url TEXT, enabled INTEGER DEFAULT 1,
    description TEXT DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mcp_acl (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,            -- 'manager' / 'jcode' / '*'
    server_id TEXT,                    -- NULL = 任意 server
    tool_pattern TEXT NOT NULL,        -- fnmatch，如 'read_*' 或 '*'
    allow INTEGER NOT NULL DEFAULT 1,
    effect TEXT DEFAULT 'enforce'      -- P2 C2：enforce|shadow（shadow 只记「本应拒绝」，不拦）
);
"""

#: PT-20261110-01：存量 `mcp_servers` 幂等补的 9 列。**旧行新列留 NULL，不回填**
#: （`db.py:327-336` 的诚实纪律）—— NULL 就表示「手工注册，无来源」。
MCP_SERVER_EXTRA_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("source_id", "TEXT"),
    ("source_key", "TEXT"),
    ("registry_name", "TEXT"),
    ("version", "TEXT"),
    ("official_status", "TEXT"),
    ("trust", "TEXT DEFAULT 'manual'"),
    ("installed_at", "TEXT"),
    ("last_used_at", "TEXT"),
    ("use_count", "INTEGER NOT NULL DEFAULT 0"),
)

#: 两条新表在 `mcpregistry.SOURCES_SCHEMA`，由本模块 `ensure_schema()` 一并执行
#: ⇒ `main.py` 的 startup 接线一个字都不用动（已在调 `mcpgw.ensure_schema()`）。

_tool_cache: Dict[str, Tuple[float, list]] = {}
_rate: Dict[str, deque] = defaultdict(deque)


#: P2 C2：ACL 规则的**作用模式**。`shadow` ＝ 只记「本应拒绝」、**不拦**（灰度）。
ACL_EFFECTS = ("enforce", "shadow")


def ensure_schema():
    db.execute_script(SCHEMA)
    db.execute_script(mcpregistry.SOURCES_SCHEMA)
    # P2 C2：存量库幂等补 `effect` 列。**缺失=enforce**（与旧行为逐字一致 —— 灰度是选择进入的）。
    have = {r["name"] for r in db.query("PRAGMA table_info(mcp_acl)")}
    if "effect" not in have:
        db.execute("ALTER TABLE mcp_acl ADD COLUMN effect TEXT DEFAULT 'enforce'")
    # PT-20261110-01：mcp_servers 逐列幂等补；索引**一律建在 ALTER 之后**
    # （db.py:156-159 教训：列不存在就 CREATE INDEX ⇒ 存量库启动即挂）。
    have_srv = {r["name"] for r in db.query("PRAGMA table_info(mcp_servers)")}
    for col, decl in MCP_SERVER_EXTRA_COLUMNS:
        if col not in have_srv:
            db.execute("ALTER TABLE mcp_servers ADD COLUMN %s %s" % (col, decl))
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_mcp_servers_source"
        " ON mcp_servers(source_id, registry_name, version)"
        " WHERE source_id IS NOT NULL")
    mcpregistry.seed_default_source()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_rate(subject: str) -> None:
    window = _rate[subject]
    cut = time.monotonic() - 60
    while window and window[0] < cut:
        window.popleft()
    if len(window) >= RATE_PER_MIN:
        raise HTTPException(429, f"MCP 限流：{subject} 超过 {RATE_PER_MIN}/min")
    window.append(time.monotonic())


def _resolve_acl(rows: list, server_id: str, tool: str) -> Tuple[bool, str, List[int]]:
    """ACL 判定的**唯一真相**（纯函数，不碰 db，便于 L0 逐条断言）。

    入参 rows 必须是已经按 agent 筛过的规则行（含 `*` 通配行）。
    返回 (allowed, 人类可读理由, 决定性规则 id 列表)。

    判定顺序（09-24 定案，**刻意做成与插入顺序无关**）：
      1. 无一行覆盖本 server/tool → 若该 agent 完全没有规则行：放行（"首次接入零摩擦"）；
         若有规则但不覆盖：拒（白名单语义，未覆盖即拒）。
      2. 覆盖行里出现任何 `allow=0` → **拒**（deny 优先）。
      3. 否则 → 放行。

    为什么不再"取第一条匹配行定生死"：`mcp_acl` 除主键外零索引，今天靠 rowid 序看着稳定，
    一旦有人给 `agent_id` 建索引，查询计划从 `SCAN` 翻成 `SEARCH USING INDEX`，
    同一份数据的判定结果就会**翻面**（deny 抢先 = 原本放行的 agent 直接 403）。
    那是"优先级 = 插入顺序"的隐藏语义，实测复现过，故改为显式 deny 优先。
    """
    covering = _acl_covering(rows, server_id, tool)
    if not covering:
        if not rows:
            return True, "无规则行：默认放行（首次接入零摩擦）", []
        return False, "白名单未覆盖该工具", []
    denied = [int(r["id"]) for r in covering if not r["allow"]]
    if denied:
        return False, "命中显式 deny 规则", denied
    return True, "命中 allow 规则且无 deny 覆盖", [int(r["id"]) for r in covering]


def _acl_rows(agent_id: str) -> list:
    # ORDER BY id 只为让**日志与闸门**可复现；判定本身已不依赖顺序（见 _resolve_acl）。
    return db.query("SELECT * FROM mcp_acl WHERE agent_id IN (?, '*') ORDER BY id",
                    (agent_id,))


def _acl_effect(row: dict) -> str:
    """规则作用模式。**缺列/空值/null 一律折算 enforce**（旧行不得因为新列而变成不拦）。"""
    v = (row.get("effect") or "").strip().lower()
    return "shadow" if v == "shadow" else "enforce"


def _current_acl_mode() -> str:
    """运行时全局模式：模块变量为准（测试 monkeypatch 它即可），归一化兜底。"""
    return _acl_global_mode(MCP_ACL_MODE)


def _acl_covering(rows: list, server_id: str, tool: str) -> list:
    """覆盖本 server/tool 的规则行（不限 effect）。

    这是全文件**唯一**的 fnmatch 匹配入口（`test_no_duplicate_acl_implementation` 钉着）：
    `_resolve_acl` 与全局盘点的 rule_hit 都走这里，不许各抄一份匹配式。
    """
    return [r for r in rows
            if (not r["server_id"] or r["server_id"] == server_id)
            and fnmatch.fnmatch(tool, r["tool_pattern"] or "")]


def _shadow_record_view(rec) -> Optional[Dict[str, Any]]:
    """把一条盘点记录（db 行 / detail dict / 直传 dict）归一成聚合视图。

    纯函数：不碰 db。识别 `detail` 为 JSON 字符串或 dict 两种形态；
    `rule_hit` 缺失时由 `rules/shadow_rules` 是否非空推断——**有规则覆盖即不算零命中**。
    """
    if rec is None:
        return None
    try:
        outer = dict(rec)
    except Exception:  # noqa: BLE001
        return None
    detail: Dict[str, Any] = {}
    raw = outer.get("detail")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            detail = parsed if isinstance(parsed, dict) else {}
        except Exception:  # noqa: BLE001
            detail = {}
    elif isinstance(raw, dict):
        detail = raw
    merged = {**outer, **detail}
    subject = str(outer.get("subject") or detail.get("subject") or "")
    subj_server, _, subj_tool = subject.partition("/")
    server = (merged.get("server_id") or merged.get("server") or merged.get("server_name")
              or merged.get("name") or subj_server or "")
    tool = str(merged.get("tool") or subj_tool or "")
    if "rule_hit" in merged:
        rule_hit = bool(merged.get("rule_hit"))
    else:
        rule_hit = bool(merged.get("rules") or merged.get("shadow_rules")
                        or merged.get("decided_by"))
    if "would_deny" in merged:
        would_deny = bool(merged.get("would_deny"))
    elif "global_would_deny" in merged:
        would_deny = bool(merged.get("global_would_deny"))
    elif "shadow_would_deny" in merged:
        would_deny = bool(merged.get("shadow_would_deny"))
    else:
        would_deny = str(outer.get("status") or "") == "would_deny"
    return {"server_id": str(server), "server": str(server), "tool": tool,
            "agent_id": str(merged.get("agent_id") or ""),
            "rule_hit": rule_hit, "would_deny": would_deny}


def acl_shadow_report(records=None) -> dict:
    """T-16 聚合：从 shadow 盘点记录生「无规则命中却放行」清单 + 建议基线行。

    入参 `records` 可直接传记录列表（纯函数路径，L0 用）；为 `None` 时读既有事件面
    `profile_events` 里 `source='mcp_acl_shadow'` 的行。**只聚合、绝不写规则库**——
    基线行是供人审的文本（每 server 一行 `tool_pattern=*`），落库须人工走 `POST /mcp/acl`。
    逐规则 shadow 的 `would_deny`（有规则覆盖）不进零命中清单。
    """
    if records is None:
        try:
            records = db.query(
                "SELECT source,subject,status,detail,created_at FROM profile_events"
                " WHERE source='mcp_acl_shadow' ORDER BY id")
        except Exception:  # noqa: BLE001  无库/未建表时给空盘点，不炸读方
            records = []
    records = list(records or [])
    agg: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for rec in records:
        view = _shadow_record_view(rec)
        if not view or not view["server_id"]:
            continue
        if not view["would_deny"] or view["rule_hit"]:
            continue
        key = (view["server_id"], view["tool"], view["agent_id"])
        row = agg.get(key)
        if row is None:
            row = {"server_id": view["server_id"], "server": view["server_id"],
                   "tool": view["tool"], "agent_id": view["agent_id"],
                   "rule_hit": False, "would_deny": True, "count": 0}
            agg[key] = row
        row["count"] += 1
    no_rule_hit = [agg[k] for k in sorted(agg)]
    servers = sorted({r["server_id"] for r in no_rule_hit})
    baseline_lines = [
        f"agent_id=* server_id={sid} tool_pattern=* allow=1 effect=enforce"
        f"  # T-16 shadow 建议基线，人审后手工写入 mcp_acl（勿自动落库）"
        for sid in servers]
    mode = _current_acl_mode()
    return {"mode": mode, "acl_mode": mode,
            "total_records": len(records),
            "no_rule_hit": no_rule_hit,
            "uncovered": no_rule_hit,
            "allowed_without_rule": no_rule_hit,
            "servers": servers,
            "baseline_lines": baseline_lines,
            "baseline": baseline_lines}


def _acl_check(agent_id: Optional[str], server_id: str, tool: str) -> dict:
    """ACL 判定（P2 C2 起**返回决定对象**而不是只抛异常）。

    灰度口径（刻意做成两层算）：
      · **实际决定**只由 `enforce` 规则算出 —— shadow 规则对生死**零影响**；
      · 另把 `enforce+shadow` 全量算一遍；两者不一致（全量会拒、实际放行）⇒ 记一条
        `mcp_acl_shadow` 的 `would_deny`，供「新规则先跑一段再上任」。
    shadow 规则**只会多说话，不会少拦**：实际为拒时照旧 403。

    T-16 全局盘点（`MCP_ACL_MODE`，默认 `shadow`）：实际放行但**无任何规则覆盖**
    （不限 effect）时，再记一条同名事件（`kind=no_rule_hit, would_deny=true`），
    表示「第二阶段翻 default-deny 后此调用将被拒」。命中规则则不记全局
    `would_deny`（逐规则 shadow 另算）。全局 `enforce` 是第二阶段预留分支：
    本单默认不走它，只有显式把开关设成 `enforce` 才把零命中翻成 403。
    两类盘点互斥（零命中 ⇒ 无 shadow 规则可致 would_deny），故每次放行至多一条事件。
    """
    aid = (agent_id or "anon").strip() or "anon"   # 缺省身份折算成 anon，受 `*` 规则约束
    # 改前：`if not agent_id: return` —— agent_id 来自请求体自报，留空即跳过整套 ACL；
    # 那 4 条规则（guest 全拒 / * 对 ekko 全拒）看起来"已配置"，实际全是装饰。
    rows = _acl_rows(aid)
    enforced = [r for r in rows if _acl_effect(r) == "enforce"]
    allowed, reason, by = _resolve_acl(enforced, server_id, tool)
    mode = _current_acl_mode()
    rule_hit = bool(_acl_covering(rows, server_id, tool))
    decision = {"allowed": allowed, "reason": reason, "rules": by,
                "shadow_would_deny": False, "shadow_rules": [],
                "acl_mode": mode, "mode": mode, "rule_hit": rule_hit,
                "would_deny": False, "global_would_deny": False}
    if allowed:
        # 第二阶段（T-16，2026-12-16 用户裁定起生产 .env = enforce）：零命中翻 403。
        # 拒前先落一条 `mcp_acl_enforce` 事件（验收要求「被拒且事件可见」；
        # 记账不得吃掉真正的 403）。
        if mode == "enforce" and not rule_hit:
            try:
                db.log_profile_event(
                    "mcp_acl_enforce", f"{server_id}/{tool}", "denied", None,
                    detail={"agent_id": aid, "server_id": server_id,
                            "server": server_id, "tool": tool,
                            "rule_hit": False, "would_deny": True,
                            "acl_mode": mode, "reason": reason,
                            "actual": "deny（enforce 零命中默认拒绝）"})
            except Exception:  # noqa: BLE001  审计记账不得吃掉 403
                pass
            raise HTTPException(
                403, f"ACL 拒绝 {aid} 调用 {server_id}/{tool}：{reason}"
                     "；MCP_ACL_MODE=enforce 无规则命中默认拒绝")
        per_rule_would_deny = False
        s_reason = reason
        shadows = [r for r in rows if _acl_effect(r) == "shadow"]
        if shadows:
            s_allowed, s_reason, s_by = _resolve_acl(rows, server_id, tool)
            if not s_allowed:
                per_rule_would_deny = True
                decision["shadow_would_deny"] = True
                decision["shadow_rules"] = [int(i) for i in s_by]
        global_would_deny = (mode == "shadow" and not rule_hit)
        decision["global_would_deny"] = bool(global_would_deny)
        decision["would_deny"] = bool(per_rule_would_deny or global_would_deny)
        if mode == "shadow" and decision["would_deny"]:
            kind = "no_rule_hit" if global_would_deny else "shadow_rule"
            try:
                db.log_profile_event(
                    "mcp_acl_shadow", f"{server_id}/{tool}", "would_deny", None,
                    detail={"agent_id": aid, "server_id": server_id,
                            "server": server_id, "tool": tool,
                            "rule_hit": rule_hit, "would_deny": True,
                            "global_would_deny": bool(global_would_deny),
                            "acl_mode": mode, "kind": kind,
                            "reason": s_reason if per_rule_would_deny else reason,
                            "rules": decision["shadow_rules"],
                            "actual": "allow（shadow 不拦）"})
            except Exception:  # noqa: BLE001  记账不得带倒一次真实调用
                pass
        return decision
    raise HTTPException(403, f"ACL 拒绝 {aid} 调用 {server_id}/{tool}：{reason}"
                        + (f"（规则 {by}）" if by else ""))


def _runtime_server(server: dict, runtime_env: Optional[dict] = None) -> dict:
    """把**调用时注入**的凭据折进一份 server 副本，绝不写回 db。

    刻意不改 `_session_for` 的签名：现有 L0 用 1 参替身 mock 它（`test_mcp_registry`
    / `test_mcp_idempotency_l0` / `test_mcp_acl_shadow_l0`），加参数会让那批红向
    用例集体假红。URL 的 `${VAR}`（来自 `mcpregistry.split_credential_url`）在这里
    替换，缺变量直接报出来，不静默发一个必然失败的请求。
    """
    out = dict(server)
    if out["transport"] == "http":
        url, missing = mcpregistry.resolve_url(out["url"], runtime_env)
        if missing:
            raise HTTPException(400, "缺少运行时凭据 %s（请在 env 中注入，不落库）"
                                % ",".join(missing))
        out["url"] = url
    elif runtime_env:
        env = {k: str(v) for k, v in json.loads(out["env"] or "{}").items()}
        env.update({k: str(v) for k, v in runtime_env.items()})
        out["env"] = json.dumps(env)
    return out


async def _session_for(server: dict) -> Tuple[AsyncExitStack, ClientSession]:
    stack = AsyncExitStack()
    if server["transport"] == "http":
        # mcp SDK 各版本返回 2 或 3 元组，取前两个即可（旧代码按 3 元组解包，在 2.x 下会 ValueError）
        _tup = await stack.enter_async_context(
            streamable_http_client(server["url"]))
        read, write = _tup[0], _tup[1]
    else:
        params = StdioServerParameters(
            command=server["command"],
            args=json.loads(server["args"] or "[]"),
            env={k: str(v) for k, v in json.loads(server["env"] or "{}").items()} or None)
        read, write = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return stack, session


class ServerIn(BaseModel):
    name: str
    transport: str = "stdio"
    command: Optional[str] = None
    args: Optional[list] = None
    env: Optional[dict] = None
    url: Optional[str] = None
    description: str = ""


@router.post("/mcp/servers")
async def add_server(body: ServerIn, request: Request):
    if body.transport not in ("stdio", "http"):
        raise HTTPException(400, "transport 仅支持 stdio|http")
    if body.transport == "stdio" and not body.command:
        raise HTTPException(400, "stdio 需要 command")
    if body.transport == "http" and not body.url:
        raise HTTPException(400, "http 需要 url")
    # P2 C5：出站准入。注册处拦一次（挡住直白的内网/元数据写法），调用处再拦一次。
    # 两处都拦是因为**注册先于调用**：库里的旧行可能来自本项落地之前。
    if body.url:
        why = outbound.check_url(body.url, allow_private=MCP_ALLOW_PRIVATE)
        if why:
            raise HTTPException(400, "出站准入拒绝：%s" % why)
    sid = f"{int(time.time()*1000):x}"
    now = _now()
    db.execute(
        "INSERT INTO mcp_servers(id,name,transport,command,args,env,url,description,created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (sid, body.name, body.transport, body.command,
         json.dumps(body.args or []), json.dumps(body.env or {}),
         body.url, body.description, now, now))
    # env 装的是凭据 ⇒ 只记布尔，绝不记值（审计行会成为下一次导出的正文）
    db.log_asset_event("mcp_server", sid, "create", writeauth.actor_of(request),
                       {"name": body.name, "transport": body.transport,
                        "has_env": bool(body.env), "url": body.url})

    return {"id": sid, "status": "added"}


@router.get("/mcp/servers")
async def list_servers():
    rows = db.query("SELECT * FROM mcp_servers ORDER BY created_at")
    for r in rows:
        r["args"] = json.loads(r["args"] or "[]")
        r["env"] = "(redacted)" if r["env"] and json.loads(r["env"]) else "{}"
    # P1-2：职责边界可见化 —— hub.mcp_servers 是 hub 进程内编排/注册表/ACL 的执行面；
    # magpie library.mcp 是往各 agent 分发 MCP 的分发面（由 magpie MCP router 承接）。
    # 两者可以同名但语义不同；这里只读并排暴露 + 标重名，不在两边互写（各自权威）。
    try:
        import magpie_client
        ml, merr = magpie_client.library_mcp_list()
    except Exception as e:  # noqa: BLE001 —— 互调失败不得让 MCP 页 500
        ml, merr = [], "%s: %s" % (type(e).__name__, str(e)[:160])
    hub_names = {str(r.get("name") or "") for r in rows if r.get("name")}
    lib_names = {str(s.get("name") or "") for s in ml if s.get("name")}
    for s in ml:
        s["in_hub"] = str(s.get("name") or "") in hub_names
    return {
        "servers": rows,
        "magpie_library": ml,
        "magpie_error": merr,
        "duplicates": sorted(hub_names & lib_names),
        "boundary": {
            "hub": "进程内聚合/调用/ACL（:3102 /mcp/*）+ 注册表缓存",
            "magpie": "向各 agent 分发 MCP（library.json + MCP router :3425/mcp/*）",
        },
    }


@router.delete("/mcp/servers/{sid}")
async def del_server(sid: str, request: Request):
    if not db.execute("DELETE FROM mcp_servers WHERE id=?", (sid,)):
        raise HTTPException(404, "server not found")
    _tool_cache.clear()
    db.log_asset_event("mcp_server", sid, "delete", writeauth.actor_of(request))
    return {"status": "deleted"}


class ServerProbe(BaseModel):
    """PT-20261110-01：probe 扩到 http + 运行时凭据。`command` 改可选以兼容
    现有前端 `probeServer()`（仍只发 command/args）。`env` 的值只在本次请求内存里。"""
    transport: str = "stdio"
    command: Optional[str] = None
    args: list = []
    url: Optional[str] = None
    env: dict = {}


@router.post("/mcp/servers/probe")
async def probe_server(body: ServerProbe):
    """临时起 server 看它有哪些工具（不落库）——添加前的'预览'语义。"""
    if body.transport == "http":
        if not body.url:
            raise HTTPException(400, "http 需要 url")
        why = mcpregistry.check_probe_url(body.url, MCP_ALLOW_PRIVATE)
        if why:
            raise HTTPException(400, "出站准入拒绝：%s" % why)
        fake = {"transport": "http", "url": body.url,
                "command": None, "args": "[]", "env": "{}"}
    elif body.transport == "stdio":
        if not body.command:
            raise HTTPException(400, "stdio 需要 command")
        fake = {"transport": "stdio", "command": body.command,
                "args": json.dumps(body.args), "env": "{}", "url": None}
    else:
        raise HTTPException(400, "transport 仅支持 stdio|http")
    tools = await _list_tools(fake, use_cache=False, runtime_env=body.env)
    return {"tools": [{"name": t.name, "description": (t.description or "")[:120]}
                      for t in tools]}


async def _list_tools(server: dict, use_cache: bool = True,
                      runtime_env: Optional[dict] = None):
    """列某 server 的工具。`use_cache=False` 给 probe 用——
    probe 是"改完 server 代码后预览"的语义，吃 60s 缓存会**静默给出旧工具表**，
    属于本机最禁的"全绿但信息是旧的"那一族。"""
    # PT-20261110-01：旧写法 `server["id"] if "id" in server else server["command"]`
    # 在 http fake（既无 id 又无 command）上直接 KeyError。改成三者兜底。
    key = (server.get("id") or server.get("url") or server.get("command") or "")
    hit = _tool_cache.get(key)
    if use_cache and hit and time.monotonic() - hit[0] < LIST_TTL_S:
        return hit[1]
    async with AsyncExitStack() as outer:
        stack, session = await _session_for(_runtime_server(server, runtime_env))
        outer.push_async_callback(stack.aclose)
        resp = await asyncio.wait_for(session.list_tools(), timeout=30)
        tools = resp.tools
    if use_cache:
        _tool_cache[key] = (time.monotonic(), tools)
    return tools


class AclIn(BaseModel):
    agent_id: str
    tool_pattern: str
    server_id: Optional[str] = None
    allow: bool = True
    # P2 C2：`enforce`（默认）| `shadow`（只记「本应拒绝」不拦——新规则先灰度）
    effect: str = "enforce"


@router.post("/mcp/acl")
async def add_acl(body: AclIn, request: Request):
    aid = None
    if body.server_id:
        rows = db.query("SELECT id FROM mcp_servers WHERE id=? OR name=?",
                        (body.server_id, body.server_id))
        # 空列表时 [0] 抛 IndexError ⇒ 500，且看不出是"传了个不存在的 server"；
        # 语义上就是 404，调用方可据此区分参数错与内部故障。
        if not rows:
            raise HTTPException(404, f"mcp server 不存在: {body.server_id}")
        aid = rows[0]["id"]
    if body.effect not in ACL_EFFECTS:
        raise HTTPException(400, "effect 必须是 %s" % (list(ACL_EFFECTS),))
    db.execute("INSERT INTO mcp_acl(agent_id,server_id,tool_pattern,allow,effect)"
               " VALUES(?,?,?,?,?)",
               (body.agent_id, aid, body.tool_pattern, 1 if body.allow else 0, body.effect))
    db.log_asset_event("mcp_acl", str(aid or "*"), "bind", writeauth.actor_of(request),
                       {"agent_id": body.agent_id, "tool_pattern": body.tool_pattern,
                        "allow": bool(body.allow), "effect": body.effect})
    return {"status": "added"}


@router.get("/mcp/acl")
async def list_acl():
    return {"rules": db.query("SELECT * FROM mcp_acl ORDER BY id")}


@router.delete("/mcp/acl/{acl_id}")
async def del_acl(acl_id: int, request: Request):
    row = db.query("SELECT agent_id,server_id,tool_pattern,allow FROM mcp_acl WHERE id=?",
                   (acl_id,))
    if not db.execute("DELETE FROM mcp_acl WHERE id=?", (acl_id,)):
        raise HTTPException(404, "rule not found")
    db.log_asset_event("mcp_acl", str(acl_id), "unbind", writeauth.actor_of(request),
                       dict(row[0]) if row else None)
    return {"status": "deleted"}


def _tool_shape(t) -> Dict[str, Any]:
    """把 mcp SDK 的 Tool 对象摊平成门面输出。**必须带 inputSchema**：
    改前只出 4 个键，调用方拿不到参数 schema，而前端是个自由 JSON 文本框——
    等于让 agent 猜参数名（09-24 侦察实测 mcp 2.1.1 的 `Tool` 有 `input_schema`，
    别名 `inputSchema`，缓存里存的就是真 Tool 对象 ⇒ 补 schema 零协议改动）。
    description 仍可截断，但**截断必须留痕**（`description_truncated` + 原长度），
    静默截断会让"这个工具就是这么个用途"的假象进 agent 上下文。"""
    desc = t.description or ""
    d: Dict[str, Any] = {"name": t.name, "description": desc[:DOC_CHARS_MAX]}
    if len(desc) > DOC_CHARS_MAX:
        d["description_truncated"] = True
        d["description_chars"] = len(desc)
    # P2 C17：描述质量（模板归一 + 完备性三态）。**对原始 desc 判定**，不吃上面的截断。
    d["description_quality"] = tooldesc.quality(desc)
    schema = None
    got = None
    try:  # 优先走 pydantic 别名（不同 mcp 版本属性名是 input_schema / inputSchema）
        dumped = t.model_dump(by_alias=True)
        # ⚠ 用「是不是 dict」判定，不用真值判定：无参工具的 inputSchema 就是 {}
        #   （闸门 test_envelope_all_ok_has_empty_note 抓出来的：写 `a or b` 会把
        #    合法的「真的没参数」误报成 schema_missing，白给 agent 一条假警告。）
        if isinstance(dumped.get("inputSchema"), dict):
            got = dumped["inputSchema"]
        elif isinstance(dumped.get("input_schema"), dict):
            got = dumped["input_schema"]
    except Exception:  # noqa: BLE001
        got = (getattr(t, "input_schema", None)
               if isinstance(getattr(t, "input_schema", None), dict) else None)
        if got is None and isinstance(getattr(t, "inputSchema", None), dict):
            got = t.inputSchema
    if got is None:
        d["inputSchema"] = {}
        d["schema_missing"] = True   # 拿不到 schema 要**说出来**，不能给个空 dict 当"没有参数"
    else:
        d["inputSchema"] = got
    return d


@router.get("/mcp/tools")
async def aggregated_tools():
    """聚合工具清单（门面信封：逐 server 的 `backends[]/degraded/note/took_ms`）。

    旧键 `tools`/`count`/`errors` 一个不动——前端 `loadMcp()` 与 `pickTool()` 在吃它们。
    """
    t0 = time.monotonic()
    out, errors, backends = [], {}, []
    servers = db.query("SELECT * FROM mcp_servers WHERE enabled=1 ORDER BY created_at")
    for s in servers:
        bs = int((time.monotonic() - t0) * 1000)
        try:
            tools = await _list_tools(dict(s))
            for t in tools:
                item = _tool_shape(t)
                item.update({"server": s["id"], "server_name": s["name"]})
                out.append(item)
            backends.append({"name": s["name"], "ok": True, "count": len(tools),
                             "ms": int((time.monotonic() - t0) * 1000) - bs,
                             "error": None})
        except Exception as e:  # noqa: BLE001  # 单路挂≠整体挂：如实记 degraded，继续跑下一路
            errors[s["name"]] = repr(e)[:200]
            backends.append({"name": s["name"], "ok": False, "count": 0,
                             "ms": int((time.monotonic() - t0) * 1000) - bs,
                             "error": repr(e)[:200]})
    degraded = [b["name"] for b in backends if not b["ok"]]
    resp: Dict[str, Any] = {
        "tools": out, "count": len(out), "errors": errors,
        "backends": backends, "degraded": degraded,
        "took_ms": int((time.monotonic() - t0) * 1000),
    }
    notes = []
    if degraded:
        notes.append(f"{len(degraded)} 个 server 列工具失败，清单不完整：{','.join(degraded)}")
    if any(x.get("description_truncated") for x in out):
        notes.append(f"部分 description 已截到 {DOC_CHARS_MAX} 字（见 description_truncated）")
    if any(x.get("schema_missing") for x in out):
        notes.append("部分工具未给出 inputSchema（上游没返回，参数名需自查）")
    resp["note"] = "；".join(notes)
    # P2 C17：质量分布（门面的一等输出，供面板显示「本机工具描述完备率」）。
    _by_v = {"complete": 0, "partial": 0, "insufficient": 0}
    for x in out:
        v = (x.get("description_quality") or {}).get("verdict")
        if v in _by_v:
            _by_v[v] += 1
    resp["description_quality"] = dict(_by_v, total=len(out))
    return resp


@router.get("/mcp/select")
async def select_tools(task: str = "", n: int = 8, agent: str = ""):
    """按任务描述裁剪工具子集（P2 C17；手册：「按任务裁剪工具集」）。

    手册第 15 章：面对开放任务的 Agent 应「根据任务描述寻找候选，只把相关 Tool 说明放入
    Context，避免预先加载所有服务的完整 Schema」。本端点即那条通道的**只读门面**：

    - 先取聚合清单（复用 `/mcp/tools` 的 `_tool_shape`，**同源**，不另写一份扫描）；
    - 用 `tooldesc.select` 打分裁剪（复用 `skill_relevance` 的 BM25F，不建第二套口径）；
    - 若给了 `agent`，**顺带叠 ACL**：`allowed=false` 的工具从裁剪结果里剔除
      （否则会把「相关但你无权调」的工具塞进上下文，再在调用时 403 —— 那是让 agent 白试）。

    **如实报被裁掉多少**（`considered/selected/dropped`）——裁剪本身必须可解释，
    不能让调用方以为「工具就这么几个」。选不出时给 `why`，不返回看着像「没有相关工具」的空表。
    """
    t0 = time.monotonic()
    agg = await aggregated_tools()
    tools = agg.get("tools") or []
    cleaned = [{"name": x.get("name"), "description": x.get("description") or "",
                "server": x.get("server"), "server_name": x.get("server_name"),
                "description_quality": x.get("description_quality")}
               for x in tools]
    sel = tooldesc.select(task, cleaned, n=n)
    dropped_acl = 0
    if agent.strip():
        rows = _acl_rows(agent.strip())
        kept = []
        for it in sel.get("items") or []:
            allowed, _reason, _by = _resolve_acl(rows, it.get("server"), it.get("name"))
            if allowed:
                kept.append(it)
            else:
                dropped_acl += 1
        sel["items"] = kept
        sel["selected"] = len(kept)
        sel["dropped_acl"] = dropped_acl
    sel["took_ms"] = int((time.monotonic() - t0) * 1000)
    return sel


class RegistryIn(BaseModel):
    agent: str = "manager"


@router.get("/mcp/registry")
async def tool_registry(agent: str = ""):
    """工具注册表面门：某个 agent 视角下「有哪些工具 + 能不能调 + 被哪条规则决定」。

    为什么要它：ACL 的判定此前**只在 403 那一刻可见**，运维在前端看到 4 条规则
    却推不出「manager 到底能调哪些」——而 hub 的口径是门面 + ACL + 审计，
    "可解释的生效策略"本就该是门面的一等输出。**不新建表**，纯派生视图。
    """
    t0 = time.monotonic()
    aid = (agent or "anon").strip() or "anon"
    rows = _acl_rows(aid)
    servers = db.query("SELECT * FROM mcp_servers WHERE enabled=1 ORDER BY created_at")
    out, backends = [], []
    for s in servers:
        bs = int((time.monotonic() - t0) * 1000)
        try:
            tools = await _list_tools(dict(s))
            items = []
            for t in tools:
                allowed, reason, by = _resolve_acl(rows, s["id"], t.name)
                items.append({"name": t.name, "allowed": allowed,
                              "reason": reason, "decided_by": by})
            out.append({"server": s["id"], "server_name": s["name"],
                        "enabled": True, "tools": items,
                        "allowed_count": sum(1 for i in items if i["allowed"])})
            backends.append({"name": s["name"], "ok": True, "count": len(items),
                             "ms": int((time.monotonic() - t0) * 1000) - bs, "error": None})
        except Exception as e:  # noqa: BLE001
            out.append({"server": s["id"], "server_name": s["name"], "enabled": True,
                        "tools": [], "allowed_count": 0, "error": repr(e)[:200]})
            backends.append({"name": s["name"], "ok": False, "count": 0,
                             "ms": int((time.monotonic() - t0) * 1000) - bs,
                             "error": repr(e)[:200]})
    return {"agent": aid, "rules": [{"id": int(r["id"]), "agent_id": r["agent_id"],
                                     "server_id": r["server_id"],
                                     "tool_pattern": r["tool_pattern"],
                                     "allow": int(r["allow"])} for r in
                                    db.query("SELECT * FROM mcp_acl ORDER BY id")
                                    if r["agent_id"] in (aid, "*")],
            "servers": out, "count": len(out),
            "backends": backends,
            "degraded": [b["name"] for b in backends if not b["ok"]],
            "semantics": "deny 优先，与插入顺序无关；无规则行则默认放行；有规则未覆盖则拒",
            "note": "生效策略为派生视图，判定与 _acl_check 同源（_resolve_acl 是唯一真相）",
            "took_ms": int((time.monotonic() - t0) * 1000)}


class CallIn(BaseModel):
    server: str            # server id 或 name
    tool: str
    args: dict = {}
    agent_id: Optional[str] = None
    #: PT-20261110-01：调用时注入的凭据（替换 url 里的 `${VAR}` / 并入 stdio env）。
    #: **只在本次请求内存里存在，绝不写回 mcp_servers**。
    env: dict = {}


async def _call_one(body: CallIn) -> dict:
    """单次 MCP 工具调用的**唯一实现**。

    `POST /mcp/call` 与 `POST /mcp/run` 都走这里 —— 复制一份调用逻辑就会让
    ACL / 幂等键 / resilience / 审计出现第二套漂移（本仓「两套并行实现只修一套」
    的复发点）。失败以 `out.ok=False` 返回，由调用方决定要不要转成 502。
    """
    # 确保 db 已初始化（manager 调 mcp_call 路径可能绕过 main.py init）
    # ⚠ 09-24 改：以前是无条件 `init_db(config.Config().db_path)`，而 init_db 会把**全局连接重指**。
    #   生产上看似无害（路径相同），但：① 任何 in-process 测试一发 /mcp/call 就会从 tmp 库
    #   切到生产库，后续写入全落在真库上（本机已实际造成一次污染，见 PENDING-TASKS 当日台账）；
    #   ② P0 往 init_db 里加了 wal_checkpoint(TRUNCATE)，本意“只在启动时收一次”，
    #   按次重进＝每次工具调用都与 4 个后台写循环抢 checkpoint。故改成「没连接才初始化」。
    if not db.is_open():
        try:
            db.init_db(config.Config().db_path)
        except Exception:  # noqa: BLE001
            pass
    _check_rate(body.agent_id or "anon")
    rows = db.query("SELECT * FROM mcp_servers WHERE enabled=1 AND (id=? OR name=?)",
                    (body.server, body.server))
    if not rows:
        raise HTTPException(404, f"MCP server 未注册: {body.server}")
    # P2 C5：调用前再过一次出站准入 —— 库里可能有**本项落地之前**注册的行。
    # 零网络开销（纯字符串/ipaddress 判定，不做 DNS）。
    srv = rows[0]
    if srv.get("url"):
        why = outbound.check_url(srv["url"], allow_private=MCP_ALLOW_PRIVATE)
        if why:
            raise HTTPException(400, "该 server 地址被出站准入拒绝：%s" % why)
    server = dict(rows[0])
    acl_decision = _acl_check(body.agent_id, server["id"], body.tool)
    # P1-6 接线②：**逻辑调用**的标识与幂等键（2026-10-16）。
    #   `call_id`：一次逻辑调用的标识，**跨 attempt 不变**（用于把同一件事的多次尝试归到一起）；
    #   `idempotency_key`：由 (server, tool, 规范化 args) 确定性导出 —— 与调用方无关、**绝不吃时间戳/随机数**
    #     ⇒ 同一个逻辑请求重发多次也得到同一把键，下游据此可判「这件事是否已经发生过」。
    #   ⚠ **刻意不自动重试**（`attempts=1`）：MCP 工具的副作用未知（可能是写），
    #   盲目重试 = 可能重复执行。本项只把「可幂等」这件事**变成可用信息**；
    #   要重试必须逐点显式决定（模块口径：接入不是全局默认）。
    call_id = resilience.new_call_id()
    idem = resilience.idempotency_key(
        "mcp_call", server["id"], body.tool,
        json.dumps(body.args or {}, sort_keys=True, ensure_ascii=False))
    t0 = time.monotonic()
    status = "success"
    try:
        async with AsyncExitStack() as outer:
            stack, session = await _session_for(_runtime_server(server, body.env))
            outer.push_async_callback(stack.aclose)

            async def _once():
                return await asyncio.wait_for(
                    session.call_tool(body.tool, body.args), timeout=CALL_TIMEOUT_S)
            result = await resilience.instance.acall(
                resilience.breaker_key(f"mcp:{server['id']}", body.tool), _once,
                attempts=1, sleep_budget_s=0.0,
                record=_record_attempt, call_id=call_id)
        texts = [c.text for c in (result.content or []) if getattr(c, "type", "") == "text"]
        is_err = bool(getattr(result, "is_error", False))
        out = {"ok": not is_err,
               "content": "\n".join(texts)[:20000],
               "is_error": is_err,
               "call_id": call_id, "idempotency_key": idem}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        status = "fail"
        out = {"ok": False, "error": repr(e)[:500],
               "call_id": call_id, "idempotency_key": idem}
    finally:
        db.log_profile_event("mcp_call", f"{server['name']}/{body.tool}", status,
                             int((time.monotonic() - t0) * 1000),
                             detail={"agent_id": body.agent_id, "call_id": call_id,
                                     "idempotency_key": idem,
                                     # P2 C2：影子规则「本应拒绝」的可查证据
                                     "acl_shadow_would_deny": (acl_decision or {}).get("shadow_would_deny"),
                                     "acl_shadow_rules": (acl_decision or {}).get("shadow_rules"),
                                     # T-16：全局盘点三元组（模式/是否命中/将来是否会拒）
                                     "acl_mode": (acl_decision or {}).get("acl_mode"),
                                     "acl_rule_hit": (acl_decision or {}).get("rule_hit"),
                                     "acl_would_deny": (acl_decision or {}).get("would_deny")})
    # PT-20261110-01 ④「用过的服务器持久化」：成功才计一次，记账失败不倒带调用。
    if out.get("ok"):
        try:
            db.execute("UPDATE mcp_servers SET use_count=COALESCE(use_count,0)+1,"
                       " last_used_at=? WHERE id=?", (_now(), server["id"]))
        except Exception:  # noqa: BLE001
            pass
    return out


@router.post("/mcp/call")
async def mcp_call(body: CallIn):
    out = await _call_one(body)
    if not out.get("ok"):
        raise HTTPException(502, json.dumps(out, ensure_ascii=False))
    return out


# ══════════════════════════════════════════════════════════════════════════
# PT-20261110-01 · 源 / 目录 / 安装 / 一键编排
#
# 命名避撞：`/mcp/registry` 已是「agent 视角工具注册表派生视图」（:473，
# tests/test_mcp_registry.py 钉着）⇒ 源一律 `/mcp/sources`、本地目录 `/mcp/catalog`。
# 写路由全部由 main.py 的全局 write_gate 覆盖，另在 authz.WRITE_ROUTE_SCOPES 登记。
# ══════════════════════════════════════════════════════════════════════════

class SourceIn(BaseModel):
    kind: str = "official_registry"
    label: str = ""
    base_url: str


class SourcePatchIn(BaseModel):
    label: Optional[str] = None
    enabled: Optional[bool] = None
    base_url: Optional[str] = None


class SyncIn(BaseModel):
    search: str = ""
    force: bool = False


class InstallIn(BaseModel):
    cache_key: str
    auto: bool = False
    name: str = ""


class RunIn(BaseModel):
    task: str = ""
    agent_id: str = "manager"
    auto_install: bool = False
    n: int = 8
    mode: str = "plan"          # plan（默认 dry）| exec
    cache_key: str = ""         # 指定安装哪张卡；空 = 用发现结果 top-1
    server: str = ""            # exec 指定目标 server（id/name）
    tool: str = ""              # exec 指定目标 tool
    call_args: dict = {}        # 结构化参数由调用方给，不让 hub 引入 LLM 猜参数
    call_env: dict = {}         # 运行时凭据，绝不落库


def _err(exc: Exception) -> HTTPException:
    """把逻辑层的 ValueError/LookupError/PermissionError 翻成带人话的 4xx。"""
    if isinstance(exc, LookupError):
        return HTTPException(404, str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(403, str(exc))
    return HTTPException(400, str(exc))


@router.get("/mcp/sources")
async def list_sources():
    return {"sources": mcpregistry.source_list(),
            "default_base_url": mcpregistry.OFFICIAL_REGISTRY}


@router.post("/mcp/sources")
async def add_source(body: SourceIn, request: Request):
    try:
        res = mcpregistry.source_add(body.kind, body.label, body.base_url)
    except (ValueError, LookupError, PermissionError) as e:
        raise _err(e)
    db.log_asset_event("mcp_source", res.get("id") or "deduped",
                       "create" if not res.get("deduped") else "update",
                       writeauth.actor_of(request),
                       {"kind": body.kind, "base_url": body.base_url})
    return res


@router.patch("/mcp/sources/{sid}")
async def patch_source(sid: str, body: SourcePatchIn, request: Request):
    try:
        res = mcpregistry.source_patch(sid, body.label, body.enabled, body.base_url)
    except (ValueError, LookupError, PermissionError) as e:
        raise _err(e)
    db.log_asset_event("mcp_source", sid, "update", writeauth.actor_of(request),
                       {"enabled": body.enabled, "label": body.label})
    return res


@router.delete("/mcp/sources/{sid}")
async def delete_source(sid: str, request: Request):
    try:
        res = mcpregistry.source_delete(sid)
    except (ValueError, LookupError, PermissionError) as e:
        raise _err(e)
    db.log_asset_event("mcp_source", sid, "delete", writeauth.actor_of(request))
    return res


@router.post("/mcp/sources/{sid}/sync")
async def sync_source(sid: str, body: SyncIn, request: Request):
    """手动抓一次源。失败不清空旧缓存，`degraded/last_error` 如实回。"""
    try:
        res = mcpregistry.sync_source(sid, body.search, body.force)
    except (ValueError, LookupError, PermissionError) as e:
        raise _err(e)
    db.log_asset_event("mcp_source", sid, "update", writeauth.actor_of(request),
                       {"pages": res.get("pages"), "fetched": res.get("fetched"),
                        "degraded": res.get("degraded")})
    return res


@router.get("/mcp/sources/{sid}/servers")
async def source_servers(sid: str, limit: int = 100):
    rows = db.query(
        "SELECT cache_key,name,version,title,description,status,is_latest,"
        " transport_hint,has_secret,fetched_at FROM mcp_source_cache"
        " WHERE source_id=? ORDER BY name LIMIT ?", (sid, min(max(limit, 1), 500)))
    return {"servers": [dict(r) for r in rows], "count": len(rows)}


@router.get("/mcp/catalog")
async def catalog(q: str = "", n: int = 20, status: str = "active"):
    """可装池派生视图 + 按任务 BM25F 发现（纯本地缓存，零网络零费用）。"""
    if status != "active":
        raise HTTPException(400, "status 只支持 active（deprecated/deleted 不入可装池）")
    return mcpregistry.catalog(q, n)


@router.post("/mcp/install")
async def install_server(body: InstallIn, request: Request):
    """把缓存卡落库成 `mcp_servers`。凭据值不落库，URL 只留 `${VAR}` 占位。"""
    try:
        prepared = mcpregistry.prepare_install(body.cache_key, auto=body.auto)
    except (ValueError, LookupError, PermissionError) as e:
        raise _err(e)
    spec = prepared["spec"]
    sid = f"{int(time.time()*1000):x}"
    now = _now()
    # 幂等：同 (source_id, registry_name, version) 已装过就回既有行
    dup = db.query(
        "SELECT id FROM mcp_servers WHERE source_id=? AND registry_name=? AND version=?",
        (prepared["source_id"], prepared["registry_name"], prepared["version"]))
    if dup:
        return {"id": dup[0]["id"], "status": "deduped", "installed": False}
    name = (body.name or "").strip()[:80] or prepared["registry_name"].split("/")[-1]
    db.execute(
        "INSERT INTO mcp_servers(id,name,transport,command,args,env,url,enabled,"
        "description,created_at,updated_at,source_id,source_key,registry_name,"
        "version,official_status,trust,installed_at,use_count) "
        "VALUES(?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,0)",
        (sid, name, spec["transport"], spec["command"],
         json.dumps(spec["args"]), json.dumps(spec["env"]),
         spec["url"], prepared["description"], now, now,
         prepared["source_id"], body.cache_key, prepared["registry_name"],
         prepared["version"], prepared["official_status"], prepared["trust"], now))
    _tool_cache.clear()
    db.log_asset_event(
        "mcp_server", sid, "create", writeauth.actor_of(request),
        {"name": name, "transport": spec["transport"],
         "source_id": prepared["source_id"], "registry_name": prepared["registry_name"],
         "version": prepared["version"], "trust": prepared["trust"],
         # env 里只有非敏感默认值；secret 只记名字，绝不记值
         "has_env": bool(spec["env"]),
         "required_secrets": spec["required_secrets"]})
    if body.auto:
        db.log_profile_event("mcp_source", "install_auto", "success", None,
                             detail={"cache_key": body.cache_key, "server_id": sid})
    return {"id": sid, "status": "installed", "installed": True,
            "name": name, "spec": spec}


@router.post("/mcp/run")
async def mcp_run(body: RunIn, request: Request):
    """「我只要结果」：discover →（可选 install）→ select → call 一次收在 hub 内。

    `mode=plan`（默认）是 dry：只读本地库与缓存，**不写盘、不联网、不拉起进程、
    不花钱**；`mode=exec` 才执行。`auto_install` 默认 false，且只对 top-1 生效。
    """
    t0 = time.monotonic()
    if body.mode not in ("plan", "exec"):
        raise HTTPException(400, "mode 仅支持 plan|exec")
    out: Dict[str, Any] = {
        "task": body.task, "mode": body.mode, "agent_id": body.agent_id,
        "auto_install": body.auto_install,
        "discovered": [], "installed": [], "selected": [], "calls": [],
        "considered": 0, "degraded": [], "note": "", "why": None,
    }
    # ① 发现（本地缓存，零网络）
    cat = mcpregistry.catalog(body.task, max(body.n, 1))
    out["discovered"] = cat["items"]
    out["considered"] = cat["considered"]
    out["why"] = cat.get("why")
    if cat.get("note") and body.mode == "plan":
        out["note"] = cat["note"]
    if cat["considered"] == 0:
        out["degraded"].append("本地目录为空：先添加源并同步")
    # ② 安装（仅 exec + auto_install，且只 top-1，额度闸在 prepare_install 里）
    if body.mode == "exec" and body.auto_install:
        key = body.cache_key or (cat["items"][0]["cache_key"] if cat["items"] else "")
        if not key:
            out["degraded"].append("没有可安装的候选（发现为空）")
        else:
            try:
                inst = await install_server(
                    InstallIn(cache_key=key, auto=True), request)
                out["installed"].append(inst)
            except HTTPException as e:
                out["degraded"].append("自动安装被拒：%s" % e.detail)
    # ③ 按任务裁剪已注册工具（复用 select_tools，进程内调用，不自调 HTTP）
    if body.mode == "exec":
        sel = await select_tools(body.task, n=body.n, agent=body.agent_id)
        out["selected"] = sel.get("items") or []
        if sel.get("why"):
            out["why"] = "；".join(x for x in (out["why"], sel["why"]) if x)
        if sel.get("dropped_acl"):
            out["note"] = "；".join(x for x in (
                out["note"], "%d 个工具被 ACL 裁掉" % sel["dropped_acl"]) if x)
        # ④ 执行（调用方给结构化 args，不让 hub 引入 LLM 猜参数）
        target = None
        if body.server and body.tool:
            target = (body.server, body.tool)
        elif out["selected"]:
            it = out["selected"][0]
            target = (it.get("server") or "", it.get("name") or "")
        if not target or not target[0] or not target[1]:
            out["degraded"].append("没有可调用的目标工具：请给 server+tool，"
                                   "或先安装并让 /mcp/select 选出工具")
        else:
            try:
                res = await _call_one(CallIn(
                    server=target[0], tool=target[1], args=body.call_args,
                    agent_id=body.agent_id, env=body.call_env))
                out["calls"].append({"server": target[0], "tool": target[1],
                                     "ok": bool(res.get("ok")), "result": res})
                if not res.get("ok"):
                    out["degraded"].append("工具调用失败：%s" %
                                           (res.get("error") or "is_error"))
            except HTTPException as e:
                out["calls"].append({"server": target[0], "tool": target[1],
                                     "ok": False, "error": str(e.detail),
                                     "http": e.status_code})
                out["degraded"].append("工具调用被拒：%s" % e.detail)
    else:
        out["note"] = "；".join(x for x in (
            out["note"], "plan 模式为 dry：未写盘、未联网、未拉起进程、未产生扣费；"
            "带 mode=exec + call_args 才会真调") if x)
    out["took_ms"] = int((time.monotonic() - t0) * 1000)
    return out
