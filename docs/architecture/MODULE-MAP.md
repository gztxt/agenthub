# MODULE-MAP — `src/` 模块职责地图

> 生成时间：2026-12-20。基线分支 `iteration/20261220`，HEAD `ad9225b`（详见 `CODEBASE-INVENTORY.md` §1）。
> 本篇把 `src/` 下**全部 182 个 `.py` 文件**归类；其中顶层 143 个按职责分 A–K 十一组，
> 子包 `adapters/`（5）、`catalog/`（16）、`vendor/`（18）单列。每行「职责」取自源码模块 docstring 首行，
> 不是人工转述——重跑下方命令可逐字复核。

## 1. 一句话结论

- 顶层 143 个模块、68,399 行，归为 11 组；最大的三组是 H（MCP/互调/借鉴/项目，11,526 行）、
  E（任务引擎，10,089 行）、D（模型配置/用量，8,404 行），合计占顶层 44%。
- 全部 182 个 `.py` 合计 74,932 行（`adapters/` 1,356 + `catalog/` 3,113 + `vendor/` 2,064 + 顶层 68,399）。
- 循环依赖：顶层 import 期仅 1 组（`memory` ↔ `memory_archive`）；含函数内懒加载共 4 组 31 个模块，
  最大一组 22 个（记忆/模型配置/技能/refscout），详见 `CODEBASE-INVENTORY.md` §5。

## 2. 分组总览（顶层 143 / 68,399 行）

| 组 | 主题 | 模块数 | 行数 | 占比 |
|---|---|---:|---:|---:|
| A | 核心入口与基础层 | 18 | 5,623 | 8.2% |
| B | 鉴权 / 审批 / 安全边界 | 18 | 6,190 | 9.0% |
| C | Agent 发现 / 画像 / 健康 | 11 | 4,959 | 7.3% |
| D | 模型配置 / 用量 / 判定 | 21 | 8,404 | 12.3% |
| E | 任务引擎 | 11 | 10,089 | 14.7% |
| F | 记忆中心与检索联邦 | 6 | 4,477 | 6.5% |
| G | 技能体系 | 9 | 6,022 | 8.8% |
| H | MCP / 互调 / 借鉴 / 参考情报 / 项目 | 20 | 11,526 | 16.9% |
| I | 会话 / 终端 / 事件流 | 12 | 5,215 | 7.6% |
| J | 资产 / 编目 / 数据集 / 设置 | 10 | 3,462 | 5.1% |
| K | 领域路由 / 资源 / 日志 | 7 | 2,432 | 3.6% |
| | **合计** | **143** | **68,399** | **100%** |

## 3. 体量 Top 10（拆分候选，非当下动作）

| 模块 | 行数 | 说明 |
|---|---:|---|
| `tasks_runner.py` | 2452 | 调度循环 + 单任务执行 + 验证结算 + 僵死兜底，四件事一文件 |
| `skill.py` | 2265 | `/api/skill/*` 门面，读写同一文件 |
| `main.py` | 2196 | 入口 + 中间件装配 + 仍留在本文件的少量路由 |
| `modelcfg_writers.py` | 1843 | 各 agent 的模型读写器（从 modelcfg.py 拆出后仍最大） |
| `tasks_dag.py` | 1825 | 拆解 + DAG 校验 + 合成 + 成本闸门 + 路由 |
| `borrow.py` | 1769 | 借鉴台 |
| `sessions_store.py` | 1691 | 会话仓库适配层 |
| `term.py` | 1572 | Web 终端 pty + WS |
| `tasks.py` | 1548 | 任务状态机门面（已拆出 tiers/runner/dag/replan 四件） |
| `embed_proxy.py` | 1410 | 第三方 Web UI 注入代理 |

## 4. 分组明细（A–K）

> 行数 = `wc -l`；职责 = `ast` 解析模块 docstring 首行（无 docstring 记为空）。包内子模块不重复计入。

### A 核心入口与基础层（18 个 / 5623 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `__init__.py` | 2 | Agent Hub - 本机多 Agent 统一管理中心 |
| `main.py` | 2196 | Agent Hub - 主入口（Agent_Manager 融合版 v0.3.0） |
| `config.py` | 184 | 配置管理 |
| `appstate.py` | 13 | 应用级共享状态（C2：组装与领域路由分离后的唯一可变状态载体）。 |
| `db.py` | 548 | SQLite 数据层（借鉴 Agent_Manager telemetry_store 的账本先行设计） |
| `datastore.py` | 357 | 统一读取层：五个数据域的**单一入口** + 物理落点的显式声明 |
| `ports.py` | 115 | 端口管理器（Agent_Manager ports.rs 的 Linux /proc 移植版） |
| `registry.py` | 101 | 适配器注册表：agent_id -> adapter 实例（Phase 2：补齐 claude/jcode 直连） |
| `meta.py` | 52 | 协议能力协商（P4 批次，借鉴 t3code 工程思维）。 |
| `logjson.py` | 196 | JSON 行日志（v0.13.185）。 |
| `staticguard.py` | 267 | 静态资源服务模块（判据 + 组装 + 发射；纯核心零框架依赖）。 |
| `retention.py` | 161 | 保留期清理：把「只增不减」的表变成有界的（PT-20261024-08 批次 B3/B4）。 |
| `selfattest.py` | 414 | 自证层（P0-2）：让 /health 能回答「此刻跑的是哪一份代码」。 |
| `healthx.py` | 212 | /health 的**纯函数**辅助层：把"画像最近检测时间"这类派生量从 main.py 里抽出来。 |
| `csp.py` | 140 | CSP / 安全响应头（v0.13.185）。 |
| `gwprobe.py` | 220 | 上游网关（magpie :3425，旧 CCR 已退役）连通性 + **模型注册清单**的缓存式体检，给 /health 用。 |
| `gwurl.py` | 63 | 网关 URL 归一（2026-11-27 互调修复）。 |
| `jsonspan.py` | 382 | JSON 的**定点编辑**：只改目标 key 的字符区间，绝不整文件重新序列化。 |

### B 鉴权 / 审批 / 安全边界（18 个 / 6190 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `writeauth.py` | 447 | 写端点鉴权闸门（v0.13.6 / P1-7 扩展）。 |
| `authz.py` | 481 | 端点 → scope 声明表（P0-1：只声明，不执行）。 |
| `users.py` | 770 | 用户与按功能授权模块（v0.13.x，2026-11-07 用户裁定新增）。 |
| `approvals.py` | 550 | 审批三态（P1-2，手册 A12）：ALLOW / DENY / **ASK** + Preview–Approve–Commit–Verify。 |
| `boundary.py` | 283 | 纳管边界的四维分级（P0-5；对标 AI Agent Handbook C12「强制边界 vs 观测边界」）。 |
| `outbound.py` | 103 | 出站地址准入（P2 C5；手册 C5：「**出站默认拒绝**，封禁云元数据端点与内网保留段」）。 |
| `mask.py` | 125 | 出站可逆脱敏：把密钥换成占位符出门，回包再把真值填回去（v0.13.181）。 |
| `resilience.py` | 601 | 出站调用韧性层：退避重试（单次调用层）+ 熔断（跨调用层）。 |
| `admission.py` | 461 | 外部资产准入六阶段（P2 C7）：把「下载了就能用」改成「检查过才进得来」。 |
| `actionplane.py` | 512 | 统一 Action Plane（P2 A10；手册：行动归一为 Action Request/Result + 生命周期）。 |
| `release.py` | 286 | Agent Release manifest（P2 A1）：把「这个 agent 现在是什么」聚成一个**带 hash 的发布单元**。 |
| `execsem.py` | 192 | 统一执行语义枚举（P2 C3；手册 C3：「统一 Agent 执行语义枚举作跨框架**公共词表**」）。 |
| `evidence.py` | 213 | 证据分层与研判原语（P0-4）：把 PASS/FAIL 二元升级为「不可判定」一等公民。 |
| `ctxmanifest.py` | 124 | Context Manifest（P1-1，手册 A7 / C9）—— 一次上下文装配的**可回放清单**。 |
| `traceview.py` | 202 | 端到端 Trace 因果链（P2 A11）：把分散在三张表里的事件沿**同一个 `trace_id`** 聚成一条链。 |
| `tooldesc.py` | 239 | 工具描述质量（P2 C17；手册 C17：「工具瓶颈不在数量而在**描述质量**： |
| `artifact_verify.py` | 227 | 产物落地校验（2026-11-28，用户令 A：治「说做完了但其实没做」的假绿）。 |
| `dispatch_artifacts.py` | 374 | 派发产物落点守卫（PT-20261127-02 → v0.13.223）。 |

### C Agent 发现 / 画像 / 健康（11 个 / 4959 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `agentscan.py` | 573 | 安装态扫描：从文件系统枚举「刚装上的编码 Agent」，登记成可出卡片的条目。 |
| `capabilities.py` | 387 | Agent 能力矩阵：**终端 / 原生界面 / 模型设置** 三件套的唯一真相源（v0.13.156）。 |
| `discovery.py` | 359 | Agent 发现（画像驱动版：按本机实际运行检测，非端口判定） |
| `profiles.py` | 1267 | 实体画像注册表（P1：按本机实际运行情况判定，端口只作端点发现不作存在性判据） |
| `vitals.py` | 910 | 可用心跳 vitals —— 「which 到了」≠「能用」（2026-09-21 判定方式第二轮优化） |
| `memvitals.py` | 689 | memvitals —— 记忆中心健康探针（PT-20261018-08 P0，2026-10-18） |
| `memstats.py` | 102 | 本地记忆便签的 staleness **观测**（件 3 / spec §5 的 B-2 改判）。 |
| `memview.py` | 122 | 内存口径可观测：把「hub 本体」与「hub 托管的」分开报（PT-20261024-08 批次 B5）。 |
| `tier_perf.py` | 116 | 模型**实测**表现（档内排序的输入，2026-11-28）。 |
| `scanner.py` | 299 | 只读发现源扫描器（部署方案 S2 落地：动态探针的"无副作用"版本） |
| `sources.py` | 135 | 项目类型自动识别（Agent_Manager agent_sources.rs 识别规则的 Python 移植） |

### D 模型配置 / 用量 / 判定（21 个 / 8404 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `modelcfg.py` | 1106 | 各 Agent 默认模型的统一设置后端（v0.13.41：设置 → 模型子菜单）。 |
| `modelcfg_shape.py` | 191 | 模型 ID 形状闸门 + agent 常量（2026-10-31 从 modelcfg.py 拆出，B4 片2）。 |
| `modelcfg_verify.py` | 385 | 模型落点有效性判定 / 漂移体检 / 修复建议（2026-10-31 从 modelcfg.py 拆出，B4 片2）。 |
| `modelcfg_writers.py` | 1843 | 各 agent 的模型读写器 + 定点改写工具（2026-10-31 从 modelcfg.py 拆出，B4 片2）。 |
| `modelgate.py` | 312 | 配置模型 ⊂ 网关清单 —— 启动 + `/health` 闸门（2026-11-02 第 11 点）。 |
| `modelprofile.py` | 193 | 模型能力**边界**画像 —— 从 CCR 账本实测数据推出，不含任何人工断言。 |
| `models_cache.py` | 100 | 模型列表的成功路径缓存（2026-10-05，v0.13.79）。 |
| `api_models.py` | 150 | 领域路由 · 模型清单（C2：从 `main.py` 抽出）。 |
| `modelcalls.py` | 175 | 模型调用计量：设置页「模型计量」的**全 agent 用量**报表 + agenthub 自身明细。 |
| `magpie_usage.py` | 407 | magpie 用量账本聚合（模型计量 / 成本报表，2026-12-17）。 |
| `usage_ledger.py` | 344 | CCR usage 账本**只读**聚合门面（P0-2）。 |
| `ledgernorm.py` | 191 | CCR 账本字段归一化 —— P0-c 建模型画像前的口径定义。 |
| `cost_backfill.py` | 280 | magpie 账本 → hub 任务成本回填（2026-11-27 互调 P3）。 |
| `cost_keys.py` | 150 | Per-task magpie gateway key（成本精确归因，2026-12-17）。 |
| `judge_cache.py` | 215 | 判定结果持久化缓存（2026-10-22，用户要求「同样问题无需再次消耗 token」）。 |
| `llm.py` | 912 | LLM 网关客户端（Anthropic 协议 → 本机 FCC:8082 /v1/messages） |
| `local_judge.py` | 489 | 判定后端统一入口（2026-10-23；2026-10-23 晚接 DeepSeek-Flash）。 |
| `remote_judge.py` | 395 | 远端判定后端：Agnes-2.5-Flash（CCR `agnes/agnes-2.5-flash`），2026-10-29 起。 |
| `chain_judge.py` | 335 | 主链判定：把本地模型放到「有处置后果、但判错不致命」的两个位置（2026-10-23）。 |
| `summarize.py` | 192 | 本地摘要提炼（2026-10-23，用户令「添加摘要提炼模块」）。 |
| `api_summarize.py` | 39 | 领域路由 · 摘要提炼（2026-10-23）。 |

### E 任务引擎（11 个 / 10089 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `tasks.py` | 1548 | 任务 DAG 协同引擎（部署方案 S3 的 Python 落地：SQLite 状态机 + asyncio） |
| `tasks_dag.py` | 1825 | Leader 拆解：LLM 出 JSON DAG → 校验 → 落库，外加汇总节点与模型白名单。 |
| `tasks_runner.py` | 2452 | 任务执行器：调度循环、单任务执行、验证与结算、僵死兜底。 |
| `tasks_tiers.py` | 1237 | 任务分层与检索注入（tasks.py 的纯逻辑层，PT-20261031-02 片3 文件级拆分）。 |
| `tasks_replan.py` | 271 | 重拆（第二轮）：闸门、digest、自动钩子。人工与自动**同一套闸门**。 |
| `verifier.py` | 251 | 任务验证器（P0-3）：**执行者不得自证 success** —— 产物是否合格由这里判。 |
| `tiercfg.py` | 698 | 难度 → **起始档位**（starting tier）。只决定第一次发给哪个模型，不做别的。 |
| `dispatch_weights.py` | 249 | 派发权重：把历史 `tasks` 行折成「哪个 agent / 哪个模型值得再派」的可解释排名。 |
| `run_summary.py` | 233 | run 级「总结摘要」的唯一口径 + **持久化**（2026-11-30，用户令「存档到历史任务的总结」）。 |
| `intake.py` | 1194 | 接单前置（Intake）：一次调用做四查，产出一份可复核的简报。 |
| `outputguard.py` | 131 | 产物分类器：判断一条任务输出**能不能当作「模型擅长什么」的证据**。 |

### F 记忆中心与检索联邦（6 个 / 4477 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `memory.py` | 1057 | 记忆中心（Agent_Manager 三层记忆模型 L1-L3 的轻量移植） |
| `memory_archive.py` | 420 | memory_archive —— 统一归档写入口（v0.13.161，PT-20261025-11）。 |
| `memfed.py` | 971 | 联邦记忆源适配器（v0.13.26 批1：把「本机所有 agent 记忆」接进检索联邦） |
| `memindex.py` | 990 | memindex —— A4 索引投影层（2026-10-02）。 |
| `tdai_client.py` | 495 | tdai_client.py — TDAI 主记忆服务的唯一出口（v0.13.16 / PT-20260924-08 主线 T0-1） |
| `kb.py` | 544 | 联邦检索门面 /api/kb/* —— 把本机**已有**的检索能力并发调起、融合、逐路表态。 |

### G 技能体系（9 个 / 6022 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `skill.py` | 2265 | 技能门面 /api/skill/* —— 只读列出/读取本机磁盘上**真实在用**的 SKILL.md，并对照 TDAI 注册表。 |
| `skill_assets.py` | 466 | 技能资产管理（P1-5 其余四件；手册 A9：Skill 当**软件资产**管）。 |
| `skill_direct.py` | 517 | 第二数据源：从各家 agent 的会话转录里采集**真实发生的技能调用**。 |
| `skill_relevance.py` | 303 | 技能相关性打分（同步内存 BM25F）—— `/api/skill/relevant` 的快路径。 |
| `skill_rerank.py` | 260 | 技能候选的**免费模型重排**（2026-10-22，PT-20261022-13 / A4 替代方案）。 |
| `skill_store.py` | 1288 | SkillHub 商店门面（`/api/skill/store/*`）：搜索、安装到指定发现点。 |
| `skill_triggers.py` | 354 | 技能检索触发词表（2026-10-22 批 A1）—— **检索词表**，不是技能内容副本。 |
| `skill_usage.py` | 197 | D3：技能调用记账与「零调用僵尸榜」。 |
| `skill_weights.py` | 372 | 技能权重（PT-20261020-01）：把「曝光」与「使用」分成两个量，再合成一个可分桶追溯的分数。 |

### H MCP / 互调 / 借鉴 / 参考情报 / 项目（20 个 / 11526 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `mcpgw.py` | 1133 | MCP 聚合网关（部署方案 S4：统一工具路由 + ACL + 限流） |
| `mcpregistry.py` | 639 | MCP 服务器「源」与本地目录（PT-20261110-01 数据/逻辑层）。 |
| `hubmcp.py` | 1117 | Hub MCP Server —— 把 agent-hub 的本机事实源以 MCP 形式暴露给外部 Agent（Hermes 等）。 |
| `magpie_client.py` | 618 | magpie 互调客户端（2026-11-27）。 |
| `api_magpie.py` | 135 | magpie bridge API: hub 前端/外部的 magpie 统一入口。 |
| `borrow.py` | 1769 | 借鉴台（BorrowWorks）：把一个外部项目**只读地**解构成可借鉴的逻辑与契约。 |
| `refscout.py` | 548 | 参考情报（RefScout）：功能模块 → GitHub 借鉴源情报卡。 |
| `refscout_base.py` | 306 | 常量 + 基础工具（时间 / 缓存 / 脱敏 / token / HTTP 头）。被其余全部模块依赖，自身不 import 本包任何模块。 |
| `refscout_collect.py` | 786 | 清单展开（awesome / HelloGitHub → 它收录的项目）+ 采集主流程。网络密集，跑在线程池。 |
| `refscout_install.py` | 250 | 安装前体检（2026-10-31，PT-20261031-03 #3「安装测试执行链」的第一档）。 |
| `refscout_kb.py` | 244 | 参考情报的**长期知识库**（2026-10-31，用户裁定「已检索过的摘要要能当下次参考」）。 |
| `refscout_rank.py` | 259 | 查询构造与打分（**纯函数**：输入字符串/字典，输出分数）。 |
| `refscout_render.py` | 153 | 卡片渲染（**纯函数**：输入 dict，输出 markdown）。不碰 db / 网络。 |
| `refscout_sources.py` | 237 | 情报来源：自有 GitHub 仓（含 fork）的同步与列表。只碰 GitHub API 与 ghsettings。 |
| `cliapps.py` | 246 | CLI Apps（应用功能模块）：nanobot 应用模块的 hub 适配层。 |
| `cloudcli.py` | 201 | CloudCLI 项目直达（v0.13.29）：项目清单 + 点击快速开始会话。 |
| `localprojects.py` | 604 | 本机项目清单（v0.13.30）：多根 git 仓库扫描 + 合并 CloudCLI 项目。 |
| `githubprojects.py` | 1135 | GitHub 远端仓库清单 + 即时克隆（v0.13.31）：本机项目页的远端半程。 |
| `ghsettings.py` | 998 | 设置 → GitHub 子菜单：远程地址 / key / 归属 / 克隆落点（v0.13.42）。 |
| `api_apps.py` | 148 | `/api/apps/*`：CLI Apps（应用功能模块）的 REST 面。 |

### I 会话 / 终端 / 事件流（12 个 / 5215 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `term.py` | 1572 | Web 终端（P2-B：hub 自建 pty + WebSocket + xterm.js） |
| `term_events.py` | 322 | 把当前终端会话的磁盘转录转成 P3 结构化事件（自动关联，不需用户输入）。 |
| `term_record.py` | 361 | 终端会话录制（PT-20260927-16）：pty I/O 落盘 + 回放。 |
| `term_rules.py` | 299 | term_rules.py — 终端 URL 扫描纯函数块（T-31 自 term.py 抽出）。 |
| `api_events.py` | 178 | P3 v1 事件出口：SSE 流 + interrupt（不碰 pty 终端链路）。 |
| `events.py` | 182 | P3 v1 归一化事件契约（供 headless / 直连适配层使用，不碰 pty 终端链路）。 |
| `sessions_store.py` | 1691 | 会话仓库适配层（v0.13.0）：只读把各 agent 自己在磁盘上的历史会话归一成 Item。 |
| `sessions_export.py` | 139 | 会话导出的**纯渲染层**（JSON / CSV）+ 落盘即脱敏。 |
| `export_batch.py` | 59 | 会话导出的批量取消息（2026-10-05，v0.13.79）—— 把 N+1 收敛成一次 IN 查询。 |
| `session_scope.py` | 28 | 会话可见性口径：哪些 `chat_sessions` 是「子代理/派发产物」而不是用户会话。 |
| `api_sessions.py` | 167 | 领域路由 · 会话（C2：从 `main.py` 抽出）。 |
| `hook.py` | 217 | Hook 遥测路由（Agent_Manager agent_http.rs 语义移植） |

### J 资产 / 编目 / 数据集 / 设置（10 个 / 3462 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `dataset.py` | 438 | 数据集 / 评估 / 经验库存储（P0-1 切片 A：四表 + `grain` 唯一键 + `split` 隔离）。 |
| `api_dataset.py` | 79 | 数据集 / 经验库只读路由（P0-1 切片 B/C）。 |
| `api_catalog.py` | 132 | 统一编目只读门面 /api/catalog/*（PT-20261025-12 P0）。 |
| `audit.py` | 215 | 资产变更审计的**只读查询**门面。 |
| `prefs.py` | 114 | 应用级偏好 KV（v0.13.36）：两项目页的收藏/隐藏状态落服务端。 |
| `settings_bundle.py` | 328 | 配置包导出 / 导入（PT-20260927-15 / P2）。 |
| `cronjobs.py` | 311 | 定时任务引擎（部署方案 S4：croniter tick + shell/agent_prompt/http 三类） |
| `embed_proxy.py` | 1410 | embed_proxy.py — 第三方 Web UI「外框统一」注入代理（用户 09-20 选定方案 b）。 |
| `embed_rules.py` | 311 | embed_rules.py — embed 桥纯函数块（T-31 自 embed_proxy.py 抽出）。 |
| `dshws.py` | 124 | dsh 工作区联动（v0.13.148）：hub 按 cwd 拉起 dsh 会话时，把 cwd 注册成 |

### K 领域路由 / 资源 / 日志（7 个 / 2432 行）

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `api_agents.py` | 552 | 领域路由 · Agent 与直连对话（C2：从 `main.py` 抽出）。 |
| `api_vitals.py` | 45 | 领域路由 · 体检 / 画像（C2：从 `main.py` 抽出）。 |
| `api_system.py` | 91 | 系统级路由 · 自重启 / 关机（设置页的落地动作）。 |
| `botboy.py` | 279 | Botboy（v0.13.170）：DS Bot 团队面板 —— 只读投影，不建第二权威副本。 |
| `resources.py` | 595 | 资源监控（v0.13.52 起；v0.13.253 Argus 式增强）：列出本机所有 Agent 的进程资源占用，支持一键结束。 |
| `hublog.py` | 326 | Hub 日志中心（v0.13.46，v0.13.47 并入运行日志）：设置→日志子菜单的数据面。 |
| `runlog.py` | 544 | 运行日志（v0.13.27）：三中心检索调用的留痕 + 可翻页查询门面。 |

### SUB adapters 5

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `adapters/__init__.py` | 1 | Manager Agent 适配器包 |
| `adapters/base.py` | 93 | 适配器抽象基类 |
| `adapters/cli_agent.py` | 904 | CLI Agent 适配器：一次子任务 = 一个**无头进程**。 |
| `adapters/openai_compat.py` | 275 | 通用 OpenAI 兼容适配器（claude→CCR:3456 与 jcode:3457 共用） |
| `adapters/tdai.py` | 83 | TDAI 记忆适配器 |

### SUB catalog 16

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `catalog/__init__.py` | 14 | catalog 统一编目库（PT-20261025-12）。 |
| `catalog/adapter.py` | 153 | catalog adapter —— 适配器基类 + 注册表（PT-20261025-12 P0）。 |
| `catalog/adapters/__init__.py` | 24 | catalog.adapters —— 只读适配器集合（PT-20261025-12 P0+P1）。 |
| `catalog/adapters/agents.py` | 171 | agents 适配器 —— agent 名录（PT-20261025-12 P0）。 |
| `catalog/adapters/docs.py` | 222 | docs 适配器 —— wiki + 顶层文档扫描（PT-20261025-12 P1）。 |
| `catalog/adapters/logs.py` | 167 | logs 适配器 —— hub 运行日志扫描（PT-20261025-12 P1 / 2026-11-04 重写）。 |
| `catalog/adapters/memory.py` | 132 | memory 适配器 —— 统一归档记忆读取（PT-20261025-12 P1）。 |
| `catalog/adapters/projects.py` | 108 | projects 适配器 —— 本机项目名录（PT-20261025-12 P0）。 |
| `catalog/adapters/sessions.py` | 335 | sessions 适配器 —— 归档会话备份扫描（PT-20261025-12 P1）。 |
| `catalog/adapters/skills.py` | 108 | skills 适配器 —— 本机技能名录（PT-20261025-12 P0）。 |
| `catalog/adapters/tasks.py` | 133 | tasks 适配器 —— 任务派发记录读取（2026-11-05 P2）。 |
| `catalog/query.py` | 393 | catalog query —— 统一查询入口（PT-20261025-12 P0）。 |
| `catalog/schedule.py` | 209 | 编目扫描调度（PT-20261025-12 P1 遗留项）。 |
| `catalog/schema.py` | 314 | catalog 统一编目库 —— schema 定义与幂等迁移（PT-20261025-12 P0）。 |
| `catalog/store.py` | 474 | catalog store —— 连接、事务、批量 upsert（PT-20261025-12 P0）。 |
| `catalog/verify.py` | 156 | catalog 质量闸门（PT-20261025-12 P2）。 |

### SUB vendor 18

| 模块 | 行数 | 职责（源码 docstring 首行） |
|---|---:|---|
| `vendor/cli_apps/httpx.py` | 22 | `httpx` 的名字转接（hub venv 里装的是 `httpx2`，没有 `httpx` 这个名字）。 |
| `vendor/cli_apps/loguru.py` | 46 | `loguru` 的最小替身（hub venv 不装 loguru）。 |
| `vendor/cli_apps/nanobot/__init__.py` | 9 | 本地 vendored 的 `nanobot` 包根（**唯一非字节级文件**）。 |
| `vendor/cli_apps/nanobot/agent/__init__.py` | 4 | 空壳包标记（上游同名文件用懒加载再导出 role 类，与 skills 元数据无关）。 |
| `vendor/cli_apps/nanobot/agent/plugins.py` | 52 | `nanobot.agent.plugins` 的替身（**适配层，非上游副本**）。 |
| `vendor/cli_apps/nanobot/agent/skill_metadata.py` | 41 |  |
| `vendor/cli_apps/nanobot/apps/__init__.py` | 3 |  |
| `vendor/cli_apps/nanobot/apps/cli/__init__.py` | 11 |  |
| `vendor/cli_apps/nanobot/apps/cli/service.py` | 1495 |  |
| `vendor/cli_apps/nanobot/apps/cli/utils.py` | 59 |  |
| `vendor/cli_apps/nanobot/apps/protocol.py` | 56 | Neutral manifest shape for settings-managed agent apps. |
| `vendor/cli_apps/nanobot/config/__init__.py` | 1 | 空壳包标记（上游同名文件用懒加载再导出 config 模型，我们只用 paths/home）。 |
| `vendor/cli_apps/nanobot/config/home.py` | 26 |  |
| `vendor/cli_apps/nanobot/config/paths.py` | 74 |  |
| `vendor/cli_apps/nanobot/security/__init__.py` | 1 |  |
| `vendor/cli_apps/nanobot/security/workspace_policy.py` | 128 | Workspace path boundary helpers. |
| `vendor/cli_apps/nanobot/utils/__init__.py` | 1 | 空壳包标记（上游同名文件是 sys.modules 别名表，我们只用 file_io）。 |
| `vendor/cli_apps/nanobot/utils/file_io.py` | 35 |  |

## 5. 子包说明

- `adapters/`（5 个 / 1,356 行）：任务执行适配器——`cli_agent.py`（无头 CLI 进程，904 行）是主执行路径，
  `openai_compat.py`（275 行）调 claude/jcode 兼容端点，`tdai.py` 只做记忆适配。
- `catalog/`（16 个 / 3,113 行）：统一编目库（`catalog.db`，29 张表，见 `CODEBASE-INVENTORY.md` §4）；
  `adapters/` 下 9 个只读适配器（agents/docs/logs/memory/projects/sessions/skills/tasks），`query.py` 是统一查询入口。
- `vendor/`（18 个 / 2,064 行）：vendored `nanobot`（其中 `apps/cli/service.py` 1,495 行占大头）+ `httpx`/`loguru` 替身，
  除 `__init__.py` 与替身外为上游副本，**不在常规改代码范围内**。
- 注意：仍有不少顶层 `.py` 同时承担「库 + FastAPI 路由」两职（如 `memory.py`、`tasks.py`、`users.py`），
  路由总数 253 HTTP + 1 WS 实测见 `CODEBASE-INVENTORY.md` §3；逐路由归属见后续 `API-INVENTORY.md`。

## 6. 复核命令（每个数字可重算）

```bash
cd /fs/1000/ftp/技术文档/agenthub
# 顶层模块清单与行数（143 / 68,399）
wc -l src/*.py | tail -1
ls src/*.py | wc -l
# 全 src 合计（182 / 74,932）
find src -name '*.py' -print0 | xargs -0 wc -l | tail -1
find src -name '*.py' | wc -l
# 分组行数：按组内模块名列表逐个 wc -l 累加，核对与 §2 一致
# （复现脚本思路：组名→模块列表字典 + ast.get_docstring 取首行，即生成 §4 表的同一脚本）
# 循环依赖复现脚本见 CODEBASE-INVENTORY.md §5
```

## 7. 与旧文档的差异

- 计划/旧盘点称「207 项 `src` 模块」→ 实测 **182 个 `.py`**（143 顶层 + 39 子包）。多出的 25 是历史口径
  把非 `.py` 文件或已删除模块计入，不再追认；本篇以实测为准。
