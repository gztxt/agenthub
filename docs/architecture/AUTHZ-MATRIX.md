# AgentHub 鉴权矩阵（AUTHZ-MATRIX）

> 实测日期：2026-12-20。数据源：`src/*.py` AST 路由表（同 `API-INVENTORY.md`，254 条）+ `src/authz.py` 的 `WRITE_ROUTE_SCOPES` / `SIDE_EFFECT_ROUTES` / `EXEMPT_WRITE_ROUTES` / `SCOPES`。
> 本文是 `T1-01` 交付物：每条路由 → 动作类别（读 / 建 / 改 / 删 / 执行 / 审批 / 管理）→ scope → 是否副作用 → 当前强制状态。

## 0. 口径

- **scope 全集（9 个，`src/authz.py:25-35`）**：
  - `hub.agent.write`
  - `hub.catalog.write`
  - `hub.mcp.write`
  - `hub.memory.write`
  - `hub.ops.write`
  - `hub.settings.write`
  - `hub.skill.write`
  - `hub.task.write`
  - `hub.user.admin`
- **用途模板（`src/authz.py:43-57`）**：
  - `read-only` → 0 个 scope（零写 scope）
  - `agent-manage` → 2 个 scope（`hub.agent.write`, `hub.task.write`）
  - `admin` → 9 个 scope（全集）
  - 签发默认：token=`read-only`、session=`admin`、basic=`read-only`（Basic 可用 `HUB_BASIC_SCOPE_MAP` 指定模板名或 scope 数组）。
- **动作类别判定规则**（按优先级顺序，命中即停）：
  1. `豁免(自带鉴权)`：`(module, method, path)` ∈ `EXEMPT_WRITE_ROUTES`（4 条）。
  2. `读`：GET / WebSocket（不参与 scope，`enforce_verdict` 对非写方法恒放行）。
  3. `删`：DELETE；`改`：PUT / PATCH。（删/改先于执行判定：`borrow` 的 `DELETE /api/borrow/jobs/{job_id}` 同时命中 `SIDE_EFFECT_ROUTES`，类别记 `删`，副作用列仍为 `是`。）
  4. `审批`：路径末段为 `approve` / `deny` / `decide` / `settle` / `accept` / `reject` / `revoke` / `password-clear`（人工审批或裁决动作）。
  5. `执行`：命中 `SIDE_EFFECT_ROUTES` 的 POST（起进程 / 调 LLM / 出外网 / 改全局配置 / 扫描）。
  6. `管理`：scope ∈ {`hub.user.admin`, `hub.settings.write`} 的其余写路由。
  7. `建`：其余 POST（登记类写入）。
- **当前强制状态**（`src/writeauth.py:355-390`）：`HUB_AUTHZ_ENFORCE=1` 时 `enforce_verdict` 对**所有写方法**强制（不再仅副作用），`scopes is None`（旧令牌）一律拒；`=0`（默认）时只干跑记账（`dryrun_verdict`）。判定异常 fail-open 并计数。
- **副作用强制的历史口径**：`authz.py:247` 注释写「33 条」，`authz.py:373` 注释写「只强制 22 条副作用端点」；实测 `SIDE_EFFECT_ROUTES` 为 **38 条**，且 `enforce_verdict` 已改为对所有写路由生效。

## 1. 对账结论

| 校验项 | 结果 |
|---|---|
| 路由总数 / 写路由 / 读路由（GET+WS） | 254 / 119 / 135 |
| `WRITE_ROUTE_SCOPES` 条目 | 119；写路由漏声明 **0**；表中有、路由无 **0** |
| `SIDE_EFFECT_ROUTES` 条目 | 38；全部在 `WRITE_ROUTE_SCOPES` 中 **38/38**；无对应路由 **0**；非写方法 **0** |
| `EXEMPT_WRITE_ROUTES` 条目 | 4；无对应路由 **0**；全部也在 `WRITE_ROUTE_SCOPES` 中 **4/4** |

### 1.1 动作类别 × scope 分布

| 类别 | 路由数 | PUT/PATCH | DELETE | POST | scope 分布 |
|---|---|---|---|---|---|
| 读 | 135 | 0 | 0 | 0 | — |
| 建 | 36 | 0 | 0 | 36 | hub.catalog.write×11 / hub.skill.write×8 / hub.task.write×4 / hub.mcp.write×4 / hub.memory.write×4 / hub.agent.write×3 / hub.ops.write×2 |
| 改 | 9 | 9 | 0 | 0 | hub.memory.write×3 / hub.settings.write×2 / hub.agent.write×1 / hub.ops.write×1 / hub.mcp.write×1 / hub.user.admin×1 |
| 删 | 16 | 0 | 16 | 0 | hub.catalog.write×4 / hub.agent.write×3 / hub.mcp.write×3 / hub.ops.write×1 / hub.settings.write×1 / hub.memory.write×1 / hub.skill.write×1 / hub.task.write×1 / hub.user.admin×1 |
| 执行 | 37 | 0 | 0 | 37 | hub.ops.write×14 / hub.agent.write×7 / hub.task.write×6 / hub.mcp.write×4 / hub.settings.write×3 / hub.catalog.write×2 / hub.skill.write×1 |
| 审批 | 8 | 0 | 0 | 8 | hub.catalog.write×2 / hub.ops.write×2 / hub.task.write×2 / hub.user.admin×2 |
| 管理 | 9 | 0 | 0 | 9 | hub.settings.write×6 / hub.user.admin×3 |
| 豁免(自带鉴权) | 4 | 0 | 0 | 4 | hub.user.admin×2 / hub.ops.write×1 / hub.agent.write×1 |

### 1.2 scope → 路由数

| scope | 写路由数 | 其中副作用 | 其中豁免 |
|---|---|---|---|
| `hub.agent.write` | 15 | 7 | 1 |
| `hub.catalog.write` | 19 | 3 | 0 |
| `hub.mcp.write` | 12 | 4 | 0 |
| `hub.memory.write` | 8 | 0 | 0 |
| `hub.ops.write` | 21 | 14 | 1 |
| `hub.settings.write` | 12 | 3 | 0 |
| `hub.skill.write` | 10 | 1 | 0 |
| `hub.task.write` | 13 | 6 | 0 |
| `hub.user.admin` | 9 | 0 | 2 |
| 合计 | 119 | 38 | 4 |

## 2. 副作用路由逐一对应（`SIDE_EFFECT_ROUTES`，38 条）

| # | 模块 | 方法 | 路径 | 源位置 | scope | 类别 | 是否有路由 |
|---|---|---|---|---|---|---|---|
| 1 | `api_agents` | POST | `/api/agents/{agent_id}/chat` | `src/api_agents.py:525` | `hub.agent.write` | 执行 | 是 |
| 2 | `api_agents` | POST | `/api/agents/{agent_id}/chat/stream` | `src/api_agents.py:540` | `hub.agent.write` | 执行 | 是 |
| 3 | `api_agents` | POST | `/api/agents/{agent_id}/ui-start` | `src/api_agents.py:368` | `hub.agent.write` | 执行 | 是 |
| 4 | `api_events` | POST | `/api/agents/{agent_id}/chat/events` | `src/api_events.py:108` | `hub.agent.write` | 执行 | 是 |
| 5 | `api_events` | POST | `/api/agents/{agent_id}/interrupt` | `src/api_events.py:157` | `hub.agent.write` | 执行 | 是 |
| 6 | `cloudcli` | POST | `/start` | `src/cloudcli.py:157` | `hub.agent.write` | 执行 | 是 |
| 7 | `term` | POST | `/api/term/sessions` | `src/term.py:679` | `hub.agent.write` | 执行 | 是 |
| 8 | `borrow` | POST | `/api/borrow/jobs` | `src/borrow.py:1694` | `hub.catalog.write` | 执行 | 是 |
| 9 | `borrow` | DELETE | `/api/borrow/jobs/{job_id}` | `src/borrow.py:1740` | `hub.catalog.write` | 删 | 是 |
| 10 | `borrow` | POST | `/api/borrow/jobs/{job_id}/retry` | `src/borrow.py:1721` | `hub.catalog.write` | 执行 | 是 |
| 11 | `mcpgw` | POST | `/mcp/call` | `src/mcpgw.py:884` | `hub.mcp.write` | 执行 | 是 |
| 12 | `mcpgw` | POST | `/mcp/install` | `src/mcpgw.py:1015` | `hub.mcp.write` | 执行 | 是 |
| 13 | `mcpgw` | POST | `/mcp/run` | `src/mcpgw.py:1058` | `hub.mcp.write` | 执行 | 是 |
| 14 | `mcpgw` | POST | `/mcp/sources/{sid}/sync` | `src/mcpgw.py:985` | `hub.mcp.write` | 执行 | 是 |
| 15 | `api_apps` | POST | `/api/apps/bridge` | `src/api_apps.py:138` | `hub.ops.write` | 执行 | 是 |
| 16 | `api_apps` | POST | `/api/apps/{name}/install` | `src/api_apps.py:85` | `hub.ops.write` | 执行 | 是 |
| 17 | `api_apps` | POST | `/api/apps/{name}/run` | `src/api_apps.py:121` | `hub.ops.write` | 执行 | 是 |
| 18 | `api_apps` | POST | `/api/apps/{name}/test` | `src/api_apps.py:112` | `hub.ops.write` | 执行 | 是 |
| 19 | `api_apps` | POST | `/api/apps/{name}/uninstall` | `src/api_apps.py:103` | `hub.ops.write` | 执行 | 是 |
| 20 | `api_apps` | POST | `/api/apps/{name}/update` | `src/api_apps.py:94` | `hub.ops.write` | 执行 | 是 |
| 21 | `api_summarize` | POST | `/api/summarize` | `src/api_summarize.py:26` | `hub.ops.write` | 执行 | 是 |
| 22 | `api_system` | POST | `/api/system/restart` | `src/api_system.py:61` | `hub.ops.write` | 执行 | 是 |
| 23 | `api_system` | POST | `/api/system/shutdown` | `src/api_system.py:76` | `hub.ops.write` | 执行 | 是 |
| 24 | `api_vitals` | POST | `/api/vitals/sweep` | `src/api_vitals.py:42` | `hub.ops.write` | 执行 | 是 |
| 25 | `cronjobs` | POST | `/api/jobs/{jid}/run` | `src/cronjobs.py:162` | `hub.ops.write` | 执行 | 是 |
| 26 | `githubprojects` | POST | `/api/github/clone` | `src/githubprojects.py:1062` | `hub.ops.write` | 执行 | 是 |
| 27 | `main` | POST | `/api/scan/run` | `src/main.py:1711` | `hub.ops.write` | 执行 | 是 |
| 28 | `resources` | POST | `/api/resources/kill` | `src/resources.py:464` | `hub.ops.write` | 执行 | 是 |
| 29 | `ghsettings` | POST | `/api/settings/github/apply` | `src/ghsettings.py:916` | `hub.settings.write` | 执行 | 是 |
| 30 | `modelcfg` | POST | `/api/settings/model/apply` | `src/modelcfg.py:1084` | `hub.settings.write` | 执行 | 是 |
| 31 | `settings_bundle` | POST | `/api/settings/import` | `src/settings_bundle.py:321` | `hub.settings.write` | 执行 | 是 |
| 32 | `skill_assets` | POST | `/api/skill-assets/{slug}` | `src/skill_assets.py:320` | `hub.skill.write` | 执行 | 是 |
| 33 | `tasks` | POST | `/api/tasks/{run_id}/resume` | `src/tasks.py:1497` | `hub.task.write` | 执行 | 是 |
| 34 | `tasks` | POST | `/api/tasks/{run_id}/retry` | `src/tasks.py:1363` | `hub.task.write` | 执行 | 是 |
| 35 | `tasks` | POST | `/api/tasks/{run_id}/start` | `src/tasks.py:1353` | `hub.task.write` | 执行 | 是 |
| 36 | `tasks_dag` | POST | `/api/tasks/decompose` | `src/tasks_dag.py:1532` | `hub.task.write` | 执行 | 是 |
| 37 | `tasks_dag` | POST | `/api/tasks/plan/run` | `src/tasks_dag.py:1818` | `hub.task.write` | 执行 | 是 |
| 38 | `tasks_replan` | POST | `/api/tasks/{run_id}/replan` | `src/tasks_replan.py:265` | `hub.task.write` | 执行 | 是 |

## 3. 写路由全量矩阵（119 条）

### 3.1 建（36 条）

| 模块 | 方法 | 路径 | 源位置 | scope | 副作用 | 豁免 |
|---|---|---|---|---|---|---|
| `actionplane` | POST | `/api/actions` | `src/actionplane.py:483` | `hub.catalog.write` | 否 | 否 |
| `admission` | POST | `/api/admission/tickets` | `src/admission.py:430` | `hub.catalog.write` | 否 | 否 |
| `admission` | POST | `/api/admission/scan` | `src/admission.py:439` | `hub.catalog.write` | 否 | 否 |
| `admission` | POST | `/api/admission/tickets/{slug}/{version}/stage` | `src/admission.py:454` | `hub.catalog.write` | 否 | 否 |
| `api_agents` | POST | `/api/agents/{agent_id}/verify` | `src/api_agents.py:164` | `hub.agent.write` | 否 | 否 |
| `api_agents` | POST | `/api/agents/detect` | `src/api_agents.py:187` | `hub.agent.write` | 否 | 否 |
| `api_agents` | POST | `/api/agents` | `src/api_agents.py:193` | `hub.agent.write` | 否 | 否 |
| `borrow` | POST | `/api/borrow/import` | `src/borrow.py:1748` | `hub.catalog.write` | 否 | 否 |
| `cronjobs` | POST | `/api/jobs` | `src/cronjobs.py:96` | `hub.ops.write` | 否 | 否 |
| `intake` | POST | `/task` | `src/intake.py:1182` | `hub.task.write` | 否 | 否 |
| `main` | POST | `/api/csp/report` | `src/main.py:1271` | `hub.ops.write` | 否 | 否 |
| `mcpgw` | POST | `/mcp/servers` | `src/mcpgw.py:435` | `hub.mcp.write` | 否 | 否 |
| `mcpgw` | POST | `/mcp/servers/probe` | `src/mcpgw.py:514` | `hub.mcp.write` | 否 | 否 |
| `mcpgw` | POST | `/mcp/acl` | `src/mcpgw.py:567` | `hub.mcp.write` | 否 | 否 |
| `mcpgw` | POST | `/mcp/sources` | `src/mcpgw.py:951` | `hub.mcp.write` | 否 | 否 |
| `memory` | POST | `/api/memory/archive` | `src/memory.py:458` | `hub.memory.write` | 否 | 否 |
| `memory` | POST | `/api/memory/l1` | `src/memory.py:533` | `hub.memory.write` | 否 | 否 |
| `memory` | POST | `/api/memory/l1/batch` | `src/memory.py:545` | `hub.memory.write` | 否 | 否 |
| `memory` | POST | `/api/memory/l2/rebuild` | `src/memory.py:726` | `hub.memory.write` | 否 | 否 |
| `refscout` | POST | `/scout` | `src/refscout.py:412` | `hub.catalog.write` | 否 | 否 |
| `refscout` | POST | `/sources` | `src/refscout.py:420` | `hub.catalog.write` | 否 | 否 |
| `refscout` | POST | `/cards/{card_id}/refresh` | `src/refscout.py:465` | `hub.catalog.write` | 否 | 否 |
| `refscout` | POST | `/kb/probe` | `src/refscout.py:493` | `hub.catalog.write` | 否 | 否 |
| `refscout` | POST | `/kb/test` | `src/refscout.py:501` | `hub.catalog.write` | 否 | 否 |
| `refscout` | POST | `/kb/promote` | `src/refscout.py:515` | `hub.catalog.write` | 否 | 否 |
| `skill` | POST | `/invoke` | `src/skill.py:1309` | `hub.skill.write` | 否 | 否 |
| `skill` | POST | `/auto` | `src/skill.py:1383` | `hub.skill.write` | 否 | 否 |
| `skill` | POST | `/install` | `src/skill.py:1801` | `hub.skill.write` | 否 | 否 |
| `skill_assets` | POST | `/api/skill-assets/{slug}/transition` | `src/skill_assets.py:329` | `hub.skill.write` | 否 | 否 |
| `skill_store` | POST | `/install` | `src/skill_store.py:1187` | `hub.skill.write` | 否 | 否 |
| `skill_store` | POST | `/acquire` | `src/skill_store.py:1218` | `hub.skill.write` | 否 | 否 |
| `skill_store` | POST | `/login` | `src/skill_store.py:1248` | `hub.skill.write` | 否 | 否 |
| `skill_store` | POST | `/logout` | `src/skill_store.py:1280` | `hub.skill.write` | 否 | 否 |
| `tasks` | POST | `/api/tasks/{run_id}/cost-backfill` | `src/tasks.py:1111` | `hub.task.write` | 否 | 否 |
| `tasks` | POST | `/api/tasks/{run_id}/pause` | `src/tasks.py:1508` | `hub.task.write` | 否 | 否 |
| `tasks` | POST | `/api/tasks/{run_id}/cancel` | `src/tasks.py:1522` | `hub.task.write` | 否 | 否 |

### 3.2 改（9 条）

| 模块 | 方法 | 路径 | 源位置 | scope | 副作用 | 豁免 |
|---|---|---|---|---|---|---|
| `api_sessions` | PATCH | `/api/sessions/{session_id}` | `src/api_sessions.py:134` | `hub.agent.write` | 否 | 否 |
| `cronjobs` | PUT | `/api/jobs/{jid}` | `src/cronjobs.py:132` | `hub.ops.write` | 否 | 否 |
| `ghsettings` | PATCH | `/api/settings/github/sources/{sid}` | `src/ghsettings.py:985` | `hub.settings.write` | 否 | 否 |
| `mcpgw` | PATCH | `/mcp/sources/{sid}` | `src/mcpgw.py:964` | `hub.mcp.write` | 否 | 否 |
| `memory` | PUT | `/api/memory/l1/{mid}` | `src/memory.py:416` | `hub.memory.write` | 否 | 否 |
| `memory` | PUT | `/api/memory/l2` | `src/memory.py:709` | `hub.memory.write` | 否 | 否 |
| `memory` | PUT | `/api/memory/l3` | `src/memory.py:720` | `hub.memory.write` | 否 | 否 |
| `prefs` | PUT | `/api/prefs/{key}` | `src/prefs.py:96` | `hub.settings.write` | 否 | 否 |
| `users` | PUT | `/api/users/{name}/perms` | `src/users.py:742` | `hub.user.admin` | 否 | 否 |

### 3.3 删（16 条）

| 模块 | 方法 | 路径 | 源位置 | scope | 副作用 | 豁免 |
|---|---|---|---|---|---|---|
| `api_agents` | DELETE | `/api/agents/{agent_id}` | `src/api_agents.py:219` | `hub.agent.write` | 否 | 否 |
| `api_sessions` | DELETE | `/api/sessions/{session_id}` | `src/api_sessions.py:145` | `hub.agent.write` | 否 | 否 |
| `borrow` | DELETE | `/api/borrow/jobs/{job_id}` | `src/borrow.py:1740` | `hub.catalog.write` | 是 | 否 |
| `cronjobs` | DELETE | `/api/jobs/{jid}` | `src/cronjobs.py:155` | `hub.ops.write` | 否 | 否 |
| `ghsettings` | DELETE | `/api/settings/github/sources/{sid}` | `src/ghsettings.py:993` | `hub.settings.write` | 否 | 否 |
| `mcpgw` | DELETE | `/mcp/servers/{sid}` | `src/mcpgw.py:495` | `hub.mcp.write` | 否 | 否 |
| `mcpgw` | DELETE | `/mcp/acl/{acl_id}` | `src/mcpgw.py:594` | `hub.mcp.write` | 否 | 否 |
| `mcpgw` | DELETE | `/mcp/sources/{sid}` | `src/mcpgw.py:975` | `hub.mcp.write` | 否 | 否 |
| `memory` | DELETE | `/api/memory/l1/{mid}` | `src/memory.py:556` | `hub.memory.write` | 否 | 否 |
| `refscout` | DELETE | `/sources/{sid}` | `src/refscout.py:424` | `hub.catalog.write` | 否 | 否 |
| `refscout` | DELETE | `/cards/{card_id}` | `src/refscout.py:472` | `hub.catalog.write` | 否 | 否 |
| `refscout` | DELETE | `/kb/probe` | `src/refscout.py:509` | `hub.catalog.write` | 否 | 否 |
| `skill` | DELETE | `/remove` | `src/skill.py:1887` | `hub.skill.write` | 否 | 否 |
| `tasks` | DELETE | `/api/tasks/{run_id}` | `src/tasks.py:1539` | `hub.task.write` | 否 | 否 |
| `term` | DELETE | `/api/term/sessions/{sid}` | `src/term.py:966` | `hub.agent.write` | 否 | 否 |
| `users` | DELETE | `/api/users/{name}` | `src/users.py:759` | `hub.user.admin` | 否 | 否 |

### 3.4 执行（37 条）

| 模块 | 方法 | 路径 | 源位置 | scope | 副作用 | 豁免 |
|---|---|---|---|---|---|---|
| `api_agents` | POST | `/api/agents/{agent_id}/ui-start` | `src/api_agents.py:368` | `hub.agent.write` | 是 | 否 |
| `api_agents` | POST | `/api/agents/{agent_id}/chat` | `src/api_agents.py:525` | `hub.agent.write` | 是 | 否 |
| `api_agents` | POST | `/api/agents/{agent_id}/chat/stream` | `src/api_agents.py:540` | `hub.agent.write` | 是 | 否 |
| `api_apps` | POST | `/api/apps/{name}/install` | `src/api_apps.py:85` | `hub.ops.write` | 是 | 否 |
| `api_apps` | POST | `/api/apps/{name}/update` | `src/api_apps.py:94` | `hub.ops.write` | 是 | 否 |
| `api_apps` | POST | `/api/apps/{name}/uninstall` | `src/api_apps.py:103` | `hub.ops.write` | 是 | 否 |
| `api_apps` | POST | `/api/apps/{name}/test` | `src/api_apps.py:112` | `hub.ops.write` | 是 | 否 |
| `api_apps` | POST | `/api/apps/{name}/run` | `src/api_apps.py:121` | `hub.ops.write` | 是 | 否 |
| `api_apps` | POST | `/api/apps/bridge` | `src/api_apps.py:138` | `hub.ops.write` | 是 | 否 |
| `api_events` | POST | `/api/agents/{agent_id}/chat/events` | `src/api_events.py:108` | `hub.agent.write` | 是 | 否 |
| `api_events` | POST | `/api/agents/{agent_id}/interrupt` | `src/api_events.py:157` | `hub.agent.write` | 是 | 否 |
| `api_summarize` | POST | `/api/summarize` | `src/api_summarize.py:26` | `hub.ops.write` | 是 | 否 |
| `api_system` | POST | `/api/system/restart` | `src/api_system.py:61` | `hub.ops.write` | 是 | 否 |
| `api_system` | POST | `/api/system/shutdown` | `src/api_system.py:76` | `hub.ops.write` | 是 | 否 |
| `api_vitals` | POST | `/api/vitals/sweep` | `src/api_vitals.py:42` | `hub.ops.write` | 是 | 否 |
| `borrow` | POST | `/api/borrow/jobs` | `src/borrow.py:1694` | `hub.catalog.write` | 是 | 否 |
| `borrow` | POST | `/api/borrow/jobs/{job_id}/retry` | `src/borrow.py:1721` | `hub.catalog.write` | 是 | 否 |
| `cloudcli` | POST | `/start` | `src/cloudcli.py:157` | `hub.agent.write` | 是 | 否 |
| `cronjobs` | POST | `/api/jobs/{jid}/run` | `src/cronjobs.py:162` | `hub.ops.write` | 是 | 否 |
| `ghsettings` | POST | `/api/settings/github/apply` | `src/ghsettings.py:916` | `hub.settings.write` | 是 | 否 |
| `githubprojects` | POST | `/api/github/clone` | `src/githubprojects.py:1062` | `hub.ops.write` | 是 | 否 |
| `main` | POST | `/api/scan/run` | `src/main.py:1711` | `hub.ops.write` | 是 | 否 |
| `mcpgw` | POST | `/mcp/call` | `src/mcpgw.py:884` | `hub.mcp.write` | 是 | 否 |
| `mcpgw` | POST | `/mcp/sources/{sid}/sync` | `src/mcpgw.py:985` | `hub.mcp.write` | 是 | 否 |
| `mcpgw` | POST | `/mcp/install` | `src/mcpgw.py:1015` | `hub.mcp.write` | 是 | 否 |
| `mcpgw` | POST | `/mcp/run` | `src/mcpgw.py:1058` | `hub.mcp.write` | 是 | 否 |
| `modelcfg` | POST | `/api/settings/model/apply` | `src/modelcfg.py:1084` | `hub.settings.write` | 是 | 否 |
| `resources` | POST | `/api/resources/kill` | `src/resources.py:464` | `hub.ops.write` | 是 | 否 |
| `settings_bundle` | POST | `/api/settings/import` | `src/settings_bundle.py:321` | `hub.settings.write` | 是 | 否 |
| `skill_assets` | POST | `/api/skill-assets/{slug}` | `src/skill_assets.py:320` | `hub.skill.write` | 是 | 否 |
| `tasks` | POST | `/api/tasks/{run_id}/start` | `src/tasks.py:1353` | `hub.task.write` | 是 | 否 |
| `tasks` | POST | `/api/tasks/{run_id}/retry` | `src/tasks.py:1363` | `hub.task.write` | 是 | 否 |
| `tasks` | POST | `/api/tasks/{run_id}/resume` | `src/tasks.py:1497` | `hub.task.write` | 是 | 否 |
| `tasks_dag` | POST | `/api/tasks/decompose` | `src/tasks_dag.py:1532` | `hub.task.write` | 是 | 否 |
| `tasks_dag` | POST | `/api/tasks/plan/run` | `src/tasks_dag.py:1818` | `hub.task.write` | 是 | 否 |
| `tasks_replan` | POST | `/api/tasks/{run_id}/replan` | `src/tasks_replan.py:265` | `hub.task.write` | 是 | 否 |
| `term` | POST | `/api/term/sessions` | `src/term.py:679` | `hub.agent.write` | 是 | 否 |

### 3.5 审批（8 条）

| 模块 | 方法 | 路径 | 源位置 | scope | 副作用 | 豁免 |
|---|---|---|---|---|---|---|
| `actionplane` | POST | `/api/actions/{action_id}/decide` | `src/actionplane.py:492` | `hub.catalog.write` | 否 | 否 |
| `actionplane` | POST | `/api/actions/{action_id}/settle` | `src/actionplane.py:504` | `hub.catalog.write` | 否 | 否 |
| `approvals` | POST | `/api/approvals/{aid}/approve` | `src/approvals.py:506` | `hub.ops.write` | 否 | 否 |
| `approvals` | POST | `/api/approvals/{aid}/deny` | `src/approvals.py:539` | `hub.ops.write` | 否 | 否 |
| `tasks` | POST | `/api/tasks/{run_id}/accept` | `src/tasks.py:1417` | `hub.task.write` | 否 | 否 |
| `tasks` | POST | `/api/tasks/{run_id}/reject` | `src/tasks.py:1453` | `hub.task.write` | 否 | 否 |
| `users` | POST | `/api/users/{name}/password-clear` | `src/users.py:480` | `hub.user.admin` | 否 | 否 |
| `users` | POST | `/api/users/{name}/revoke` | `src/users.py:729` | `hub.user.admin` | 否 | 否 |

### 3.6 管理（9 条）

| 模块 | 方法 | 路径 | 源位置 | scope | 副作用 | 豁免 |
|---|---|---|---|---|---|---|
| `ghsettings` | POST | `/api/settings/github/test` | `src/ghsettings.py:903` | `hub.settings.write` | 否 | 否 |
| `ghsettings` | POST | `/api/settings/github/clear` | `src/ghsettings.py:937` | `hub.settings.write` | 否 | 否 |
| `ghsettings` | POST | `/api/settings/github/refresh` | `src/ghsettings.py:943` | `hub.settings.write` | 否 | 否 |
| `ghsettings` | POST | `/api/settings/github/sources` | `src/ghsettings.py:977` | `hub.settings.write` | 否 | 否 |
| `modelcfg` | POST | `/api/settings/model/verify-live` | `src/modelcfg.py:1062` | `hub.settings.write` | 否 | 否 |
| `modelcfg` | POST | `/api/settings/model/undo` | `src/modelcfg.py:1095` | `hub.settings.write` | 否 | 否 |
| `users` | POST | `/api/users/{name}/password` | `src/users.py:443` | `hub.user.admin` | 否 | 否 |
| `users` | POST | `/api/users` | `src/users.py:574` | `hub.user.admin` | 否 | 否 |
| `users` | POST | `/api/users/{name}/credentials` | `src/users.py:628` | `hub.user.admin` | 否 | 否 |

### 3.7 豁免(自带鉴权)（4 条）

| 模块 | 方法 | 路径 | 源位置 | scope | 副作用 | 豁免 |
|---|---|---|---|---|---|---|
| `hook` | POST | `/telemetry/events/{source}` | `src/hook.py:60` | `hub.ops.write` | 否 | 是 |
| `term` | POST | `/api/term/status` | `src/term.py:818` | `hub.agent.write` | 否 | 是 |
| `users` | POST | `/api/users/login` | `src/users.py:396` | `hub.user.admin` | 否 | 是 |
| `users` | POST | `/api/users/logout` | `src/users.py:429` | `hub.user.admin` | 否 | 是 |

## 4. 读路由（GET + WebSocket，135 条）

读方法不参与 scope（`src/authz.py:417-418`），只受登录闸门与 user_perms 菜单可见性约束。按模块汇总，完整路径与行号见 `API-INVENTORY.md` §3。

| 模块 | GET | WS | 路由列表 |
|---|---|---|---|
| `actionplane` | 2 | 0 | `/api/actions`, `/api/actions/{action_id}` |
| `admission` | 2 | 0 | `/api/admission/tickets`, `/api/admission/tickets/{slug}/{version}` |
| `api_agents` | 5 | 0 | `/api/agents`, `/api/agents/releases`, `/api/agents/wb-summary`, `/api/agents/{agent_id}`, `/api/agents/{agent_id}/ui-status` |
| `api_apps` | 3 | 0 | `/api/apps`, `/api/apps/health`, `/api/apps/installed` |
| `api_catalog` | 4 | 0 | `/get`, `/query`, `/status`, `/verify` |
| `api_dataset` | 7 | 0 | `/api/dataset/list`, `/api/dataset/{dataset_id}/badcases`, `/api/dataset/{dataset_id}/items`, `/api/dataset/{dataset_id}/train`, `/api/dataset/{dataset_id}/versions`, `/api/experience/list`, `/api/experience/search` |
| `api_magpie` | 2 | 0 | `/api/magpie/status`, `/api/magpie/ui` |
| `api_models` | 1 | 0 | `/api/models` |
| `api_sessions` | 3 | 0 | `/api/sessions`, `/api/sessions/export`, `/api/sessions/{session_id}/messages` |
| `api_summarize` | 1 | 0 | `/api/summarize/status` |
| `api_vitals` | 1 | 0 | `/api/vitals` |
| `approvals` | 1 | 0 | `/api/approvals` |
| `audit` | 3 | 0 | `/api/audit/list`, `/api/audit/trace`, `/api/audit/verdicts` |
| `borrow` | 5 | 0 | `/api/borrow/engines`, `/api/borrow/health`, `/api/borrow/jobs`, `/api/borrow/jobs/{job_id}`, `/api/borrow/jobs/{job_id}/report.md` |
| `botboy` | 1 | 0 | `/api/botboy/overview` |
| `cloudcli` | 1 | 0 | `/projects` |
| `cronjobs` | 1 | 0 | `/api/jobs` |
| `ghsettings` | 2 | 0 | `/api/settings/github`, `/api/settings/github/sources` |
| `githubprojects` | 2 | 0 | `/api/github/repos`, `/api/github/sync` |
| `hook` | 4 | 0 | `/telemetry/events`, `/telemetry/traces`, `/telemetry/trajectories`, `/telemetry/usage/summary` |
| `hublog` | 1 | 0 | `/api/hublog` |
| `kb` | 3 | 0 | `/browse`, `/search`, `/status` |
| `localprojects` | 1 | 0 | `/api/localprojects` |
| `main` | 7 | 0 | `/`, `/api/datastore`, `/api/memory`, `/api/ports`, `/api/ports/{port}`, `/health`, `/static/{file_path:path}` |
| `mcpgw` | 8 | 0 | `/mcp/acl`, `/mcp/catalog`, `/mcp/registry`, `/mcp/select`, `/mcp/servers`, `/mcp/sources`, `/mcp/sources/{sid}/servers`, `/mcp/tools` |
| `memfed` | 1 | 0 | `/api/memory/fedsources` |
| `memory` | 8 | 0 | `/api/memory/archive`, `/api/memory/archive/matrix`, `/api/memory/context`, `/api/memory/l1`, `/api/memory/l2`, `/api/memory/l3`, `/api/memory/search`, `/api/memory/vitals` |
| `meta` | 1 | 0 | `/api/meta` |
| `modelcalls` | 2 | 0 | `/api/monitor/model-calls`, `/api/monitor/model-calls/overview` |
| `modelcfg` | 3 | 0 | `/api/settings/model/preview`, `/api/settings/model/verify`, `/api/settings/models` |
| `prefs` | 1 | 0 | `/api/prefs/{key}` |
| `refscout` | 7 | 0 | `/cards`, `/cards/{card_id}`, `/cards/{card_id}/md`, `/jobs/{job_id}`, `/kb`, `/sources`, `/status` |
| `resources` | 1 | 0 | `/api/resources` |
| `runlog` | 2 | 0 | `/api/runlog`, `/api/runlog/cost` |
| `settings_bundle` | 1 | 0 | `/api/settings/export` |
| `skill` | 9 | 0 | `/budget`, `/catalog`, `/invocations`, `/list`, `/read`, `/relevant`, `/status`, `/usage`, `/zombies` |
| `skill_assets` | 2 | 0 | `/api/skill-assets`, `/api/skill-assets/{slug}` |
| `skill_store` | 3 | 0 | `/auth`, `/search`, `/status` |
| `tasks` | 12 | 0 | `/api/tasks/costs`, `/api/tasks/overview`, `/api/tasks/pool`, `/api/tasks/runs`, `/api/tasks/stats`, `/api/tasks/stream`, `/api/tasks/tiers`, `/api/tasks/weights`, `/api/tasks/{run_id}`, `/api/tasks/{run_id}/chain`, `/api/tasks/{run_id}/events`, `/api/tasks/{run_id}/summary` |
| `term` | 7 | 1 | `/api/session-events`, `/api/term/activity`, `/api/term/history/{agent_id}`, `/api/term/recording/{sid}`, `/api/term/recording/{sid}/frames`, `/api/term/sessions`, `/api/term/sessions/{sid}/events`, `/ws/term/{sid}` (WS) |
| `users` | 3 | 0 | `/api/users`, `/api/users/whoami`, `/api/users/{name}` |

## 5. 缺口与给 T1-02 的输入

1. **scope 粒度是 9 个粗粒度 `hub.*.write`**，无法表达计划 T1-02 要求的 `project.read/write`、`task.create/execute/approve`、`terminal.create/control`、`process.inspect/kill`、`memory.read/write/promote`、`knowledge.read/write`、`skill.read/install`、`mcp.read/execute`、`github.read/write`、`system.admin` 等细分档；映射基础见 §1.2 与 §3。
2. **读路由无任何 scope**：§4 的 135 条在 enforce 模式下对持 read-only token 也可读（依赖登录 + perms）。若 T1-02 要引入 `*.read`，需在 `enforce_verdict` 之前新增读面判定，并同步 `writeauth` 的「读方法不受 scope 约束」两处口径（`authz.py:417` 与 `writeauth.py` 对应分支）。
3. **豁免路由与 scope 并存**：4 条豁免路由也登记在 `WRITE_ROUTE_SCOPES`（全部 `hub.user.admin`/`hub.ops.write`/`hub.agent.write`），靠 `EXEMPT_WRITE_ROUTES` 优先命中生效；T1-02 拆细 scope 时勿把豁免改成依赖 scope 判定。
4. **注释漂移（只记不改，T1-02 改 authz.py 时顺手修正）**：`authz.py:3`「99 条写端点里 90 条」、`:100`「113 条」、`:247`「33 条」、`:373`「只强制 22 条」均与实测（254 总路由 / 119 写 / 38 副作用 / 全写强制）不符。
5. **非副作用写路由中的审批面**：`approvals` 的 approve/deny、`actionplane` 的 decide/settle、`tasks` 的 accept/reject 目前在 `SIDE_EFFECT_ROUTES` 之外，仅靠 scope 控制；T1-03 审批票闭环应覆盖这一组（§3.5 共 8 条）。
