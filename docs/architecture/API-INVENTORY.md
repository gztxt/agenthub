# AgentHub 接口盘点（API-INVENTORY）

> 实测日期：2026-12-20（工作区快照）。由 AST 解析 `src/*.py` 全量装饰器生成，并与运行中服务导出的 OpenAPI 交叉校验。
> 仓库根：`/fs/1000/ftp/技术文档/agenthub`。本文是 `T0-02` 交付物，无直接测试覆盖的写路由清单供 `B1` 使用。

## 0. 口径与复现

- **路由来源**：`src/*.py` 中所有 `@<obj>.<method>("...")` 装饰函数（含 `APIRouter` 前缀、`main.py`/`tasks.py` 的 `include_router` 挂载、`modelcalls.build_router()`）。
- **鉴权表**：`src/authz.py` 的 `SIDE_EFFECT_ROUTES`（副作用路由）与 `WRITE_ROUTE_SCOPES`（写路由→scope 声明）。
- **OpenAPI 对照**：`/tmp/agenthub-openapi.json`（253 个 HTTP 操作）。唯一差异是 `GET /static/{file_path:path}`（源码 Starlette 转换器写法）对应 OpenAPI `GET /static/{file_path}`，属同一条路由。
- **测试覆盖启发式**（扫描 `tests/**/*.py` + `scripts/**/*.py`，共 467 个文件）：
  - `直` = 测试源码中命中该路由的完整路径模板（参数位通配、前后加词/斜杠边界），或命中其 handler 函数名且该测试文件提及所属模块；
  - `模` = 未直接命中，但测试源码提及该路由所属模块（`import <mod>` / `from <mod> import` / `<mod>.xxx`）；
  - `—` = 两者皆无。
- **启发式边界**：`模`/`—` 只说明「测试源码没有直接写出这条路径或 handler」，**不等于零测试**。已观察到的反例：
  - `src/api_apps.py` 的 5 条写路由被 `tests/test_cliapps_l0.py:103` 以 `"/api/apps/{name}/%s" % act` 动态拼串断言源码并端到端调用模块函数；
  - `src/users.py` 的 `resolve_token`/`_validate_perms` 等被 `tests/test_users.py` 直接单测；
  - `src/borrow.py` 的作业函数被 `tests/test_borrow_l0.py` 直接调用；
  - `src/refscout.py` 的 `add_source`/`delete_source` 被 `tests/test_refscout_sources_l0.py` 直接调用（路由 handler 名不同）。
- **重复实现**：按 `(method, 完整路径)` 归并 **0 条重复**；把 `{param}` 归一化为 `{}` 后仍 **0 条重复**。

## 1. 汇总

| 项 | 实测值 |
|---|---|
| 路由总数 | **254**（46 个模块文件） |
| HTTP 方法 | GET 134 / POST 94 / DELETE 16 / PUT 6 / PATCH 3 / WEBSOCKET 1 |
| 写路由（POST/PUT/PATCH/DELETE） | **119**，全部在 `WRITE_ROUTE_SCOPES` 中声明（0 条漏声明） |
| 副作用路由（`SIDE_EFFECT_ROUTES`） | **38**，全部是写路由（0 条 GET 副作用声明） |
| 写路由直接测试覆盖（`直`） | **77 / 119**（路径命中 62，handler 命中 45） |
| 无直接测试覆盖的写路由（`模`/`—`） | **42**（其中 `模` 42，`—` 0） |
| 全部路由直接覆盖（`直`） | **170 / 254** |

### 1.1 分模块路由统计

| 模块文件 | 路由 | GET | POST | DELETE | PUT | PATCH | WS | 写路由 | 副作用 | 写路由直覆盖 | 无直覆盖写 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `src/actionplane.py` | 5 | 2 | 3 | 0 | 0 | 0 | 0 | 3 | 0 | 1 | 2 |
| `src/admission.py` | 5 | 2 | 3 | 0 | 0 | 0 | 0 | 3 | 0 | 3 | 0 |
| `src/api_agents.py` | 12 | 5 | 6 | 1 | 0 | 0 | 0 | 7 | 3 | 4 | 3 |
| `src/api_apps.py` | 9 | 3 | 6 | 0 | 0 | 0 | 0 | 6 | 6 | 1 | 5 |
| `src/api_catalog.py` | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/api_dataset.py` | 7 | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/api_events.py` | 2 | 0 | 2 | 0 | 0 | 0 | 0 | 2 | 2 | 2 | 0 |
| `src/api_magpie.py` | 2 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/api_models.py` | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/api_sessions.py` | 5 | 3 | 0 | 1 | 0 | 1 | 0 | 2 | 0 | 2 | 0 |
| `src/api_summarize.py` | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 1 | 1 | 0 |
| `src/api_system.py` | 2 | 0 | 2 | 0 | 0 | 0 | 0 | 2 | 2 | 2 | 0 |
| `src/api_vitals.py` | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 1 | 0 | 1 |
| `src/approvals.py` | 3 | 1 | 2 | 0 | 0 | 0 | 0 | 2 | 0 | 2 | 0 |
| `src/audit.py` | 3 | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/borrow.py` | 9 | 5 | 3 | 1 | 0 | 0 | 0 | 4 | 3 | 0 | 4 |
| `src/botboy.py` | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/cloudcli.py` | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 1 | 1 | 0 |
| `src/cronjobs.py` | 5 | 1 | 2 | 1 | 1 | 0 | 0 | 4 | 1 | 3 | 1 |
| `src/ghsettings.py` | 9 | 2 | 5 | 1 | 0 | 1 | 0 | 7 | 1 | 2 | 5 |
| `src/githubprojects.py` | 3 | 2 | 1 | 0 | 0 | 0 | 0 | 1 | 1 | 1 | 0 |
| `src/hook.py` | 5 | 4 | 1 | 0 | 0 | 0 | 0 | 1 | 0 | 1 | 0 |
| `src/hublog.py` | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/intake.py` | 1 | 0 | 1 | 0 | 0 | 0 | 0 | 1 | 0 | 1 | 0 |
| `src/kb.py` | 3 | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/localprojects.py` | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/main.py` | 9 | 7 | 2 | 0 | 0 | 0 | 0 | 2 | 1 | 2 | 0 |
| `src/mcpgw.py` | 20 | 8 | 8 | 3 | 0 | 1 | 0 | 12 | 4 | 9 | 3 |
| `src/memfed.py` | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/memory.py` | 16 | 8 | 4 | 1 | 3 | 0 | 0 | 8 | 0 | 8 | 0 |
| `src/meta.py` | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/modelcalls.py` | 2 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/modelcfg.py` | 6 | 3 | 3 | 0 | 0 | 0 | 0 | 3 | 1 | 3 | 0 |
| `src/prefs.py` | 2 | 1 | 0 | 0 | 1 | 0 | 0 | 1 | 0 | 1 | 0 |
| `src/refscout.py` | 16 | 7 | 6 | 3 | 0 | 0 | 0 | 9 | 0 | 0 | 9 |
| `src/resources.py` | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 1 | 1 | 0 |
| `src/runlog.py` | 2 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `src/settings_bundle.py` | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 1 | 1 | 0 |
| `src/skill.py` | 13 | 9 | 3 | 1 | 0 | 0 | 0 | 4 | 0 | 4 | 0 |
| `src/skill_assets.py` | 4 | 2 | 2 | 0 | 0 | 0 | 0 | 2 | 1 | 0 | 2 |
| `src/skill_store.py` | 7 | 3 | 4 | 0 | 0 | 0 | 0 | 4 | 0 | 3 | 1 |
| `src/tasks.py` | 21 | 12 | 8 | 1 | 0 | 0 | 0 | 9 | 3 | 6 | 3 |
| `src/tasks_dag.py` | 2 | 0 | 2 | 0 | 0 | 0 | 0 | 2 | 2 | 2 | 0 |
| `src/tasks_replan.py` | 1 | 0 | 1 | 0 | 0 | 0 | 0 | 1 | 1 | 1 | 0 |
| `src/term.py` | 11 | 7 | 2 | 1 | 0 | 0 | 1 | 3 | 1 | 3 | 0 |
| `src/users.py` | 12 | 3 | 7 | 1 | 1 | 0 | 0 | 9 | 0 | 6 | 3 |

## 2. 无直接测试覆盖的写路由清单（供 B1）

共 **42** 条。`模块被测试提及数` = `tests/` 中提及该模块的测试文件数，用来区分「模块整体没人测」与「只是这条路由没被直接写出来」。B1 补测时优先处理 `副作用=是` 的路由。

| # | 方法 | 完整路径 | 模块 | 源位置 | scope | 副作用 | 模块被测试提及数 |
|---|---|---|---|---|---|---|---|
| 1 | POST | `/api/agents/{agent_id}/chat/stream` | api_agents | `src/api_agents.py:540` | hub.agent.write | 是 | 9 |
| 2 | POST | `/api/agents/{agent_id}/ui-start` | api_agents | `src/api_agents.py:368` | hub.agent.write | 是 | 9 |
| 3 | POST | `/api/apps/{name}/install` | api_apps | `src/api_apps.py:85` | hub.ops.write | 是 | 1 |
| 4 | POST | `/api/apps/{name}/run` | api_apps | `src/api_apps.py:121` | hub.ops.write | 是 | 1 |
| 5 | POST | `/api/apps/{name}/test` | api_apps | `src/api_apps.py:112` | hub.ops.write | 是 | 1 |
| 6 | POST | `/api/apps/{name}/uninstall` | api_apps | `src/api_apps.py:103` | hub.ops.write | 是 | 1 |
| 7 | POST | `/api/apps/{name}/update` | api_apps | `src/api_apps.py:94` | hub.ops.write | 是 | 1 |
| 8 | POST | `/api/vitals/sweep` | api_vitals | `src/api_vitals.py:42` | hub.ops.write | 是 | 1 |
| 9 | POST | `/api/borrow/jobs` | borrow | `src/borrow.py:1694` | hub.catalog.write | 是 | 3 |
| 10 | DELETE | `/api/borrow/jobs/{job_id}` | borrow | `src/borrow.py:1740` | hub.catalog.write | 是 | 3 |
| 11 | POST | `/api/borrow/jobs/{job_id}/retry` | borrow | `src/borrow.py:1721` | hub.catalog.write | 是 | 3 |
| 12 | POST | `/api/jobs/{jid}/run` | cronjobs | `src/cronjobs.py:162` | hub.ops.write | 是 | 3 |
| 13 | POST | `/api/skill-assets/{slug}` | skill_assets | `src/skill_assets.py:320` | hub.skill.write | 是 | 4 |
| 14 | POST | `/api/tasks/{run_id}/resume` | tasks | `src/tasks.py:1497` | hub.task.write | 是 | 53 |
| 15 | POST | `/api/actions/{action_id}/decide` | actionplane | `src/actionplane.py:492` | hub.catalog.write | 否 | 1 |
| 16 | POST | `/api/actions/{action_id}/settle` | actionplane | `src/actionplane.py:504` | hub.catalog.write | 否 | 1 |
| 17 | POST | `/api/agents/{agent_id}/verify` | api_agents | `src/api_agents.py:164` | hub.agent.write | 否 | 9 |
| 18 | POST | `/api/borrow/import` | borrow | `src/borrow.py:1748` | hub.catalog.write | 否 | 3 |
| 19 | POST | `/api/settings/github/clear` | ghsettings | `src/ghsettings.py:937` | hub.settings.write | 否 | 5 |
| 20 | POST | `/api/settings/github/sources` | ghsettings | `src/ghsettings.py:977` | hub.settings.write | 否 | 5 |
| 21 | DELETE | `/api/settings/github/sources/{sid}` | ghsettings | `src/ghsettings.py:993` | hub.settings.write | 否 | 5 |
| 22 | PATCH | `/api/settings/github/sources/{sid}` | ghsettings | `src/ghsettings.py:985` | hub.settings.write | 否 | 5 |
| 23 | POST | `/api/settings/github/test` | ghsettings | `src/ghsettings.py:903` | hub.settings.write | 否 | 5 |
| 24 | POST | `/mcp/sources` | mcpgw | `src/mcpgw.py:951` | hub.mcp.write | 否 | 15 |
| 25 | DELETE | `/mcp/sources/{sid}` | mcpgw | `src/mcpgw.py:975` | hub.mcp.write | 否 | 15 |
| 26 | PATCH | `/mcp/sources/{sid}` | mcpgw | `src/mcpgw.py:964` | hub.mcp.write | 否 | 15 |
| 27 | DELETE | `/api/ref/cards/{card_id}` | refscout | `src/refscout.py:472` | hub.catalog.write | 否 | 6 |
| 28 | POST | `/api/ref/cards/{card_id}/refresh` | refscout | `src/refscout.py:465` | hub.catalog.write | 否 | 6 |
| 29 | DELETE | `/api/ref/kb/probe` | refscout | `src/refscout.py:509` | hub.catalog.write | 否 | 6 |
| 30 | POST | `/api/ref/kb/probe` | refscout | `src/refscout.py:493` | hub.catalog.write | 否 | 6 |
| 31 | POST | `/api/ref/kb/promote` | refscout | `src/refscout.py:515` | hub.catalog.write | 否 | 6 |
| 32 | POST | `/api/ref/kb/test` | refscout | `src/refscout.py:501` | hub.catalog.write | 否 | 6 |
| 33 | POST | `/api/ref/scout` | refscout | `src/refscout.py:412` | hub.catalog.write | 否 | 6 |
| 34 | POST | `/api/ref/sources` | refscout | `src/refscout.py:420` | hub.catalog.write | 否 | 6 |
| 35 | DELETE | `/api/ref/sources/{sid}` | refscout | `src/refscout.py:424` | hub.catalog.write | 否 | 6 |
| 36 | POST | `/api/skill-assets/{slug}/transition` | skill_assets | `src/skill_assets.py:329` | hub.skill.write | 否 | 4 |
| 37 | POST | `/api/skill/store/logout` | skill_store | `src/skill_store.py:1280` | hub.skill.write | 否 | 7 |
| 38 | POST | `/api/tasks/{run_id}/cancel` | tasks | `src/tasks.py:1522` | hub.task.write | 否 | 53 |
| 39 | POST | `/api/tasks/{run_id}/pause` | tasks | `src/tasks.py:1508` | hub.task.write | 否 | 53 |
| 40 | POST | `/api/users/logout` | users | `src/users.py:429` | hub.user.admin | 否 | 10 |
| 41 | POST | `/api/users/{name}/password-clear` | users | `src/users.py:480` | hub.user.admin | 否 | 10 |
| 42 | PUT | `/api/users/{name}/perms` | users | `src/users.py:742` | hub.user.admin | 否 | 10 |

## 3. 全量路由表（254 条）

按模块文件、路径、方法排序。`覆盖` 列见 §0 定义；`scope` 列对写路由取自 `WRITE_ROUTE_SCOPES`，读路由留空。

### `src/actionplane.py`（5 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/actions` | `src/actionplane.py:464` | `list_action_requests` | 读 | 否 |  | 直 |
| POST | `/api/actions` | `src/actionplane.py:483` | `submit_action` | 写 | 否 | hub.catalog.write | 直 |
| GET | `/api/actions/{action_id}` | `src/actionplane.py:475` | `get_action` | 读 | 否 |  | 模 |
| POST | `/api/actions/{action_id}/decide` | `src/actionplane.py:492` | `decide_action` | 写 | 否 | hub.catalog.write | 模 |
| POST | `/api/actions/{action_id}/settle` | `src/actionplane.py:504` | `settle_action` | 写 | 否 | hub.catalog.write | 模 |

### `src/admission.py`（5 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/admission/scan` | `src/admission.py:439` | `static_scan_endpoint` | 写 | 否 | hub.catalog.write | 直 |
| GET | `/api/admission/tickets` | `src/admission.py:424` | `list_admission_tickets` | 读 | 否 |  | 直 |
| POST | `/api/admission/tickets` | `src/admission.py:430` | `open_admission_ticket` | 写 | 否 | hub.catalog.write | 直 |
| GET | `/api/admission/tickets/{slug}/{version}` | `src/admission.py:446` | `get_admission_ticket` | 读 | 否 |  | 直 |
| POST | `/api/admission/tickets/{slug}/{version}/stage` | `src/admission.py:454` | `record_admission_stage` | 写 | 否 | hub.catalog.write | 直 |

### `src/api_agents.py`（12 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/agents` | `src/api_agents.py:60` | `list_agents` | 读 | 否 |  | 直 |
| POST | `/api/agents` | `src/api_agents.py:193` | `register_agent` | 写 | 否 | hub.agent.write | 直 |
| POST | `/api/agents/detect` | `src/api_agents.py:187` | `detect` | 写 | 否 | hub.agent.write | 直 |
| GET | `/api/agents/releases` | `src/api_agents.py:133` | `list_releases` | 读 | 否 |  | 直 |
| GET | `/api/agents/wb-summary` | `src/api_agents.py:82` | `wb_summary` | 读 | 否 |  | 直 |
| DELETE | `/api/agents/{agent_id}` | `src/api_agents.py:219` | `unregister_agent` | 写 | 否 | hub.agent.write | 直 |
| GET | `/api/agents/{agent_id}` | `src/api_agents.py:154` | `get_agent` | 读 | 否 |  | 直 |
| POST | `/api/agents/{agent_id}/chat` | `src/api_agents.py:525` | `chat` | 写 | 是 | hub.agent.write | 直 |
| POST | `/api/agents/{agent_id}/chat/stream` | `src/api_agents.py:540` | `chat_stream` | 写 | 是 | hub.agent.write | 模 |
| POST | `/api/agents/{agent_id}/ui-start` | `src/api_agents.py:368` | `start_agent_ui` | 写 | 是 | hub.agent.write | 模 |
| GET | `/api/agents/{agent_id}/ui-status` | `src/api_agents.py:338` | `agent_ui_status` | 读 | 否 |  | 直 |
| POST | `/api/agents/{agent_id}/verify` | `src/api_agents.py:164` | `verify_agent` | 写 | 否 | hub.agent.write | 模 |

### `src/api_apps.py`（9 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/apps` | `src/api_apps.py:67` | `apps_catalog` | 读 | 否 |  | 直 |
| POST | `/api/apps/bridge` | `src/api_apps.py:138` | `apps_bridge` | 写 | 是 | hub.ops.write | 直 |
| GET | `/api/apps/health` | `src/api_apps.py:58` | `apps_health` | 读 | 否 |  | 直 |
| GET | `/api/apps/installed` | `src/api_apps.py:77` | `apps_installed` | 读 | 否 |  | 直 |
| POST | `/api/apps/{name}/install` | `src/api_apps.py:85` | `apps_install` | 写 | 是 | hub.ops.write | 模 |
| POST | `/api/apps/{name}/run` | `src/api_apps.py:121` | `apps_run` | 写 | 是 | hub.ops.write | 模 |
| POST | `/api/apps/{name}/test` | `src/api_apps.py:112` | `apps_test` | 写 | 是 | hub.ops.write | 模 |
| POST | `/api/apps/{name}/uninstall` | `src/api_apps.py:103` | `apps_uninstall` | 写 | 是 | hub.ops.write | 模 |
| POST | `/api/apps/{name}/update` | `src/api_apps.py:94` | `apps_update` | 写 | 是 | hub.ops.write | 模 |

### `src/api_catalog.py`（4 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/catalog/get` | `src/api_catalog.py:107` | `get` | 读 | 否 |  | 直 |
| GET | `/api/catalog/query` | `src/api_catalog.py:93` | `search` | 读 | 否 |  | 直 |
| GET | `/api/catalog/status` | `src/api_catalog.py:72` | `status` | 读 | 否 |  | 直 |
| GET | `/api/catalog/verify` | `src/api_catalog.py:126` | `verify` | 读 | 否 |  | 直 |

### `src/api_dataset.py`（7 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/dataset/list` | `src/api_dataset.py:24` | `list_datasets` | 读 | 否 |  | — |
| GET | `/api/dataset/{dataset_id}/badcases` | `src/api_dataset.py:61` | `dataset_badcases` | 读 | 否 |  | — |
| GET | `/api/dataset/{dataset_id}/items` | `src/api_dataset.py:32` | `dataset_items` | 读 | 否 |  | — |
| GET | `/api/dataset/{dataset_id}/train` | `src/api_dataset.py:40` | `dataset_train` | 读 | 否 |  | 直 |
| GET | `/api/dataset/{dataset_id}/versions` | `src/api_dataset.py:51` | `dataset_versions` | 读 | 否 |  | — |
| GET | `/api/experience/list` | `src/api_dataset.py:70` | `experience_list` | 读 | 否 |  | — |
| GET | `/api/experience/search` | `src/api_dataset.py:76` | `experience_search` | 读 | 否 |  | — |

### `src/api_events.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/agents/{agent_id}/chat/events` | `src/api_events.py:108` | `chat_events` | 写 | 是 | hub.agent.write | 直 |
| POST | `/api/agents/{agent_id}/interrupt` | `src/api_events.py:157` | `interrupt` | 写 | 是 | hub.agent.write | 直 |

### `src/api_magpie.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/magpie/status` | `src/api_magpie.py:106` | `magpie_status` | 读 | 否 |  | 模 |
| GET | `/api/magpie/ui` | `src/api_magpie.py:77` | `magpie_ui` | 读 | 否 |  | 直 |

### `src/api_models.py`（1 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/models` | `src/api_models.py:30` | `list_models` | 读 | 否 |  | 直 |

### `src/api_sessions.py`（5 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/sessions` | `src/api_sessions.py:31` | `list_sessions` | 读 | 否 |  | 直 |
| GET | `/api/sessions/export` | `src/api_sessions.py:58` | `export_sessions` | 读 | 否 |  | 直 |
| DELETE | `/api/sessions/{session_id}` | `src/api_sessions.py:145` | `delete_session` | 写 | 否 | hub.agent.write | 直 |
| PATCH | `/api/sessions/{session_id}` | `src/api_sessions.py:134` | `rename_session` | 写 | 否 | hub.agent.write | 直 |
| GET | `/api/sessions/{session_id}/messages` | `src/api_sessions.py:51` | `session_messages` | 读 | 否 |  | 直 |

### `src/api_summarize.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/summarize` | `src/api_summarize.py:26` | `post_summarize` | 写 | 是 | hub.ops.write | 直 |
| GET | `/api/summarize/status` | `src/api_summarize.py:38` | `get_summarize_status` | 读 | 否 |  | 模 |

### `src/api_system.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/system/restart` | `src/api_system.py:61` | `system_restart` | 写 | 是 | hub.ops.write | 直 |
| POST | `/api/system/shutdown` | `src/api_system.py:76` | `system_shutdown` | 写 | 是 | hub.ops.write | 直 |

### `src/api_vitals.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/vitals` | `src/api_vitals.py:25` | `get_vitals` | 读 | 否 |  | 直 |
| POST | `/api/vitals/sweep` | `src/api_vitals.py:42` | `post_sweep` | 写 | 是 | hub.ops.write | 模 |

### `src/approvals.py`（3 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/approvals` | `src/approvals.py:481` | `list_approvals` | 读 | 否 |  | 直 |
| POST | `/api/approvals/{aid}/approve` | `src/approvals.py:506` | `approve_one` | 写 | 否 | hub.ops.write | 直 |
| POST | `/api/approvals/{aid}/deny` | `src/approvals.py:539` | `deny_one` | 写 | 否 | hub.ops.write | 直 |

### `src/audit.py`（3 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/audit/list` | `src/audit.py:65` | `audit_list` | 读 | 否 |  | 直 |
| GET | `/api/audit/trace` | `src/audit.py:187` | `audit_trace` | 读 | 否 |  | 模 |
| GET | `/api/audit/verdicts` | `src/audit.py:141` | `audit_verdicts` | 读 | 否 |  | 直 |

### `src/borrow.py`（9 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/borrow/engines` | `src/borrow.py:1664` | `engines` | 读 | 否 |  | 模 |
| GET | `/api/borrow/health` | `src/borrow.py:1764` | `borrow_health` | 读 | 否 |  | 模 |
| POST | `/api/borrow/import` | `src/borrow.py:1748` | `import_explore` | 写 | 否 | hub.catalog.write | 模 |
| GET | `/api/borrow/jobs` | `src/borrow.py:1689` | `jobs` | 读 | 否 |  | 模 |
| POST | `/api/borrow/jobs` | `src/borrow.py:1694` | `new_job` | 写 | 是 | hub.catalog.write | 模 |
| DELETE | `/api/borrow/jobs/{job_id}` | `src/borrow.py:1740` | `drop_job` | 写 | 是 | hub.catalog.write | 模 |
| GET | `/api/borrow/jobs/{job_id}` | `src/borrow.py:1704` | `job_detail` | 读 | 否 |  | 模 |
| GET | `/api/borrow/jobs/{job_id}/report.md` | `src/borrow.py:1712` | `job_report` | 读 | 否 |  | 模 |
| POST | `/api/borrow/jobs/{job_id}/retry` | `src/borrow.py:1721` | `retry_job` | 写 | 是 | hub.catalog.write | 模 |

### `src/botboy.py`（1 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/botboy/overview` | `src/botboy.py:277` | `api_botboy_overview` | 读 | 否 |  | 模 |

### `src/cloudcli.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/cloudcli/projects` | `src/cloudcli.py:144` | `cloudcli_projects` | 读 | 否 |  | 直 |
| POST | `/api/cloudcli/start` | `src/cloudcli.py:157` | `cloudcli_start` | 写 | 是 | hub.agent.write | 直 |

### `src/cronjobs.py`（5 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/jobs` | `src/cronjobs.py:120` | `list_jobs` | 读 | 否 |  | 直 |
| POST | `/api/jobs` | `src/cronjobs.py:96` | `create_job` | 写 | 否 | hub.ops.write | 直 |
| DELETE | `/api/jobs/{jid}` | `src/cronjobs.py:155` | `delete_job` | 写 | 否 | hub.ops.write | 直 |
| PUT | `/api/jobs/{jid}` | `src/cronjobs.py:132` | `patch_job` | 写 | 否 | hub.ops.write | 直 |
| POST | `/api/jobs/{jid}/run` | `src/cronjobs.py:162` | `run_job_now` | 写 | 是 | hub.ops.write | 模 |

### `src/ghsettings.py`（9 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/settings/github` | `src/ghsettings.py:897` | `settings_github_view` | 读 | 否 |  | 模 |
| POST | `/api/settings/github/apply` | `src/ghsettings.py:916` | `settings_github_apply` | 写 | 是 | hub.settings.write | 直 |
| POST | `/api/settings/github/clear` | `src/ghsettings.py:937` | `settings_github_clear` | 写 | 否 | hub.settings.write | 模 |
| POST | `/api/settings/github/refresh` | `src/ghsettings.py:943` | `settings_github_refresh` | 写 | 否 | hub.settings.write | 直 |
| GET | `/api/settings/github/sources` | `src/ghsettings.py:969` | `sources_view` | 读 | 否 |  | 模 |
| POST | `/api/settings/github/sources` | `src/ghsettings.py:977` | `sources_add` | 写 | 否 | hub.settings.write | 模 |
| DELETE | `/api/settings/github/sources/{sid}` | `src/ghsettings.py:993` | `sources_delete` | 写 | 否 | hub.settings.write | 模 |
| PATCH | `/api/settings/github/sources/{sid}` | `src/ghsettings.py:985` | `sources_patch` | 写 | 否 | hub.settings.write | 模 |
| POST | `/api/settings/github/test` | `src/ghsettings.py:903` | `settings_github_test` | 写 | 否 | hub.settings.write | 模 |

### `src/githubprojects.py`（3 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/github/clone` | `src/githubprojects.py:1062` | `github_clone` | 写 | 是 | hub.ops.write | 直 |
| GET | `/api/github/repos` | `src/githubprojects.py:907` | `github_repos` | 读 | 否 |  | 直 |
| GET | `/api/github/sync` | `src/githubprojects.py:956` | `github_sync` | 读 | 否 |  | 直 |

### `src/hook.py`（5 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/telemetry/events` | `src/hook.py:90` | `list_events` | 读 | 否 |  | 模 |
| POST | `/telemetry/events/{source}` | `src/hook.py:60` | `push_event` | 写 | 否 | hub.ops.write | 直 |
| GET | `/telemetry/traces` | `src/hook.py:214` | `list_traces` | 读 | 否 |  | 直 |
| GET | `/telemetry/trajectories` | `src/hook.py:176` | `list_trajectories` | 读 | 否 |  | 模 |
| GET | `/telemetry/usage/summary` | `src/hook.py:110` | `usage_summary` | 读 | 否 |  | 模 |

### `src/hublog.py`（1 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/hublog` | `src/hublog.py:246` | `hublog_query` | 读 | 否 |  | 直 |

### `src/intake.py`（1 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/intake/task` | `src/intake.py:1182` | `api_intake` | 写 | 否 | hub.task.write | 直 |

### `src/kb.py`（3 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/kb/browse` | `src/kb.py:461` | `kb_browse` | 读 | 否 |  | 直 |
| GET | `/api/kb/search` | `src/kb.py:289` | `kb_search` | 读 | 否 |  | 直 |
| GET | `/api/kb/status` | `src/kb.py:503` | `kb_status` | 读 | 否 |  | 直 |

### `src/localprojects.py`（1 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/localprojects` | `src/localprojects.py:601` | `local_projects` | 读 | 否 |  | 直 |

### `src/main.py`（9 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/` | `src/main.py:1773` | `dashboard` | 读 | 否 |  | 直 |
| POST | `/api/csp/report` | `src/main.py:1271` | `csp_report` | 写 | 否 | hub.ops.write | 直 |
| GET | `/api/datastore` | `src/main.py:1675` | `datastore_describe` | 读 | 否 |  | 模 |
| GET | `/api/memory` | `src/main.py:1803` | `get_memory_alias` | 读 | 否 |  | 直 |
| GET | `/api/ports` | `src/main.py:1737` | `api_ports` | 读 | 否 |  | 直 |
| GET | `/api/ports/{port}` | `src/main.py:1751` | `api_port_detail` | 读 | 否 |  | 模 |
| POST | `/api/scan/run` | `src/main.py:1711` | `scan_run` | 写 | 是 | hub.ops.write | 直 |
| GET | `/health` | `src/main.py:1490` | `health` | 读 | 否 |  | 直 |
| GET | `/static/{file_path:path}` | `src/main.py:1299` | `_static_no_cache` | 读 | 否 |  | 直 |

### `src/mcpgw.py`（20 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/mcp/acl` | `src/mcpgw.py:589` | `list_acl` | 读 | 否 |  | 直 |
| POST | `/mcp/acl` | `src/mcpgw.py:567` | `add_acl` | 写 | 否 | hub.mcp.write | 直 |
| DELETE | `/mcp/acl/{acl_id}` | `src/mcpgw.py:594` | `del_acl` | 写 | 否 | hub.mcp.write | 直 |
| POST | `/mcp/call` | `src/mcpgw.py:884` | `mcp_call` | 写 | 是 | hub.mcp.write | 直 |
| GET | `/mcp/catalog` | `src/mcpgw.py:1007` | `catalog` | 读 | 否 |  | 直 |
| POST | `/mcp/install` | `src/mcpgw.py:1015` | `install_server` | 写 | 是 | hub.mcp.write | 直 |
| GET | `/mcp/registry` | `src/mcpgw.py:736` | `tool_registry` | 读 | 否 |  | 直 |
| POST | `/mcp/run` | `src/mcpgw.py:1058` | `mcp_run` | 写 | 是 | hub.mcp.write | 直 |
| GET | `/mcp/select` | `src/mcpgw.py:692` | `select_tools` | 读 | 否 |  | 模 |
| GET | `/mcp/servers` | `src/mcpgw.py:465` | `list_servers` | 读 | 否 |  | 直 |
| POST | `/mcp/servers` | `src/mcpgw.py:435` | `add_server` | 写 | 否 | hub.mcp.write | 直 |
| POST | `/mcp/servers/probe` | `src/mcpgw.py:514` | `probe_server` | 写 | 否 | hub.mcp.write | 直 |
| DELETE | `/mcp/servers/{sid}` | `src/mcpgw.py:495` | `del_server` | 写 | 否 | hub.mcp.write | 直 |
| GET | `/mcp/sources` | `src/mcpgw.py:945` | `list_sources` | 读 | 否 |  | 模 |
| POST | `/mcp/sources` | `src/mcpgw.py:951` | `add_source` | 写 | 否 | hub.mcp.write | 模 |
| DELETE | `/mcp/sources/{sid}` | `src/mcpgw.py:975` | `delete_source` | 写 | 否 | hub.mcp.write | 模 |
| PATCH | `/mcp/sources/{sid}` | `src/mcpgw.py:964` | `patch_source` | 写 | 否 | hub.mcp.write | 模 |
| GET | `/mcp/sources/{sid}/servers` | `src/mcpgw.py:998` | `source_servers` | 读 | 否 |  | 模 |
| POST | `/mcp/sources/{sid}/sync` | `src/mcpgw.py:985` | `sync_source` | 写 | 是 | hub.mcp.write | 直 |
| GET | `/mcp/tools` | `src/mcpgw.py:643` | `aggregated_tools` | 读 | 否 |  | 直 |

### `src/memfed.py`（1 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/memory/fedsources` | `src/memfed.py:937` | `list_fed_sources` | 读 | 否 |  | 直 |

### `src/memory.py`（16 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/memory/archive` | `src/memory.py:480` | `archive_list` | 读 | 否 |  | 直 |
| POST | `/api/memory/archive` | `src/memory.py:458` | `archive_create` | 写 | 否 | hub.memory.write | 直 |
| GET | `/api/memory/archive/matrix` | `src/memory.py:489` | `archive_matrix` | 读 | 否 |  | 直 |
| GET | `/api/memory/context` | `src/memory.py:820` | `injection_context` | 读 | 否 |  | 直 |
| GET | `/api/memory/l1` | `src/memory.py:386` | `list_l1` | 读 | 否 |  | 直 |
| POST | `/api/memory/l1` | `src/memory.py:533` | `create_l1` | 写 | 否 | hub.memory.write | 直 |
| POST | `/api/memory/l1/batch` | `src/memory.py:545` | `create_l1_batch` | 写 | 否 | hub.memory.write | 直 |
| DELETE | `/api/memory/l1/{mid}` | `src/memory.py:556` | `delete_l1` | 写 | 否 | hub.memory.write | 直 |
| PUT | `/api/memory/l1/{mid}` | `src/memory.py:416` | `update_l1` | 写 | 否 | hub.memory.write | 直 |
| GET | `/api/memory/l2` | `src/memory.py:704` | `get_l2` | 读 | 否 |  | 直 |
| PUT | `/api/memory/l2` | `src/memory.py:709` | `put_l2` | 写 | 否 | hub.memory.write | 直 |
| POST | `/api/memory/l2/rebuild` | `src/memory.py:726` | `rebuild_l2` | 写 | 否 | hub.memory.write | 直 |
| GET | `/api/memory/l3` | `src/memory.py:715` | `get_l3` | 读 | 否 |  | 直 |
| PUT | `/api/memory/l3` | `src/memory.py:720` | `put_l3` | 写 | 否 | hub.memory.write | 直 |
| GET | `/api/memory/search` | `src/memory.py:567` | `search_memory` | 读 | 否 |  | 直 |
| GET | `/api/memory/vitals` | `src/memory.py:1005` | `memory_vitals` | 读 | 否 |  | 模 |

### `src/meta.py`（1 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/meta` | `src/meta.py:45` | `get_meta` | 读 | 否 |  | 直 |

### `src/modelcalls.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/monitor/model-calls` | `src/modelcalls.py:165` | `mcl_list` | 读 | 否 |  | 直 |
| GET | `/api/monitor/model-calls/overview` | `src/modelcalls.py:160` | `mcl_overview` | 读 | 否 |  | 直 |

### `src/modelcfg.py`（6 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/settings/model/apply` | `src/modelcfg.py:1084` | `settings_model_apply` | 写 | 是 | hub.settings.write | 直 |
| GET | `/api/settings/model/preview` | `src/modelcfg.py:1071` | `settings_model_preview` | 读 | 否 |  | 模 |
| POST | `/api/settings/model/undo` | `src/modelcfg.py:1095` | `settings_model_undo` | 写 | 否 | hub.settings.write | 直 |
| GET | `/api/settings/model/verify` | `src/modelcfg.py:1043` | `settings_model_verify` | 读 | 否 |  | 模 |
| POST | `/api/settings/model/verify-live` | `src/modelcfg.py:1062` | `settings_model_verify_live` | 写 | 否 | hub.settings.write | 直 |
| GET | `/api/settings/models` | `src/modelcfg.py:1030` | `settings_models` | 读 | 否 |  | 直 |

### `src/prefs.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/prefs/{key}` | `src/prefs.py:89` | `get_pref` | 读 | 否 |  | 直 |
| PUT | `/api/prefs/{key}` | `src/prefs.py:96` | `put_pref` | 写 | 否 | hub.settings.write | 直 |

### `src/refscout.py`（16 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/ref/cards` | `src/refscout.py:432` | `api_cards` | 读 | 否 |  | 直 |
| DELETE | `/api/ref/cards/{card_id}` | `src/refscout.py:472` | `api_delete` | 写 | 否 | hub.catalog.write | 模 |
| GET | `/api/ref/cards/{card_id}` | `src/refscout.py:436` | `api_card` | 读 | 否 |  | 模 |
| GET | `/api/ref/cards/{card_id}/md` | `src/refscout.py:440` | `api_card_md` | 读 | 否 |  | 模 |
| POST | `/api/ref/cards/{card_id}/refresh` | `src/refscout.py:465` | `api_refresh` | 写 | 否 | hub.catalog.write | 模 |
| GET | `/api/ref/jobs/{job_id}` | `src/refscout.py:428` | `api_job` | 读 | 否 |  | 模 |
| GET | `/api/ref/kb` | `src/refscout.py:479` | `api_ref_kb` | 读 | 否 |  | 直 |
| DELETE | `/api/ref/kb/probe` | `src/refscout.py:509` | `api_ref_kb_probe_cleanup` | 写 | 否 | hub.catalog.write | 模 |
| POST | `/api/ref/kb/probe` | `src/refscout.py:493` | `api_ref_kb_probe` | 写 | 否 | hub.catalog.write | 模 |
| POST | `/api/ref/kb/promote` | `src/refscout.py:515` | `api_ref_kb_promote` | 写 | 否 | hub.catalog.write | 模 |
| POST | `/api/ref/kb/test` | `src/refscout.py:501` | `api_ref_kb_test` | 写 | 否 | hub.catalog.write | 模 |
| POST | `/api/ref/scout` | `src/refscout.py:412` | `api_scout` | 写 | 否 | hub.catalog.write | 模 |
| GET | `/api/ref/sources` | `src/refscout.py:416` | `api_sources` | 读 | 否 |  | 模 |
| POST | `/api/ref/sources` | `src/refscout.py:420` | `api_source_add` | 写 | 否 | hub.catalog.write | 模 |
| DELETE | `/api/ref/sources/{sid}` | `src/refscout.py:424` | `api_source_delete` | 写 | 否 | hub.catalog.write | 模 |
| GET | `/api/ref/status` | `src/refscout.py:522` | `api_status` | 读 | 否 |  | 模 |

### `src/resources.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/resources` | `src/resources.py:447` | `list_resources` | 读 | 否 |  | 直 |
| POST | `/api/resources/kill` | `src/resources.py:464` | `kill_resource` | 写 | 是 | hub.ops.write | 直 |

### `src/runlog.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/runlog` | `src/runlog.py:433` | `runlog_query` | 读 | 否 |  | 直 |
| GET | `/api/runlog/cost` | `src/runlog.py:507` | `runlog_cost` | 读 | 否 |  | 直 |

### `src/settings_bundle.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/settings/export` | `src/settings_bundle.py:308` | `export_settings` | 读 | 否 |  | 直 |
| POST | `/api/settings/import` | `src/settings_bundle.py:321` | `import_settings` | 写 | 是 | hub.settings.write | 直 |

### `src/skill.py`（13 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/skill/auto` | `src/skill.py:1383` | `skill_auto` | 写 | 否 | hub.skill.write | 直 |
| GET | `/api/skill/budget` | `src/skill.py:2157` | `skill_budget` | 读 | 否 |  | 直 |
| GET | `/api/skill/catalog` | `src/skill.py:1442` | `skill_catalog` | 读 | 否 |  | 直 |
| POST | `/api/skill/install` | `src/skill.py:1801` | `skill_install` | 写 | 否 | hub.skill.write | 直 |
| GET | `/api/skill/invocations` | `src/skill.py:1487` | `skill_invocations` | 读 | 否 |  | 直 |
| POST | `/api/skill/invoke` | `src/skill.py:1309` | `skill_invoke` | 写 | 否 | hub.skill.write | 直 |
| GET | `/api/skill/list` | `src/skill.py:1004` | `skill_list` | 读 | 否 |  | 直 |
| GET | `/api/skill/read` | `src/skill.py:1267` | `skill_read` | 读 | 否 |  | 直 |
| GET | `/api/skill/relevant` | `src/skill.py:1975` | `skill_relevant` | 读 | 否 |  | 直 |
| DELETE | `/api/skill/remove` | `src/skill.py:1887` | `skill_remove` | 写 | 否 | hub.skill.write | 直 |
| GET | `/api/skill/status` | `src/skill.py:1655` | `skill_status` | 读 | 否 |  | 直 |
| GET | `/api/skill/usage` | `src/skill.py:1633` | `skill_usage_report` | 读 | 否 |  | 直 |
| GET | `/api/skill/zombies` | `src/skill.py:1955` | `skill_zombies` | 读 | 否 |  | 直 |

### `src/skill_assets.py`（4 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/skill-assets` | `src/skill_assets.py:289` | `list_skill_assets` | 读 | 否 |  | 模 |
| GET | `/api/skill-assets/{slug}` | `src/skill_assets.py:307` | `get_skill_asset` | 读 | 否 |  | 模 |
| POST | `/api/skill-assets/{slug}` | `src/skill_assets.py:320` | `upsert_skill_asset` | 写 | 是 | hub.skill.write | 模 |
| POST | `/api/skill-assets/{slug}/transition` | `src/skill_assets.py:329` | `transition_skill_asset` | 写 | 否 | hub.skill.write | 模 |

### `src/skill_store.py`（7 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/skill/store/acquire` | `src/skill_store.py:1218` | `store_acquire` | 写 | 否 | hub.skill.write | 直 |
| GET | `/api/skill/store/auth` | `src/skill_store.py:1242` | `store_auth` | 读 | 否 |  | 直 |
| POST | `/api/skill/store/install` | `src/skill_store.py:1187` | `store_install` | 写 | 否 | hub.skill.write | 直 |
| POST | `/api/skill/store/login` | `src/skill_store.py:1248` | `store_login` | 写 | 否 | hub.skill.write | 直 |
| POST | `/api/skill/store/logout` | `src/skill_store.py:1280` | `store_logout` | 写 | 否 | hub.skill.write | 模 |
| GET | `/api/skill/store/search` | `src/skill_store.py:1171` | `store_search` | 读 | 否 |  | 直 |
| GET | `/api/skill/store/status` | `src/skill_store.py:1157` | `store_status` | 读 | 否 |  | 直 |

### `src/tasks.py`（21 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/tasks/costs` | `src/tasks.py:1126` | `task_costs` | 读 | 否 |  | 直 |
| GET | `/api/tasks/overview` | `src/tasks.py:319` | `tasks_overview` | 读 | 否 |  | 直 |
| GET | `/api/tasks/pool` | `src/tasks.py:272` | `dispatch_pool` | 读 | 否 |  | 直 |
| GET | `/api/tasks/runs` | `src/tasks.py:692` | `list_runs` | 读 | 否 |  | 直 |
| GET | `/api/tasks/stats` | `src/tasks.py:811` | `task_stats` | 读 | 否 |  | 直 |
| GET | `/api/tasks/stream` | `src/tasks.py:1026` | `tasks_stream` | 读 | 否 |  | 直 |
| GET | `/api/tasks/tiers` | `src/tasks.py:433` | `dispatch_tiers` | 读 | 否 |  | 直 |
| GET | `/api/tasks/weights` | `src/tasks.py:796` | `task_weights` | 读 | 否 |  | 模 |
| DELETE | `/api/tasks/{run_id}` | `src/tasks.py:1539` | `delete_run` | 写 | 否 | hub.task.write | 直 |
| GET | `/api/tasks/{run_id}` | `src/tasks.py:1179` | `get_run` | 读 | 否 |  | 直 |
| POST | `/api/tasks/{run_id}/accept` | `src/tasks.py:1417` | `accept_run` | 写 | 否 | hub.task.write | 直 |
| POST | `/api/tasks/{run_id}/cancel` | `src/tasks.py:1522` | `cancel_run` | 写 | 否 | hub.task.write | 模 |
| GET | `/api/tasks/{run_id}/chain` | `src/tasks.py:1063` | `run_chain` | 读 | 否 |  | 直 |
| POST | `/api/tasks/{run_id}/cost-backfill` | `src/tasks.py:1111` | `cost_backfill_run` | 写 | 否 | hub.task.write | 直 |
| GET | `/api/tasks/{run_id}/events` | `src/tasks.py:968` | `run_events` | 读 | 否 |  | 直 |
| POST | `/api/tasks/{run_id}/pause` | `src/tasks.py:1508` | `pause_run` | 写 | 否 | hub.task.write | 模 |
| POST | `/api/tasks/{run_id}/reject` | `src/tasks.py:1453` | `reject_run` | 写 | 否 | hub.task.write | 直 |
| POST | `/api/tasks/{run_id}/resume` | `src/tasks.py:1497` | `resume_run` | 写 | 是 | hub.task.write | 模 |
| POST | `/api/tasks/{run_id}/retry` | `src/tasks.py:1363` | `retry_run` | 写 | 是 | hub.task.write | 直 |
| POST | `/api/tasks/{run_id}/start` | `src/tasks.py:1353` | `start_run` | 写 | 是 | hub.task.write | 直 |
| GET | `/api/tasks/{run_id}/summary` | `src/tasks.py:1203` | `run_summary` | 读 | 否 |  | 直 |

### `src/tasks_dag.py`（2 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/tasks/decompose` | `src/tasks_dag.py:1532` | `decompose` | 写 | 是 | hub.task.write | 直 |
| POST | `/api/tasks/plan/run` | `src/tasks_dag.py:1818` | `plan_run` | 写 | 是 | hub.task.write | 直 |

### `src/tasks_replan.py`（1 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| POST | `/api/tasks/{run_id}/replan` | `src/tasks_replan.py:265` | `replan_run` | 写 | 是 | hub.task.write | 直 |

### `src/term.py`（11 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/session-events` | `src/term.py:867` | `stored_session_events` | 读 | 否 |  | 模 |
| GET | `/api/term/activity` | `src/term.py:757` | `term_activity` | 读 | 否 |  | 直 |
| GET | `/api/term/history/{agent_id}` | `src/term.py:906` | `agent_history` | 读 | 否 |  | 直 |
| GET | `/api/term/recording/{sid}` | `src/term.py:923` | `term_recording_status` | 读 | 否 |  | 模 |
| GET | `/api/term/recording/{sid}/frames` | `src/term.py:941` | `term_recording_frames` | 读 | 否 |  | 模 |
| GET | `/api/term/sessions` | `src/term.py:877` | `list_sessions` | 读 | 否 |  | 直 |
| POST | `/api/term/sessions` | `src/term.py:679` | `create_session` | 写 | 是 | hub.agent.write | 直 |
| DELETE | `/api/term/sessions/{sid}` | `src/term.py:966` | `kill_session` | 写 | 否 | hub.agent.write | 直 |
| GET | `/api/term/sessions/{sid}/events` | `src/term.py:853` | `session_events` | 读 | 否 |  | 模 |
| POST | `/api/term/status` | `src/term.py:818` | `report_status` | 写 | 否 | hub.agent.write | 直 |
| WEBSOCKET | `/ws/term/{sid}` | `src/term.py:1282` | `term_ws` | 读 | 否 |  | 直 |

### `src/users.py`（12 条）

| 方法 | 完整路径 | 源位置 | handler | 读写 | 副作用 | scope | 覆盖 |
|---|---|---|---|---|---|---|---|
| GET | `/api/users` | `src/users.py:562` | `list_users` | 读 | 否 |  | 模 |
| POST | `/api/users` | `src/users.py:574` | `create_user` | 写 | 否 | hub.user.admin | 直 |
| POST | `/api/users/login` | `src/users.py:396` | `login` | 写 | 否 | hub.user.admin | 直 |
| POST | `/api/users/logout` | `src/users.py:429` | `logout` | 写 | 否 | hub.user.admin | 模 |
| GET | `/api/users/whoami` | `src/users.py:593` | `whoami` | 读 | 否 |  | 直 |
| DELETE | `/api/users/{name}` | `src/users.py:759` | `delete_user` | 写 | 否 | hub.user.admin | 直 |
| GET | `/api/users/{name}` | `src/users.py:611` | `user_detail` | 读 | 否 |  | 直 |
| POST | `/api/users/{name}/credentials` | `src/users.py:628` | `issue_token` | 写 | 否 | hub.user.admin | 直 |
| POST | `/api/users/{name}/password` | `src/users.py:443` | `change_password` | 写 | 否 | hub.user.admin | 直 |
| POST | `/api/users/{name}/password-clear` | `src/users.py:480` | `clear_password` | 写 | 否 | hub.user.admin | 模 |
| PUT | `/api/users/{name}/perms` | `src/users.py:742` | `set_perms` | 写 | 否 | hub.user.admin | 模 |
| POST | `/api/users/{name}/revoke` | `src/users.py:729` | `revoke` | 写 | 否 | hub.user.admin | 直 |

