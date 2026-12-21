# AgentHub 功能矩阵（FEATURE-MATRIX）

> 实测日期：2026-12-20。与 `API-INVENTORY.md` 同源（`/tmp/routes.json` + 测试覆盖启发式）。
> 目的：按用户可见功能域组织 254 条路由，标出路由数、写路由、副作用、直接测试覆盖与测试文件分布，供 `B1` 定补测顺序。

## 0. 读表说明

- `路由`/`写路由`/`副作用`：来自 `API-INVENTORY.md` 同一份 AST 盘点；
- `写路由直覆盖`：写路由中测试源码直接命中路径或 handler 的条数（口径见 `API-INVENTORY.md` §0）；
- `测试文件(关键词)`：`tests/**/*.py` 文件名命中该功能域关键词的文件数（仅指示测试资产分布，不等于覆盖）；
- **所有无直接覆盖的写路由**共 42 条，逐条明细见 `API-INVENTORY.md` §2。

## 1. 功能域矩阵

| 功能域 | 模块文件 | 路由 | 写路由 | 副作用 | 写路由直覆盖 | 无直覆盖写 | 测试文件(关键词) | 代表测试文件 |
|---|---|---|---|---|---|---|---|---|
| F1 认证与用户管理 | `users` | 12 | 9 | 0 | 6 | 3 | 11 | `test_authz_declaration_l0.py`, `test_authz_scopes.py`, `test_dsh_token_pid.py`, `test_hubmcp_scope.py` |
| F2 Agent 注册与对话 | `api_agents`, `api_events` | 14 | 9 | 5 | 6 | 3 | 6 | `test_agent_chat_retry_l0.py`, `test_agent_sync.py`, `test_agentscan.py`, `test_cli_agent_adapter.py` |
| F3 任务编排与定时调度 | `tasks`, `tasks_dag`, `tasks_replan`, `cronjobs` | 29 | 16 | 7 | 12 | 4 | 40 | `test_collab_plan_l0.py`, `test_cost_key_inject_l0.py`, `test_cost_keys_l0.py`, `test_cost_normalize_l0.py` |
| F4 记忆系统 | `memory`, `memfed`, `main(部分)` | 19 | 8 | 0 | 8 | 0 | 21 | `test_archive_roots.py`, `test_datastore_cache_l0.py`, `test_embed_authority_rewrite.py`, `test_embed_css_layers.py` |
| F5 技能层 | `skill`, `skill_store`, `skill_assets` | 24 | 10 | 1 | 7 | 3 | 31 | `test_hub_skill_inject_l0.py`, `test_skill_assets_p1_5_l0.py`, `test_skill_assets_register_l0.py`, `test_skill_auto.py` |
| F6 MCP 网关 | `mcpgw` | 20 | 12 | 4 | 9 | 3 | 11 | `mcp_demo_server.py`, `test_hubmcp_scope.py`, `test_mcp_acl_shadow_l0.py`, `test_mcp_fulltext_defaults.py` |
| F7 应用管理与目录 | `api_apps`, `api_catalog`, `cloudcli` | 15 | 7 | 7 | 2 | 5 | 6 | `test_api_models_catalog.py`, `test_catalog.py`, `test_catalog_drift_l0.py`, `test_cliapps_l0.py` |
| F8 参考侦察与知识库 | `refscout`, `kb` | 19 | 9 | 0 | 0 | 9 | 16 | `eval_refscout.py`, `test_kb_federation.py`, `test_kb_freshness_l0.py`, `test_kb_frontend_pages.py` |
| F9 借用引擎与任务入口 | `borrow`, `intake`, `api_summarize` | 12 | 6 | 4 | 2 | 4 | 5 | `test_borrow_l0.py`, `test_intake_cli_l0.py`, `test_intake_l0.py`, `test_intake_verdict_l0.py` |
| F10 审批、动作面与准入 | `approvals`, `actionplane`, `admission` | 13 | 8 | 0 | 6 | 2 | 5 | `test_actionplane_p2_a10_l0.py`, `test_admission_p2_c7_l0.py`, `test_approval_p3_assoc.py`, `test_approvals_p1_2_l0.py` |
| F11 观测、审计与系统运维 | `api_system`, `api_vitals`, `resources`, `runlog`, `hook`, `audit`, `main(部分)` | 23 | 7 | 5 | 6 | 1 | 21 | `test_api_system_shutdown.py`, `test_asset_audit.py`, `test_audit_api.py`, `test_audit_verdicts.py` |
| F12 模型与设置 | `modelcfg`, `modelcalls`, `api_models`, `settings_bundle`, `ghsettings`, `prefs`, `meta` | 23 | 12 | 3 | 7 | 5 | 21 | `test_api_models_catalog.py`, `test_ghsettings.py`, `test_ghsettings_atomic.py`, `test_meta_l0.py` |
| F13 终端与聊天会话 | `term`, `api_sessions` | 16 | 5 | 1 | 5 | 0 | 58 | `retired_test_term_record_total_cache_v013100.py`, `test_session_cwd_l0.py`, `test_session_scope_l0.py`, `test_sessions_export.py` |
| F14 数据集与经验检索 | `api_dataset` | 7 | 0 | 0 | 0 | 0 | 7 | `test_dataset.py`, `test_dataset_d5d16.py`, `test_dataset_eval.py`, `test_dataset_pipeline.py` |
| F15 外链集成与杂项 | `githubprojects`, `localprojects`, `botboy`, `hublog`, `api_magpie` | 8 | 1 | 1 | 1 | 0 | 11 | `test_botboy.py`, `test_github_projects.py`, `test_hublog.py`, `test_hublog_cli.py` |
| **合计** | 46 个模块文件 | **254** | **119** | **38** | **77** | **42** | — | — |

## 2. 各功能域路由明细

### F1 认证与用户管理

- 路由 12（写 9，副作用 0）；写路由直覆盖 6/9。
- 无直接测试覆盖的写路由（3）：`POST /api/users/logout`、`POST /api/users/{name}/password-clear`、`PUT /api/users/{name}/perms`
- 模块：`src/users.py`

### F2 Agent 注册与对话

- 路由 14（写 9，副作用 5）；写路由直覆盖 6/9。
- 无直接测试覆盖的写路由（3）：`POST /api/agents/{agent_id}/chat/stream`、`POST /api/agents/{agent_id}/ui-start`、`POST /api/agents/{agent_id}/verify`
- 模块：`src/api_agents.py`, `src/api_events.py`

### F3 任务编排与定时调度

- 路由 29（写 16，副作用 7）；写路由直覆盖 12/16。
- 无直接测试覆盖的写路由（4）：`POST /api/jobs/{jid}/run`、`POST /api/tasks/{run_id}/cancel`、`POST /api/tasks/{run_id}/pause`、`POST /api/tasks/{run_id}/resume`
- 模块：`src/cronjobs.py`, `src/tasks.py`, `src/tasks_dag.py`, `src/tasks_replan.py`

### F4 记忆系统

- 路由 19（写 8，副作用 0）；写路由直覆盖 8/8。
- 无直接测试覆盖的写路由：无。
- 模块：`src/memfed.py`, `src/memory.py`；`src/main.py` 部分路由

### F5 技能层

- 路由 24（写 10，副作用 1）；写路由直覆盖 7/10。
- 无直接测试覆盖的写路由（3）：`POST /api/skill-assets/{slug}`、`POST /api/skill-assets/{slug}/transition`、`POST /api/skill/store/logout`
- 模块：`src/skill.py`, `src/skill_assets.py`, `src/skill_store.py`

### F6 MCP 网关

- 路由 20（写 12，副作用 4）；写路由直覆盖 9/12。
- 无直接测试覆盖的写路由（3）：`POST /mcp/sources`、`PATCH /mcp/sources/{sid}`、`DELETE /mcp/sources/{sid}`
- 模块：`src/mcpgw.py`

### F7 应用管理与目录

- 路由 15（写 7，副作用 7）；写路由直覆盖 2/7。
- 无直接测试覆盖的写路由（5）：`POST /api/apps/{name}/install`、`POST /api/apps/{name}/run`、`POST /api/apps/{name}/test`、`POST /api/apps/{name}/uninstall`、`POST /api/apps/{name}/update`
- 模块：`src/api_apps.py`, `src/api_catalog.py`, `src/cloudcli.py`

### F8 参考侦察与知识库

- 路由 19（写 9，副作用 0）；写路由直覆盖 0/9。
- 无直接测试覆盖的写路由（9）：`DELETE /api/ref/cards/{card_id}`、`POST /api/ref/cards/{card_id}/refresh`、`POST /api/ref/kb/probe`、`DELETE /api/ref/kb/probe`、`POST /api/ref/kb/promote`、`POST /api/ref/kb/test`、`POST /api/ref/scout`、`POST /api/ref/sources`、`DELETE /api/ref/sources/{sid}`
- 模块：`src/kb.py`, `src/refscout.py`

### F9 借用引擎与任务入口

- 路由 12（写 6，副作用 4）；写路由直覆盖 2/6。
- 无直接测试覆盖的写路由（4）：`POST /api/borrow/import`、`POST /api/borrow/jobs`、`DELETE /api/borrow/jobs/{job_id}`、`POST /api/borrow/jobs/{job_id}/retry`
- 模块：`src/api_summarize.py`, `src/borrow.py`, `src/intake.py`

### F10 审批、动作面与准入

- 路由 13（写 8，副作用 0）；写路由直覆盖 6/8。
- 无直接测试覆盖的写路由（2）：`POST /api/actions/{action_id}/decide`、`POST /api/actions/{action_id}/settle`
- 模块：`src/actionplane.py`, `src/admission.py`, `src/approvals.py`

### F11 观测、审计与系统运维

- 路由 23（写 7，副作用 5）；写路由直覆盖 6/7。
- 无直接测试覆盖的写路由（1）：`POST /api/vitals/sweep`
- 模块：`src/api_system.py`, `src/api_vitals.py`, `src/audit.py`, `src/hook.py`, `src/resources.py`, `src/runlog.py`；`src/main.py` 部分路由

### F12 模型与设置

- 路由 23（写 12，副作用 3）；写路由直覆盖 7/12。
- 无直接测试覆盖的写路由（5）：`POST /api/settings/github/clear`、`POST /api/settings/github/sources`、`PATCH /api/settings/github/sources/{sid}`、`DELETE /api/settings/github/sources/{sid}`、`POST /api/settings/github/test`
- 模块：`src/api_models.py`, `src/ghsettings.py`, `src/meta.py`, `src/modelcalls.py`, `src/modelcfg.py`, `src/prefs.py`, `src/settings_bundle.py`

### F13 终端与聊天会话

- 路由 16（写 5，副作用 1）；写路由直覆盖 5/5。
- 无直接测试覆盖的写路由：无。
- 模块：`src/api_sessions.py`, `src/term.py`

### F14 数据集与经验检索

- 路由 7（写 0，副作用 0）；写路由直覆盖 0/0。
- 无直接测试覆盖的写路由：无。
- 模块：`src/api_dataset.py`

### F15 外链集成与杂项

- 路由 8（写 1，副作用 1）；写路由直覆盖 1/1。
- 无直接测试覆盖的写路由：无。
- 模块：`src/api_magpie.py`, `src/botboy.py`, `src/githubprojects.py`, `src/hublog.py`, `src/localprojects.py`

## 3. 缺口与 B1 喂料

- 42 条无直接测试覆盖的写路由分布在 15 个模块，完整表见 `API-INVENTORY.md` §2；按副作用优先的最小补测集：
  - 副作用=是 且无直接覆盖：**14** 条。
  - 副作用=否 且无直接覆盖：**28** 条。
- 无直接覆盖写路由最多的模块（前 5）：`refscout`(9)、`api_apps`(5)、`ghsettings`(5)、`borrow`(4)、`api_agents`(3)
- 启发式可能漏判「间接测试」（动态拼串、直接调用同名业务函数），B1 开工前先跑 `API-INVENTORY.md` §0 列出的反例测试确认。

