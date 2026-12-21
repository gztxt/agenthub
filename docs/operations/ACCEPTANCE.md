# agenthub 部署与安全验收清单（借自 ai-os-v1 A–G 适配）

> 目的：把 ai-os-v1 `docs/ACCEPTANCE.md` 的部署/安全验收结构按 agenthub 实际形态落地，
> 不再照搬其 Docker Compose/PostgreSQL 栈，也不把 ai-os-v1 整套融合进 agenthub。
> 口径：仅覆盖本机 agenthub（systemd user 服务 + SQLite + magpie 模型网关 + Hub API/UI）。
> 执行方式：每项给出可复核命令或已知证据入口；全部 P0 通过才允许发布。
> 关联：`docs/operations/RESTORE-RUNBOOK.md`、`docs/AGENTHUB-NEXT-ITERATION-TASKS-20261220.md`。

## 发布闸门（Release Gate）

- [ ] A–G 七节全部通过，任何一项失败不得发布。
- [ ] 未在 V1/生产默认开启无人值守破坏性动作（自动删除、批量 kill、无条件重启终端等）。
- [ ] 变更期间遵守铁律：改已有文件先同目录备份、禁 `sed -i`/全局替换、禁 `pkill -f`/`killall`、禁写 crontab。
- [ ] `bump`/发布版本源 `src/main.py::VERSION` 与 `/health.version` 一致，且 `code_stale=false`。

状态记录（每次验收填写）：

| 项 | 日期 | 执行人 | 结果 | 证据/命令输出摘要 |
|---|---|---|---|---|
| A 主机与服务 | | | | |
| B 网关安全与 API | | | | |
| C 模型网关与外部模型 | | | | |
| D SQLite 数据与迁移 | | | | |
| E Agent 连通与会话 | | | | |
| F 备份/还原/影子 | | | | |
| G 工作流端到端 | | | | |

## A. 主机与服务生命周期（Host & Service）

目标：确认运行的是目标代码，监听双栈合规，起停可控且不误杀会话。

- [ ] 服务单元：`systemctl --user status agenthub.service` 为 active（`Restart=always` 由 systemd 托管）。
- [ ] 端口：默认 `PORT=3102`，`HOST` 必须为 `::` 双栈；若经 `run_dualstack.py` 启动，`/health.listen.listen_degraded=false`，禁止回退 `0.0.0.0`。
- [ ] 健康字段：`GET http://127.0.0.1:3102/health` 可读，核对
      `status`、`version`、`git_sha_boot`/`git_sha_now`、`code_fp_boot`/`code_fp_worktree`、
      `running_matches_head`、`code_stale=false`、`db_ok=true`、`term_sessions`、
      `memory_backend.state`、`magpie_gateway.state`。
- [ ] 重启纪律：重启只走 `bash scripts/hub-restart.sh --reason "..."` 或
      `systemctl --user restart agenthub.service`；重启前确认 `term_sessions == 0`，有会话时不得强停。
- [ ] 回退：保留上次可用 commit/备份路径；回退后重新核对 `/health` 的 `running_matches_head=true`。
- [ ] 日志：`journalctl --user -u agenthub.service --no-pager | tail -100` 无未处理启动异常；按规则优先 `| rtk log`。

最小证据：

```bash
systemctl --user is-active agenthub.service
curl -s http://127.0.0.1:3102/health | python3 -m json.tool | \
  grep -E '"status"|"version"|"db_ok"|"code_stale"|"running_matches_head"|"term_sessions"|"listen_degraded"'
```

## B. 网关安全与 API 边界（Gateway Security & API）

目标：读写分权生效、未登录写请求失败关闭、敏感配置不入库。

- [ ] 读取策略：回环内读端点可直接访问；非回环读取需要登录态（Cookie `hub_session` 或 HTTP Basic）。
- [ ] 写策略：所有写端点经 `src/writeauth.py::decide`，仅接受登录会话 Cookie 或 HTTP Basic；
      无认证请求返回 401/403，用户库不可用时 fail-closed 返回 503（不是放行）。
- [ ] 统一授权：写路径经 `src/authz.py` 校验，不允许新增绕过 `decide` 的直写路由。
- [ ] 凭据：`.env` 不入 git；`HUB_GATEWAY_OPENAI_KEY`、`MANAGER_LLM_API_KEY`、`HOOK_AUTH_TOKEN`
      不出现在日志、响应、git diff 中；`TERM_TOKEN` 已废弃，不再作为鉴权凭据。
- [ ] 危险动作：`/api/resources/kill` 等进程/终端操作需要登录态，且只允许精确目标，禁止 `pkill -f`/`killall`。
- [ ] 反向代理/外网入口若启用：TLS 终结在代理层，转发到 `localhost:3102` 或双栈内部地址，并保留登录校验。
- [ ] 基础安全回归：`tests/test_writeauth.py`、`tests/test_authz_declaration_l0.py`、`tests/test_authz_fine_l0.py`、`tests/test_authz_hardening_l0.py` 通过。

## C. 模型网关与外部模型连通（Model Gateway）

目标：模型调用走统一网关、凭据来源明确、失败可降级观察，task 与外部调用可关联。

- [ ] 网关配置：`MANAGER_LLM_BASE_URL=http://127.0.0.1:3425/v1`（magpie）+ `MANAGER_LLM_API_KEY` + `MANAGER_LLM_MODEL` 已设置且不在仓库内。
- [ ] 网关探针：`/health.magpie_gateway.state` 非异常；异常时确认影响范围（对话受影响，终端不受影响）。
- [ ] 适配器契约：`src/adapters/openai_compat.py` 成功返回保留 `success/agent/response/model/usage`，允许新增
      `external_run_id`；重试与 429 退避由适配器测试覆盖。
- [ ] 外部调用关联：chat 响应的 `external_run_id`（或 `run_id`）写入 `task_attempts.external_run_id`，
      截断上限 200 字符；空值不覆盖已有值。
- [ ] 能力降级：每个 agent adapter 的失败/超时被隔离并记录，不使主服务不可用；调度层可按 capability 跳过不可用 adapter。
- [ ] 成本/额度：若启用 `COST_EXACT_KEYS=1`，确认 gateway 短命 key 能签发并写入 `tasks.caller_key_name`。

最小证据：

```bash
curl -s http://127.0.0.1:3102/health | python3 -m json.tool | grep -A3 magpie_gateway
venv/bin/python -m pytest -q tests/test_agent_chat_retry_l0.py tests/test_task_attempts_l0.py
```

## D. SQLite 数据与迁移（Data & Schema）

目标：主库可读、迁移幂等、旧记录兼容、并发写不静默覆盖。

- [ ] 主库可读写：`/health.db_ok=true`；`PRAGMA integrity_check` 为 `ok`（见 F 节备份校验）。
- [ ] 迁移幂等：重复触发 `ensure_schema()` / `db.add_missing_columns()` 不报错、不重复加列；
      触发器 `trg_tasks_version` 存在且可重建。
- [ ] 任务状态机：`tasks.status` 迁移受状态机约束；`tasks.version` 初始为 1，任意 UPDATE 自动递增，
      显式 `SET version=version+1` 只加一次。
- [ ] 乐观锁：`set_task_status(..., expected_version=N)` 版本匹配才更新，过期版本返回 0 且不覆盖新状态。
- [ ] Task Attempt：`task_attempts` 含 `external_run_id`、尝试序号、状态、摘要等字段；旧库缺失列可幂等补齐。
- [ ] 记忆字段：`memories` 含 `memory_id, layer, category, content, source, source_ref, project_id, agent_id,
      created_at, updated_at, confidence, status, version, expires_at`；旧记录可读，NULL 层读作 `unknown`，
      `_tag_memory_layers` 行为不回归。
- [ ] 产物元数据：任务/项目产物含校验与溯源字段（如 `checksum_sha256`、`description`、`created_by`、
      `created_at`、验证状态），旧记录可读，迁移幂等可重跑。
- [ ] 项目域表：`projects`、`project_artifacts`、`project_acceptances`、`project_workflows` 等建表/补列幂等。
- [ ] 回归证据：`tests/test_task_statemachine_l0.py`、`tests/test_task_attempts_l0.py`、
      `tests/test_memory_layers_l0.py`、`tests/test_projectshub_l0.py` 通过。

## E. Agent 连通与会话（Agent Connectivity）

目标：所有已登记 agent 可检测、可派发、可查看会话；终端生命周期不误伤已有会话。

- [ ] 注册表：`GET /api/agents` 列出本机可用 agent，卡片字段（模型、原生界面、终端能力）与实际一致。
- [ ] 探测：`POST /api/agents/detect` 对目标目录返回可识别 agent；不存在的 CLI 明确报不可用，不静默成功。
- [ ] 对话：`POST /api/agents/{id}/chat` 与 SSE `/chat/stream` 对已配置 agent 可用；错误/超时返回结构化错误。
- [ ] 会话：`GET /api/sessions`、`GET /api/sessions/{id}/messages` 能读到历史；`/api/term/history/{agent_id}` 需登录。
- [ ] 终端：`POST /api/term/sessions` 创建/续聊遵循 session_id；重启前检查 `term_sessions`，销毁顺序测试通过。
- [ ] 能力清单：每个 adapter 声明 capability，调度只将任务派给满足能力且健康的 agent。
- [ ] 回归证据：`tests/test_agent_chat_retry_l0.py`、`tests/test_term_*.py`、`tests/test_adapters_*` 通过。

## F. 备份 / 还原 / 影子环境（Backup & Restore）

目标：出事可恢复，且恢复流程不破坏生产写库。

- [ ] 备份：`python3 scripts/backup_verify.py backup --src data --dest work/backups/<ts>` 成功，
      生成 `BACKUP-INFO.txt`，内含 `PRAGMA integrity_check=ok`。
- [ ] 校验：`python3 scripts/backup_verify.py verify --src work/backups/<ts> --dbs agents.db,catalog.db`
      返回 `OK`。
- [ ] 还原演练：在影子/隔离副本完成一次 restore；还原前自动把目标另存为 `.bak-<时间戳>-restore`。
- [ ] 影子：`bash scripts/shadow_start.sh 3290` 仅绑 `127.0.0.1`，`DATA_DIR`/`LOG_DIR`/`AGENTHUB_NATIVE_DB` 隔离，
      `/health.db_ok=true`；停止时按 `work/shadow-data/shadow.pid` 精确 kill。
- [ ] 生产还原：确认 `term_sessions == 0` 后停服务，按 `docs/operations/RESTORE-RUNBOOK.md` 还原，重启后核对 `/health`。
- [ ] 默认库清单正确：`agents.db` 与 `catalog.db` 在列；0 字节陈旧 `data/tasks.db` 不纳入默认备份。

证据模板：

```bash
python3 scripts/backup_verify.py backup --src data --dest work/backups/$(date +%Y%m%d-%H%M%S)
python3 scripts/backup_verify.py verify --src work/backups/<ts> --dbs agents.db,catalog.db
bash scripts/shadow_start.sh 3290 && curl -s http://127.0.0.1:3290/health
```

## G. 工作流端到端（Workflow E2E）

目标：一个任务能从登记、派发、重试、产物校验到交付视图完整闭环，并可观测。

- [ ] 创建任务/轮次：任务写入 `tasks`，状态按状态机流转，非法迁移被拒绝。
- [ ] 派发与重试：失败按策略重试，每次尝试写入 `task_attempts`（含错误摘要、耗时、模型、`external_run_id`）；
      重试回执幂等，不重复执行已完成副作用。
- [ ] 取消与资源释放：取消任务后子进程/租约被释放，迟到结果不覆盖已取消状态。
- [ ] 故障恢复：重启/崩溃后可按持久化租约恢复未完成 attempt，租约过期的任务可被重新接管。
- [ ] 审批闭环：需要人工确认的动作生成审批票，无票/格式错/无效票被拒绝，有效票消费后状态迁移。
- [ ] 产物校验：生成的 artifact 校验和/描述/创建人/时间/验证状态落库；重复迁移幂等，旧 artifact 可读。
- [ ] Project Hub：项目交付视图聚合结果、变更文件、git diff、生成文档、测试结果、失败项、验收证据、成本、下一步。
- [ ] 记忆协同：M1/M2/M3 口径一致，`memories` 扩展字段可读写，检索按层/项目/agent/来源过滤可用。
- [ ] 证据：`bash scripts/run_tests.sh hermetic` 全绿且零跳过；关键验收用 L2 `verify_*`/`probe_*` 手动复核并记录。

## 附：借自 ai-os-v1 的边界说明

- 仅借用其验收分节 A–G 的组织方式与「发布闸门」思想。
- 不引入其 Compose/PostgreSQL/远程模型托管栈；agenthub 继续使用本机 systemd + SQLite + magpie。
- 不在生产默认启用无人值守破坏性动作。
