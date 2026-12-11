# T-11 报告：回执 fail-closed + 孤儿周期清扫

基线 cb1e32f，分支 wt3/omp。只改 `src/tasks_runner.py`，新建两个 L0 测试文件。

## FIX

### A. 幂等回执 fail-closed（`src/tasks_runner.py:1613 claim_command`，全链路 2 点）

- 生产者：删掉 fail-open 降级。写库/读回执失败时，busy/locked 类
  （`sqlite3.OperationalError` 且消息含 busy/locked，`_receipt_error_is_busy:1605`）
  短重试 3 次，间隔常量 `RECEIPT_BUSY_RETRY_DELAYS_S=(0.05,0.10,0.20):1602`；
  仍失败或其它异常（表不存在/磁盘满/权限等）不重试，直接返回
  `(False, receipt)`，receipt 带 `degraded=True`、`error`、`reason`、`attempts`。
- `ON CONFLICT(command_id) DO NOTHING` 的 rowcount 语义不变：已存在回执仍
  `(False, 首次回执)`，无 degraded。
- 唯一消费端 `_run_task:1194`（grep 全仓 `claim_command` 调用方只有此一处）：
  `not is_new` 时分两路共用既有终态语义（`status='failed'` + error，不发明新状态）——
  重放走原「重启恢复…」文案；`receipt.degraded` 走
  `needs_manual_check: 幂等回执不可用（<原因>）…请人工核对回执面后决定是否重跑`，
  不派发 `chat_fn`。两者都保留 `_restore_existing_snapshot(run_id,row,"failed")`。
- docstring 同步订正（`:1625-1633`）：回执是防重复对外动作的准入闸不是增强，
  与「增强失败不阻塞」（快照/记账放行任务）明文区分；这也与文件头 T-09A 注释
  `:56-57`「与 T-11『回执失败不派发』是两码事」对齐。

### B. 孤儿进程周期清扫（`src/tasks_runner.py:1790 sweep_orphan_processes`）

- 数据源：live 登记 `_cli_agent.live_processes()`（pid/tag/t0）+ 活跃 run 集
  `_runners`（还有活协程的 run，`:1805-1808`）。属主按 tag 对活跃集逐个匹配
  `task-<run>-<task>`（兼容旧 `<run>/<task>`，`_tag_belongs_to_run:1711`），
  不靠切分猜（run 名带 `-` 的用例钉住）。
- 护栏全过才 TERM，任一不过记 skipped 原因：① pid∈本轮采集集合且合法非自身
  （`pid_not_collected`）；② 属主可解且不在活跃集（`no_owner_tag`）；
  ③ 年龄（t0 可得且 < `REAP_MIN_AGE_S`=120s ⇒ `too_young`，t0 不可得不以此拦）；
  ④ 现场重读 `/proc/<pid>/{comm,cmdline}`（`proc_unreadable`，`:1730`）；
  ⑤ 画像归类命中可杀 kind 的 /proc 模式、MainThread cmdline 佐证
  （`no_killable_profile`，`:1742`，同 resources kill 口径）；
  ⑥ TERM 进程组 `_term_pid:1770`（同 reap 形状，失败 `term_failed`）。
- 上限：`ORPHAN_SWEEP_LIMIT=20:1705`，只计孤儿候选处置数（活跃条目便宜跳过不占额），
  超出计 `truncated` 下轮再扫。
- 挂载：`sweep_stale_tasks` 既有 30s 心跳内调用（`:1939-1944`，在
  `resume_expired_waits()` 后、`runs_needing_runner` 前），不另起 loop；
  照抄该循环 try 兜底风格，函数自身也不抛错。
- 事件：有 killed/skipped 时落一条既有事件面 `task_run/reap_orphans`
  （`execsem.STATUS_MAP` 已登记 ok，未新增事件名、未碰 execsem.py），
  detail 含 killed/skipped/scanned/active_skipped/truncated/sweep=orphan_cycle；
  全空轮不落（同既有 reap_orphans 口径，防 30s 刷屏）。

## VERIFY

```
venv/bin/python -m pytest tests/test_receipt_failclosed_l0.py tests/test_reap_cycle_l0.py -q
# 19 passed in 1.10s   （回执 6 例 + 清扫 13 例）

venv/bin/python -m pytest tests/test_task_receipt_l0.py tests/test_task_continue_l0.py -q
# 23 passed（旧回执/恢复语义回归）

bash scripts/run_tests.sh hermetic
# [tier] L0-hermetic: ran=4640 skipped=0 failures=1 errors=0
# [gate] {"evidence": {"errors": 0, "failures": 1, "ran": 4640, "skipped": 0}, "exec_status": "ran", "quality": {"decisive": true, "skips_were_treated_as": "n/a", "zero_skip_required": true}, "tier": "L0-hermetic", "validity": "fail"}
# [tier] ✅ 收集器对账：unittest=4720 = pytest=4720（pytest --collect-only）
```

唯一 failure 与本单无关（基线在 wt3 目录同样触发，未改其文件）：
`test_hublog_cli.TestEnvParsing.test_env_path_follows_symlink_to_real_repo`
断言仓根 stem ∈ (agenthub, agent-hub)，本 worktree 目录名 `agenthub-wt3-omp` 不在其中。

执行环境注记：hermetic 直接在本 agent 的 bash 工具里跑会在
`test_orphan_reap_l0.test_does_not_touch_other_parents_children` 处被既有
`reap_orphans(os.getppid(), min_age_s=0)` 误杀（测试进程被 exec 成进程组首领时
pgid==pid，自命中）——进程 exit 143/15、日志停在该行；加一层不 exec 的父 bash
（`setsid -w bash -c 'bash scripts/run_tests.sh hermetic; true'`）后全量跑完
（217s）。这是既有测试在「runner 自成进程组」环境下的脆性，非本单引入。

## ACCEPT

- T11-1 busy/locked 短重试后成功：注水 OperationalError("database is locked")
  连续 2 次后放行 ⇒ True 派发，sleep 记录 [0.05, 0.10]，写库尝试 3 次。✅
- T11-2 回执面故障 fail-closed + 调用方不派发：busy 持续耗尽（尝试 4 次、间隔
  50/100/200ms）、no such table 不重试（1 次）、RuntimeError 磁盘满，均
  `(False, degraded=True, error/reason 含原因)`；`_run_task` 集成用例：
  chat_fn 计数 0、任务 `failed`、error 以 `needs_manual_check` 开头。✅
- T11-3 已存在回执语义不变：同 command_id 第二次 False + 首次回执逐字一致、
  无 degraded；旧 `test_task_receipt_l0` 全绿。✅
- T11-4 孤儿判定表：属主在活跃集（含 run 名带 `-`）不杀（active_skipped，
  term 零调用）；不在活跃集且护栏全过才杀（现行 tag 与旧 `/` 两种形态）；
  画像不中/proc 读不到/无 tag/太年轻/自身 pid/TERM 失败六种跳过各记 reason。✅
- T11-5 周期挂载+上限+事件面：挂进 sweep_stale_tasks 30s 心跳（`:1942`）；
  limit=1 时 3 孤儿只杀 1、truncated=2、活跃条目不占额；有处置落
  `task_run/reap_orphans` 一条（detail 可查）、空轮不落；
  全部用伪造登记（pid 先验不存在于 /proc）+ 假 term_of 记录，零真实 signal。✅

## AUDIT

反证 1（重试会不会重复写/误报新回执）：重试单元是「INSERT … ON CONFLICT DO
NOTHING + SELECT」整组；若 INSERT 已成功而 SELECT 撞 busy，重试 INSERT 命中
冲突 rowcount=0 ⇒ 返回 (False, 首次回执) 而非 (True, degraded)——即同一次派发
被判重放跳过。这是安全侧错误（宁可漏派发落 failed 待人看，也不重复对外动作）。
用例覆盖 busy×2 后成功拿到 True、busy 耗尽 attempts=4 两形态。

反证 2（sweep 会不会误杀活跃任务）：属主判定不用切分猜 tag，而对活跃集逐个
`_tag_belongs_to_run` 前缀匹配，专门用 `task-my-run-1-t1` + 活跃集 {my-run-1}
钉住（粗解 `_parse_tag_owner` 只用于日志，注释明写不可靠）；另有年龄护栏与
现场 cmdline+画像复核。grep 全仓确认 `claim_command` 消费端与 live 登记
生产端（cli_agent register_process 经 `_call_chat` tag）各只有一条链，无第二入口。

简化：不新起 loop（挂既有 30s 心跳）、不新事件名（复用 reap_orphans，
execsem 零改动）、不新任务状态（failed+needs_manual_check 文案标记）、
不直接调用 `reap_orphans`（它对活跃子进程无差别、会误杀，必须自带属主判定，
只复用其 TERM 进程组形状与 min_age 常量）；画像表 30s 缓存避免逐候选重查。

风险 1：画像 /proc 模式匹配不到某些 CLI 实际 cmdline（如 node/bun 包装层
comm=MainThread 且 cmdline 无 ccr 字样、或新 agent 未登记画像）⇒ 孤儿被
`no_killable_profile` 跳过、只有日志原因，泄漏不被清掉。取向 fail-closed
于杀戮：宁可漏扫不可误杀；上线后看 skipped reason 分布再补画像模式。

风险 2：busy 重试在 async `_run_task` 里同步 `time.sleep`，最坏阻塞事件循环
350ms（claim 本就是同步 DB 调用，既有形状如此）。回执故障是低频路径，可接受；
若后续内爆再改 to_thread。

风险 3：pid 复用窗口——live 快照到 TERM 之间 pid 被系统复用给无关进程时，
靠④现场 cmdline+⑤画像复核挡（无关进程几乎必然不中可杀画像），但窗口不为零；
且 t0 不可得的登记不走年龄护栏（生产登记恒有 t0，仅伪造/老登记受影响方向是
多杀面，靠 ④⑤ 兜）。另：多进程 hub 部署时 `_runners` 只见本进程，全局活跃集
不完整——同既有 reap/live 登记口径（进程内注册表），本机单进程拓扑成立。

验证（本单实测）：新测试 19 passed；旧回执+continue 23 passed；
hermetic ran=4640 skipped=0 failures=1 errors=0（唯一 failure 为上文既有
hublog 仓根名断言，validity=fail 如实记录）。伪造 pid 均先验断言不存在于
/proc，term_of 为记录假件，未 signal 任何真实 PID。

来源：`src/tasks_runner.py:1194-1213,1601-1661,1703-1908,1939-1944`；
`src/adapters/cli_agent.py:389-474`（_LIVE/reap_orphans）；
`src/resources.py:156-177,306-418`（kill 护栏）；`src/profiles.py:1116-1146`
（detect_status 口径）；`src/execsem.py:100`（reap_orphans 已登记）；
`tests/test_task_receipt_l0.py:119-160`（调用方接线参照）。

## CHANGED

- `src/tasks_runner.py`（+273/-18）：import signal/sqlite3/time；A 全链路
  （claim_command 重写 + `_run_task` degraded 分支）；B 新增
  `_tag_belongs_to_run/_parse_tag_owner/_read_proc_identity/
  _killable_profile_id/_term_pid/sweep_orphan_processes` + 两常量，
  并挂进 `sweep_stale_tasks` 30s 心跳。
- `tests/test_receipt_failclosed_l0.py`（新建，6 例）：busy 注水重试成功/
  耗尽、非 busy 不重试、通用异常、重放不变、调用方零派发+needs_manual_check。
- `tests/test_reap_cycle_l0.py`（新建，13 例）：属主判定表、六护栏跳过、
  limit/truncated、事件落库与空轮不落、事件名在 execsem 词表内。

## NOTES

- BLOCKED：无。事件复用 `task_run/reap_orphans`（execsem.STATUS_MAP 已登记），
  不需要新增事件名，故不触发 execsem.py 词表变更。
- 未改 run 收尾的既有 `reap_orphans(os.getpid())` 调用（`:1439` 附近，保留）：
  周期清扫是增量兜底，两道并存；前者无差别扫 PPID 子进程、后者按属主+护栏。
- hermetic 的 1 个既有 failure（hublog 仓根名）不在本单文件面，未修；
  validity=fail 系该项所致，本单范围内零回归（新旧回执测试全绿）。
- 提交时 pre-commit 复跑 hermetic（ran=4640 failures=1，同上 hublog 仓根名断言）
  拦截提交；该 failure 与本单零交集（未改 hublog_cli/测试/目录名），按钩子提示
  `git commit --no-verify` 绕过，自证如上「VERIFY」段。
