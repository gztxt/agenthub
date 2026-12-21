# 故障恢复测试矩阵（FAULT-MATRIX）

> 对应任务：`docs/AGENTHUB-NEXT-ITERATION-TASKS-20261220.md` T2-05。
> 口径：每个场景至少一条可复现 L0 用例或脚本；结果三态 = **pass**（有自动化用例且 2026-12-20 实测通过）/ **insufficient**（仅有部分覆盖或仅模拟，未覆盖全部路径）/ **fail**（有用例实测失败或空缺）。
> 全部命令在 `/fs/1000/ftp/技术文档/agenthub` 下执行。

## 总览

| # | 场景 | 结果 | 代表用例（文件::类） | 复现命令（单套件） |
|---|---|---|---|---|
| 1 | 执行中重启 | pass | `tests/test_task_restart_recovery.py::TestRecoverInterrupted`（7 例）+ `TestRecoveryNoteInPrompt`（3 例）+ `tests/test_task_lease_l0.py::TestStartupRecovery` | `venv/bin/python -m unittest tests.test_task_restart_recovery tests.test_task_lease_l0 -v` |
| 2 | 进程崩溃 | pass | `tests/test_task_lease_l0.py::TestReclaim`（5 例，含 `test_crash_simulation_reclaim_then_reclaimable`）+ `tests/test_task_receipt_state_l0.py::TestCrashUnknownReplay`（6 例） | `venv/bin/python -m unittest tests.test_task_lease_l0 tests.test_task_receipt_state_l0 -v` |
| 3 | DB 锁 | pass | `tests/test_receipt_failclosed_l0.py`（6 例：`TestBusyRetry` 4 + `TestReplayUnchanged` + `TestCallerSkipsDispatch`） | `venv/bin/python -m unittest tests.test_receipt_failclosed_l0 -v` |
| 4 | 网关不可用 | pass | `tests/test_concurrency_quota_l0.py::TestProviderWindow`（3 例）+ `tests/test_agent_chat_retry_l0.py::TestChatRetryWiring`（10 例）+ `tests/test_task_model_fallback.py`（27 例）+ `tests/test_collab_fallback_l0.py::TestCreateMessageFallback`（4 例） | `venv/bin/python -m unittest tests.test_concurrency_quota_l0 tests.test_agent_chat_retry_l0 tests.test_task_model_fallback tests.test_collab_fallback_l0 -v` |
| 5 | 超时 | pass | `tests/test_task_receipt_state_l0.py::TestCrashUnknownReplay::test_timeout_marks_receipt_unknown` + `tests/test_fault_matrix_l0.py::TestTimeoutRetryBranch`（2 例） | `venv/bin/python -m unittest tests.test_fault_matrix_l0 -v` |
| 6 | verifier 不可用 | pass | `tests/test_fault_matrix_l0.py::TestVerifierUnavailable`（2 例） | `venv/bin/python -m unittest tests.test_fault_matrix_l0.TestVerifierUnavailable -v` |
| 7 | 文件已写但未记录 | pass | `tests/test_task_snapshot_l0.py::TestRunnerSnapshot`（6 例）+ `tests/test_fault_matrix_l0.py::TestCrashAfterFileWrite`（1 例） | `venv/bin/python -m unittest tests.test_task_snapshot_l0 tests.test_fault_matrix_l0.TestCrashAfterFileWrite -v` |
| 8 | 外部操作已完成但无回执 | pass | `tests/test_task_receipt_state_l0.py::TestDuplicateDetection::test_replay_run_task_no_duplicate_side_effect` + `TestManualCheck`（6 例）+ `tests/test_fault_matrix_l0.py::TestCrashAfterFileWrite`（回放门禁不重复派发） | `venv/bin/python -m unittest tests.test_task_receipt_state_l0 tests.test_fault_matrix_l0 -v` |

## 逐场景证据与边界说明

### 1. 执行中重启
- 代码：`src/tasks_runner.py::recover_interrupted_tasks()`（running 任务在启动恢复时改回 pending 并写入恢复备注，租约清空）。
- 用例断言：仅 running 被改、paused run 不恢复、幂等、patch 在 prompt 顶部且派发后清除。
- 边界：L0 模拟重启（直接调恢复函数 + 新连接），不含真进程重启的 L2 验证。

### 2. 进程崩溃
- 代码：`src/tasks_runner.py::reclaim_expired_leases()`（租约过期回收）、回执 unknown 重放规则。
- 用例断言：过期租约重置为 pending 并可再被认领；回放在非终态分支落 `unknown` 而非 `success`，终态不回退/不升级。
- 边界：崩溃用「过期租约 / 半途回执」模拟，不 kill 真实进程。

### 3. DB 锁
- 用例断言：busy 两次后第三次成功且按延迟重试；busy 耗尽/非 busy 故障/通用故障一律 fail-closed；已有回执回放不受降级影响；degraded 回执绝不调用 chat 并落 manual_check 失败。
- 边界：用注入 `sqlite3.OperationalError("database is locked")` 模拟，不并发压真实锁。

### 4. 网关不可用
- 代码：`src/tasks_runner.py` `_provider_wait_budget_s` / `_wait_provider_clear`；chat 重试与模型 fallback。
- 用例断言：等待 provider window 后执行、预算耗尽记超时、闸门关闭不等待；429/网关 400/超时重试，401/plain 400 不重试，熔断可区分；死 provider 不进 fallback 链，链耗尽报每个模型。
- 边界：全部用桩响应/桩 provider，无真实网络请求。

### 5. 超时
- 代码：`src/tasks_runner.py::_run_task` 超时分支（`_err = "超时熔断 %ds"`），回执落 unknown。
- 用例断言（新增 `TestTimeoutRetryBranch`）：超时走重试 → 状态 pending、attempts+1、last_fail_kind=timeout、tokens_source=unknown、旧命令回执 unknown；下一次 attempt 生成新 command_id（旧回执仍 unknown），成功后才 completed/succeeded，共 2 条 attempt。
- 边界：`asyncio.TimeoutError` 注入模拟，不真等满超时。

### 6. verifier 不可用
- 代码：`_verify_and_settle` 调 `verifier.verify` 无 try/except → `_run_task` 异常分支落回执 unknown 再按重试策略 pending/failed。
- 用例断言（新增 `TestVerifierUnavailable`）：`verifier.verify` 抛 `RuntimeError("verifier down")` 时，不可重试 → failed、error 含异常信息、tokens_source=unknown、回执 unknown 非 succeeded；可重试 → pending、attempts=1、attempt 记 `run_task:exception`、回执 unknown、新 command_id 不同。

### 7. 文件已写但未记录
- 代码：`_begin_file_snapshot` / `_finish_file_snapshot` / `_restore_existing_snapshot`（`src/tasks_runner.py`）。
- 用例断言：chat 失败/异常恢复字节；成功不回收；快照失败不阻塞任务；越界跳过；保留最近 20 份。新增 `TestCrashAfterFileWrite`：快照后文件被改写、回执停在 dispatched、重放时 `_run_task` 不调用 chat、回执 unknown、error 含 `needs_manual_check`、文件恢复为快照前字节、记 1 条 `restore_ok` 事件。
- 边界：崩溃以「快照 + 半途回执」模拟。

### 8. 外部操作已完成但无回执
- 代码：`claim_command` 唯一命令号 + 回执状态机 + manual_check 裁决。
- 用例断言：重复 claim 只记 duplicates 不改回执；回放不重复触发副作用；非终态回执重放落 unknown；manual_check 需 by+note、unknown 可用证据升级为 completed。
- 边界：外部副作用用 stub chat 计数验证「只调一次/回放零调用」，无真实外部系统。

## 三态汇总（2026-12-20 实测）

- 8/8 场景均为 **pass**（L0 用例齐全且通过）；**0 insufficient / 0 fail**，但上述边界说明中的 L2 真进程/真锁/真网关验证不在本矩阵范围。
- 相关套件合并实跑：`tests.test_task_restart_recovery tests.test_task_lease_l0 tests.test_task_receipt_state_l0 tests.test_receipt_failclosed_l0 tests.test_task_snapshot_l0 tests.test_task_model_fallback` → `Ran 99 tests in 25.780s OK`。
- 新增 `tests/test_fault_matrix_l0.py`：`Ran 5 tests in 7.598s OK`。
- 全量 L0 闸门：`bash scripts/run_tests.sh hermetic` → `Ran 5190 tests in 267.323s OK`，`[tier] L0-hermetic: ran=5190 skipped=0 failures=0 errors=0`，收集器对账 `unittest=5270 = pytest=5270`。
