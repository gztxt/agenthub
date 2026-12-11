# T-14 cron 三件套：并发帽 + 去重键 + 失败升级

分支 `wt4/pi`，基线 `bfcbd1c`。只改 `src/cronjobs.py`、新建 `tests/test_cronjob_guards_l0.py`。

## FIX

1. **同 job 重入拒绝（并发帽/去重键）**：模块级 `_running_jobs` 集合；`_fire` 先查集、
   已在运行则记 `cron_run` 事件（status=`skipped`，经 `execsem.STATUS_MAP["cron_run"]`
   反查得 `_CRON_SKIPPED`，非自创字面量；detail=`reason=already_running`）并返回，
   不更新 `last_run/last_status`。查集→add 在任何 await 前同步完成，单线程无竞态窗口；
   tick 与手动 `run_job_now` 同走 `_fire`，两入口同门。原执行体改名 `_fire_once`。
2. **tick 异常不再静默**：主循环 `except: pass` 改为 `log.exception("[cron] tick 异常…")`
   后继续下一轮；单 job 到期判定异常由静默 `continue` 改为带 job 名/id 的 warning 后
   跳过该 job。循环体抽为 `_tick_once()` 供 L0 直接驱动一轮。既有 gather 并发触发 +
   `return_exceptions=True` 保留，`[cron] … 触发失败` 日志保留。
3. **连续失败升级可见**：`jobs` 加 `fail_streak INTEGER NOT NULL DEFAULT 0`（SCHEMA 新列 +
   `ensure_schema` 对存量库 PRAGMA 查列后 ALTER 幂等补列）。每次执行从库读现值计数
   （成功清零、失败 +1），写回列并进事件 detail；≥3（`FAIL_STREAK_ESCALATE_AT`）时
   detail 加 `escalated=true` 并打 warning。status 仍走词表 `fail`，不发明新原始词；
   列缺失时 UPDATE 退回旧列、计数只留事件 detail 并留 warning。
4. **agent_prompt 计量**：`agent_prompt` 分支在拿到 chat 结果后、结果截断前，若适配器
   回了真实 `usage` dict，经现成 `modelcalls.record(model, usage, scene="other",
   status=…, duration_ms=…, request_id="cron-<jid>-<ts>", error=…)` 落账
   （`ensure_schema` 幂等兜底）；计量异常只 warning 不带倒执行。无 usage 不记行，
   不造 0 token 假账。Wave-3 词表引用（`_CRON_OK/_CRON_FAIL` 经
   `execsem.STATUS_MAP["cron_run"]` 反查）原样保留，未回退字面量。

## VERIFY

- `venv/bin/python -m pytest tests/test_cronjob_guards_l0.py -q` → **7 passed**。
  覆盖：长任务不重入（chat 只调一次、skipped 事件、运行集收尾清空、真实结果不被跳过轮覆盖）；
  skipped 词与 execsem 词表一致；单 job 判定异常不阻塞同轮其余 job；
  tick 主循环异常留痕不静默；fail_streak 1→2→3 升级可见、成功清零；
  存量表 ensure_schema 双调幂等补列；usage 经 modelcalls 落账、无 usage 不造假行。
- `bash scripts/run_tests.sh hermetic` → `ran=4669 skipped=0 failures=0 errors=0`，
  `validity=pass`（decisive=true）；收集器对账 unittest=4749 = pytest=4749。
  任务预告的 wt4 目录名触发 `test_hublog_cli` 预存 failure **本次未出现**，如实记录：
  hermetic 全绿、零跳过。

## ACCEPT

| 编号 | 判据 | 结论 |
|---|---|---|
| T14-1 | 同 job 已有 running 实例时跳过本轮 tick、不重入执行、记事件 | **pass**（`test_long_job_not_reentered`） |
| T14-2 | tick 主循环异常不静默 pass（记日志/事件），单 job 异常不中断其余 job | **pass**（`test_per_job_judge_error_does_not_block_others`、`test_tick_loop_exception_logged_not_silent`） |
| T14-3 | 连续失败 ≥3 在 cronjobs 层可见（进程内计数之外的落库字段 + 事件 detail + 日志） | **pass**（`test_streak_counts_escalates_and_resets`、`test_ensure_schema_idempotent_on_legacy_table`） |
| T14-4 | agent_prompt 走与任务一致的现成计量入口；无现成入口不自造账本 | **pass（有条件）**：接现成 `modelcalls.record`，见 NOTES 的 BLOCKED 点名缺口 |

## AUDIT

**反证 1（重入仍可达？）**：试图从手动 run 入口绕过并发帽——`run_job_now` 同样 await
`_fire`，与 tick 共用运行集；查集→add 间无 await 点，asyncio 单线程下第二个协程不可能
插入。反证不成立，帽有效。

**反证 2（fail_streak 快照过期会少计？）**：初版按 job 快照上的 fail_streak 递增，若快照
过期（tick 查询之后有手动 run 落库）会回退计数。已改为执行收尾时从库现读现值再 +1，
且同 job 同一时刻只有一个 running 实例，不存在并发写者。反证催生了这一改法。

**简化**：零新表、零新事件 source、零新状态词——复用 `profile_events/cron_run` 与既有
`skipped` 映射，只加一列与一个进程内集合；`_fire_once` 为原 `_fire` 原体，未改执行语义。

**风险 1**：长任务运行期间每个 tick（20s）记一条 skipped 事件，profile_events 会为长 job
持续增长；可按 detail.reason 聚合识别，量级 = 长任务时长/20s，可接受但需知情。

**风险 2**：`model_call_logs.scene` 只能落 `other`——`modelcalls.SCENES` 闭集无 cron 场景，
改它须动 `modelcalls.py`（不在本任务白名单）；cron 来源靠 `request_id=cron-*` 追溯，
报表页按 scene 分组时看不到独立 cron 维度。

**风险 3**：存量库若未跑 `ensure_schema`（main startup 已调）则 `fail_streak` 列缺失，
写入走 fallback 旧列更新，计数只在事件 detail 里、列表页 `SELECT *` 看不到该列值；
行为有 warning 留痕，不静默。

**验证**：见 VERIFY（pytest 7 例 + hermetic 全量 4669 例 validity=pass）。

**来源**：`src/cronjobs.py`（本改动）、`src/execsem.py` STATUS_MAP["cron_run"]、
`src/modelcalls.py` record()/SCENES、`src/db.py` log_profile_event()。

## CHANGED

- `src/cronjobs.py`：`_CRON_SKIPPED` 词表反查、`FAIL_STREAK_ESCALATE_AT`、
  `_running_jobs`、`_fire` 并发帽 wrapper + `_fire_once` 原体、agent_prompt 计量、
  fail_streak 计数/升级、SCHEMA 加列、`ensure_schema` 幂等补列、`_tick_once` 抽取、
  tick 异常日志化。
- `tests/test_cronjob_guards_l0.py`（新建，7 例）。

## NOTES

- **BLOCKED 点名（T14-4 缺口，不自造账本）**：① 无 `usage` 回包的适配器（CLI 类
  agent 的 native 计量、部分适配器 usage=None）无法计量——`_chat_dispatch` 结果里
  没有 usage 时 cron 层无真实 token 可记，本任务不伪造；补齐须在适配器层统一回
  usage（超出本白名单）。② scene 无 cron 维度：`modelcalls.SCENES` 须加场景名并经
  其维护者放行，本任务文件白名单不含 `modelcalls.py`。两项均已在代码注释与本报告声明，
  不以假数填账。
- `run_job_now` 命中重入时返回旧 `last_status`（被跳过轮不写库），语义=「没跑成新一轮」，
  与 skipped 事件口径一致。
- 备份：`src/cronjobs.py.bak-20261211_233853-t14-cron-guards`（同目录，未入库）。
