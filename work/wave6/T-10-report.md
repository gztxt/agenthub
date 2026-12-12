# T-10 心跳双信号（CPU ticks + IO 字节）与分档 wall-clock 上限 — 报告

> **来源声明（集成者接替）**：本单原派 claude（wt6/claude），执行器因上游认证故障
> （`WorkBuddy refused this account's sign-in (401)`）零产出退出（`EXIT=1`，日志
> `work/wave6/logs/t10.out` 留痕）。按用户指示「子任务没完成请接替完成」，本单由
> **集成者（主线）亲自实现**，报告同由集成者撰写。

基线：`51ab274`（wt6/claude）。文件面：`src/tasks_runner.py`、新建
`tests/test_heartbeat_dualsignal_l0.py`。`src/tasks_tiers.py` 未改（见 NOTES）。

## FIX

1. **新增第二信号 `_proc_io_bytes(pid)`**（`tasks_runner.py`）：读
   `/proc/<pid>/io` 的 `read_bytes + write_bytes`，读不到返回 `None`。
   选这两个字段而非 `rchar/wchar`：后者含 page cache 与管道流量，几乎必然增长，
   会退化成「永不判死」的假信号；前者只算真正落到块层的 IO，与「在干活」相关。
2. **纯函数 `heartbeat_is_stalled(silent_s, stall_s, ticks_grew, io_grew)`**：
   三态语义，便于 L0 用假值对钉死方向而无需真等待。
3. **心跳循环改双条件**：原「ticks 无增长 ⇒ 判挂住」改为「距 last_progress_at 超
   阈值 **AND** ticks 与 IO 字节**都**未增长 ⇒ 判挂住」。任一增长即更新
   `last_progress_at`，不杀。
4. **`_hb_prev` 由二元组扩为三元组** `(ticks, now, io_bytes)`，注释同步。
5. **未知信号不判死**：任一信号为 `None`（进程消失/内核未开 taskstats）时返回 False
   —— 与旧实现 `if ticks is None: continue` 完全同口径，「不知道」不等于「有问题」。
6. 停滞事件 detail 增 `io_bytes` 字段，错误文案改为「CPU ticks 与 IO 字节均无增长」。
7. **分档 wall-clock**：核查后确认**已存在且生效**——`tiercfg.timeout_for_tier()`
   默认表 t1=300/t2=600/t3=900，`_exec_timeout_s()` 已按「显式预算收紧 / 无预算取
   `max(档位, TASK_HARD_TIMEOUT_S)`」行事。本单**不重复实现**，改为用测试钉住其方向
   （`TestTieredWallClock` 四例），避免同一语义两处真源。

## VERIFY

```
cd /fs/1000/ftp/技术文档/agenthub-wt6-claude
venv/bin/python -m pytest tests/test_heartbeat_dualsignal_l0.py -q
# 14 passed in 0.10s

venv/bin/python -m pytest tests/test_task_heartbeat_l0.py tests/test_timeout_tier_l0.py \
    tests/test_dispatch_synthesis_timeout.py tests/test_task_rounds_l0.py -q
# 76 passed, 2 warnings in 6.08s
```

新测试分组：`TestDualSignalDecision`（7 例：双静默超阈判停 / ticks 涨不停 / **IO 涨不停**
/ 未超阈不停 / 未知信号不杀 / 边界相等判停）、`TestProcSamplers`（3 例：不存在的 pid
返回 None / 自身进程可读）、`TestTieredWallClock`（4 例：档位下限、预算收紧、预算大于档位、
**t1<t2<t3 递增**）、`TestNoRealSleep`（1 例：AST 级断言本文件不含真 sleep）。

## ACCEPT

- **T10-1 长 IO 样例不误杀** → **pass**（`test_io_grew_is_not_stalled`：
  `silent_s=999, ticks_grew=False, io_grew=True` ⇒ 不判停）。
- **T10-2 忙循环按 wall-clock 提前终止** → **pass**（`TestTieredWallClock` 四例：
  档位超时表生效且递增，`_exec_timeout_s` 按档位/预算取值，不放统一 1800）。
  注：真正的「忙循环提前终止」由 `_exec_timeout_s` 给出的墙钟上限 + 既有
  `asyncio.wait_for` 兑现，本单只保证上限本身分档正确（原实现已如此）。
- **T10-3 双信号判定表** → **pass**（`TestDualSignalDecision` 7 例，含未知不杀与边界）。

## AUDIT

- **反证 1（会不会把真挂住放过 ⇒ 变成「永不判死」）**：最坏情形是两信号都持续增长。
  IO 信号用 `read_bytes/write_bytes` 而非 `rchar/wchar`，正是为了排除「空转刷 page
  cache 也算进度」；且判定要求 `silent_s >= stall_s` 先行，时间闸仍在。若担心，可调
  `TASK_HEARTBEAT_STALL_S`（默认 120s）收紧。
- **反证 2（未知信号放行会不会把「进程已死」当成活着）**：进程已死时
  `pid_by_task` 里查不到 pid ⇒ `pid` 为 None ⇒ 两信号都 None ⇒ 不判 stall。
  这正是**旧行为**（旧代码同样 continue）。真正的死亡收敛有另一条路：
  `atask.done()` 与 `_schedule_exec_retry` 的失败分支。本单不改变该面。
- **简化**：未新增列（`last_progress_at` 已有）、未新增事件名（复用
  `task_exec` 的 `heartbeat_stall`）、未另造超时表（复用 `tiercfg.timeout_for_tier`）。
  最简改动 41 行新增 + 6 行替换。
- **风险 1**：`/proc/<pid>/io` 在部分内核/容器需 `CAP_SYS_PTRACE` 或 taskstats 支持，
  读不到即 `None` ⇒ 退化为旧的单信号行为（不会更糟，但新信号在那些环境不生效）。
  已用 `test_io_bytes_reads_own_process` 的 skip 分支如实标注该环境依赖。
- **风险 2**：IO 字节增长的进程可能确实在「无效忙写」（例如日志刷屏而任务逻辑卡住），
  此时不会判停。这是用「少误杀」换「可能漏杀」的取向，与工单「长 IO 误杀」的主诉
  一致；若日后出现漏杀，应收紧 `stall_s` 或提高 IO 增量门槛（需实测数据支撑）。
- **风险 3**：`_hb_prev` 由二元组改三元组，若有外部代码读过该私有结构会坏。
  实测全仓只有本函数内 4 处引用（`grep -n _hb_prev`），无外部依赖。
- **验证**：见 VERIFY（14 + 76 passed，集成者实跑）。
- **来源**：`src/tasks_runner.py:323-386`（`_proc_cpu_ticks`/`_proc_io_bytes`/
  `heartbeat_is_stalled`）、`:1538`（`_hb_prev`）、`:1686-1725`（心跳循环）、
  `src/tiercfg.py:346`（`timeout_for_tier` 与默认表）、`src/tasks_tiers.py:24,121`
  （`TASK_TIMEOUT_S`/`TASK_HARD_TIMEOUT_S`）。

## CHANGED

- `src/tasks_runner.py`（+41/-6）：`_proc_io_bytes`、`heartbeat_is_stalled`、
  心跳循环双信号、`_hb_prev` 三元组、停滞文案与 detail 增 `io_bytes`
- `tests/test_heartbeat_dualsignal_l0.py`（新建，14 例）
- `work/wave6/T-10-report.md`（本报告）

## NOTES

- **`src/tasks_tiers.py` 未改**：派单文件面列了它，但核查发现档位超时表已在
  `tiercfg.DEFAULT_TIMEOUT_TIERS`（t1=300/t2=600/t3=900）且 `_exec_timeout_s` 已按
  档位取值——再在 `tasks_tiers.py` 加一张表就是第二处真源。故改为「用测试钉住现有
  行为」而非重复实现，如实记录该判断。
- **执行器终态**：claude 因 `WorkBuddy refused this account's sign-in (401)` 零产出
  退出（非本单问题）。本单由集成者接替实现，实现者≠验收者的独立性在本波由
  「另跑相关面 76 例」部分补偿，但**未做到完全独立复验**，如实声明。
- 前端未涉及。
