"""端点 → scope 声明表（P0-1：只声明，不执行）。

为什么单独一张表：`writeauth.decide()` 现在只判「是否登录」，99 条写端点里 90 条
登录即全权。P0 要把它改成「identity + scope」，但**改判定前必须先把每条端点的
归属钉死**——否则改一行就是 97 条逐个猜。

纪律（照 T3 Code 的 `satisfies Record<...>` 思路，Python 用测试兜底）：
  · 新增任何写路由，必须在这里加一行；漏加则 `tests/test_authz_scopes.py` 失败；
  · 这里删掉一行而对不上真实路由，同样失败（防「表里有、路由没了」的僵尸授权）；
  · 本模块**当前不参与鉴权**。`write_gate` 仍是唯一闸门，行为零变化。
    接 enforce 是 P0-2，届时先干跑再切。

scope 边界（与 docs/HUB-AUTHZ-INVENTORY-20261109.md 一致）：
  hub.task.write      起/停/重排任务（能拉起 agent）
  hub.agent.write     agent 注册、对话、pty、UI 进程、会话改名
  hub.memory.write    L1/L2/L3 与归档
  hub.skill.write     技能调用/安装/卸载/商店登录
  hub.catalog.write   参考库、卡片、KB、准入、动作面
  hub.mcp.write       MCP server/ACL 管理与任意 call
  hub.settings.write  模型/GitHub/偏好/设置导入
  hub.ops.write       重启、杀进程、扫描、巡检、定时任务、审批
  hub.user.admin      用户与凭据管理
"""

SCOPES = frozenset({
    "hub.task.write",
    "hub.agent.write",
    "hub.memory.write",
    "hub.skill.write",
    "hub.catalog.write",
    "hub.mcp.write",
    "hub.settings.write",
    "hub.ops.write",
    "hub.user.admin",
})

# ── T-24（2026-12-11）用途模板：新签发凭据的默认 scope 单一真源 ──────────────
# 为什么集中在这里：收敛前「默认全量 SCOPES」散落在 users.py 三处
# （issue_session / identity_of 的 Basic 分支 / issue_token），改一处必漏两处
# ——这正是 ADHD 规则 11「发现→分析→全链路修复」要防的缝补。
# 模板只描述「用途 → 写 scope 集合」，不参与准入判定；enforce_verdict 仍是唯一闸门。
# 取值只能是 SCOPES 子集；未知模板名一律回落 read-only（fail-closed，不放宽）。
SCOPE_TEMPLATES = {
    "read-only": frozenset(),   # 只读：零写 scope（配合 perms 仍有可见面）
    "agent-manage": frozenset({"hub.agent.write", "hub.task.write"}),  # 起停 agent / 派任务
    "admin": frozenset(SCOPES),  # 全量：等价 T-24 前的历史行为，只给显式选档
}

#: 按签发面分档的默认模板（三处调用点见 users.py）：
#:   token   = 机器令牌，会散落到各工具链客户端配置 ⇒ 默认最小（read-only）；
#:   session = 浏览器登录会话，既有登录/鉴权用例（test_scope_enforce.py:84）
#:             钉死「默认全量」⇒ 保持 admin 不变；要收敛须集成者裁决并同步改该用例。
#:             可通过 HUB_SESSION_SCOPE_TEMPLATE=read-only 先实验，不预先翻默认值。
#:   basic   = 机器 Basic 身份，无配置映射 ⇒ read-only + 自有面（user_perms 不变）。
DEFAULT_TOKEN_TEMPLATE = "read-only"
DEFAULT_SESSION_TEMPLATE = "admin"
DEFAULT_BASIC_TEMPLATE = "read-only"


def scopes_for_template(name):
    """按用途模板取 scope frozenset；未知/空模板回落 read-only（绝不回落到全量）。"""
    return SCOPE_TEMPLATES.get(name, SCOPE_TEMPLATES[DEFAULT_TOKEN_TEMPLATE])


def basic_scope_map(env_raw=None):
    """解析 HUB_BASIC_SCOPE_MAP：JSON object，值可为模板名或显式 scope 数组。

    坏 JSON / 非 object ⇒ 空 dict（= 无映射 ⇒ 只读+自有面）。不抛、不回显值。
    `env_raw` 仅供 L0 夹具注入；生产路径读 os.environ，模块顶层不缓存
    （Wave-5 事故：模块顶层 os.environ 副作用让测试互相污染）。
    """
    import json as _json
    import os as _os
    raw = _os.getenv("HUB_BASIC_SCOPE_MAP", "") if env_raw is None else env_raw
    if not raw:
        return {}
    try:
        val = _json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return val if isinstance(val, dict) else {}


def basic_scopes_for(username, env_raw=None):
    """Basic 身份注入的 scope：有映射按映射，无映射 ⇒ read-only（空写 scope）。

    「自有面」= 该用户自身 user_perms（users.identity_of 里的 perms 变量）——
    它只控菜单可见性，本函数不把它转成写 scope（这正是 T-24 要钉的边界）。
    映射值：模板名（read-only/agent-manage/admin）或显式 scope 数组（只收 SCOPES 已知项）。
    """
    val = basic_scope_map(env_raw).get(username)
    if isinstance(val, str):
        return scopes_for_template(val)
    if isinstance(val, list):
        return frozenset(s for s in val if isinstance(s, str) and s in SCOPES)
    return scopes_for_template(DEFAULT_BASIC_TEMPLATE)


#: 键 = (模块名不含 .py, HTTP 方法, 路由字面量)。路由里的 `{param}` 原样保留。
#: 113 条 = 2026-11-20 源码实测（v0.13.209 新增 /api/system/shutdown）；加/删端点必须同步本表。
WRITE_ROUTE_SCOPES = {
    # 2026-12-13 借鉴台：建任务/重跑/导入解析/删记录。
    # 归 hub.catalog.write 而不是 ops.write —— 它写的是分析账（可删可重跑），
    # 不起进程、不装包、不改机器配置。
    ("borrow", "POST", "/api/borrow/jobs"): "hub.catalog.write",
    ("borrow", "POST", "/api/borrow/jobs/{job_id}/retry"): "hub.catalog.write",
    ("borrow", "POST", "/api/borrow/import"): "hub.catalog.write",
    ("borrow", "DELETE", "/api/borrow/jobs/{job_id}"): "hub.catalog.write",
    ("actionplane", "POST", "/api/actions"): "hub.catalog.write",
    ("actionplane", "POST", "/api/actions/{action_id}/decide"): "hub.catalog.write",
    # 2026-11-25：/api/apps（CLI Apps）。装/卸/跑都是「往机器上装包、起进程」，
    # 风险档与 restart/kill 同级 ⇒ hub.ops.write，不是 settings.write。
    ("api_apps", "POST", "/api/apps/{name}/install"): "hub.ops.write",
    ("api_apps", "POST", "/api/apps/{name}/update"): "hub.ops.write",
    ("api_apps", "POST", "/api/apps/{name}/uninstall"): "hub.ops.write",
    ("api_apps", "POST", "/api/apps/{name}/test"): "hub.ops.write",
    ("api_apps", "POST", "/api/apps/{name}/run"): "hub.ops.write",
    ("api_apps", "POST", "/api/apps/bridge"): "hub.ops.write",
    ("actionplane", "POST", "/api/actions/{action_id}/settle"): "hub.catalog.write",
    ("admission", "POST", "/api/admission/scan"): "hub.catalog.write",
    ("admission", "POST", "/api/admission/tickets"): "hub.catalog.write",
    ("admission", "POST", "/api/admission/tickets/{slug}/{version}/stage"): "hub.catalog.write",
    ("api_agents", "POST", "/api/agents"): "hub.agent.write",
    ("api_agents", "POST", "/api/agents/detect"): "hub.agent.write",
    ("api_agents", "DELETE", "/api/agents/{agent_id}"): "hub.agent.write",
    ("api_agents", "POST", "/api/agents/{agent_id}/chat"): "hub.agent.write",
    ("api_agents", "POST", "/api/agents/{agent_id}/chat/stream"): "hub.agent.write",
    ("api_events", "POST", "/api/agents/{agent_id}/chat/events"): "hub.agent.write",
    ("api_events", "POST", "/api/agents/{agent_id}/interrupt"): "hub.agent.write",
    ("api_agents", "POST", "/api/agents/{agent_id}/ui-start"): "hub.agent.write",
    ("api_agents", "POST", "/api/agents/{agent_id}/verify"): "hub.agent.write",
    ("api_sessions", "DELETE", "/api/sessions/{session_id}"): "hub.agent.write",
    ("api_sessions", "PATCH", "/api/sessions/{session_id}"): "hub.agent.write",
    ("api_summarize", "POST", "/api/summarize"): "hub.ops.write",
    ("api_system", "POST", "/api/system/restart"): "hub.ops.write",
    ("api_system", "POST", "/api/system/shutdown"): "hub.ops.write",
    ("api_vitals", "POST", "/api/vitals/sweep"): "hub.ops.write",
    ("approvals", "POST", "/api/approvals/{aid}/approve"): "hub.ops.write",
    ("approvals", "POST", "/api/approvals/{aid}/deny"): "hub.ops.write",
    ("cloudcli", "POST", "/start"): "hub.agent.write",
    ("cronjobs", "POST", "/api/jobs"): "hub.ops.write",
    ("cronjobs", "DELETE", "/api/jobs/{jid}"): "hub.ops.write",
    ("cronjobs", "PUT", "/api/jobs/{jid}"): "hub.ops.write",
    ("cronjobs", "POST", "/api/jobs/{jid}/run"): "hub.ops.write",
    ("ghsettings", "POST", "/api/settings/github/apply"): "hub.settings.write",
    ("ghsettings", "POST", "/api/settings/github/clear"): "hub.settings.write",
    ("ghsettings", "POST", "/api/settings/github/refresh"): "hub.settings.write",
    ("ghsettings", "POST", "/api/settings/github/sources"): "hub.settings.write",
    ("ghsettings", "DELETE", "/api/settings/github/sources/{sid}"): "hub.settings.write",
    ("ghsettings", "PATCH", "/api/settings/github/sources/{sid}"): "hub.settings.write",
    ("ghsettings", "POST", "/api/settings/github/test"): "hub.settings.write",
    ("githubprojects", "POST", "/api/github/clone"): "hub.ops.write",
    ("hook", "POST", "/telemetry/events/{source}"): "hub.ops.write",
    ("intake", "POST", "/task"): "hub.task.write",
    ("main", "POST", "/api/csp/report"): "hub.ops.write",
    ("main", "POST", "/api/scan/run"): "hub.ops.write",
    ("mcpgw", "POST", "/mcp/acl"): "hub.mcp.write",
    ("mcpgw", "DELETE", "/mcp/acl/{acl_id}"): "hub.mcp.write",
    ("mcpgw", "POST", "/mcp/call"): "hub.mcp.write",
    ("mcpgw", "POST", "/mcp/servers"): "hub.mcp.write",
    ("mcpgw", "POST", "/mcp/servers/probe"): "hub.mcp.write",
    ("mcpgw", "DELETE", "/mcp/servers/{sid}"): "hub.mcp.write",
    # PT-20261110-01：源 / 目录 / 安装 / 编排（6 条写路由）
    ("mcpgw", "POST", "/mcp/sources"): "hub.mcp.write",
    ("mcpgw", "PATCH", "/mcp/sources/{sid}"): "hub.mcp.write",
    ("mcpgw", "DELETE", "/mcp/sources/{sid}"): "hub.mcp.write",
    ("mcpgw", "POST", "/mcp/sources/{sid}/sync"): "hub.mcp.write",
    ("mcpgw", "POST", "/mcp/install"): "hub.mcp.write",
    ("mcpgw", "POST", "/mcp/run"): "hub.mcp.write",
    ("memory", "POST", "/api/memory/archive"): "hub.memory.write",
    ("memory", "POST", "/api/memory/l1"): "hub.memory.write",
    ("memory", "POST", "/api/memory/l1/batch"): "hub.memory.write",
    ("memory", "DELETE", "/api/memory/l1/{mid}"): "hub.memory.write",
    ("memory", "PUT", "/api/memory/l1/{mid}"): "hub.memory.write",
    ("memory", "PUT", "/api/memory/l2"): "hub.memory.write",
    ("memory", "POST", "/api/memory/l2/rebuild"): "hub.memory.write",
    ("memory", "PUT", "/api/memory/l3"): "hub.memory.write",
    ("modelcfg", "POST", "/api/settings/model/apply"): "hub.settings.write",
    ("modelcfg", "POST", "/api/settings/model/undo"): "hub.settings.write",
    ("modelcfg", "POST", "/api/settings/model/verify-live"): "hub.settings.write",
    ("prefs", "PUT", "/api/prefs/{key}"): "hub.settings.write",
    ("refscout", "DELETE", "/cards/{card_id}"): "hub.catalog.write",
    ("refscout", "POST", "/cards/{card_id}/refresh"): "hub.catalog.write",
    ("refscout", "DELETE", "/kb/probe"): "hub.catalog.write",
    ("refscout", "POST", "/kb/probe"): "hub.catalog.write",
    ("refscout", "POST", "/kb/promote"): "hub.catalog.write",
    ("refscout", "POST", "/kb/test"): "hub.catalog.write",
    ("refscout", "POST", "/scout"): "hub.catalog.write",
    ("refscout", "POST", "/sources"): "hub.catalog.write",
    ("refscout", "DELETE", "/sources/{sid}"): "hub.catalog.write",
    ("resources", "POST", "/api/resources/kill"): "hub.ops.write",
    ("settings_bundle", "POST", "/api/settings/import"): "hub.settings.write",
    ("skill", "POST", "/auto"): "hub.skill.write",
    ("skill", "POST", "/install"): "hub.skill.write",
    ("skill", "POST", "/invoke"): "hub.skill.write",
    ("skill", "DELETE", "/remove"): "hub.skill.write",
    ("skill_assets", "POST", "/api/skill-assets/{slug}"): "hub.skill.write",
    ("skill_assets", "POST", "/api/skill-assets/{slug}/transition"): "hub.skill.write",
    ("skill_store", "POST", "/acquire"): "hub.skill.write",
    ("skill_store", "POST", "/install"): "hub.skill.write",
    ("skill_store", "POST", "/login"): "hub.skill.write",
    ("skill_store", "POST", "/logout"): "hub.skill.write",
    ("tasks", "DELETE", "/api/tasks/{run_id}"): "hub.task.write",
    ("tasks", "POST", "/api/tasks/{run_id}/accept"): "hub.task.write",
    ("tasks", "POST", "/api/tasks/{run_id}/cancel"): "hub.task.write",
    # 2026-11-28 补登：v0.13.214 加了 magpie 成本回填端点却漏了 scope 声明
    # ⇒ 该写路由**无鉴权**（authz 闸门只认表内条目），L0 基线一直是红的。
    ("tasks", "POST", "/api/tasks/{run_id}/cost-backfill"): "hub.task.write",
    ("tasks", "POST", "/api/tasks/{run_id}/pause"): "hub.task.write",
    ("tasks", "POST", "/api/tasks/{run_id}/reject"): "hub.task.write",
    ("tasks", "POST", "/api/tasks/{run_id}/resume"): "hub.task.write",
    ("tasks", "POST", "/api/tasks/{run_id}/retry"): "hub.task.write",
    ("tasks", "POST", "/api/tasks/{run_id}/start"): "hub.task.write",
    ("tasks_dag", "POST", "/api/tasks/decompose"): "hub.task.write",
    # 2026-11-29 协同 v2：确认后的计划落 run（写任务表 + 可自动拉起 runner）
    ("tasks_dag", "POST", "/api/tasks/plan/run"): "hub.task.write",
    ("tasks_replan", "POST", "/api/tasks/{run_id}/replan"): "hub.task.write",
    ("term", "POST", "/api/term/sessions"): "hub.agent.write",
    # 2026-12-06：agent 自报进度。风险档最低 —— 不能建/杀会话、不接受命令，
    # 只写一个展示字段；但它是写方法，必须有名有姓地登记（不登记就是
    # dry-run 里的 unscoped 缺口）。
    ("term", "POST", "/api/term/status"): "hub.agent.write",
    ("term", "DELETE", "/api/term/sessions/{sid}"): "hub.agent.write",
    ("users", "POST", "/api/users"): "hub.user.admin",
    ("users", "POST", "/api/users/login"): "hub.user.admin",
    ("users", "POST", "/api/users/logout"): "hub.user.admin",
    ("users", "DELETE", "/api/users/{name}"): "hub.user.admin",
    ("users", "POST", "/api/users/{name}/credentials"): "hub.user.admin",
    ("users", "POST", "/api/users/{name}/password"): "hub.user.admin",
    ("users", "POST", "/api/users/{name}/password-clear"): "hub.user.admin",
    ("users", "PUT", "/api/users/{name}/perms"): "hub.user.admin",
    ("users", "POST", "/api/users/{name}/revoke"): "hub.user.admin",
}

#: 不参与 scope 判定的写路由：与 `writeauth.EXEMPT_PREFIXES` 逐条对应。
#: 登录/登出必须未登录可达；telemetry 由 hook.py 自带 Bearer/回环校验。
#: 入口本身不走 scope，但它们签发的会话/产生的事件仍受各自通道约束。
EXEMPT_WRITE_ROUTES = frozenset({
    ("users", "POST", "/api/users/login"),
    ("users", "POST", "/api/users/logout"),
    ("hook", "POST", "/telemetry/events/{source}"),
    # 2026-12-06：agent 自报进度。自带 per-session 随机 token（HUB_TERM_TOKEN）
    # + 回环来源双判，作用域只有一个展示字段 —— 和 telemetry 同款「端点自带鉴权」。
    ("term", "POST", "/api/term/status"),
})

#: 33 条有副作用的写路由：起进程、发外网、改全局配置、调 LLM、重扫或关机。
#: P0-3 只对这些强制 scope，其余保持登录放行，降低回归面。
SIDE_EFFECT_ROUTES = frozenset({
    # 2026-12-13 借鉴台：建任务/重跑会起线程池 + 出站抓取 + 写账；删记录写账。
    # 导入解析（/import）只有一次出站取页、不写任何状态，故不列副作用。
    ("borrow", "POST", "/api/borrow/jobs"),
    ("borrow", "POST", "/api/borrow/jobs/{job_id}/retry"),
    ("borrow", "DELETE", "/api/borrow/jobs/{job_id}"),
    ("api_agents", "POST", "/api/agents/{agent_id}/chat"),
    ("api_agents", "POST", "/api/agents/{agent_id}/chat/stream"),
    ("api_events", "POST", "/api/agents/{agent_id}/chat/events"),
    ("api_events", "POST", "/api/agents/{agent_id}/interrupt"),
    ("api_agents", "POST", "/api/agents/{agent_id}/ui-start"),
    # 2026-11-25：CLI Apps 六条。装/卸/跑 = 起子进程 + 出外网；bridge 写磁盘软链。
    ("api_apps", "POST", "/api/apps/{name}/install"),
    ("api_apps", "POST", "/api/apps/{name}/update"),
    ("api_apps", "POST", "/api/apps/{name}/uninstall"),
    ("api_apps", "POST", "/api/apps/{name}/test"),
    ("api_apps", "POST", "/api/apps/{name}/run"),
    ("api_apps", "POST", "/api/apps/bridge"),
    ("api_summarize", "POST", "/api/summarize"),
    ("api_system", "POST", "/api/system/restart"),
    ("api_system", "POST", "/api/system/shutdown"),
    ("api_vitals", "POST", "/api/vitals/sweep"),
    ("cloudcli", "POST", "/start"),
    ("cronjobs", "POST", "/api/jobs/{jid}/run"),
    ("ghsettings", "POST", "/api/settings/github/apply"),
    ("githubprojects", "POST", "/api/github/clone"),
    ("main", "POST", "/api/scan/run"),
    ("mcpgw", "POST", "/mcp/call"),
    # PT-20261110-01：发外网 / 起进程 / 改配置的三条
    ("mcpgw", "POST", "/mcp/sources/{sid}/sync"),
    ("mcpgw", "POST", "/mcp/install"),
    ("mcpgw", "POST", "/mcp/run"),
    ("modelcfg", "POST", "/api/settings/model/apply"),
    ("resources", "POST", "/api/resources/kill"),
    ("settings_bundle", "POST", "/api/settings/import"),
    ("skill_assets", "POST", "/api/skill-assets/{slug}"),
    ("tasks", "POST", "/api/tasks/{run_id}/start"),
    ("tasks", "POST", "/api/tasks/{run_id}/retry"),
    ("tasks", "POST", "/api/tasks/{run_id}/resume"),
    ("tasks_dag", "POST", "/api/tasks/decompose"),
    ("tasks_dag", "POST", "/api/tasks/plan/run"),
    ("tasks_replan", "POST", "/api/tasks/{run_id}/replan"),
    ("term", "POST", "/api/term/sessions"),
})


def scope_for(module: str, method: str, path: str):
    """返回该写路由的 scope；未声明返回 None（测试会把它判成失败）。"""
    return WRITE_ROUTE_SCOPES.get((module, method.upper(), path))


def is_side_effect(module: str, method: str, path: str) -> bool:
    return (module, method.upper(), path) in SIDE_EFFECT_ROUTES


# ── 运行时反查（P0-2 干跑用）───────────────────────────────────────────────
# 闸门手里只有 (method, path)，拿不到「模块名」；声明表按模块分键，故在这里
# 折一张 path 索引。构建时若同一 (method, path) 在不同模块落到不同 scope，
# 直接抛错——歧义必须显式消解，不许运行时随机挑一个。
def _build_path_index():
    out = {}
    for (mod, method, path), sc in WRITE_ROUTE_SCOPES.items():
        key = (method, path)
        if key in out and out[key] != sc:
            raise RuntimeError(f"scope 反查歧义：{key} → {out[key]} / {sc}")
        out[key] = sc
    return out


SCOPE_BY_PATH = _build_path_index()

import re  # noqa: E402 —— 本段专用；放这里避免动文件头


def _compile_path(tpl: str):
    """把 `/api/memory/l1/{mid}` 编译成正则；`{...}` 只吃一段非斜杠字符。"""
    parts = re.split(r"(\{[^}]+\})", tpl)
    pattern = "".join(r"[^/]+" if p.startswith("{") else re.escape(p) for p in parts)
    return re.compile("^" + pattern + "$")


#: 运行时 `request.url.path` 是**实际值**（/api/memory/l1/42），不是声明表里的
#: 模板（/api/memory/l1/{mid}）；带参路由必须靠模板匹配，否则干跑全变 unscoped。
#: 无参数的精确项排在前面，避免 `/api/agents/detect` 被 `{agent_id}` 吞掉。
_PATH_PATTERNS = [
    (m, _compile_path(p), sc)
    for (m, p), sc in sorted(SCOPE_BY_PATH.items(), key=lambda kv: "{" in kv[0][1])
]


def scope_for_path(method: str, path: str):
    """运行时按 (method, path) 反查所需 scope；未声明返回 None。

    先精确命中，再按模板匹配（`/api/memory/l1/42` → `/api/memory/l1/{mid}`）。
    """
    m = method.upper()
    exact = SCOPE_BY_PATH.get((m, path))
    if exact:
        return exact
    for pm, rx, sc in _PATH_PATTERNS:
        if pm == m and rx.match(path):
            return sc
    return None


def dryrun_verdict(method: str, path: str, scopes):
    """P0-2 干跑：只算「若 enforce 会怎样」，**绝不改变准入**。

    返回 (tag, needed_scope, why)：
      legacy       scopes is None ⇒ 沿用现行，会放行
      would_allow  会话已持该 scope
      would_deny   会话缺该 scope（干跑期仍放行，只记账）
      unscoped     端点没有 scope 声明（正常不该发生，出现即要补表）
    """
    needed = scope_for_path(method, path)
    if needed is None:
        return "unscoped", None, "端点无 scope 声明"
    if scopes is None:
        return "legacy", needed, "NULL=沿用现行，会放行"
    if needed in scopes:
        return "would_allow", needed, "会话已持该 scope"
    return "would_deny", needed, "会话缺该 scope（干跑不拒）"


# ── P0-3 enforce（默认关；只强制 22 条副作用端点）───────────────────────────
# SIDE_EFFECT_ROUTES 按 (module, method, path) 分键，但闸门手里只有 (method, path)
# 且 path 是具体值（/api/tasks/run-1/start），故同样建 path 索引 + 模板匹配。
def _build_side_index():
    exact = set()
    patterns = []
    for (_mod, method, path) in SIDE_EFFECT_ROUTES:
        if "{" in path:
            patterns.append((method, _compile_path(path)))
        else:
            exact.add((method, path))
    return exact, patterns


_SIDE_EXACT, _SIDE_PATTERNS = _build_side_index()


def is_side_effect_path(method: str, path: str) -> bool:
    """运行时按 (method, path) 判是否副作用端点；带参路由走模板匹配。"""
    m = method.upper()
    if (m, path) in _SIDE_EXACT:
        return True
    return any(pm == m and rx.match(path) for pm, rx in _SIDE_PATTERNS)


def enforce_verdict(method: str, path: str, scopes, enabled: bool):
    """P6（2026-12-08 用户裁定）准入判定：返回 (allow, tag, needed_scope, why)。

    **语义已从“只强制 22 条副作用端点”改为“所有写端点强制”**：
    用户要求「开启 scope 强制；未签发令牌的用户禁止使用，包括所有旧令牌」。

    判定顺序（enabled 时）：
    1. scopes is None ⇒ **拒**（tag=deny_no_token）
       旧令牌/旧会话全是 NULL —— 这正是用户要失效的那批。
       ⚠️ 配套必须同时改 `users.issue_session()` 默认写全量 scope，
       否则登录后写 NULL → 立即被拒 → **永久死锁**（登录都进不去）。
    2. 端点无 scope 声明（needed is None）⇒ 放行（待补表，不能因漏声明而乱拒）
    3. 持有 needed ⇒ 放行
    4. 缺 needed ⇒ **拒**（不再看是否副作用端点）
    """
    needed = scope_for_path(method, path)
    # P6 修正（2026-12-08 事故）：纯函数层面也守一道 —— 读方法不受 scope 约束。
    # 事故：调用方（writeauth）对 GET 也调本函数，NULL 改拒后连 /health 都 403。
    # 两侧都守（调用方不传 / 本函数自判）是故意的：以后新增调用方不会再掉进去。
    if method.upper() not in ("POST", "PUT", "PATCH", "DELETE"):
        return True, "read", needed, "读方法不受 scope 约束"
    if not enabled:
        return True, "disabled", needed, "HUB_AUTHZ_ENFORCE 未开启"
    if scopes is None:
        return False, "deny_no_token", needed, \
            "令牌无 scope 声明（旧令牌/旧会话）——已按 P6 裁定一律拒绝，请重新登录或重签"
    if needed is None:
        return True, "unscoped", None, "端点无 scope 声明，放行（待补表）"
    if needed in scopes:
        return True, "would_allow", needed, "会话已持该 scope"
    return False, "deny", needed, "会话缺该 scope"


# ── T-04 漏声明自检（纯函数）─────────────────────────────────────────────────
_WRITE_METHODS_T04 = ("POST", "PUT", "PATCH", "DELETE")


def _exempt_pairs_and_patterns():
    """`EXEMPT_WRITE_ROUTES` 折成 (method,path) 面：精确集 + 模板正则（纯计算）。"""
    exact = {(m, p) for (_mod, m, p) in EXEMPT_WRITE_ROUTES}
    pats = [(m, _compile_path(p)) for (_mod, m, p) in EXEMPT_WRITE_ROUTES if "{" in p]
    return exact, pats


def declaration_gaps(routes) -> dict:
    """漏声明自检（纯函数：不读文件、不连库、不打日志）。

    `routes` = `[(method, path), ...]`，path 可为声明模板（`/api/memory/l1/{mid}`）
    或运行时具体值（`/api/memory/l1/42`）——豁免与已声明判定都走模板匹配。

    只判写方法（POST/PUT/PATCH/DELETE），GET 等非写方法不计入任何一项。
    每条写路由三选一（豁免优先于已声明：豁免条目同时在 WRITE_ROUTE_SCOPES
    登记，如登录端点，归 exempt 才看得出它靠豁免放行）：
      · 豁免     —— (method,path) 命中 `EXEMPT_WRITE_ROUTES`；
      · 已声明   —— `scope_for_path` 能反查到 scope（即在 `WRITE_ROUTE_SCOPES`）；
      · 未声明   —— 两者皆不命中，进 `unscoped`（真缺口：enforce 下放行待补表）。

    返回 `{"declared": n, "unscoped": [path...], "exempt": [path...]}`；
    两个列表保序去重。畸形条目（非二元组/方法或路径非字符串）跳过，不抛。
    """
    ex_exact, ex_pats = _exempt_pairs_and_patterns()
    declared = 0
    unscoped: list = []
    exempt: list = []
    for item in routes or []:
        try:
            method, path = item
        except (TypeError, ValueError):
            continue
        if not isinstance(method, str) or not isinstance(path, str):
            continue
        m = method.upper()
        if m not in _WRITE_METHODS_T04:
            continue
        is_ex = (m, path) in ex_exact or any(
            pm == m and rx.match(path) for pm, rx in ex_pats)
        if is_ex:
            if path not in exempt:
                exempt.append(path)
        elif scope_for_path(m, path) is not None:
            declared += 1
        elif path not in unscoped:
            unscoped.append(path)
    return {"declared": declared, "unscoped": unscoped, "exempt": exempt}
