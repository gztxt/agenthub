# T-13 全局并发配额（per-agent + provider 联动）

- worktree：`/fs/1000/ftp/技术文档/agenthub-wt5-claude`（分支 `wt5/claude`，基线 `28103dc`）
- 变更面：`src/tasks_runner.py`、`src/tiercfg.py`、新建 `tests/test_concurrency_quota_l0.py`
- 备份：`src/tasks_runner.py.bak-20261212_000121-t13-quota`、`src/tiercfg.py.bak-20261212_000121-t13-quota`

## FIX

1. **进程级 per-agent 并发帽**（`tiercfg.agent_concurrency_cap()`，tiercfg.py:144-170）
   - 默认 `TASK_AGENT_CONCURRENCY` 未设 ⇒ `(2, "")`；`0/false/no/off` ⇒ `(0, "")` 显式关闭；
     非整数/负数 ⇒ `(0, "invalid:…")`，**不挡但记错**（与 `blocked_providers()` 的
     「读不到额度不挡」同口径）。
   - `tiers_source()`（tiercfg.py:173-187）增出 `agent_concurrency` /
     `agent_concurrency_error` 两键，运维能从 `/api/tasks/tiers` 看到当前帽值与读取错误。
2. **派发前 acquire、结束即 release**（tasks_runner.py:385-419、1600-1628）
   - `_agent_gate(agent_id)` 维护进程级注册表 `_agent_gates: agent_id -> (event_loop, Semaphore, cap)`；
     换事件循环或换帽值即重建（`asyncio.Semaphore` 绑定 loop，跨 loop 复用必抛
     “bound to a different event loop”）。
   - `guarded()` 在 run 级 `sem` 之内、`_run_task()` 之前 `async with gate`，异常路径也保证 release。
   - cap<=0 / tiercfg 无此函数（并行开发未落地）⇒ 直接走 `_run_task`，行为与改动前一致；
     `cap_err` 非空时记 `log.warning("[task_quota] … 不挡但记错")`。
3. **per-provider 联动**（tasks_runner.py:422-482、1600-1604）
   - provider = `model_planned or model_choice` 的 `split("/", 1)[0]`，与
     `tasks_tiers._provider_ok()` 同一口径，未自造 provider 表。
   - `_wait_provider_clear()` 在 run 级 sem **之外**轮询 `tiercfg.blocked_providers()`
     （闸门关/读不到 ⇒ `{}` ⇒ 直接过）；预算 `TASK_PROVIDER_WAIT_S`（默认 60s，每次派发现读）
     耗尽后照常派发 —— 排队是优化，不允许把 run 永久卡死。
4. **排队与等待落事件**（复用既有事件面）
   - 等 agent 帽：`task_exec` / `parked`，`detail.reason="agent_quota_wait"`，含 `cap`；
   - 等 provider：`provider_blocked_wait`；预算耗尽：`provider_blocked_timeout`，含 `provider`。
   - `task_exec/parked` 已登记在 execsem 且映射为 outcome `parked`，**未新增事件词**。

## VERIFY

命令与实测输出：

```
$ venv/bin/python -m pytest tests/test_concurrency_quota_l0.py -q
12 passed, 2 warnings in 26.69s
```

覆盖：默认帽 2 / env 改 3、1 / off / `abc` 与 `-1` 的 `(0, invalid:…)`、`tiers_source` 两键、
双 run 同 agent 扇出 max_active==2 且出现 `agent_quota_wait`、cap=1 时 max_active==1、
非法帽不挡且 WARNING 可见、单 run + `MAX_CONCURRENCY=1` 串行不变且无帽事件、
provider 窗口首轮被挡次轮放行并出现 `provider_blocked_wait`、预算耗尽出现
`provider_blocked_timeout` 且任务仍 success、闸门关不等待。

既有相邻面（本任务点名的两个文件不存在，见 NOTES）：

```
$ venv/bin/python -m pytest tests/test_task_continue_l0.py tests/test_task_rounds_l0.py \
      tests/test_task_snapshot_l0.py tests/test_task_heartbeat_l0.py -q
73 passed, 24 subtests passed in 13.89s
```

未跑 `bash scripts/run_tests.sh hermetic`（按要求留给集成者统一跑）。

## ACCEPT

- **T13-1 进程级 per-agent 并发帽**：PASS。
  证据：`test_two_runs_share_one_agent_cap`（两 run × 3 任务，假 chat 记录 max_active==2，
  无帽时该值可达 4）、`test_cap_is_adjustable_via_env`（cap=1 ⇒ max_active==1）、
  `test_default_is_two` / `test_env_overrides` / `test_explicit_off`。
  释放由 `async with gate` 保证；异常路径同一上下文管理器覆盖。
- **T13-2 per-provider 联动**：PASS。
  证据：`test_waits_for_provider_window_then_runs`（首次 `blocked_providers` 返回 provA=429，
  之后放行 ⇒ 任务 success、轮询 ≥2 次、落 `provider_blocked_wait`）；
  `test_budget_exhaustion_dispatches_and_records_timeout`（始终被挡 + 0.15s 预算 ⇒
  落 `provider_blocked_timeout` 且任务仍 success）。
  provider 来源即 `tiercfg.blocked_providers()`，闸门关闭时零查询。
- **T13-3 排队/等待事件 + 兼容铁律**：PASS。
  证据：上述两组事件断言；`test_invalid_cap_does_not_block_but_logs`（不挡 + WARNING）；
  `test_single_run_one_concurrency_unchanged`（MAX_CONCURRENCY=1 仍串行、无 `agent_quota_wait`）；
  既有 73 个 task-runner 用例全绿。

## AUDIT

**反证 1（帽若只按 run 级生效，会怎样？）**
新增测试把两条 run 放进同一 `asyncio.gather`：若没有进程级 gate，两条 run 各自的
`Semaphore(MAX_CONCURRENCY=2)` 会同时放进 4 个任务，`tr.max_active` 应为 4；
实测 ==2 ⇒ 帽确实跨 run 共享，不是 run 级信号量的重复实现。

**反证 2（事件若只是「写了就算」，会怎样？）**
`agent_quota_wait` 只在 `gate.locked()` 为真时落，且两条 run 都置 `MAX_CONCURRENCY=2`、
每 run 3 任务 ⇒ 必然有任务在 gate 外等待；测试断言事件存在。若事件落点被挪到
acquire 之后（永远不 locked），该断言红。provider 侧用「首次挡、次次挡」两种 mock
分别触发 wait 与 timeout，两条分支都可达。

**简化**
- 未新增事件名、未新增 provider 表、未新增配置读取层：复用 `task_exec/parked` +
  `detail.reason`、`tiercfg.blocked_providers()`、`tiercfg._env()`。
- 帽值读取沿用 `_tiercfg_mod()` 动态导入：旧版 tiercfg 缺函数时行为不变（一行 try/getattr）。
- 等待循环无后台线程、无 timer：`await asyncio.sleep` 在任务协程内，run 收敛/取消自然结束。

**风险 1｜跨事件循环复用信号量**：`asyncio.Semaphore` 绑定创建它的 loop（测试里每个
`asyncio.run` 都是新 loop）。注册表存 loop 身份，loop 或 cap 变化即重建；`setUp/cleanup`
清表。残余风险：同进程极高频率换 loop（非本仓路径）会反复建信号量，代价可忽略。

**风险 2｜等待中的任务占着 run 级 sem 槽**：agent gate 在 sem 内，若某 agent 被其他 run
长期占满，本 run 的等待任务会占住 `MAX_CONCURRENCY` 槽，降低本 run 对其他 agent 的吞吐。
这是「帽必须挡住派发」与「run 级槽尽量不空转」的权衡；选后者（简单、不死锁）并在
`agent_quota_wait` 事件里可见。provider 等待已刻意放在 sem 外，避免同类占用。

**风险 3｜provider 等待无限逼近预算的忙轮询**：轮询间隔 `min(5s, 剩余预算)`，预算耗尽即
派发；默认 60s。若 `blocked_providers()` 自身慢（HTTP 6s 超时），一次轮询可吃 6s，
预算会被动拉长到 ~66s。属可接受偏差，已在 `_provider_wait_budget_s()` 每次派发现读，
运维可用 `TASK_PROVIDER_WAIT_S=0` 关闭等待。

**验证**：见 VERIFY 两段实测；事件断言直接查 `profile_events` 的 `source/status/detail`，
不依赖日志文本（WARNING 用 `assertLogs`，只验证“记错”存在）。

**来源**
- `blocked_providers` 语义：`src/tiercfg.py:110-130`（闸门关/读不到 ⇒ `{}`，`_quota_last_error`）。
- provider 身份口径：`src/tasks_tiers.py` `_provider_ok()` / `_unhealthy_providers()`
  （`split("/", 1)[0]`）。
- 事件词表：`src/execsem.py` `SOURCES` / `STATUS_MAP` 内 `task_exec: parked -> parked`；
  写入点扫描闸门 `tests/test_execsem_p2_c3_l0.py:88-111`。
- 兼容路径：`src/tasks_runner.py:1495` `sem = asyncio.Semaphore(_tiers.MAX_CONCURRENCY)` 未改。
- `.env` 读取：`src/config.py:43` `load_dotenv(env_path, override=True)`。

## CHANGED

- `src/tiercfg.py`：+44/−1。新增 `DEFAULT_AGENT_CONCURRENCY`、`_agent_cap_last_error`、
  `agent_concurrency_cap()`；`tiers_source()` 增两键。
- `src/tasks_runner.py`：+125/−2。新增 `_agent_gates` 注册表、`_agent_gate()`、
  `_model_provider()`、`_provider_wait_budget_s()`、`_wait_provider_clear()`；
  `guarded()` 接入 provider 等待与 agent gate（原两行派发替换为带注释块）。
- 新建 `tests/test_concurrency_quota_l0.py`：12 用例。

## NOTES

- **BLOCKED（事件词表）**：本单文件面不含 `execsem.py`，按指示未新增事件名；复用
  `task_exec/parked`，以 `detail.reason` ∈ {`agent_quota_wait`, `provider_blocked_wait`,
  `provider_blocked_timeout`} 区分。若后续要把三种 reason 升为独立 status，需另单改 execsem。
- **BLOCKED（配置白名单）**：要求「键名进 tiercfg 既有白名单口径」，但可改文件不含
  `src/config.py`（`ENV_OVERRIDABLE` 在 config.py:31）。实际读取路径为
  `tiercfg._env()` → `os.getenv`，而 `.env` 由 `load_dotenv(override=True)` 全量载入
  （config.py:43），故 `TASK_AGENT_CONCURRENCY` 写进 `.env` 即可生效，无需改白名单。
  未改 config.py。
- **口径漂移（如实报告）**：任务书写 `src/tasks_runner.py:1180`（信号量）与
  `src/tiercfg.py:137`（quota_gate）；实测信号量在 tasks_runner.py:1495，quota_gate 在
  tiercfg.py:106-107，插入后行号再位移。以代码事实为准。
- **点名测试文件不存在**：`tests/test_task_concurrency*.py`、`tests/test_tasks_runner*.py`
  均不存在（`ls` 报 No such file）。已改跑最接近的四个 task-runner 用例文件，全绿。
- 未触碰主 checkout；未 `git add -A`。
