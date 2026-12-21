# DATA-FLOW — 任务 / 认证 / 记忆 三条主链路

> 生成时间：2026-12-20。基线分支 `iteration/20261220`，HEAD `ad9225b`。
> 每个 `file:line` 为源码锚点（`src/` 相对路径）；数字/路由见 `CODEBASE-INVENTORY.md`，模块职责见 `MODULE-MAP.md`。
> 行号会随代码漂移——复核用 `grep -n '<函数名>' src/<file>`。

---

## 链路一：任务（DAG 拆解 → 执行 → 验证 → 结算 → 重拆）

```
POST /api/tasks/decompose 或 /api/tasks/plan/run
        │
        ▼
tasks_dag.decompose / plan_run ──► _review_plan ──► _validate_dag ──► _create_run
        │                                              (tasks 表 + task_run_budgets)
        ▼
tasks_runner._start_runner ──► _execute_run ──► _run_task ──► claim_command (command_receipts)
        │                           │                  │
        │                           │                  ├─ _prepare_prompt ← tasks_tiers.retrieval_block / skill_inject_block
        │                           │                  ├─ adapters (cli_agent / openai_compat)
        │                           │                  └─ _verify_and_settle → verifier.verify → _settle
        │                           └─ _maybe_replan (tasks_replan) 闸门：failure_signature + replan_gate
        ▼
GET /api/tasks/runs / {run_id} / {run_id}/events / {run_id}/summary
```

### 1.1 拆解与建单

1. **入口**：`POST /api/tasks/decompose` → `src/tasks_dag.py:1532`（`decompose`）；
   `POST /api/tasks/plan/run` → `src/tasks_dag.py:1818`（`plan_run`）。
   外部 Agent（Hermes 等）经 Hub MCP 触发同一路径：`src/hubmcp.py:867` 调 decompose，`:926` 调 replan。
2. **校验**：`_validate_dag` `src/tasks_dag.py:790` 调 `_assert_no_orphan_leaves` `:782`（禁止孤儿叶子）；
   文件驱动依赖 `file_driven_deps` `:564`；路径预检 `path_preflight` `:479`；汇总节点 `ensure_synthesis` `:966`。
3. **成本闸门**：`_cost_gate` `src/tasks_dag.py:1421`，阈值 `_cost_gate_threshold` `:1400`；推荐模式 `recommend_mode` `:1455`。
4. **落库**：`_create_run` `src/tasks_dag.py:1017` 写 `tasks`（`src/tasks.py:167` DDL）与 `task_run_budgets`（`src/tasks.py:202`）；
   `task_runs` DDL `:211`，索引 `:226`，`ensure_schema()` `:230`。当前实库 `agents.db`：`tasks`=36 行，`task_runs`=4 行，`task_run_budgets`=0 行。
5. **计划复核**：`_review_plan` `src/tasks_dag.py:1307`（LLM 出 JSON DAG 后的复核）。

### 1.2 起跑与调度

6. **恢复与挑选**：`resume_expired_waits` `src/tasks_runner.py:649`；`runs_needing_runner` `:687`；
   `_start_runner` `:812`（调用点 `:683`、`:2121`、`:2448`）。
7. **执行主循环**：`_execute_run` `src/tasks_runner.py:1681` → `_run_task` `:1500`。
   `_resolve_exec_target` `:1007` 选执行者；`_prepare_prompt` `:906`；模型调用 `_call_chat` `:866`。
8. **检索/技能注入**：`_attach_retrieval` `src/tasks_runner.py:1090` 调 `tasks_tiers.retrieval_block` / `skill_inject_block`
   （`src/tasks_tiers.py`，由 `tasks.py` 门面 re-export）。
9. **幂等收据（防重复派发）**：`_run_task` 内 `claim_command(_command_id_for(run_id, row), run_id, "dispatch_chat")` `src/tasks_runner.py:1532`；
   `claim_command` `:2034` 执行 `INSERT INTO command_receipts(...) VALUES(?,?,?,?,?) ON CONFLICT(command_id) DO NOTHING` `:2064`，
   随后 SELECT `:2067` 判归属；`_command_id_for` `:2003`，busy 判定 `_receipt_error_is_busy` `:2026`（重试 3 次退避）；
   收据库不可用/冲突判定失败时 **fail-closed → degraded=True → 任务 failed**，宁可失败不重复派发。
10. **超时/僵死兜底**：`recover_interrupted_tasks` `src/tasks_runner.py:2085`；`sweep_orphan_processes` `:2235`；
    `_enforce_run_deadlines` `:2332`。

### 1.3 验证与结算

11. **验收判定**：`_verify_and_settle` `src/tasks_runner.py:1336` → `verifier.verify` `src/verifier.py:225`（调用点 `src/tasks_runner.py:1352`）。
    `verifier.py` 内置检查：`_verify_nonempty` `:147`、`_verify_json_array` `:170`、`_verify_contains` `:183`、`_verify_artifacts` `:193`，
    `known_kinds` `:221`，`_verdict` `:57`，同模型复核标记 `reviewer_same_model` `:70`。
    原则（docstring）：**执行者不得自证 success**。
12. **接受/重试判据**：`tasks_tiers.can_accept` / `should_retry` / `transition_ok`（`src/tasks_tiers.py`）；
    预算 `set_run_budget` / `run_spent` / `run_budget_exceeded`；时限 `deadline_from`。
    调档 `_plan_tiers` / `escalate_target` / `reassign_for_retry` / `pick_healthy_agent` / `model_fallback_target`；
    验证失败路径 `_check_accept` `src/tasks_runner.py:1248`；自失败结算 `_settle_self_failure` `:1174`。
13. **重拆（第二轮）**：`_execute_run` 结算后调 `await _replan._maybe_replan(run_id)` `src/tasks_runner.py:1751`；
    `_maybe_replan` `src/tasks_replan.py:243` → `_replan_once` `:140`；闸门 `replan_gate` `:57`、`failure_signature` `:43`、`run_meta` `:98`；
    人工与自动走**同一套闸门**（`replan_run` `:265`）。
14. **结果与成本读出**：`GET /api/tasks/runs` `src/tasks.py:691`（def）等路由族：
    `/api/tasks/pool` `:271/272`、`/overview` `:318`、`/tiers` `:432`、`/runs` `:691`、`/weights` `:795`、`/stats` `:810`、
    `{run_id}/events` `:967/968`、`/stream` `:1025`、`{run_id}/chain` `:1062/1063`、`{run_id}/cost-backfill` `:1110/1111`、
    `/costs` `:1125/1126`、`{run_id}` `:1178`、`{run_id}/summary` `:1202/1203`；
    控制面 `POST {run_id}/start` `:1352/1353`、`/retry` `:1362/1363`、`/accept` `:1416/1417`、`/reject` `:1452/1453`、
    `/resume` `:1496/1497`、`/pause` `:1507/1508`、`/cancel` `:1521/1522`、`DELETE {run_id}` `:1538/1539`。
    成本回填 `src/cost_backfill.py`（magpie 账本 → 任务成本）与 `src/cost_keys.py`（per-task key 精确归因）。

### 1.4 涉及的表与失败面

| 表 | 写入方 | 说明 |
|---|---|---|
| `tasks` | tasks_dag / tasks_runner / tasks.py | 状态机主表 |
| `task_runs` | tasks.py / tasks_runner | run 级记录 |
| `task_run_budgets` | tasks_tiers.set_run_budget | 预算（当前 0 行：未被使用） |
| `command_receipts` | tasks_runner.claim_command | 派发幂等收据（ON CONFLICT DO NOTHING） |

失败面：收据库异常 → `degraded` → 任务 failed（不重派）；验证 verdict 非 success → `should_retry`/`escalate_target` 或进入 `_maybe_replan`；超时 → `_enforce_run_deadlines`。

---

## 链路二：认证（中间件栈 → 读闸门 → 写闸门 → scope 判定）

```
HTTP 请求
  │ CORS (src/main.py:1157) → GZip (:1166)
  ▼
read_gate   src/main.py:1234 → writeauth.read_gate  src/writeauth.py:230
  │ 放行：非 GET、/、/health、/api/csp/report、/api/meta、/static/
  │ 身份：users.identity_of；匿名 loopback 放行；非 loopback 匿名 401 READ_DENY_BODY
  │ 白名单：_READ_TOKEN_ALLOW.add("/api/settings/model/catalog") main.py:1175, "/api/users/whoami" :1176
  ▼
write_gate  src/main.py:1235 → writeauth.write_gate src/writeauth.py:314
  │ identity_of → decide (:144) → dryrun 日志 → 仅写方法 + 启用 + 副作用路由才 enforce
  │ ASK 路径：返回 202 + preview，需一次性 x-hub-approval 票（approval_header :427）
  │ 设置 request.state.actor / user / user_perms；豁免合成 admin(user id 0)
  ▼
csp.middleware  src/main.py:1239
  ▼
路由（app.include_router 43 次，src/main.py:1316 起）
```

### 2.1 身份解析（谁在请求）

1. `users.identity_of` `src/users.py:211`：按序 ① Cookie session（`issue_session` `:167`，`cookie_session_token` `:196`）
   → ② HTTP Basic（PBKDF2 校验，hash 生成 `:279–307`；`resolve_token` `:117`，`parse_scopes` `:140`；
   basic scopes 由 `authz.basic_scopes_for` 给）。
   **无共享 token 路径**：`x-hub-token` 共享 token 已于 2026-11-07 删除。
2. 引导超管：`ensure_superadmin` `src/users.py:359`；登录 `POST /api/users/login` `src/users.py:395`，
   登出 `/logout` `:428`，改密 `/password` `:442`，清密 `/password-clear` `:479`。管理员闸门 `_require_admin` `:107`。

### 2.2 写闸门决策（能不能写）

3. `writeauth.decide` `src/writeauth.py:144`：**fail-closed**——非写方法 → allow；豁免路由 → exempt；
   有身份 → allow；`users` 库未打开 → 503；否则 deny。`WRITE_METHODS` `:44`，`exempt_reason` `:137`。
4. `writeauth.write_gate` `src/writeauth.py:314`：`identity_of` → `decide` → `_dry_log`（`_is_interesting` `:79`）
   → 仅对写方法且开关启用时 enforce。`enforce_error_count` `:39` 异常时 fail-open 但计数 + 结构化告警。
   副作用路由放行靠 `authz.SIDE_EFFECT_ROUTES` `src/authz.py:249`（历史 22 条），`is_side_effect_path` `:390`。
5. **ASK / 审批**：写闸门 ASK 分支（约 `src/writeauth.py:318–404`）返回 202 + `read_body_preview` `:436` 预览，
   不真正执行；客户端带一次性 `x-hub-approval` 票（`approval_header` `:427`）再次提交才放行。
   审批三态实现 `src/approvals.py`（ALLOW/DENY/ASK + Preview–Approve–Commit–Verify）。

### 2.3 scope 判定（能改什么）

6. `src/authz.py` 只声明：9 个 scope —— `hub.task.write`、`hub.agent.write`、`hub.memory.write`、`hub.skill.write`、
   `hub.catalog.write`、`hub.mcp.write`、`hub.settings.write`、`hub.ops.write`、`hub.user.admin`。
   模板：`DEFAULT_TOKEN_TEMPLATE`=只读、`DEFAULT_SESSION_TEMPLATE`=admin、`DEFAULT_BASIC_TEMPLATE`=只读。
7. 路径 → scope：`scope_for_path` `src/authz.py:339`，先精确表 `_build_path_index` `:308`，再模板正则 `_compile_path` `:323`
   （`PAYH_PATTERNS` `:334`、`_PATH_PATTERNS` `:337`）；`scope_for` `:295`。
   诊断：`dryrun_verdict` `:354`（legacy / would_allow / would_deny / unscoped）、`declaration_gaps` `:442`。
8. 执行：`enforce_verdict` `src/authz.py:398`（P6 2026-12-08 语义）——
   读永远放行；`HUB_AUTHZ_ENFORCE != 1` 时放行；启用后：
   `scopes is None` → `deny_no_token`；需要 scope 为 None → allow(unscoped)；持有 → allow；缺 → deny。
   覆盖**全部写端点**，不再限于 22 条副作用路由。豁免对 `_exempt_pairs_and_patterns` `:435`。
9. 审计留痕：`actor_of` `:302`、`identity_ok` `:289`、`read_verdict` `:200`、`read_banner_state` `:222`。

### 2.4 失败面速查

| 现象 | 位置 | 原因 |
|---|---|---|
| 401 `READ_DENY_BODY` | `writeauth.read_gate` `:230` | 非 loopback 匿名读 |
| 503 | `writeauth.decide` `:144` | `users` 库未打开 |
| 202 + preview | `writeauth.write_gate` `:314` | ASK 路径，需一次性 `x-hub-approval` |
| `deny_no_token` | `authz.enforce_verdict` `:398` | `HUB_AUTHZ_ENFORCE=1` 且无任何身份 scope |

---

## 链路三：记忆（L1–L3 存储 → 三源检索 RRF → 上下文注入）

```
写入面 PUT/POST /api/memory/l1,l2,l3,archive ──► memory_docs (+ asset_audit)
                                                    │
读/检索面 GET /api/memory/search?q=                  ▼
   ├─ local  _local_l1 (LIKE)                  ┐
   ├─ TDAI   search_memories(+conversations)   ├─ gather 并发 → RRF(_rrf_fuse) → _rank_cap → recency 决胜
   └─ memfed search_fed (8+ 联邦源)            ┘
注入面 GET /api/memory/context?q=&scenes=  ──► 分段文本 + ctxmanifest.entry 清单
索引面 memindex.build → data/memindex.db；catalog adapters/memory.py → catalog.db
```

### 3.1 存储层（单一权威 + 分层）

1. **表**：`memory_docs`（L1/L2/L3 文档，`src/memory.py` `_get_doc` `:671` / `_put_doc` `:678`）；
   统一归档写入口 `src/memory_archive.py`（表 `memories` 的读侧见 `src/catalog/adapters/memory.py`：
   src_id `memory.archive`、domain `memory`、uri `table://memories WHERE layer IN ('L1','ARCH') AND status='active'`）。
2. **审计**：`_audit_doc` `src/memory.py:690` 写 `asset_audit`（只记元数据，**永不记录正文**）。
3. **写路由**：`POST /api/memory/l1` `src/memory.py:532`，`/l1/batch` `:544`，`PUT /l1/{mid}` `:415`，
   `DELETE /l1/{mid}` `:555`，`POST /archive` `:457`；L2/L3：`GET /l2` `:703`、`PUT /l2` `:708`、`GET /l3` `:714`、`PUT /l3` `:719`、
   `POST /l2/rebuild` `:725`；`GET /api/memory/l1` `:385`、`GET /api/memory/archive` `:479`、`/archive/matrix` `:488`、`GET /api/memory/vitals` `:1004`。
4. **口径注记（源码 docstring 自述）**：本地 `memories` 表仅 4 行且 **stale（2026-09-06）**；
   TDAI 是 L1/L0/L3 的**权威源**（文档记 L1 233 / L0 5967 / L3 persona @:8420）。本地命中时**永不短路**联邦源。
   分层常量：M1/M2/M3；类别 fact/decision/constraint/preference。

### 3.2 检索层（三路并发 + RRF）

5. **入口**：`GET /api/memory/search` → `search_memory` `src/memory.py:567`。
6. **三路来源**：
   - **本地**：`_local_l1` `src/memory.py:78`（SQL LIKE，限 4 行旧数据）。
   - **TDAI**：`src/tdai_client.py:310` `search_memories`（+ 可选 `search_conversations` `:327` 情景记忆）；
     其它出口 `core_read` `:340`、`scenario_ls` `:349`、`stats` `:363`、`skill_list` `:378`、`reachable` `:391`、`backend_status` `:476`；
     无凭据/失败走 `_fail` `:194`，脱敏 `scrub` `:175`。
   - **联邦**：`memfed.search_fed` `src/memfed.py:887`；源 `FedSource` `:68`、`add_memory_layers` `:78`、`enabled_ids` `:210`；
     各源适配：`_search_claude_mem` `:281`、`_search_experiences` `:455`、`_search_archive` `:512`、
     `_search_proj` `:583`、`_search_rg_text` `:642`、通用探针 `_probe_one` `:673`；
     `RECENT_Q="__recent__"` `:760`（最近记忆通道）；权重 `fed_weight` `:970`。
7. **融合**：`_split_sources` `src/memory.py:124` → 按权威排序 routes（`local`, `tdai_l1`, `tdai_l0`, 联邦尾部），
   权重 `W_LOCAL` / `W_TDAI_L1` / `W_TDAI_L0`；`_rrf_fuse` `src/memory.py:203`（`RRF_K=60`，池 `pool_cap=max(limit, limit*4)`）；
   `_rank_cap` `src/memory.py:155`（`FUSE_TOP_FRAC` 配额，保底 `rescued_sources`）；`_recency_tiebreak` 时间决胜。
8. **返回体**：`{memories, layers, count, engine, tdai, backends[], degraded[], semantic_state, semantic_note, cap{frac,cap_n,rescued_sources,sources_in_result}, took_ms}`。
   `FED_FAST_SOURCES = local,tdai,magpie_memory,claude_mem,workbuddy_memory,claude_projects,experiences,unified_archive`；
   `FED_ITEM_CHARS=160`。
9. **索引投影**：`memindex.build` `src/memindex.py:594`（`Spec` `:179`、`proj_specs` `:188`、`enumerate_corpus` `:318`、`chunk_text` `:405`、
   `query`、`annotate_freshness` `:805`、`disk_state` `:459`、`retired` `:105`）；FTS 表 `chunk_fts*` / `chunk_ftsu*` 在 `catalog.db`。
   **实存状态**：当前 `data/` 下无 `memindex.db`（仅有 `agents.db` / `catalog.db` / `tasks.db` 0 字节孤儿，见 `CODEBASE-INVENTORY.md` §4）——不要假设它存在。
10. **统一编目**：`src/catalog/adapters/memory.py`（MemoryAdapter，读 `agents.db` 的 `memories` 表，增量扫描）；
    联邦检索门面 `/api/kb/*` 在 `src/kb.py`。

### 3.3 注入层（Context 装配）

11. **入口**：`GET /api/memory/context` → `injection_context` `src/memory.py:820`。
12. **本地 L3/L2**：直接读 `memory_docs`。
13. **TDAI 并发**（仅在本地无 L3 / 有 q / 有 scenes 时各自发起）：`core_read`（profile）、`search_memories`、`scenario_ls`，
    统一受 `CONTEXT_TIMEOUT_S`（env `MEMORY_CONTEXT_TIMEOUT`，默认 **1.2s**）墙钟约束；`PROFILE_CHARS=1200`。
14. **相关记忆**：本地 L1 + TDAI L1 经 RRF 融合。
15. **联邦尾部**：`memfed.search_fed(q or "__recent__", 20, want, wall_s=CONTEXT_TIMEOUT_S)`，按 `fed_chars` / `fed_top` 截断。
16. **输出**：`parts` 文本 + `mparts`（`ctxmanifest.entry` 可回放清单，`src/ctxmanifest.py`），返回 backends/degraded/fed 元数据。
    段序固定：**M3 Profile → M1 L2 → 相关 L1（融合）→ 联邦尾部**。
    每源有墙钟上限，**永不阻塞启动**超过单源 wall time。

### 3.4 失败面速查

| 现象 | 位置 | 原因 |
|---|---|---|
| `degraded` 含源名 | `search_memory` 返回体 / `memfed` | 单源超时/不可达，其余源仍返回 |
| 结果缺 TDAI | `tdai_client._fail` `:194` | TDAI 无凭据或不可达（`creds_summary` `:411` 可查，`_probe_once` `:436`） |
| `semantic_state` 非可用 | `memory.semantic_state_of` | 语义层依赖未就绪（`semantic_note` 给原因） |
| local 结果只有 4 条 | `_local_l1` `:78` | 本地 `memories` 表 stale，属已知；以 TDAI 为准 |

---

## 复核命令

```bash
cd /fs/1000/ftp/技术文档/agenthub
grep -n 'read_gate\|write_gate' src/main.py | head
grep -n 'def decide\|def read_gate\|def write_gate\|def identity_of' src/writeauth.py src/users.py
grep -n 'def scope_for_path\|def enforce_verdict\|SIDE_EFFECT_ROUTES' src/authz.py
grep -n 'def decompose\|def plan_run\|def _create_run' src/tasks_dag.py
grep -n 'def _execute_run\|def _run_task\|def claim_command\|def _start_runner' src/tasks_runner.py
grep -n 'def search_memory\|def injection_context\|CONTEXT_TIMEOUT_S\|RRF_K' src/memory.py | head
grep -n 'def search_fed\|RECENT_Q' src/memfed.py
```
