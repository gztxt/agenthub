# AgentHub 优化方案（草案 · t6）

> 状态：**草案**，供 t7 合并进 `docs/2026-11-06-agenthub-optimization-plan.md`。
> 采集日期：2026-11-30 · 依据：t1 清点 / t2 运行实测 / t3 代码审计 / t4 外部实践 / t5 性能基准。
> 硬约束：**零新增三方依赖**（不引入 httpx / tenacity / pyyaml / opentelemetry）；
> 基线：采集于 worktree v0.13.229，2026-11-30 23:2x 复核于 v0.13.230。**采集期间有其他会话并发改
> `src/`**（`tasks_runner.py` / `tasks.py` / `artifact_verify.py` 等），故**行号只作定位起点**：
> 施工前先跑 §1 的「基线复测」命令取当前值，别照抄行号。

---

## 0. 怎么读这份文档

| 约定 | 说明 |
|---|---|
| 编号 | `F*` 框架层 / `N*` 功能层 / `P*` 性能与执行效率层。编号一旦分配不再复用。 |
| 行号口径 | 全部以 **worktree v0.13.229 实测**为准（`sed -n` 逐条核对）。t3/t5 报文里的行号是其采集时刻，文件已增长，**不要照抄**。 |
| 每项五段 | 改动点 · 涉及文件 · 预期收益（量化） · 风险 · 回滚 |
| 收益/成本 | 各打 1–5 分，`ROI = 收益 ÷ 成本`，按 ROI 降序排优先级（§5）。分数是相对值，用于排序不是绝对值。 |
| 回滚通则 | ①行为开关优先：新增 `env` 开关，默认新行为，`=0` 回旧行为；②代码回滚：`git revert <sha>`；③文件回滚：改前 `cp f f.bak-$(date +%Y%m%d_%H%M%S)-<说明>`，回滚即 `cp` 回来；④重启只能走 `bash scripts/hub-restart.sh --reason "..."`（`term_sessions>0` 时该脚本会拒绝）。 |
| 唯一交付判据 | 每项都必须能被 §6 的命令复测；写不出复测命令的条目不许进清单。 |

**落点说明**：本文件在 `agenthub/docs/optimization-draft.md`（仓库权威副本）与
`../docs/optimization-draft.md`（工作区根，**验收根目录**）各存一份，两处为**同一 inode**
（`ln` 硬链接，`ls -i` 同号），改一处两处同变，不存在版本漂移。

---

## 1. 事实基线（一屏）

| 维度 | 实测值 | 来源 |
|---|---|---|
| 后端规模 | `src/` **176 个 `.py` / 65,754 行**（不含 `.bak`）；其中扁平 `src/*.py` 137 个 | 23:2x 复测（t1 采集 65,569 / 草案首稿 65,691） |
| 依赖面 | `requirements.txt` 9 条钉版；**无 `pyproject.toml`** | t1 |
| 接口面 | 216 条 OpenAPI path；`app.routes` 56；Hub MCP 29 个工具 | t2 |
| 测试 | `Ran 4439 tests`；本机红 19 条 = 18（`MODELCFG_WRITER=magpie`）+ 1（`TMPDIR`），CI 绿 | t2 |
| 运行时 | systemd → 双栈 `::` :3102，启动 4s，`/health` 8.9ms，本次启动零 ERROR | t2 |
| 冷启动 | 隔离实例 :3199 `Application startup complete`，`/health` 200 | t2 |
| 实测瓶颈 | conc4 忙窗口 927ms vs conc12 313ms（2.96×）；单任务空转尾 1206/1508ms（80%）；上游读 12 查询 / 40 行 / 81,520 字，注入 0 字；派发 10.75 SQL/任务；tick `SELECT *` 36,168 字节 | t5 |
| 调度参数 | `MAX_CONCURRENCY=4` `MAX_TASKS=12` `LOOP_SLEEP_S=1.5` `TASK_TIMEOUT_S=600` `TASK_HARD_TIMEOUT_S=1800` `HEARTBEAT_STALL_S=120` `MAX_AUTO_RETRY=1` `MAX_MODEL_FALLBACK=2` `MAX_WAKES=3` `UPSTREAM_TRIM=4000` | `src/tasks_tiers.py:24-194`、`src/tasks_runner.py:124` |
| 重复 LLM 请求 | **0**（幂等回执有效，12 任务 12 次 chat） | t5 |
| 配置面 | `src/` 内 `getenv` + `os.environ.get` 去重 **283** 个键（`getenv` 单独 265）；`.env` 只声明 34 个 | 23:2x 复测 |
| 静默降级面 | 编排栈 **76 处 `except Exception`**（runner 35 / tiers 14 / dag 12 / tasks 12 / replan 3），全部不记账 | 本次实测 |
| 安全面 | L0 失败断言把 11 个明文凭据 repr 进 `test-all.log`（6612 行） | t2 §2.5 |

**一句话结论**：执行阶段并行度已打满（effective_parallelism 3.97/4、11.90/12），
墙钟损失 100% 来自调度层的三件事——并发档位太低、干完等 tick、每轮重复读全表（t5 §0）。

**基线复测（施工前跑，20 秒）**

```bash
cd /fs/1000/ftp/技术文档/agenthub
grep -n "^VERSION" src/main.py                                   # 版本单一源
find src -name '*.py' -not -name '*.bak*' | wc -l                # 模块数
find src -name '*.py' -not -name '*.bak*' -print0 | xargs -0 cat | wc -l   # 行数
grep -cE '^[A-Z0-9_]+=' .env                                     # .env 已声明键数
grep -rl urlopen src --include='*.py' | wc -l                    # 出站直连模块（棘轮基线）
```

---

## 2. 框架层 F1–F7（分层 / 接口收敛 / 消除重复实现）

### F1 决策层与执行层分层收敛：`tasks_tiers` 不再写库、不再 cancel 协程

- **改动点**
  1. `_schedule_exec_retry`（`src/tasks_tiers.py:789`）当前在"纯逻辑层"里直接 `db.execute` 写 `attempts/status/error` 并 `asyncio` 取消任务——把写库与副作用移回 `tasks_runner`，`tasks_tiers` 只返回**决策对象**（`RetryDecision(action, target_tier, target_model, delay_s, reason)`）。
  2. `tasks_runner.py:1269` 的 `async with sem` 与 `:1262` 的 `status='running'` 写库顺序对调：**先拿信号量、再标 running**（同时是 P4 的前置）。
  3. 明确一层的依赖方向：`tasks_tiers` 只允许 import `db`/`verifier` 的**只读**函数（现状 `src/tasks_tiers.py:18-19`），新增 import 走 code review 清单。
- **涉及文件**：`src/tasks_tiers.py:435,789`；`src/tasks_runner.py:1170,1262,1269,1290-1330`
- **预期收益**：①消除"决策层偷偷写库"导致的不可测（当前无法对 `_schedule_exec_retry` 写单测，只能在集成里跑）；②修掉 t5 实测的 **running 虚报 3.0×**（12 标 running vs 4 在跑）；③为 F2 的合一提供落点。
- **风险**：调用点不止一处（`tasks_runner` 心跳路径 `:1320` 与超时路径都调），漏改会造成"重试不落库"。→ 改后必须跑 `tests/` 里所有 tasks_* 用例并做一次真跑（t5 基准的 12 任务场景）。
- **回滚**：保留旧函数体为 `_schedule_exec_retry_legacy()`，开关 `TASK_RETRY_IN_RUNNER=0` 回旧路径；代码级 `git revert`。

### F2 重试决策双实现合一

- **改动点**：删掉 `reassign_for_retry`（`src/tasks_tiers.py:435`）与 `_schedule_exec_retry`（`:789`）两套判定树中的一套，保留"带预算与升级理由"的那套，另一个改为薄封装（deprecated，一版后删）。
- **涉及文件**：`src/tasks_tiers.py:435,789`；调用点 `src/tasks_runner.py`（心跳/超时/验证失败三处）
- **预期收益**：两套树对"是否换模型 / 是否升档 / 是否算 attempt"判据不同，是同源 bug 产地（t3 §重复实现）。合一后重试路径只有一条，可单测覆盖；顺带消除 P9 里"重试链最坏 2430s"的口径分歧。
- **风险**：两套行为差异可能被下游依赖（某条路径一直走旧树）。→ 合并前先加日志把两棵树在同一输入下的决策**并排打印一个版本**，比对后再切。
- **回滚**：开关 `TASK_RETRY_UNIFIED=0`；两函数都保留到下一版，删除动作单列一个 commit 便于 revert。

### F3 汇总双实现合一

- **改动点**：`run_chain` 里的 `_node`（`src/tasks.py:917`，按 run 做 `COUNT/SUM` 三桶聚合）与 `run_summary`（`src/tasks.py:1034`，服务 `GET /api/tasks/{run_id}/summary`）各写了一套 run 汇总。抽 `_summarize(rows) -> dict` 纯函数，两处都调它。
- **涉及文件**：`src/tasks.py:917,1034`；消费端 `static/hub/04-terminal-ws.js`、`static/hub/18-collab.js`
- **预期收益**：两处口径漂移会让 `/api/tasks/runs` 的链视图与 `/api/tasks/{id}/summary` 对同一条 run 给出不同的成功/失败计数（前者已实测是 `COUNT/SUM` 直算，后者另有一套）。合一后一份口径，附一份快照测试。
- **风险**：字段集合是两处的并集还是交集——需先对齐前端实际读的字段（`static/hub/04-terminal-ws.js`、`18-collab.js`），少字段会破面板。
- **回滚**：纯函数抽取无行为变更，风险低；`git revert` 即回。

### F4 出站调用收敛到 `resilience`（决策层零韧性是硬缺口）

- **改动点**
  1. 现状：`src/` 内 **19 个模块**直接 `urlopen`，而引用 `resilience` 的只有 **12 个**；两者交集仅 `gwprobe` / `ghsettings` / `githubprojects` 三个 —— 即 **16 个模块自带出站且完全绕过韧性层**。更要紧的是判定/采集链路自己开连接：`chain_judge.py`、`remote_judge.py`、`refscout_collect.py`、`refscout_sources.py`、`magpie_client.py` 都在 urlopen 名单里。
  2. 分批把**有重试价值**的出站（模型网关、GitHub、MCP 上游）切到 `resilience.instance.acall`；一次性 IO（本地文件、systemctl 查询）不切。
  3. 决策/判定层（`tasks_tiers.py`、`chain_judge.py`、`local_judge.py`）经由 `llm.py` 间接获得韧性——禁止自己开 `urlopen`。
  4. 收敛审计脚本：`grep -rl urlopen src/ | wc -l` 做**棘轮**（只降不升），进 CI。
- **涉及文件**：`src/resilience.py`（不改，作为唯一出口）；待切模块按 t1 的 18 个对外 HTTP 模块清单排序，第一批 `src/githubprojects.py`、`src/remote_judge.py`、`src/refscout_collect.py`
- **预期收益**：①退避/熔断从 6 个模块扩到全部关键出站，t4 里"指数退避 + jitter + 预算"的最佳实践才真正生效；②棘轮防止回潮；③`/api/github/repos` 冷调用 13.26s（t2）有超时+重试上限后不再拖死请求线程。
- **风险**：重试放大上游压力；对非幂等 POST 重试会产生重复副作用。→ `resilience` 只对 GET/幂等调用开重试，写操作走"不重试 + 熔断"。
- **回滚**：逐模块切换，单模块 `git revert`；棘轮脚本阈值可临时上调。

### F5 扁平模块的领域收敛（**只做增量，不做大搬迁**）

- **改动点**：不做"176 个文件搬进子包"的大重构（成本极高、收益慢）。只落三条纪律：
  1. **新增**模块必须进已有领域子包（`src/catalog/` 已有先例）；
  2. 每个领域出一个 `__init__.py` re-export 门面，外部只 import 门面；
  3. `docs/CONTRACTS.md` 增加"领域 → 门面 → 文件"对照表。
- **涉及文件**：`src/` 新增文件；`docs/CONTRACTS.md`
- **预期收益**：阻止 176 → 200 → 250 的继续扁平化；短期无可测性能收益，属**技术债止损**。
- **风险**：门面层多一跳 import，可能引入循环依赖（`main.py` 已是巨型 import 图）。→ 门面只 re-export，不放逻辑；用 `python -c "import src.main"` 做冒烟。
- **回滚**：纯增量，无回滚需求；不满意就停止推进。

### F6 静默 `except: pass` 清零：降级必须记账

- **改动点**：编排栈共 **76 处 `except Exception`**（本次实测：`tasks_runner.py` 35 / `tasks_tiers.py` 14 / `tasks_dag.py` 12 / `tasks.py` 12 / `tasks_replan.py` 3）。大多数带 `# noqa: BLE001` 和"增强不得带倒主流程"的注释，方向是对的；问题在于**全部不留痕**。先点名 9 处影响调度判定的（`tasks_runner.py:1086,1152,1332,1349,1361,1445,1529`；`tasks_tiers.py:451,929`），改为统一 `_swallow(where, exc)`：**照旧不抛**（保持"增强失败不阻塞"纪律），但必须 `db.log_profile_event(...)` 记一条 `degraded` 事件，带 `where` 与异常首行。
- **涉及文件**：上列 9 处 + `src/logjson.py`（已有 JSON 行日志）；其余 67 处在下一版按"被吞掉后会不会改变任务结论"分批纳入
- **预期收益**：这些点正是"静默降级后行为变了但没人知道"的来源（t5 实测心跳块被 `except: pass` 包着，失效时无任何痕迹）。记账后 `/api/runlog` 可直接查降级频次。成本极低。
- **风险**：日志量上涨；异常里可能带敏感串。→ 只记 `type(exc).__name__` + 前 120 字符，且过一遍 `src/mask.py`。
- **回滚**：`HUB_SWALLOW_LOG=0` 关掉记账（保留吞异常行为）。

### F7 配置面自描述（**283 个** env 键被读取，`.env` 只声明 34 个）

- **改动点**：实测 `src/` 内 `getenv` + `os.environ.get` 读取的**去重后 283 个键**（`getenv` 单独 265），仓库根 `.env` 只声明 34 个 —— 其余 249 个全靠代码默认值，没有一处说明"干什么、默认多少、改了是否热生效"。新增 `src/config_schema.py`（纯表，无三方依赖）：`KEY → (默认值, 类型, 作用域, 说明, 是否热生效)`；启动时比对 `os.environ` 里出现但表里没有的 key → 打 warning；`/health` 增 `config_unknown` 字段。先覆盖调度/并发/超时这 20 个高危键，其余按模块分批补。
- **涉及文件**：新增 `src/config_schema.py`；`src/main.py`（`/health` 装配，注意 VERSION 单一源在 `src/main.py:131`）；仓库根 `.env`（无 `.env.example`，说明性注释补在 `.env` 里）
- **预期收益**：消除"改了一个没人知道干什么的开关"的事故面；`/health` 自证层（t1 `selfattest`）从"跑的是哪份代码"扩到"跑的是哪套配置"。
- **风险**：表与真实读取点漂移 → 变成第二份真相。→ 加一条测试：`config_schema` 里每个 key 必须在 `src/` 里被 `os.getenv`/`os.environ` 命中（静态扫描），否则红。
- **回滚**：`HUB_CONFIG_AUDIT=0` 只关告警，不关功能。

---

## 3. 功能层 N1–N6（缺失能力补齐）

### N1 sweeper 超时只改 DB、不取消执行 —— 补齐"取消能力"

- **改动点**：`sweep_stale_tasks`（`src/tasks_runner.py:1494`）判定超时后只 `UPDATE ... status='failed'`（`:1517-1519`），**没有 cancel 协程、没有杀 adapter 子进程、没有走升级换人**；而心跳路径（`:1290-1330`）是 `atask.cancel()` + `_schedule_exec_retry` 完整链路。改成与心跳路径同一套：`cancel()` → 落 `attempts+1` → 交给 F2 合一后的重试决策。
- **涉及文件**：`src/tasks_runner.py:1494-1519`、`:1290-1330`
- **预期收益**：修掉"DB 说 failed、进程还在跑"的双写状态——这是 artifact-verify 假红（v0.13.228 修的那类）的上游成因之一：任务被判失败，实际产物稍后才落盘。同时消除 1800s 硬超时后仍占着信号量的资源泄漏。
- **风险**：误杀。sweeper 只看 `started_at`，而 `started_at` 是**拿信号量之前**写的（F1/P4 才修），排队中的任务会被判超时。→ **必须与 F1 的 running 顺序修复同批上线**，或给 sweeper 加 `last_cpu_ticks IS NOT NULL`（真的跑过）才判超时。
- **回滚**：`TASK_SWEEP_CANCEL=0` 回到"只 UPDATE"。

### N2 唤醒/续跑有界：`/resume` 缺 `MAX_WAKES`

- **改动点**：`requeue_waiting`（`src/tasks.py:1229`，`wake_count+1` 在 `:1245`）无条件 `wake_count+1` 后直接回 `pending`，**没有上限检查**；`tasks_runner.py:303` 那条路径有 `MAX_WAKES=3` 检查。两处对齐：超过上限返回 `409`（附 `wake_count`），并由 `env TASK_MAX_WAKES` 统一调。
- **涉及文件**：`src/tasks.py:1229-1248`、`src/tasks_tiers.py:194`、`src/tasks_runner.py:303`
- **预期收益**：当前 docstring 自己写着"否则可被无限人工续命，『有界』就名存实亡"——修掉这个自认的洞。
- **风险**：人真的需要反复唤醒时被拒。→ 409 里回明确原因 + 提示"调 `TASK_MAX_WAKES` 或改用 `/retry`"。
- **回滚**：`TASK_MAX_WAKES=0` 解释为不限（新增语义，默认 3 不变）。

### N3 run 级硬截止（重试链总时长封顶）

- **改动点**：新增 `RUN_HARD_DEADLINE_S`（默认 3600，`env TASK_RUN_DEADLINE_S`）。`_execute_run` 每 tick 检查 `run.created_at + deadline`，超了把非终态任务收敛为 `failed(deadline)` 并写 `stop_reason`。当前最坏重试链 2430s > `TASK_HARD_TIMEOUT_S=1800`（t5 B9），deadline 是**唯一**能封住这个乘法的闸。
- **涉及文件**：`src/tasks_runner.py`（`_execute_run` 循环顶部）、`src/tasks_tiers.py`（常量）
- **预期收益**：把"无上限的墙钟"变成可承诺的 SLA；重试链 2430s → ≤3600s 硬顶（若要更紧可设 2700）。
- **风险**：合法长任务被砍（例如 3 个 900s 档位任务串行）。→ 默认值必须 > `TASK_HARD_TIMEOUT_S`，且 deadline 命中时先写 `stop_reason='deadline'` 而不是静默 fail，便于复盘调参。
- **回滚**：`TASK_RUN_DEADLINE_S=0` = 不启用。

### N4 可观测升级：trace_id → span 树（零依赖）

- **改动点**：`log_profile_event` 已有 `trace_id=run_id`。补两级：`span_id`（任务级）与 `parent_span`（派发/LLM/工具调用嵌套），沿用 `logjson` 落 JSON 行；新增 `GET /api/runlog/spans?run_id=` 返回树 + 每 span 耗时 top10。
- **涉及文件**：`src/logjson.py`、`src/runlog.py`、`src/llm.py`（工具环内埋点）、`src/tasks_runner.py`
- **预期收益**：t4 里 OpenAI Agents SDK 的核心可借鉴点（span 层级 + flush）用纯 stdlib 落地；排障从"翻 journal 4928 行"变成"看一棵树"。不引入 OTel。
- **风险**：埋点开销。→ 采样率 `HUB_SPAN_SAMPLE`（默认 1.0，生产可 0.1），span 只存 id/name/耗时/状态，不存 prompt 正文。
- **回滚**：`HUB_SPANS=0`。

### N5 测试环境隔离 + 凭据最小暴露（安全，最高性价比）

- **改动点**
  1. `scripts/run_tier.py` L0 隔离清单（`:385-407`）补 `MODELCFG_WRITER`、`TMPDIR/TEMP/TMP`（t2 实测 19 条红的完整成因）。
  2. `tests/test_dispatch_artifacts_l0.py:173` 失败断言改为**只比 key 集合**，不 repr 整个 `env`（消除 11 个明文凭据入日志）。
  3. 已落盘的 `test-all.log`（737KB，含明文）按 t2 建议处置：脱敏归档或删除。
- **涉及文件**：`scripts/run_tier.py:385-407`、`tests/test_dispatch_artifacts_l0.py:173`、`work/artifacts/f5ab16d2f5/t2/` 下的日志
- **预期收益**：本机 L0 从"必然红（rc=2）"回到"可判绿"，CI/本机口径一致；凭据不再进日志。改动量最小、收益最直接。
- **风险**：改断言的判定强度（从"整 dict 不含 TMPDIR"到"key 集合不含 TMPDIR"）——语义等价，但需确认 `seen["env"]` 的构造方式没把 key 改名。
- **回滚**：单个 commit revert；`run_tier.py` 的隔离清单只增不减。

### N6 零覆盖模块补测与准入闸门

- **改动点**：t1/t2 查出 3 个零覆盖模块：`api_dataset`（7 端点）、`api_magpie`（3 端点）、`refscout_render`（153 行）。各补一份最小用例（路由存在 + 401/403 行为 + 纯函数快照）；`scripts/run_tier.py` 增"新增模块必须有测试文件"的棘轮。
- **涉及文件**：新增 `tests/test_api_dataset_smoke.py` 等；`scripts/run_tier.py`
- **预期收益**：7+3 个端点是**有鉴权面的**（`/api/magpie/*` 实测 403），零覆盖等于鉴权回归无人看守。
- **风险**：补测本身可能暴露既有 bug → 会阻塞交付。→ 用例只测契约（状态码/字段存在），不测业务正确性，先建网再补洞。
- **回滚**：纯新增测试，`git revert` 即回。

---

## 4. 性能与执行效率层 P1–P9

> 全部量化目标来自 t5 §10（T1–T8），此处补实现细节与回滚。复测脚本：`work/artifacts/f5ab16d2f5/t5/f5ab16d2f5-t5-bench.py`。

### P1 并发上限 4 → 8（自适应，可回退）｜对应 T1

- **改动点**：`MAX_CONCURRENCY = 4`（`src/tasks_tiers.py:25`）改为 `int(os.getenv("TASK_MAX_CONCURRENCY", "0")) or _auto_concurrency()`；`_auto_concurrency()` 取 `min(8, max(4, nproc//2))`，再被 `MAX_TASKS=12` 兜住。
- **涉及文件**：`src/tasks_tiers.py:25-26`；`src/tasks_runner.py:1170`
- **预期收益**：12×600s 任务墙钟 **1800s → 900s（−50%）**；忙窗口 927ms → ≈460ms（t5 T1 判据：`busy_window_ms ≈ 450 ± 10%`）。
- **风险**：①内存——`/health` 实测 cgroup 2.98GB / children RSS 2.2GB，同时 8 个 adapter 子进程可能顶到内存上限；②`db.py` 单连接 + 单锁，并发翻倍会抬高锁等待。→ 上限 8 不放开；上线后观察 `cgroup_current_bytes` 与 `db` 锁等待，任一越线回 4。
- **回滚**：`TASK_MAX_CONCURRENCY=4`（无需改代码）。

### P2 完成即唤醒，取消空转尾巴｜对应 T2

- **改动点**：`_execute_run` 尾部 `await asyncio.sleep(_tiers.LOOP_SLEEP_S)`（`src/tasks_runner.py:1367`）改为 `asyncio.Event`：任务结算后 `event.set()`，主循环 `await asyncio.wait_for(event.wait(), timeout=LOOP_SLEEP_S)`；有活时 sleep 降到 0.25s。
- **涉及文件**：`src/tasks_runner.py:1170-1370`
- **预期收益**：单任务墙钟 **1.508s → ≤0.42s（−72%）**；`idle_tail_ms` 1206ms → <150ms（t5 判据）。
- **风险**：忘记 `event.clear()` 会变成忙轮询（CPU 打满）。→ 固定写法：`clear()` → 再查一遍状态 → 再 `wait()`；加一条"连续 N 次 tick 无状态变化"的计数器做断言。
- **回滚**：`TASK_WAKE_ON_DONE=0` 回纯 sleep。

### P3 上游产物按 deps 过滤｜对应 T3

- **改动点**：`_prepare_prompt`（`src/tasks_runner.py:461`）的 `SELECT task_id,output FROM tasks WHERE run_id=? AND status='success'`（`:465`）加 `AND task_id IN (deps)`，`deps` 为空直接跳过查询。
- **涉及文件**：`src/tasks_runner.py:461-480`
- **预期收益**：上游读字节 **81,520 → Σdeps×≤4000**，`deps=[]` 时为 **0**（t5 判据 `upstream_reads.chars == 0`）；同时把 O(N²) 的读放大砍掉。
- **风险**：**语义风险最高的一条**——原实现让任务看到"所有已成功任务"的产物，可能是有意的上下文冗余（提升质量）。改成只看 deps 会改变 prompt 内容。→ 灰度：先只记录"被过滤掉的字节数"不真过滤，跑 3 条真 run 比对产物质量，再切。
- **回滚**：`TASK_UPSTREAM_DEPS_ONLY=0`（默认 1）。

### P4 派发 SQL 合并：running 标记延后 + 回执同事务｜对应 T4

- **改动点**：当前每任务约 10.75 次 SQL，逐条 commit（t5 B4）。①`status='running'` 移到拿信号量之后（与 F1 同批）；②幂等回执与 running 标记合并成一个事务；③`recovery_note` 的无条件 UPDATE 加"内容变才写"条件。
- **涉及文件**：`src/tasks_runner.py:1262-1275`、`_run_task` 派发段、`claim_command`（`:1420-1450` 区域）
- **预期收益**：10.75 → **≤5 ops/任务**（t5 判据）；派发 tick 109 ops → ≤65。
- **风险**：`claim_command` 是 at-most-once 语义的唯一实现，**合事务时改坏会重复派发**（实测当前 0 重复，很宝贵）。→ 回执表逻辑**不动**，只合并它前后两条独立 UPDATE；加一条"12 任务 12 次 chat、零重复"的回归断言（t5 §11 已实测基线）。
- **回滚**：`TASK_TX_BATCH=0` 回逐条 commit。

### P5 tick 查询改窄列｜对应 T5

- **改动点**：`_execute_run` 每 tick 的 `SELECT * FROM tasks`（`src/tasks_runner.py:1175`）改为显式窄列清单（`task_id,status,deps,attempts,tier,model,started_at,last_progress_at,last_cpu_ticks,wake_count,dispatch_seq,action,prompt,goal,error,max_minutes`），大列 `output/judge_json/result_json` 只在需要时单查。
- **涉及文件**：`src/tasks_runner.py:1175` 及所有 `row["..."]` 读点
- **预期收益**：36,168 字节 → **<2,000 字节**；0.255ms → <0.05ms；1800s run 从 ≈43MB 读降到 ≈2.4MB。
- **风险**：漏列 → `KeyError` 在深层炸。→ 用 `row.get(k)` 兜底并先跑一遍全量 `tests/`；补一条"窄列清单 ⊇ 代码里所有 `row[...]` 键"的静态测试。
- **回滚**：保留 `_tick_rows_full()` 旧函数，`TASK_TICK_NARROW=0` 切回。

### P6 心跳批量写｜对应 T6

- **改动点**：同一 tick 内多任务的 `last_progress_at/last_cpu_ticks` 更新合并成 1 条 `UPDATE ... CASE`；当前每 tick 每任务 1–2 UPDATE + commit，1800s run 折合 4,800–9,600 次。
- **涉及文件**：`src/tasks_runner.py:1290-1300`
- **预期收益**：UPDATE 次数 → **≤1,200/run**（每 tick 1 条）；`execute_n` 下降 ≥60%（t5 判据）。
- **风险**：stall 检测精度。→ 只在**同一 tick 内**合并，不前移/延后采样；`HEARTBEAT_STALL_S=120` 远大于 tick 间隔，精度损失可忽略。
- **回滚**：`TASK_HB_BATCH=0`。

### P7 `chain_judge` 缓存落地｜对应 T7

- **改动点**：`classify_output(..., use_cache=True)`（`src/chain_judge.py:160-166`）当前 `use_cache` 是**空参数**，注释直说"不落缓存"。接到已有的 `src/judge_cache.py`，缓存键 `(sha256(output), prompt_version, model)`，TTL 7 天。
- **涉及文件**：`src/chain_judge.py:160-166,233`、`src/judge_cache.py`
- **预期收益**：同产物重复判定 **0 次 LLM 调用**；单次判定 1.5–3.7s，重试/复判场景直接省掉。
- **风险**：判错被固化。→ 键里含 `prompt_version`，改提示即失效；缓存**只用于** `classify`（有处置后果但判错不致命），不用于 `artifact_verify`/权限判定。
- **回滚**：`CHAIN_JUDGE_CACHE=0`。

### P8 流式输出（token 级）｜新增

- **改动点**：`llm.py` 只有 `TIMEOUT = aiohttp.ClientTimeout(total=240)`（`:257`）的整包请求，**无 `stream` 字样**；现有"流式"只是 `chat_tools_loop(on_step=...)` 的**步骤级**回调（工具调用/结果）。前端侧实测 **`static/hub/*.js` 里零个 `EventSource`**，即链路两端都没有 token 级推送。补 token 级：`llm.chat_stream()` 用 `aiohttp` 的 `resp.content.iter_any()` 解析 SSE，`main.py` 加一条 SSE 端点，聊天面板（在 `static/hub/04-terminal-ws.js`）渲染增量。
- **涉及文件**：`src/llm.py`、`src/main.py`、`static/hub/04-terminal-ws.js`（改后必须跑 `bash scripts/build_hubjs.sh` + `tests/test_hubjs_split.py` 逐字节闸门）
- **预期收益**：人感知首字延迟从"整包 240s 上限"降到首 token；t4 里三家框架都有、本仓唯一完全缺失的能力。
- **风险**：前端分片是 15 个文件拼 `static/hub.js`，有逐字节闸门；流式会牵动工具环（tool_use 块的增量拼装容易断）。→ **只对无工具的纯对话开流式**，工具环保持整包；成本最高的一条，排 W3。
- **回滚**：`HUB_STREAM_TOKENS=0`，前端回整包渲染。

### P9 三层超时口径统一 + 两个慢端点

- **改动点**
  1. 三层超时现状：任务档位超时（`_exec_timeout_s` `src/tasks_runner.py:202`）、sweeper 兜底（`:1513`，`budget+120`）、adapter 侧（档位超时 `+30`）。补一条**不变量测试**：`adapter > 档位 > 0` 且 `sweeper > adapter`，任一违反即红。
  2. 慢端点：`/api/github/repos` 冷调用 **13.26s**、`/api/catalog/verify` **4.37s**（t2）。前者加短 TTL 缓存 + 单飞（single-flight），后者改后台任务 + 只读上次结果。
- **涉及文件**：`src/tasks_runner.py:202,1513`、`src/githubprojects.py`、`src/api_catalog.py`
- **预期收益**：超时口径不再靠人肉记忆；两个端点从"必超时一次"变成秒回。
- **风险**：缓存让"刚加的仓库看不到"。→ TTL 30s + 手动刷新参数 `?refresh=1`；回滚给 `HUB_GH_CACHE=0`。
- **回滚**：`HUB_GH_CACHE=0`、`HUB_CATALOG_ASYNC=0`。

---

## 5. 优先级总表（按 收益/成本 降序）

| 序 | 编号 | 条目 | 层 | 收益 | 成本 | ROI | 优先级 | 一批能验的判据 |
|---|---|---|---|---|---|---|---|---|
| 1 | P1 | 并发 4→8 自适应 | 性能 | 5 | 1 | **5.0** | P0 | `busy_window_ms ≈ 450±10%` |
| 2 | P3 | 上游按 deps 过滤 | 性能 | 4 | 1 | **4.0** | P0 | `upstream_reads.chars == 0` |
| 3 | P5 | tick 窄列 | 性能 | 3 | 1 | **3.0** | P0 | `row_bytes_in_tick_select < 2000` |
| 4 | N5 | 测试隔离 + 凭据脱敏 | 功能 | 3 | 1 | **3.0** | P0 | L0 `rc=0`；日志无 key 值 |
| 5 | N1 | sweeper 真取消 | 功能 | 4 | 2 | **2.0** | P0 | 无 "failed 但进程在跑" |
| 6 | N2 | `/resume` 有界 | 功能 | 2 | 1 | **2.0** | P0 | 第 4 次 resume 返回 409 |
| 7 | P2 | 完成即唤醒 | 性能 | 4 | 2 | **2.0** | P0 | `idle_tail_ms < 150` |
| 8 | F2 | 重试决策合一 | 框架 | 3 | 2 | **1.5** | P1 | 两树决策并排比对一致 |
| 9 | F3 | 汇总合一 | 框架 | 3 | 2 | **1.5** | P1 | 两接口同 run 字段相等 |
| 10 | N3 | run 硬截止 | 功能 | 3 | 2 | **1.5** | P1 | 注入连续失败 → deadline 收敛 |
| 11 | F6 | 静默 except 记账 | 框架 | 2 | 2 | **1.0** | P1 | 降级事件可在 `/api/runlog` 查 |
| 12 | F7 | 配置自描述 | 框架 | 2 | 2 | **1.0** | P1 | 未知 env → `/health` 报警 |
| 13 | P4 | 派发 SQL 合并 | 性能 | 3 | 3 | **1.0** | P1 | `ops ≤ 5/任务`；零重复派发 |
| 14 | P6 | 心跳批量写 | 性能 | 3 | 3 | **1.0** | P1 | `execute_n` −60% |
| 15 | P7 | judge 缓存 | 性能 | 2 | 2 | **1.0** | P1 | 同输入 2 次 → chat.calls 不增 |
| 16 | P9 | 超时口径 + 慢端点 | 性能 | 2 | 2 | **1.0** | P1 | 不变量测试绿；两端点 <1s |
| 17 | F4 | 出站收敛 resilience | 框架 | 3 | 3 | **1.0** | P1 | `urlopen` 模块数棘轮只降 |
| 18 | N4 | span 树 | 功能 | 3 | 3 | **1.0** | P1 | `/api/runlog/spans` 出树 |
| 19 | F1 | 分层收敛（含 running 顺序） | 框架 | 3 | 4 | **0.75** | P2 | running 虚报 3.0× → ≤1.0× |
| 20 | P8 | token 级流式 | 性能 | 3 | 4 | **0.75** | P2 | 首 token 时延可测 |
| 21 | N6 | 零覆盖补测 | 功能 | 2 | 3 | **0.67** | P2 | 3 模块有 smoke 用例 |
| 22 | F5 | 领域收敛（增量） | 框架 | 2 | 5 | **0.40** | P3 | 新增模块进子包 |

**组合预期**（P1+P2+P3）：12×600s 任务 **1801.5s → ≈900s（−50%）**，DB 写量 **−60%**（t5 §10）。

---

## 6. 可执行改造清单（三波，可直接勾选施工）

> 施工铁律：改前备份 `cp f f.bak-$(date +%Y%m%d_%H%M%S)-<说明>`；禁 `sed -i`；改后 `bash scripts/run_tests.sh hermetic-clean`；
> 需要重启走 `bash scripts/hub-restart.sh --reason "..."`（`term_sessions>0` 会被拒）。

### W1（P0，预计 1 天，全部可独立上线）

- [ ] **N5-a** `scripts/run_tier.py:385-407` 隔离清单补 `MODELCFG_WRITER`、`TMPDIR/TEMP/TMP` → 验：`env MODELCFG_WRITER=magpie venv/bin/python -m pytest tests/test_modelcfg.py -q` 全绿
- [ ] **N5-b** `tests/test_dispatch_artifacts_l0.py:173` 断言改 key 集合比对 → 验：失败信息不含任何 value
- [ ] **P1** `src/tasks_tiers.py:25` → `TASK_MAX_CONCURRENCY` + `_auto_concurrency()`；验：`bench.py` 加 `(8, 0.1)` 复测 `busy_window_ms ≈ 450`
- [ ] **P3** `src/tasks_runner.py:465` 加 `AND task_id IN (deps)`（先灰度记字节）→ 验：`upstream_reads.chars == 0`
- [ ] **P5** `src/tasks_runner.py:1175` 窄列 + `TASK_TICK_NARROW` → 验：`row_bytes_in_tick_select < 2000`
- [ ] **P2** `src/tasks_runner.py:1367` 改 `Event` 唤醒 → 验：`idle_tail_ms < 150`
- [ ] **N2** `src/tasks.py:1229` 加 `MAX_WAKES` 检查 → 验：第 4 次 `/resume` 返回 409
- [ ] **N1** `src/tasks_runner.py:1494` 超时走 cancel+重试（**必须与 F1 的 running 顺序同批**）→ 验：人为造超时，进程确实退出

### W2（P1，预计 2–3 天）

- [ ] **F1** running 标记移到 `async with sem` 之后（`:1262/:1269` 对调）→ 验：running 数 ≤ 并发上限
- [ ] **F2** `src/tasks_tiers.py:435` 与 `:789` 合一，旧函数留 deprecated 薄封装
- [ ] **F3** 抽 `_summarize(rows)`，`src/tasks.py:917/:1034` 共用
- [ ] **F6** 静默点改 `_swallow()` + `log_profile_event`
- [ ] **F7** 新增 `src/config_schema.py` + `/health.config_unknown` + 静态一致性测试
- [ ] **N3** `RUN_HARD_DEADLINE_S=3600` → 验：注入连续失败，run 在 deadline 收敛
- [ ] **P4** running 标记与回执同事务（**不动 `claim_command` 逻辑**）→ 验：`ops ≤ 5`、零重复派发
- [ ] **P6** 心跳 `UPDATE ... CASE` 合并 → 验：`execute_n` −60%
- [ ] **P7** `chain_judge` 接 `judge_cache` → 验：同输入二次判定 LLM 调用为 0
- [ ] **P9** 超时三层不变量测试 + 两个慢端点缓存/异步化
- [ ] **N4** span 两级埋点 + `/api/runlog/spans`

### W3（P2/P3，按需推进）

- [ ] **F4** 出站收敛第一批（`githubprojects` / `remote_judge` / `refscout_collect`）+ `urlopen` 棘轮
- [ ] **P8** `llm.chat_stream()` + SSE 端点 + `04-terminal-ws.js` 增量渲染（需过 `test_hubjs_split.py` 逐字节闸门）
- [ ] **N6** 3 个零覆盖模块 smoke 用例 + 新模块测试棘轮
- [ ] **F5** 领域门面（只对新模块强制）

---

## 7. 不采纳项与理由（避免 t7 重复讨论）

| 项 | 结论 | 理由 |
|---|---|---|
| 拆分 `src/main.py`（原计划 A1） | **继续冻结** | 旧计划 `docs/2026-11-06-agenthub-optimization-plan.md` 已判：拆 main 的回归面（56 路由 + 中间件顺序 + `/health` 自证）远大于收益；本方案用 F7 从"配置侧"降低 main 的复杂度，不动物理结构。 |
| 引入 httpx / tenacity / pyyaml / opentelemetry | **不允许** | 零新增三方依赖是硬约束；t4 全部 6 类实践均已用 stdlib 给出等价落地（`resilience.py` 退避、`json` 配置、`logjson` span）。 |
| SQLite 换 Postgres / 加连接池 | **不采纳** | 单进程单连接是本仓刻意选择（`db.py` 单锁）；t5 实测 tick 读 0.255ms 不是瓶颈，P5/P6 已够。 |
| AutoGen 式 group chat | **不采纳** | t4：AutoGen 已归档（官方建议迁 MAF）；本仓 DAG 模型更适合可验收的协同。 |
| 全量 176 模块搬迁子包 | **降级为 F5 增量纪律** | 成本 5、收益 2，纯风险动作。 |
| 引入向量检索做 upstream 裁剪 | **不采纳** | P3 的 deps 过滤已把注入量降到 Σdeps×4000，加向量库违反零依赖且收益未证。 |

---

## 8. 与 t7 的交接（合并进 `docs/2026-11-06-agenthub-optimization-plan.md` 时）

1. **保留编号**：`F*/N*/P*` 直接作为最终计划的条目 ID，便于代码注释与 commit message 引用（如 `perf(P1): MAX_CONCURRENCY 自适应 #P1`）。
2. **保留五段式**：改动点 / 涉及文件 / 预期收益 / 风险 / 回滚——旧计划里 A5/C2/U1 等条目也是这个结构，可直接并列。
3. **判据必须回填 t5 的真实数值**（927ms/313ms、81,520 字、10.75 ops、36,168 字节），不要换成形容词。
4. **W1 可以立即开工**：7 条全部可独立上线、全部有 env 回滚、全部有复测命令。
5. **N1 与 F1 是耦合项**，最终计划里必须写成"同批上线"，否则拆开做会误杀排队任务。

---

## 9. 证据索引

| 结论 | 证据位置 |
|---|---|
| 模块清点、无 pyproject、9 条依赖 | `work/artifacts/f5ab16d2f5/t1/f5ab16d2f5-t1-agenthub-inventory.md` |
| 19 条测试红的成因、4439 tests、冷启动、慢端点、11 个明文凭据 | `work/artifacts/f5ab16d2f5/t2/f5ab16d2f5-t2-agenthub-runtime.md` §2/§3/§5 |
| sweeper 只改库、双实现、静默 except、三层超时 | `work/artifacts/f5ab16d2f5/t3/f5ab16d2f5-t3-orchestration-issues.md` |
| 6 类外部实践 + 10 条官方坑 | `work/artifacts/f5ab16d2f5/t4/f5ab16d2f5-t4-external-practices.md` |
| 并发/尾巴/读放大/SQL 计数/T1–T8 判据 | `work/artifacts/f5ab16d2f5/t5/f5ab16d2f5-t5-performance-bench.md` + `-bench-results.json` + `-bench.py` |
| 本文档引用的代码行 | 逐条 `sed -n` / `grep -n` 复核（v0.13.229 采集，v0.13.230 抽核 `tasks_tiers.py:25`、`tasks_runner.py:1170/1175/1262-1270`、`tasks.py:1229`、`chain_judge.py:160-166` 仍一致）：`tasks_tiers.py:24,25-26,39,72,102,108,194,435,789`；`tasks_runner.py:124,202,460-466,1170,1175,1262,1269,1290-1330,1367,1494-1519`；`tasks.py:917,1034,1229,1245`；`tasks_replan.py:187`；`llm.py:257,618,682`；`chain_judge.py:160-166,233`；出站口径：`src/` 内 `urlopen` **19 个模块**、引用 `resilience` **12 个**，交集 3 个 |
