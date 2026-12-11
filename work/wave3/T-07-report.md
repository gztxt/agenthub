# T-07 任务状态机中心化（shadow 优先）报告

基线：cb1e32f（wt3/claude）。白名单内文件：src/tasks_tiers.py、src/tasks_runner.py、
src/tasks.py、src/cronjobs.py、src/execsem.py（仅词表对齐）、新建 tests/test_task_statemachine_l0.py。

## FIX

1. `tasks_tiers.py`：新增 `TRANSITIONS: dict[str, frozenset[str]]`（11 态全键、终态空集）、
   纯函数 `transition_ok(frm, to)`、`explain(frm, to)`。表由全仓 status 写点反推登记（头注写明依据）。
2. `tasks_runner.py`：新增统一入口 `set_task_status(run_id, task_id, to, *, why="", sets=None, where_extra=None)`；
   runner 内 22 处 `SET status=` 直写 → 20 处改道经此入口（其它列/事件逐字等价搬运，`_now()` 调用次数与顺序不变），
   残余 3（入口自身 SQL + 2 处声明的直写，见 NOTES）。shadow 否决只记 warning + `task_exec/status_mismatch`
   事件不拦截；`TASK_SM_ENFORCE=1` 时抛 ValueError。
3. `execsem.py`：词表登记 `"status_mismatch": "degraded"`（挂现有 `task_exec` 段，未新增 source，避免 SOURCES 闸门手术）；
   口径同 `mcp_acl_shadow.would_deny`：观测到异常但未阻断 ⇒ degraded。
4. `cronjobs.py`：success/fail 字面量删除，改为从 `execsem.STATUS_MAP["cron_run"]` 反查（`_CRON_OK/_CRON_FAIL`），
   存入 `jobs.last_status` 的字符串不变（success/fail）。
5. `tasks.py`：`_RUN_AGG_SQL` 的 waiting 桶由字面量 `('waiting_input','waiting_approval','paused')`
   改为 `%(parked_in)s` 占位、由 `_tiers.PARKED_STATUSES` 生成；生成结果逐字不变。`_RUN_STATE_SQL` 无状态字面量，未动。

## VERIFY

- `venv/bin/python -m pytest tests/test_task_statemachine_l0.py -q` → **16 passed**（0.50s）
  - 主干 31 条转移逐条钉在 TRANSITIONS 内；终态无出边；复活例外负向钉死（不在表内）；
  - transition_ok/explain 正反例 + 未知态；PARKED 只能回 pending/终态/paused（test_parked_only_*）；
  - shadow：pending→success 非法不抛、照常落库（error 列等价）、warning 日志 + status_mismatch 事件留痕；
  - enforce：同转移抛 ValueError 且状态不变；合法转移 sets 逐字等价；where_extra 守卫、缺行不抛均覆盖。
- runner `grep -rn "SET status=" src/tasks_runner.py | wc -l`：改道前 **22** → 改道后 **3**
  （helper 自身 1 + blocked 复活直写 1 + 整 run 批量收敛直写 1，均头注声明）。
- `bash scripts/run_tests.sh hermetic`（排除 1 个预存自杀用例后全量，见 NOTES）→
  **ran=4630 skipped=0 failures=1 errors=0，validity=fail（唯一 failure 为预存的
  test_hublog_cli 环境 FAIL，与本波无关）**；新测试 16 例被 hermetic 收集并通过；
  收集器对账 unittest=4710 = pytest=4710。

## ACCEPT

- T07-1 转移表：`TRANSITIONS` 在 `tasks_tiers.py`，由 grep 全量写点反推；终态四项空集；PARKED 三态只回 pending/终态/paused。
  → **pass**（tests/test_task_statemachine_l0.py::TestTransitionTable）
- T07-2 纯函数：`transition_ok`/`explain` 不连库；非法解释含合法去向，未知态单独提示。
  → **pass**（TestPureFunctions）
- T07-3 统一入口：`set_task_status` 在 `tasks_runner.py`；shadow 默认只记日志+事件、enforce 抛 ValueError；
  主干 20 处改道、行为逐字等价（其它列、事件、_now() 次序）。 → **pass**（TestSetTaskStatus + grep 22→3）
- T07-4 cron 词表：`cronjobs.py` 不再自创字面量，反查 `execsem.STATUS_MAP["cron_run"]`；落库字符串不变。
  → **pass**（TestVocabAlignment.test_cron_vocab_derived_from_execsem）
- T07-5 `_RUN_STATE_SQL` 收敛：派生逻辑实际在 `_RUN_AGG_SQL` waiting 桶，改为中心常量生成，结果字符串逐字相同。
  → **pass**（TestVocabAlignment.test_run_agg_sql_waiting_bucket_uses_parked）

## AUDIT

- 反证 1（终态真无出边）：`success→*、failed→*、blocked→*、cancelled→*` 逐一 `transition_ok==False`，
  且 `failed→pending`/`blocked→pending` 两条复活被 test_revive_exceptions_not_in_table 负向钉死——
  两条复活走声明过的直写路径，表不被污染。
- 反证 2（shadow 真不拦截）：shadow 下 pending→success 照常落库（status==success、error 列写入），
  同时 warning + profile_events 留痕 1 行；enforce 下抛错且状态仍 pending。两态行为互不串扰（mock.patch.dict 隔离 env）。
- 简化：未新增 execsem source（复用 task_exec 段加一个映射词）；未给 set_task_status 加花哨签名——`sets/where_extra`
  只为承载原 UPDATE 的其它列与守卫，属等价搬运必需，非功能膨胀。
- 风险 1：`set_task_status` 每次写多一次 SELECT 读当前状态；同连接同进程，无跨连接竞态面；行不存在时跳过校验
  （UPDATE 本就影响 0 行，与原行为一致）。
- 风险 2：enforce 打开后，`_schedule_exec_retry`（tasks_tiers 内 3 处）与 tasks.py 的 7 个写 API 仍是直写不在入口内，
  不受 enforce 管辖；如需全覆盖，是下一波的活，本波按任务书只动 runner。
- 风险 3：转移表若漏登记某条现网转移，shadow 只记 degraded 留痕、不拦截，上线后可在 runlog 按 status_mismatch 聚合核对，
  再决定是否开 enforce——这正是 shadow 优先的用意。
- 验证：新测试直跑 16 passed 且 hermetic 内收集通过；既有 test_task_statemachine.py 32 passed；
  grep 22→3；hermetic（排除预存自杀用例）ran=4630 skipped=0 failures=1（预存 hublog）errors=0，
  收集器对账 4710=4710。
- 来源：全仓 `SET status=` grep 逐点登记（runner 22 / tiers 3 / tasks 7）；`db.log_profile_event`、`execsem.STATUS_MAP`
  签名经 inspect 与源码直读核对。

## CHANGED

- `src/tasks_tiers.py`（+49：TRANSITIONS + transition_ok + explain + 登记头注）
- `src/tasks_runner.py`（set_task_status 入口 + 20 处改道 + 2 处声明直写；242 行变更）
- `src/tasks.py`（_RUN_AGG_SQL waiting 桶收敛，4 行）
- `src/cronjobs.py`（词表反查，4 处字面量替换）
- `src/execsem.py`（task_exec 段登记 status_mismatch→degraded）
- `tests/test_task_statemachine_l0.py`（新建，16 例）

## NOTES

- 两条故意直写（不经 set_task_status，均在 tasks_runner.py 头注声明）：
  1. blocked→pending 自愈复活（上游恢复）：终态复活不在表内，声明直写；
  2. 整 run 批量 pending→failed 收敛：多行 UPDATE 无单任务 frm 可校验，声明直写。
- `tasks_tiers.py` 内 `_schedule_exec_retry` 的 3 处直写（agent 自愈/模型回退/升档重试回 pending）
  均从 running/verifying 出发、落点 pending，在表内合法；本波不改道（任务书只要求 runner），
  在 TRANSITIONS 头注与本报告声明。
- `tasks.py` 写 API（retry_run→pending、accept/reject_run、requeue_waiting、pause_run、cancel_run）保持直写，
  其中 retry_run 的 failed→pending 是声明的复活例外（与审计反证 1 对应）。
- waiting→paused（pause_run 对 parked 任务置 paused）纳入表内：paused 本身即 PARKED 态，
  任务书「PARKED 只能回 pending 或进终态」括号注之外的现网语义，故登记进表并由
  test_parked_only_pending_terminal_or_paused 钉住允许集 {pending, paused} ∪ 终态。
- 自转移（frm==to）一律非法：表内无自环。缺行（frm=None）跳过校验直接 UPDATE（影响 0 行，与原行为一致）。
- 改前备份（同目录，未入库）：5 个 src 文件各一份 `*.bak-20261211_103900-t07-statemachine`。
- tests/tiers.py 无需登记：L0 归类规则是「test_*.py 无 @host_only 即 L0」，新文件自动入层；
  hermetic 已实证收集（日志 16 例 + 对账 4710=4710 相等）。
- hermetic 两处预存问题（均与本波 5 文件无关，不在本波白名单内修，仅声明）：
  1. 不排除时套件在 `test_orphan_reap_l0.test_does_not_touch_other_parents_children` 被 SIGTERM(143)
     截断：该例以 `os.getppid()` 为父过滤调 `cli.reap_orphans`，hermetic 是进程内 unittest、
     runner 进程恰为进程组首领时回收器误杀 runner 本身。cli_agent.py 不在本波 diff 内；
     该文件单跑 7 passed。本波以「临时移开该文件跑全量、跑完还原」取证（git 状态已核：该文件无改动）。
  2. 唯一 failure `test_hublog_cli.test_env_path_follows_symlink_to_real_repo`：断言仓库根 stem ∈
     {agenthub, agent-hub}，当前 worktree 目录名 agenthub-wt3-claude 不满足——环境形态问题，非代码。
