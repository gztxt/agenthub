# AgentHub 评估与优化方案（终版）

> 本文件取代 `2026-11-06` 版（那一版是"落地结果表"，只有 6 条 PASS + 1 条冻结；旧文备份见
> `docs/2026-11-06-agenthub-optimization-plan.md.bak-20261130_152725-before-t7-rewrite`）。
> 汇总 run `f5ab16d2f5` 的 t1~t6 全部产物，并由 t7 在 2026-11-30 对每条代码锚点重新核对行号、对每项性能数字重新实跑。
>
> **证据约定**
> - `文件:行号` = 当前工作树代码（HEAD `2b67bae`，12 个脏文件；行号随时会漂，只作定位用）
> - `$ 命令` = 本轮 t7 实跑输出，原样摘录
> - `[tN]` = 上游产物，路径见 §7
> - `[URL]` = 外部官方文档
>
> **判定用词（全文一致）**
> | 标记 | 含义 |
> |---|---|
> | **[实测]** | 本轮跑过命令/打过接口，有输出 |
> | **[代码]** | 读了当前源码，行号可核 |
> | **[上游实测]** | 上游 t1~t6 跑过，本轮未复跑 |
> | **[未验证]** | 无证据，只是待查项 |
> | **[推测]** | 有间接依据但未证实，**不得当结论引用** |

---

## 0. 一句话结论

瓶颈不在架构，在三处调度层缺陷 + 一处安全面：

1. 调度循环固定空转：单任务墙钟 1.511s 里 1.207s 是 sleep 尾巴（79.9%）。**[实测]**
2. 并发闸硬编码 4，12 任务被迫排队：把并发放到 12 且 loop sleep 1.5→0.1，墙钟 1.514s → 0.426s（−71.9%）。**[实测]**
3. 上游读取没按依赖过滤：12 任务平铺 DAG 白读 41 行 / 83,558 字符，注入量为 0。**[实测]**
4. 测试断言失败时把**整份子进程环境**打进日志，含十余个凭据键名（值已确认是明文）。**[实测]**

---

## 1. 基线（本轮实跑，2026-11-30）

| 项 | 值 | 证据 |
|---|---|---|
| 版本 | `0.13.230` | `src/main.py:132` |
| Git | `2b67bae`，12 个脏文件 | `git rev-parse --short HEAD` / `git status --porcelain \| wc -l` |
| 后端模块 | `src/*.py` 137 个 / 59,360 行（扁平，无子包） | `ls src/*.py \| wc -l`、`cat src/*.py \| wc -l` |
| 路由模块 | `src/api_*.py` 11 个；`src/main.py` 1,810 行 / 43 处 `include_router` | `ls src/api_*.py \| wc -l`、`grep -c include_router src/main.py` |
| 在线 API 面 | OpenAPI 216 paths / 243 operations | `curl -s localhost:3102/openapi.json` |
| 第三方依赖 | 9 个固定版本，无 `pyproject.toml`/`package.json`（零新增依赖是硬约束） | `requirements.txt` |
| 测试 | `tests/test_*.py` 294 个 | `ls tests/test_*.py \| wc -l` |
| 前端 | `static/hub/` 15 个编号分片 + `hub.js` 装载器，无构建 | `find . -maxdepth 3 -name '*.js'` |
| 配置面 | `.env` 34 个键 vs 源码 250 个不同 `os.getenv` 键 | `grep -c '^[A-Z_]*=' .env`、`grep -rho 'os.getenv("[A-Z_]*"' src/*.py \| sort -u \| wc -l` |
| 服务状态 | `GET /health` → 200，6.9 ms | `curl -o /dev/null -w '%{http_code} %{time_total}'` |

**调度层默认参数（全部硬编码或半可调）**

| 参数 | 值 | 位置 | 可否用 env 调 |
|---|---|---|---|
| `TASK_TIMEOUT_S` | 600 | `src/tasks_tiers.py:24` | 可 |
| **`MAX_CONCURRENCY`** | **4** | **`src/tasks_tiers.py:25`** | **不可（硬编码）** |
| `MAX_TASKS` | 12 | `src/tasks_tiers.py:26` | 不可 |
| `LOOP_SLEEP_S` | 1.5 | `src/tasks_tiers.py:32` | 可（`TASK_LOOP_SLEEP_S`） |
| `TASK_HARD_TIMEOUT_S` | 1800 | `src/tasks_tiers.py:72` | 可 |
| `MAX_WAKES` | 3 | `src/tasks_tiers.py:194` | 可 |

---

## 2. 模块运行情况总表

分组依据 t2 的 35 路由模块清单 `[t2] §8`；本表只保留可判定项，逐行给证据。

### 2.1 运行时（在线实测）

| 模块 | 现状 | 判定 | 证据 |
|---|---|---|---|
| HTTP 服务（uvicorn 双栈 `::`:3102） | `/health` 200 / 6.9 ms，`db_ok:true` | **[实测]** 正常 | `curl localhost:3102/health` |
| 任务 API | `/api/tasks/runs`、`/api/tasks/overview`、`/api/tasks/pool`、`/api/tasks/{run_id}/resume`、`/replan` 均在 OpenAPI 内并返回 200 | **[实测]** 正常 | OpenAPI 216 paths；`curl -o /dev/null -w '%{http_code}'` |
| 技能检索 | `/api/skill/relevant?q=test` → 200 | **[实测]** 正常 | 同上 |
| Agent 目录 | `/api/agents` 及 5 个子路径在 OpenAPI 内 | **[实测]** 正常 | OpenAPI 路径枚举 |
| 内存分层 M1/M2/M3 | `/api/memory`、`/api/memory/l1`、`/api/memory/context`、`/api/memory/archive` 已注册 | **[实测]** 路由存在 | OpenAPI 路径枚举；语义分层 **[未验证]** |
| 模型配置 | `/api/settings/model/{apply,preview,undo,verify,verify-live}` 已注册 | **[实测]** 路由存在 | OpenAPI 路径枚举 |
| 监控 | `/api/monitor/model-calls`、`/api/vitals` 存在；**无 `/metrics`**，无 Prometheus 出口 | **[实测]** 缺 OTel/Prom 标准出口 | 探 `/metrics` → 404 |
| MCP 出口 | 启动日志 `Hub MCP 出口：29 个工具` | **[实测]** 正常 | 进程启动日志 |
| 协同（collab） | 无 `/api/collab/*` 路径；协同任务走 `/api/tasks/*` | **[实测]** 无独立前缀 | OpenAPI 无 `collab` 命中 |
| 认证 | 无凭据 GET `/api/tasks/runs` 返回 200（本机回环） | **[实测]** 观察项，**未判定为缺陷** | 探针；设计意图 **[未验证]** |

### 2.2 代码面（读码确证）

| 模块 | 现状 | 判定 | 证据 |
|---|---|---|---|
| 任务调度器 | tick 轮询，`LOOP_SLEEP_S=1.5` 固定休眠 | **[代码]** | `src/tasks_runner.py:1367` |
| 并发闸 | 每个 run 一个 `asyncio.Semaphore(4)`，**无进程级总闸** | **[代码]** 缺陷 | `src/tasks_runner.py:1170` |
| 上游注入 | `SELECT ... WHERE run_id=? AND status='success'`，**无 `task_id IN (deps)`** | **[代码]** 缺陷 | `src/tasks_runner.py:465` |
| tick 读表 | `SELECT *` 全行（含 `output`/`judge_json`），单次 36,168 B | **[实测]** 缺陷 | `src/tasks_runner.py:1175`；bench `row_bytes_in_tick_select=36168` |
| 超时兜底 sweeper | 30s 一轮，标 `failed/超时兜底`；**不 cancel 子进程、不触发重试** | **[代码]** 缺陷 | `src/tasks_runner.py:1494`、`:1517` |
| runner 自愈 | 2026-11-30 新增：死 runner 自动续跑 | **[代码]** 已修 | `src/tasks_runner.py:1523` 注释与紧随逻辑 |
| 重试决策 | 两套并存：`reassign_for_retry` 与 `_schedule_exec_retry` | **[代码]** 缺陷 | `src/tasks_tiers.py:435`、`:789` |
| 人工续命 | `requeue_waiting` 不查 `MAX_WAKES`，可无限 `/resume` | **[代码]** 缺陷 | `src/tasks.py:1229` |
| 静默吞异常 | 任务链 5 个模块共 76 处 `except Exception` | **[实测]** 风险 | `grep -c 'except Exception'`：tasks.py 12 / tasks_runner.py 35 / tasks_tiers.py 14 / tasks_dag.py 12 / tasks_replan.py 3 |
| 出网方式 | 19 个模块直接用 `urllib.urlopen`，无统一超时/重试封装 | **[实测]** 缺陷面 | `grep -rl urlopen src \| wc -l` = 19 |
| venv 脚本 | 18 个 `venv/bin/*` 的 shebang 指向已改名的 `agent-hub/` 旧路径 | **[实测]** 缺陷 | `grep -l 'agent-hub/' venv/bin/* \| wc -l` = 18 `[t2] §9` |
| 测试隔离 | `scripts/run_tier.py:376-401` 只钉 `MEMINDEX_DB`，**不剥 TMPDIR/TEMP/TMP、不剥 MODELCFG_WRITER** | **[代码]** 缺陷 | `scripts/run_tier.py:387` |
| 断言泄密 | 失败消息把整份 env 当断言参数打印 | **[实测]** 安全面 | `tests/test_dispatch_artifacts_l0.py:173-174` |
| 环境分隔 | `MODELCFG_WRITER` 已进白名单并优先于 `.env` | **[代码]** 已修 | `src/config.py:31`、`:66` |

### 2.3 本轮实跑的两个红灯（原始输出）

```
$ MODELCFG_WRITER=magpie ./venv/bin/python -m pytest tests/test_modelcfg.py -q
18 failed, 113 passed, 3 skipped in 19.69s

$ TMPDIR=/fs/1000/ftp/技术文档/agenthub/work/tmp ./venv/bin/python -m pytest tests/test_dispatch_artifacts_l0.py -q
1 failed, 12 passed in 0.36s
FAILED tests/test_dispatch_artifacts_l0.py::TestAdapterWiring::test_plain_chat_env_untouched
AssertionError: 'TMPDIR' unexpectedly found in {...}
```

第二条的 `{...}` 是**完整子进程环境**，实测含 11 个以上凭据键（`ANTHROPIC_API_KEY`、`OPENAI_API_KEY`、
`MANAGER_LLM_API_KEY`、`OPENROUTER_API_KEY`、`PARALLEL_API_KEY`、`WIGOLO_LLM_API_KEY`、`HUB_GATEWAY_TOKEN`、
`TERM_TOKEN`、`HUB_SUPERADMIN_PW`、`HUB_PASSCODE`、`CLAUDE_CODE_MESSAGING_TOKEN`），值为明文。
**本文件不复制任何值**；`[t2] §9/§11` 已记录同类泄漏出现在 `logs/test-all.log` 与 `f5ab16d2f5-t2-l0-hermetic.log`，**勿外传**。

---

## 3. 分层优化改造清单与优先级

ROI = 收益 ÷ 成本（各 1~5 分，分越高越该先做）。"证据"列给的是当前代码的实测缺陷点。

### L1 正确性与安全（先做，4 项）

| 编号 | 改动点 | 证据 | 收益 | 成本 | ROI |
|---|---|---|---|---|---|
| **N1** | 测试隔离补全 + 断言脱敏：`scripts/run_tier.py` 隔离块增 `TMPDIR/TEMP/TMP/MODELCFG_WRITER` 存-清-还；`tests/test_dispatch_artifacts_l0.py:173` 改成只断言键集合，值先脱敏 | §2.3 两条红灯；`run_tier.py:387` | 5 | 1 | **5.0** |
| **N2** | sweeper 兜底补齐：`sweep_stale_tasks` 在标 failed 前先 `_kill_group` + 记 `cancel_reason`，并走 `_schedule_exec_retry` | `tasks_runner.py:1494`、`:1517` | 4 | 2 | 2.0 |
| **N3** | `/resume` 加 `MAX_WAKES` 上限：`requeue_waiting` 增加 `wake_count < MAX_WAKES` 条件并返回实际续命条数 | `tasks.py:1229`；`tasks_tiers.py:194` | 3 | 1 | 3.0 |
| **N4** | 重试双实现合一：`reassign_for_retry` 与 `_schedule_exec_retry` 抽成单一决策函数，两边只传上下文 | `tasks_tiers.py:435`、`:789` | 4 | 3 | 1.3 |

### L2 性能与调度效率（接着做，5 项）

| 编号 | 改动点 | 证据 | 收益 | 成本 | ROI |
|---|---|---|---|---|---|
| **P1** | `MAX_CONCURRENCY` 改 env 可调（默认仍 4），并在 runner 层加进程级总闸 | `tasks_tiers.py:25`；bench 12 并发 → 墙钟 −71.9% | 5 | 1 | **5.0** |
| **P2** | 上游查询加依赖过滤：`... AND task_id IN (?,?,...)`，无依赖时直接跳过查询 | `tasks_runner.py:465`；bench 白读 83,558 字符 | 5 | 1 | **5.0** |
| **P3** | tick 读表收窄：只取调度需要的列（`task_id,status,deps,exec_id,started_at` 等），`output`/`judge_json` 按需单查 | `tasks_runner.py:1175`；36,168 B/次 | 4 | 2 | 2.0 |
| **P4** | 自适应轮询：有 running 任务时 sleep 降到 0.1~0.2s，全 idle 时回升 1.5s（等价"事件驱动 + 退避"） | `tasks_runner.py:1367`；单任务 idle_tail 1,207 ms（79.9%）`[实测]` | 5 | 2 | 2.5 |
| **P5** | 派发开销压缩：单任务派发 10.83 次 DB 操作 → 目标 ≤5（合并预算查询/`isfile` 探测，各 12 次/run） | bench `per_task_dispatch.total_ops=10.83`、`budget_queries=12`、`brief_isfile_probes=12` | 3 | 3 | 1.0 |

**本轮 bench 复跑（12 任务、纯调度开销，chat_sleep 0.3s）**

| 配置 | 墙钟 | busy_window | idle_tail | 有效并行度 | 上游白读 |
|---|---|---|---|---|---|
| conc=4, loop=1.5（**默认**） | 1.514 s | 932.5 ms | 581.6 ms | 3.96 | 12 次 / 41 行 / **83,558 字符** |
| conc=12, loop=0.1 | **0.426 s** | 319.2 ms | 106.7 ms | 11.9 | 0 字符 |
| 单任务 conc=4, loop=1.5 | 1.511 s | 303.8 ms | **1,207.1 ms** | 1.0 | — |

单点耗时（micro）：`tick_select` 0.253 ms / 36,168 B；`upstream_select` 0.022 ms；`proc_stat_read` 10.8 µs。
**结论**：固定 1.5s 轮询把单任务的有效执行占比压到 20%；平铺 DAG 的上游查询是纯浪费。两点都能用不到 20 行改动拿掉。

### L3 可观测性与功能补齐（4 项）

| 编号 | 改动点 | 证据 / 依据 | 收益 | 成本 | ROI |
|---|---|---|---|---|---|
| **F1** | 自建五层 span（run→task→attempt→llm_call→tool_call）落在 SQLite，复用现有表；**零新依赖** | `[t4]` OpenAI Agents SDK tracing 分层 `[URL https://openai.github.io/openai-agents-python/tracing/]` | 4 | 3 | 1.3 |
| **F2** | 全局用量聚合：按 run 汇总 token/耗时/失败率，对齐 `UsageMetrics` 口径 | `[t4]` CrewAI UsageMetrics `[URL https://docs.crewai.com/]` | 3 | 2 | 1.5 |
| **F3** | `/metrics` 文本出口（Prometheus exposition 格式，手写 60 行即可，不引 prometheus_client） | §2.1 实测 `/metrics` 404 | 3 | 2 | 1.5 |
| **F4** | 补 `.env.example`（34 键全部列出，值留空） | `[t2] §9`；`.env` 实测 34 键 vs 源码 250 键 | 2 | 1 | 2.0 |

### L4 结构与技术债（4 项）

| 编号 | 改动点 | 证据 | 收益 | 成本 | ROI |
|---|---|---|---|---|---|
| **S1** | 修 venv 18 个脚本 shebang（指向旧目录名），或直接重建 venv | `grep -l 'agent-hub/' venv/bin/* \| wc -l` = 18 `[实测]` | 3 | 1 | 3.0 |
| **S2** | 出网收口：19 个 `urlopen` 归到单一 `http_client`（带超时/重试/超时分级），不引 httpx | `grep -rl urlopen src \| wc -l` = 19 `[实测]` | 4 | 4 | 1.0 |
| **S3** | 静默异常分级：76 处 `except Exception` 里，超时/取消类必须 `raise` 或记 warning，其余保留但加计数 | `grep -c 'except Exception'` `[实测]` | 3 | 3 | 1.0 |
| **S4** | 拆 `main.py` 1,810 行 —— **维持冻结**（2026-11-06 版结论：33 路由已在 `api_*.py`，净收益 0） | `wc -l src/main.py`；`docs/../.bak-...before-t7-rewrite` §A1 | 1 | 4 | 0.3 |

### 不采纳（附理由）

| 项 | 理由 |
|---|---|
| 引入 LangGraph / CrewAI / OTel SDK | 违反"零新增第三方依赖"硬约束；三者可借鉴的机制（波次推进、事件流、span 分层）均可用现有 asyncio + SQLite 手写 `[t4]` |
| AutoGen 作为参考基线 | 上游已归档（successor: Microsoft Agent Framework），不作为最佳实践来源 `[t4]` |
| 换掉 SQLite 状态机 | 单机单进程场景无收益；bench 显示 SQL 只占墙钟 1.3%，瓶颈在调度节奏不在存储 `[实测]` |
| 拆 `main.py` | 见 S4 |

---

## 4. 可立即执行的前 3 项改动

三项都不引新依赖、不改对外接口、单文件可回滚。总耗时约 **45 分钟**（含跑测试）。

### E1 — 测试隔离补全 + 断言脱敏（ROI 5.0，约 20 分钟）

**为什么先做**：这是唯一一条"活的安全面"——任何人跑一次 hermetic 测试失败，整份凭据就落进 CI 日志。§2.3 已复现。

**改动点**
1. `scripts/run_tier.py:376-401` 隔离块里，把 `TMPDIR`、`TEMP`、`TMP`、`MODELCFG_WRITER` 一并纳入 save→清空→restore（照现有 `saved_memdb` 写法，`:376` 与 `:474` 是一对）。
2. `tests/test_dispatch_artifacts_l0.py:173-174` 断言前把 env 脱敏：只断言键集合，失败消息里不出现任何值。
3. 生产侧不改（`src/config.py:31` 白名单已正确）。

**执行**
```bash
cd /fs/1000/ftp/技术文档/agenthub
cp scripts/run_tier.py scripts/run_tier.py.bak-$(date +%Y%m%d_%H%M%S)-env-isolation
cp tests/test_dispatch_artifacts_l0.py tests/test_dispatch_artifacts_l0.py.bak-$(date +%Y%m%d_%H%M%S)-redact
# …用 Edit 精确改两处，禁止 sed -i…
```

**验收**
```bash
./venv/bin/python -m pytest tests/test_dispatch_artifacts_l0.py -q          # 期望 13 passed
MODELCFG_WRITER=magpie ./venv/bin/python -m pytest tests/test_modelcfg.py -q # 期望 0 failed
bash scripts/run_tests.sh hermetic 2>&1 | tail -20                          # 期望全绿、输出无凭据键
```

**风险**：隔离过严可能让依赖真实 `TMPDIR` 的用例变红 → 用 `hermetic` 档先跑一遍确认。
**回滚**：`mv` 两个 `.bak-*` 回原名。

---

### E2 — 上游查询加依赖过滤（ROI 5.0，约 10 分钟）

**为什么先做**：一行 SQL，正确性 + 性能双收益，且是 t5 的验收硬指标（`upstream_reads.chars == 0`）。

**改动点**：`src/tasks_runner.py:465`
当前：`SELECT task_id,output FROM tasks WHERE run_id=? AND status='success'`
改为：先取本任务 `deps`，再 `... AND task_id IN (占位符列表)`；`deps` 为空时**直接跳过查询**（当前是空读一次全表）。

**执行**
```bash
cp src/tasks_runner.py src/tasks_runner.py.bak-$(date +%Y%m%d_%H%M%S)-upstream-deps-filter
# Edit src/tasks_runner.py:465 附近
```

**验收**
```bash
cd work/artifacts/f5ab16d2f5/t7
/fs/1000/ftp/技术文档/agenthub/venv/bin/python f5ab16d2f5-t7-bench.py 2>&1 | \
  ./venv/bin/python -c "import sys,json; [print(json.loads(l).get('upstream_reads')) for l in sys.stdin if l.startswith('{')]"
# 期望：平铺 DAG 的 chars == 0；有依赖的 DAG 只读到直接上游
./venv/bin/python -m pytest tests/ -q -k "upstream or inject or dag" | tail -5
```

**风险**：漏掉间接依赖（transitive）会导致任务拿到空上游 → 用 t5 的 `test_dag` 类用例覆盖；若任务依赖里存的是 "waiting" 状态上游，过滤后行为与现在等价。
**回滚**：`mv src/tasks_runner.py.bak-* src/tasks_runner.py`。

---

### E3 — 并发闸与轮询节奏 env 化（ROI 5.0，约 15 分钟）

**为什么第三**：收益最大（−71.9% 墙钟），但需要重启服务才生效，且要观察真实负载下的内存/速率，所以排在两个纯代码项之后。

**改动点**
1. `src/tasks_tiers.py:25` → `MAX_CONCURRENCY = int(os.getenv("TASK_MAX_CONCURRENCY", "4"))`（默认不变，向后兼容）。
2. `src/tasks_runner.py:1367` 的 `sleep(LOOP_SLEEP_S)` 改为条件休眠：本轮有 running 任务时用 `min(LOOP_SLEEP_S, 0.2)`，全 idle 时用 `LOOP_SLEEP_S`。
3. `src/tasks_runner.py:1170` 的 per-run 信号量之外，加进程级 `asyncio.Semaphore` 总闸（阈值取 `MAX_CONCURRENCY * 2`），防止多 run 叠加打爆。

**执行**
```bash
cp src/tasks_tiers.py src/tasks_tiers.py.bak-$(date +%Y%m%d_%H%M%S)-conc-env
cp src/tasks_runner.py src/tasks_runner.py.bak-$(date +%Y%m%d_%H%M%S)-adaptive-poll
```

**验收**
```bash
# 1) 不开服务，先看纯调度收益（bench 自带 --concurrency）
cd work/artifacts/f5ab16d2f5/t7 && /fs/1000/ftp/技术文档/agenthub/venv/bin/python f5ab16d2f5-t7-bench.py 2>&1 | grep -o '"wall_s": [0-9.]*'
# 期望：conc=12 且 loop=0.1 那两组 wall_s < 0.6
# 2) 重启服务（term_sessions 必须为 0）
curl -s localhost:3102/health | grep -o '"term_sessions":[0-9]*'
bash scripts/hub-restart.sh --reason "E3 并发闸 env 化 + 自适应轮询"
# 3) 起一个真实多任务 run，观察 /api/tasks/overview 的并发与墙钟
```

**风险**：并发 12 时若下游模型 API 有速率限制会 429 → 总闸保持在 `MAX_CONCURRENCY*2` 内，且 `MAX_MODEL_FALLBACK=2` 已有兜底 `[代码] src/tasks_tiers.py`。
**回滚**：`mv` 两个 `.bak-*` 回原名并 `hub-restart.sh --reason "回滚 E3"`。

---

## 5. 未验证清单（不得当结论引用）

| 项 | 缺什么 |
|---|---|
| M1/M2/M3 记忆分层的实际命中率与召回质量 | 只确认路由存在，未跑检索质量的定量评估 |
| 无凭据访问 `/api/tasks/runs` 返回 200 是否为设计意图 | 未读认证中间件判定策略 |
| 35 个路由模块中约 24 个的**业务**正确性 | t2 只覆盖了模块存活与代表性路径，未逐模块跑功能用例 `[t2] §10` |
| 并发提到 12 后的真实内存峰值与模型 API 速率表现 | bench 是桩执行器，不含真实 LLM 延迟 |
| `MAX_TASKS=12` 是否适合真实工作负载 | 无真实 run 的分位数数据 |
| 前端 15 分片的交互正确性 | 未做浏览器端回归 |
| 外部实践（波次调度/reducer 合并）在本仓的净收益 | 仅做了机制对照，未实现原型 `[t4]` |

---

## 6. 2026-11-06 版既有结论的处置

旧版是"落地结果表"，其 PASS 项本轮不重做，保留如下（来源：旧文全文，备份时间 2026-11-30 15:27）：

| 旧编号 | 结论 | 本轮处置 |
|---|---|---|
| A5 | 原子写 PASS | 保留 |
| C2 | `.bak` 归档 PASS（140 文件 / 31 MB，仓库 394→254） | 保留 |
| U1 | 767 行 pin PASS | 保留 |
| U2 | 终端重连 PASS | 保留 |
| B2 | bundle 单源 PASS | 保留 |
| — | 全量回归 3894 用例 OK | 保留（本轮未复跑全量） |
| A1 | 拆 `main.py` 已冻结 | 维持冻结，见 S4 |
| — | 死模型 `alibaba/deepseek-v4-pro` 由用户裁定跳过 | 保留 |

**新增于本版**：N1/N3/P1/P2/P3/P4/S1 全部为本轮新识别，旧版未涉及。

---

## 7. 证据索引

**上游产物**（均在 `/fs/1000/ftp/技术文档/agenthub/work/artifacts/f5ab16d2f5/`）

| 代号 | 文件 |
|---|---|
| `[t1]` | `t1/f5ab16d2f5-t1-agenthub-inventory.md`（396 行，12 域模块清单） |
| `[t2]` | `t2/f5ab16d2f5-t2-agenthub-runtime.md`（507 行，§8 模块状态表 / §9 缺陷 / §10 未验证 / §11 证据文件） |
| `[t3]` | `t3/f5ab16d2f5-t3-orchestration-issues.md`（138 行，Top-5 编排缺陷 + 路径映射勘误） |
| `[t4]` | `t4/f5ab16d2f5-t4-external-practices.md`（10 条引用，8 份一手官方文档） |
| `[t5]` | `t5/f5ab16d2f5-t5-performance-bench.md` + `f5ab16d2f5-t5-bench-results.json` + `f5ab16d2f5-t5-bench.py` |
| `[t6]` | `t6/f5ab16d2f5-t6-optimization-draft.md`（369 行，ROI 表 + 三波执行清单） |
| `[t7]` | 本文件 + `f5ab16d2f5-t7-bench.py` + `f5ab16d2f5-t5-bench-results.json`（本轮复跑输出） |

**外部文档**（`[t4]` 引用，均为官方一手来源）

- LangGraph 调度与持久化：`https://langchain-ai.github.io/langgraph/concepts/low_level/`
- CrewAI Flows / UsageMetrics：`https://docs.crewai.com/`
- OpenAI Agents SDK tracing（五层 span）：`https://openai.github.io/openai-agents-python/tracing/`
- OpenTelemetry GenAI 语义约定：`https://opentelemetry.io/docs/specs/semconv/gen-ai/`

**本轮执行的命令清单（可复现）**

```bash
git rev-parse --short HEAD && git status --porcelain | wc -l
ls src/*.py | wc -l && cat src/*.py | wc -l && wc -l < src/main.py
curl -s localhost:3102/openapi.json | ./venv/bin/python -c "import json,sys;d=json.load(sys.stdin);print(len(d['paths']))"
curl -s -o /dev/null -w '%{http_code} %{time_total}\n' localhost:3102/health
grep -rn 'MAX_CONCURRENCY\|LOOP_SLEEP_S' src/tasks_tiers.py
grep -n "AND status='success'" src/tasks_runner.py
grep -n 'SELECT \* FROM tasks WHERE run_id' src/tasks_runner.py
grep -n 'def requeue_waiting' src/tasks.py
grep -c 'except Exception' src/tasks*.py
grep -rl urlopen src | wc -l
grep -l 'agent-hub/' venv/bin/* | wc -l
./venv/bin/python work/artifacts/f5ab16d2f5/t7/f5ab16d2f5-t7-bench.py
```
