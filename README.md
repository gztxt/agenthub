# Agent Hub（智管 Web）

本机多 Agent 统一管理中心（无头 Web 版），**语义移植自 [Zafer-Liu/Agent_Manager](https://github.com/Zafer-Liu/Agent_Manager) v0.3.0（Apache-2.0）**——
移植数据模型/协议口径/交互语义，未复制上游源文件；桌面形态（进程起停/Tauri 命令/
Qdrant sidecar）按本机 NAS 军规有意裁剪。评估全文见
[`docs/Agent_Manager_融合评估报告.md`](docs/Agent_Manager_融合评估报告.md)（2026-09-06 融合裁定）。

**第一次用请先读 [`docs/QUICKSTART.md`](docs/QUICKSTART.md)** —— 从零跑起来、配置、验收、故障排查。
本文是完整说明：从定位、分层、每个页面的用途，到接口分组、`/health` 判据、起停、容量与测试闸门。

> **版本历史见 [`CHANGELOG.md`](CHANGELOG.md)** —— 本文只讲「现在是什么、怎么用」，不讲「哪一版改了什么」。
> 逐版本施工流水见 [`docs/HISTORY-features.md`](docs/HISTORY-features.md)。
>
> **口径**：数字取自 2026-12-17 运行实例（v0.13.251 / `1a8544c`）。版本号、路由数、文件数随施工变动，
> **冲突时以 `src/`、`/health` 与当次实测为准**，不要照抄本文数字。

## 环境要求

- **Python 3.11+**（生产 venv 实测 `3.11.x`；用到 `X | None` 形式注解与 `asyncio.to_thread`）
- 依赖锁见 [`requirements.txt`](requirements.txt) —— 版本号取自生产 venv `pip freeze` 实测值，
  **不是**随手写的（无 `pyproject.toml`/`uv.lock`，重建 venv 就靠它，锁错无人察觉）
- 零新增第三方依赖是硬约束：不用 httpx / tenacity / pyyaml，HTTP 只用 `urllib`
- 部署形态：systemd user 单元（无 Docker）——pty + 容器化会消解本机的进程隔离假设
- 目标平台是 Linux（PTY + systemd）；其他系统可以裸跑，但守护单元与进程隔离假设不成立

## 三分钟定位

三条边界先记住：

- **不代理模型推理**：对话与终端能力依赖被管理 Agent 自己的安装与凭据，Hub 一个模型都不含。
- **不替你装 Agent**：纳管对象必须本机自己装好、自己鉴权；Hub 只负责探测、挂载与留痕。
- **不做多租户**：单机 SQLite 单写者，进程隔离假设建立在宿主机 pty 上，容器化交付不在支持范围。

四层能力构成骨架（细节见「全景分层」与「模块职责」）：

| 能力           | 一句话                                              | 主要落点                              |
| -------------- | --------------------------------------------------- | ------------------------------------- |
| 画像驱动检测   | 不靠端口猜状态，`/proc` + systemd + docker 三路判定 | `src/profiles.py`                     |
| 三层记忆中心   | M1 最近 / M2 库 / M3 画像                           | `src/memory.py`、`src/memfed.py`      |
| 任务编排与验收 | 声明式 DAG + 验收三态，执行者不得自证 success       | `src/tasks_dag.py`、`src/verifier.py` |
| 自证层         | `/health` 同时报提交、指纹、是否落后 HEAD           | `src/healthx.py`、`src/selfattest.py` |

**适合**：本机装了多个编码 Agent、想要统一入口与长期上下文的人；愿意用 systemd 守护、
能接受单机 SQLite 的个人或小团队。
**不适合**：需要多租户与水平扩展的平台场景；期望 Hub 自带模型或代装 Agent 的用户；
需要容器化交付的环境；只要一个聊天框的用户。

## 现在是什么

四类对象一张卡片墙（讲台 + 座位视图），判定**不靠端口**：

- **Agent**（`agent`）：pi / claude / codex / jcode / grok / opencode / cloudcli / qwenpaw …
  四种入口 = 原生会话(embed) / 终端(term) / 对话(chat) / ↗UI。CLI 型走 hub 自建 pty
  （`src/term.py`：WebSocket + 本地化 xterm.js，argv 不经客户端、无 shell，命令取自画像）
- **网关**（`gateway`）：magpie（:3425）唯一在役
- **服务 / 记忆 / 工具**：只给快捷方式，无对话按钮

> ⚠️ **记忆口径改判（2026-11-07，方案 `AgentHub优化设计方案.md` §5，v0.13.192）**：
> 旧口径「L1 本地 / L2 FTS+向量+RRF / L3 压缩重建」（本段上方原句与 DESIGN.md §4）已作废，
> 以 M1/M2/M3 为准。旧句保留不删，加横幅标注，引用时一律认新口径。
>
> | 层  | 用户看到的名字 | 内容                                                                                            | 写入者               |
> | --- | -------------- | ----------------------------------------------------------------------------------------------- | -------------------- |
> | M1  | 最近           | 会话摘录、终端摘要、任务轨迹（默认 30 天）                                                      | hub 自动             |
> | M2  | 库             | **FTS/LIKE + TDAI 远程语义 + RRF**（2026-12-13 T-21：本机无向量实现），可按 Agent/项目/任务过滤 | 归档任务或人工钉住   |
> | M3  | 画像           | 稳定偏好、环境事实、禁止项                                                                      | 仅人工或带引用的晋升 |

接口清单见 `src/` 各模块 docstring；逐版本做了什么见 `CHANGELOG.md`。
> **借鉴台（2026-12-13，v0.13.247）**：`/api/borrow/*` + 系统菜单「借鉴台」。
> 给一个具体项目（本机目录 / GitHub owner/repo / Claude Explore 导入件），
> 自动跑 `survey → digest → compare → adopt`：出模块地图与接口契约 → 多目标对标矩阵 → 落地方案。
> **全程只读**（不写目标、不克隆、不改代码），LLM 只吃摘要且失败只降级；
> Explore 为 2026-12-10 上线的 Artifacts 二创页、**无公开 API**，故只做导入式解构与改造指令草稿。
> 口径与验收见 [`docs/BORROW-WORKBENCH-20261213.md`](docs/BORROW-WORKBENCH-20261213.md)。

## 全景分层

自上而下五层，上层只依赖下层接口，不反向穿透：

| 层         | 组成                                                                                      | 关键点                                                           |
| ---------- | ----------------------------------------------------------------------------------------- | ---------------------------------------------------------------- |
| 访问层     | 浏览器控制台 `hub.js`、移动端窄屏形态                                                     | HTTP Basic / 登录 Cookie `hub_session`                           |
| 接入层     | FastAPI 应用 `src/main.py`、路由装配、统一写鉴权 `writeauth`、双栈监听 `run_dualstack.py` | 261 条路由（装饰器实测）                                         |
| 领域层     | 纳管与画像、终端与对话、记忆与检索、任务与编排、知识与技能、治理                          | `profiles` / `term` / `memory` / `tasks_dag` / `skill` / `authz` |
| 适配层     | PTY + WebSocket、OpenAI 兼容适配器、可嵌入 Web UI、只读会话适配                           | `src/term.py`、`src/adapters/`                                   |
| 数据与下游 | SQLite `data/agents.db`、日志与录制、Agent CLI 进程、模型网关、记忆后端                   | 单写者；网关只是被纳管项                                         |

一条判据贯穿五层：**Hub 不含任何模型**。网关（OpenAI 兼容口）和记忆后端（TDAI）都是被纳管的
基础设施，不可用时分别影响对话与记忆检索，终端不受影响。

## 一次请求怎么走

以「在终端里打开 Claude Code」为例，每一跳都有明确归属：

1. **鉴权先于业务**：写操作统一进 `src/writeauth.py::decide`，只认登录会话 Cookie 或 HTTP Basic；
   用户库不可用直接 503 —— 失败方向是关闭，不是打开。
2. **解析实体与能力**：`registry` 查实体，`profiles` 给出入口能力（能否 embed / term / chat）；
   前端按能力渲染模式 tab，不靠硬编码白名单。
3. **开一条 PTY**：`src/term.py` 在本机 fork 伪终端，`argv` 由服务端按画像决定、不经客户端、
   不经过 shell；初始尺寸必须显式给对（`0×0` 会让部分 TUI 永久卡死）。
4. **WebSocket 双向透传**：前端用仓库内置的 xterm 渲染（离线 vendor，无 CDN）；
   尺寸意图由一侧 claim、另一侧 update，避免两端同时改窗口大小。
5. **留痕与回收**：会话 ID 与摘要落库，空闲会话按 TTL 回收；开启 `TERM_RECORD` 时另写录制表。
   回收失败不会让进程泄漏，由守护单元兜底。

## 模块职责与边界

`src/` 是平铺结构（仅 `adapters/`、`catalog/` 两个子包），靠命名分域：

| 职责       | 代表模块                                                 | 边界与注意                                                       |
| ---------- | -------------------------------------------------------- | ---------------------------------------------------------------- |
| 纳管与探测 | `profiles` · `registry` · `discovery` · `agentscan`      | 画像签名在 `agent_signatures.json`；装了不等于可用               |
| 终端       | `term` · `term_events` · `term_record`                   | 本仓最大子系统；PTY、WS、TTL、尺寸所有权都在这里                 |
| 对话与模型 | `llm` · `adapters` · `modelcfg` · `modelgate`            | 零新增依赖，HTTP 只用 `urllib`；模型配置有三条写入通道，需防漂移 |
| 记忆       | `memory` · `memfed` · `memindex` · `memstats`            | M1/M2/M3 三层；M2 = FTS/LIKE + 远程语义 + RRF，本机无向量实现    |
| 任务       | `tasks` · `tasks_dag` · `tasks_runner` · `verifier`      | DAG + 验收三态；执行者不得自证 success                           |
| 知识       | `kb` · `skill` · `skill_store` · `refscout`              | 知识库走 turbovec + TDAI；技能有检索权重与触发词                 |
| 可观测     | `healthx` · `selfattest` · `vitals` · `audit` · `hublog` | 自证层要能区分「没重启」与「不是最新代码」                       |
| 治理       | `authz` · `users` · `writeauth` · `boundary` · `mask`    | 写端点 fail-closed；日志与导出默认脱敏                           |

## 关键设计约束

这些约束改了会**静默故障**，因此都写进了测试闸门或自证字段：

1. **必须双栈监听**：HTTP 服务绑 `::`。uvicorn 的 `--host ::` 实测是 IPv6-only，所以生产入口是
   `run_dualstack.py`（自建 `V6ONLY=0` 的 socket 再交给 uvicorn）。换成 `0.0.0.0` 会退化成
   IPv4-only 且服务端零报错，只会由 `/health` 的 `listen.listen_degraded` 点名。
2. **SQLite 单写者**：`data/agents.db` 只有一个写者。写入路径做过三轮优化（进程内缓存 →
   计数表 + 触发器 → 后台检查点），不要在这条路径上再挂同步动作。
3. **前端产物不可手改**：`static/hub.js` 是 21 个分片拼出的构建产物，真源在 `static/hub/*.js`；
   改分片后跑 `scripts/build_hubjs.sh` 重建，手改产物会在下次构建被覆盖。
4. **写端点 fail-closed**：未登录 401，用户库不可用 503。终端只认登录态；
   旧的 `TERM_TOKEN` / `HUB_PASSCODE` 共享令牌已废弃，不再接受。
5. **零新增第三方依赖**：不用 httpx / tenacity / pyyaml，HTTP 只用标准库 `urllib`；
   依赖锁在 `requirements.txt`，取自生产 venv 的 `pip freeze` 实测值。
6. **进程归 systemd 管**：起停一律走 `systemctl --user agenthub.service`，不生成也不采信 pidfile；
   `Restart=always` 意味着手工 kill 主进程不是「重启」，而是等守护把你拉起来。

## 目录结构

克隆下来先认这九处，其余按需再读：

```text
agenthub/
├── src/                    # 180 个 .py（约 7.4 万行）：顶层平铺 + adapters/ catalog/ 两个子包
│   ├── main.py             # FastAPI 入口：VERSION 单一版本源 + 路由装配
│   ├── config.py           # 读 .env（覆盖模式，环境变量优先）
│   ├── term.py             # PTY + WebSocket + TTL + 尺寸所有权
│   ├── profiles.py         # 画像驱动检测（/proc + systemd + docker）
│   ├── memory.py           # M1/M2/M3 三层记忆
│   ├── tasks_dag.py        # 声明式 DAG 与验收三态
│   ├── borrow.py           # 借鉴台四阶段流水线
│   └── writeauth.py        # 写端点统一鉴权（fail-closed）
├── static/
│   ├── hub/                # 21 个前端分片（真源）
│   ├── hub.js              # 构建产物，由 build_hubjs.sh 生成
│   └── vendor/             # xterm 与 addon（离线，无 CDN）
├── templates/index.html    # 唯一模板：结构 + :root 设计 token
├── tests/                  # L0 hermetic + L1 host 分层；含文档漂移闸门
├── docs/                   # 设计、评估、施工与使用文档
├── scripts/                # 构建、测试闸门、重启与自检脚本
├── deploy/                 # systemd unit 副本（与生产逐字一致）
├── data/                   # 运行时数据：agents.db / 日志 / 录制，不入 git
└── run_dualstack.py        # 生产入口：双栈监听
```

## 前端组织方式

没有框架、没有 npm、没有打包器。21 个分片按加载顺序拼成一个 `hub.js`，靠约定而非模块系统隔离。

| 分片                  | 负责                                                                        | 说明                           |
| --------------------- | --------------------------------------------------------------------------- | ------------------------------ |
| `01-core-boot`        | 启动、`api()`、加载实体、Esc 出口                                           | 健康状态的单一真源             |
| `02-nav-and-poll`     | 侧栏渲染、轮询                                                              | 分组与权限过滤                 |
| `03-agents-cards`     | Agent 卡片、终端渲染器分支                                                  | 改 xterm 必看                  |
| `04-terminal-ws`      | 终端 WS 客户端、尺寸 claim/update                                           | 各页顶层状态在此声明           |
| `05-chat-and-history` | 对话、历史会话、侧栏忙碌点                                                  | 会话切换与导出                 |
| `06-manager-tasks`    | Manager 对话、任务页、Esc 优先级                                            | 全局快捷键出口                 |
| `09`–`13`             | 本机项目、GitHub 项目、资源、活动、终端触控                                 | 资源页懒加载，活动 8s 独立轮询 |
| `15`–`24`             | 工作台、事件、应用、协作、借鉴台、记忆、对话页、技能、知识库/端口、协同任务 | 按页拆片，避免单文件膨胀       |

没有 07 / 08 / 14 号分片 —— 编号是历史演进痕迹，不是缺文件；分片清单由
`tests/test_ls_guard.py` 闸门锁住，少一个或多个都会红。

## 功能模块地图

七个分组对应日常使用中七件不同的事。每条都标注数据来源，方便在界面上找到、在源码里定位。

### 1. 总览与工作台

- **「需要你处理」面板**：按注意力排序 —— 失败任务、待确认验收、异常 Agent、到期定时任务浮到顶部，
  已停止的实体折叠在底部。数据由独立分片拉取重渲，不与主轮询耦合。
- **规模统计与四态图例**：Agent 总数、可用数、基础设施数、异常数四个口径并排；
  在线 / 可启动 / 离线 / 异常四色对应每张卡的颜色。「可用」是 vitals 实测能服，不是「装了」。
- 注册自定义 Agent 与自动扫描的入口也在这一页。

### 2. Agent 工作区

同一个实体，按自身能力给出四种入口；前端不硬编码名单，能力由画像决定：

| 形态              | 适合                               | 依赖                     | 鉴权             |
| ----------------- | ---------------------------------- | ------------------------ | ---------------- |
| 原生会话（embed） | Agent 自带成熟 Web UI              | 宿主界面地址可达         | 宿主自己的登录态 |
| 终端（term）      | 完整 TUI、按键交互、长会话         | 本机 PTY + 本地 xterm    | Hub 登录态       |
| 对话（chat）      | 轻量提问、换模型对比、留存历史     | OpenAI 兼容适配器 + 网关 | Hub 登录态       |
| ↗UI 新窗口        | 界面被 iframe 限制、需要浏览器能力 | 宿主界面地址可达         | 宿主自己的登录态 |

终端页要点：多会话芯片并列，支持新建、重连、TTL 回收；查找、右键复制/粘贴、字号调整；
结构化事件面板只读转录，不污染终端字节流。对话页工具栏三件套：模型（从网关动态拉取）、
工作目录（作为上下文注入）、会话（新建/重命名/删除/导出）；导出默认脱敏，凭据与私密路径不外带。
跨 Agent 活动点以 8 秒独立轮询刷新，侧栏直接看到谁在忙。

### 3. 项目与资源

- **本机项目**：自动检索项目目录，标注最近活动与星标，可直接作为对话工作目录或开新会话。
- **GitHub 项目**：列出账号下的仓库与活跃度，把「本地这份对应哪个远端」对上号；需要访问令牌。
- **资源监控**（v0.13.253 Argus 式增强）：运行中 Agent 的 CPU/内存/线程/FD/IO 与进程树，
  支持搜索/排序/详情（ppid、状态、启动时间、exe/cwd）、单进程 SIGTERM/SIGKILL、按 Agent 批量结束、
  自动刷新（并入统一页面轮询，页面不可见时暂停）。四道护栏：只对画像归类的 Agent 开放、
  杀前核对 `/proc/<pid>/cmdline` 归属（采集与 kill 共用 `_proc_matches` 单一真源）、
  目标已消失视为成功、前端二次确认 + 写鉴权；另核对 `start_ticks` 防 PID 复用误杀。
- **端口占用**：只枚举不 kill —— 「杀自己的 Agent 可以，杀别人的服务不行」。

### 4. 记忆・技能・知识

- **记忆中心**：检索结果按 RRF 融合排序；记忆后端不可用时降级，不阻塞主服务。
- **技能中心**：管理技能包与触发词，按使用反馈调整检索权重，让「什么任务该调哪个技能」可解释，
  而不是全量塞进上下文；技能资产与注入脚本分离管理。
- **知识库**：本机文档检索层（turbovec + TDAI），与记忆库分开 —— 知识库放「资料」，记忆库放「经验」。
- **MCP 服务器**：登记与查看启停状态、工具清单；MCP 给工具，技能给流程，两者不混。

### 5. 任务与自动化

- **协同任务（DAG）**：声明式 DAG 描述依赖与并行分支，每步独立验收结论。支持重规划与分层难度路由。
- **定时任务**：按 cron 触发 Agent 任务，侧栏徽标显示启用数，运行记录可回看失败原因；
  与协同任务共用执行器与验收口径。
- **应用（CLI Apps）**：管理随仓库引入的常驻 CLI 应用模块，统一启停与状态展示。
  应用是工具，Agent 是对话方。

验收三态是这一组的核心口径：

| 验收态 | 含义                           | 后续动作                           |
| ------ | ------------------------------ | ---------------------------------- |
| 通过   | 证据齐全且与验收条件逐条对应   | 可进入下游步骤                     |
| 不通过 | 证据表明条件未满足             | 回到执行侧修正，保留原证据         |
| 判不了 | 证据不足、目标不可达或口径冲突 | 单独标记，不折算成通过，交人工裁定 |

### 6. 借鉴台

跨项目解构与对标工作台，适合「这个项目有什么值得抄」，**不适合直接改目标仓库**。四阶段：

1. **survey · 只读测绘**：扫描目录与入口，生成模块地图与接口契约；只读 realpath、safe_child
   三重护栏，闸门用 stat 快照比对确认没有写入。
2. **digest · 精读归纳**：测绘结果压缩成摘要再交给模型，模型只吃摘要；调用失败只降级为词法结果
   并标注 basis，不伪造结论。
3. **compare · 对标矩阵**：多目标并排比较，逐维度给出「有 / 无 / 不同做法」；单目标时明确标 skip。
4. **adopt · 落地方案**：输出「搬到本机要改哪几处」的方案与改造指令草稿，只出方案不执行改动。

不做自动改代码的原因：借鉴台的价值是判断，不是执行；只读才能保证建议可被人复核。

### 7. 设置与治理

- **模型与计量**：配置各 Agent 使用的模型与网关地址，查看调用量与 token 成本。
  静默的 0 视为异常信号，不是「没花钱」；模型配置有多条写入通道，改完要核对是否漂移。
- **GitHub**：访问令牌与默认账号；令牌只落在受控文件，不写进前端。
- **日志**：运行日志与结构化事件集中查看，按级别、来源、时间过滤。
- **用户授权**：按用户分配页面与分组权限；无权限的组整组不渲染，权限过滤在叶子级与分组级都生效。
- **重启与关机**：走受鉴权的写端点；重启后以 `/health` 的提交与指纹为准，而不是「进程起来了」。
- **安全边界**：凭据只在 `.env`（0600）与被管 Agent 自己的 env 文件里；日志与导出默认脱敏；
  写操作留痕；失败方向是关闭。

## 接口分组

按 `@app` / `@router` 装饰器的真实路径统计（2026-12-17 实测 261 条），只列主干前缀。
逐模块契约看各文件 docstring 与 [`docs/CONTRACTS.md`](docs/CONTRACTS.md)。

| 前缀             | 用途                                   | 代表端点                                       |
| ---------------- | -------------------------------------- | ---------------------------------------------- |
| `/api/tasks`     | 协同任务：DAG 定义、运行、验收、重规划 | `/api/tasks`、`/api/tasks/{id}/run`            |
| `/api/memory`    | 记忆检索、上下文装配、归档与重建       | `/api/memory/search`、`/api/memory/context`    |
| `/api/settings`  | 模型、GitHub、日志、用户等配置读写     | `/api/settings/*`                              |
| `/api/agents`    | 纳管实体的增删查、探测、对话           | `/api/agents`、`/api/agents/{id}/chat`         |
| `/api/users`     | 账号与权限分配                         | `/api/users/*`                                 |
| `/api/term`      | 终端会话、历史、WebSocket 升级         | `/api/term/sessions`、`/api/term/history/{id}` |
| `/api/borrow`    | 借鉴台四阶段流水线                     | `/api/borrow/survey` … `/adopt`                |
| `/api/apps`      | CLI 应用的启停与清单                   | `/api/apps/*`                                  |
| `/api/sessions`  | 统一会话与消息历史                     | `/api/sessions/{id}/messages`                  |
| `/api/jobs`      | 定时任务增删改查与触发                 | `/api/jobs/*`                                  |
| `/api/resources` | 进程资源与结束进程                     | `/api/resources/kill`                          |
| `/telemetry`     | 遥测写入、事件查询、用量汇总           | `/telemetry/events`、`/usage/summary`          |
| `/health`        | 健康与自证                             | `GET /health`                                  |

**读写不同权**：回环内的读端点可直接访问；非回环读端点需要登录；所有写端点走
`src/writeauth.py::decide`，只认登录会话 Cookie 或 HTTP Basic，用户库不可用时返回 503 而不是放行。

常用端点速查：

```
GET  /health                          POST /api/agents/{id}/chat    {message,session_id?}
GET  /api/agents/{id}                 POST /api/agents/{id}/chat/stream (SSE)
POST /api/agents/detect  {dir}        GET  /api/sessions | /api/sessions/{id}/messages
POST /api/agents         {dir,name?}  GET  /api/ports
DELETE /api/agents/{id}               GET  /api/memory/l1|search|l2|l3|context|l2/rebuild
POST /telemetry/events/{source}       GET  /telemetry/events | /telemetry/usage/summary

GET  /api/term/history/{agent_id}?limit=3   盘上历史会话（标题＝用户问题原文，需登录）
POST /api/term/sessions  {agent_id, session_id?}   带 session_id 即续聊该条历史
```

## `/health` 字段怎么读

排障时第一个该看的接口。它回答的不是「进程活着吗」，而是「跑的是不是这份代码」。

| 字段                                                 | 含义                                   | 异常时说明什么                           |
| ---------------------------------------------------- | -------------------------------------- | ---------------------------------------- |
| `version`                                            | 服务版本（单一版本源在 `src/main.py`） | 与仓库 tag 不一致即部署错分支            |
| `git_sha_boot`                                       | 进程启动时的提交                       | 与 `git_sha_now` 不同 = 启动后仓库又动了 |
| `code_fp_boot` / `code_fp_worktree` / `code_fp_head` | 代码内容指纹三份对照                   | boot 与 worktree 不一致 = 改了没重启     |
| `running_matches_head`                               | 运行内容是否与 HEAD 一致               | `false` 时页面可能仍是旧逻辑             |
| `code_stale`                                         | 是否存在「有改动未生效」               | `true` 的第一动作是重启，不是清缓存      |
| `db_ok`                                              | SQLite 可读写                          | `false` 时写端点会级联失败               |
| `term_sessions`                                      | 当前终端会话数                         | 重启前应等它归零，否则会杀到在跑的会话   |
| `memory_backend.state`                               | 记忆后端探针（含延迟与凭据来源）       | `degraded` 时记忆检索降级，不影响主服务  |
| `magpie_gateway.state`                               | 模型网关探针（magpie :3425）           | 异常时对话受影响，终端不受影响           |
| `listen.listen_degraded`                             | 监听是否退化为单栈                     | `true` 通常是没走 `run_dualstack.py`     |

最小核对脚本：

```bash
curl -s http://127.0.0.1:3102/health | python3 -m json.tool | \
  grep -E '"status"|"version"|"db_ok"|"code_stale"|"running_matches_head"|"term_sessions"'
```

## 配置（.env）

`.env` 由 `src/config.py` 以**覆盖模式**加载（环境变量优先），且**不入 git**（含凭据）。常用项：

- `PORT` / `HOST`：监听端口（默认 `3102`）与地址（**必须 `::`**，双栈铁律）
- `DATA_DIR` / `LOG_DIR`：数据与日志目录（默认仓内 `./data`、`./logs`）
- `HUB_GATEWAY_OPENAI_KEY` 留空时自动读本机 jcode 的 provider env（magpie OpenAI 口）
- `MANAGER_LLM_BASE_URL=http://127.0.0.1:3425/v1`（magpie）+ `MANAGER_LLM_API_KEY` + `MANAGER_LLM_MODEL`
- `COST_EXACT_KEYS=1`：派发时给每个任务签一枚 magpie 短命 gateway key（默认 `0` 关闭）。
  只对实测支持环境变量鉴权的 `claude-code` / `codex` / `dsh` 生效；key 名写入
  `tasks.caller_key_name`，成本回填据此收敛到唯一调用。`COST_KEY_TTL` 默认 `6h`。
- `HOOK_AUTH_TOKEN` 留空=仅回环可写；对外接入必须设置
- `TERM_RECORD`：终端录制开关（`0` 关闭，省容量，代价是没有回放）
- `TERM_TOKEN`：**已废弃（2026-11-07 C 档）**，终端鉴权改走登录会话 Cookie / HTTP Basic，保留仅为兼容历史 .env

## 访问

- 本地: `http://127.0.0.1:3102/` ｜ 局域网: `http://<hub-host>:3102/` ｜ Tailscale: `http://<tailscale-host>:3102/`

> 具体域名与 IP 因部署而异，不写进仓库；按本机 `hostname -I` 与 `tailscale ip -4` 结果替换占位符。

## 起停与重启

一律经 systemd；仓内脚本只是包装，不自己维护 pidfile：

```bash
bash agent-hubctl.sh {start|stop|restart|status|log|token}   # 仓内脚本，自解析所在目录
bash agent-hubctl.sh token                                  # 提示 TERM_TOKEN 已废弃、给出登录态指引（C 档后不再打印 token）
systemctl --user restart agenthub.service                   # 唯一正确的「重启」
```

机制：起停一律经 `systemctl --user agenthub.service`（`Restart=always` 归 systemd 管），
**不再生成/采信 pidfile**；`status` 与 `systemctl --user is-active` 同口径。
`~/.config/systemd/user/agenthub.service` 由 `deploy/agenthub.service` 安装而来。

- **先看会话再重启**：`term_sessions` 不为 0 时重启会掐断在跑的终端会话。本机重启脚本会先等停稳；
  强制重启需要显式开关，不要养成习惯。
- **重启后的验收口径**：不是「进程起来了」，而是 `running_matches_head=true`，
  且 `code_fp_boot` 与 `code_fp_head`、`code_fp_worktree` 三份一致。

## 容量与保留

单机 SQLite 形态，容量问题基本都出在写入路径与录制上：

- `data/agents.db` 只有一个写者；终端录制曾把它推到百万行级。写入路径已做三轮优化
  （进程内缓存、单行计数表加触发器、关闭 WAL 自动检查点改后台），不要再挂同步动作。
- 终端录制可关：`TERM_RECORD=0` 停止录制，省容量，代价是没有终端回放。
  开启时按保留策略清理，别让录制表无限长。会话空闲按 TTL 回收，录制与回收是两件事。

## 测试闸门与提交纪律

本仓对「假绿」很敏感：闸门跑的是工作区，不是暂存区。

| 闸门                            | 跑什么                               | 注意                                                |
| ------------------------------- | ------------------------------------ | --------------------------------------------------- |
| `scripts/run_tests.sh hermetic` | L0：不依赖本机形态的用例             | 要求 0 skip，skip 会被当成不充分                    |
| `scripts/run_tests.sh all`      | L0 + L1 本机形态                     | L1 会碰真实端口与进程                               |
| `scripts/run_tier.py all`       | hermetic + 密钥扫描 + 真调用自检     | 单次约数分钟；并行会话的在途改动会让闸门变红        |
| `scripts/prepush.sh`            | 推前检查，含密钥扫描与历史 blob 扫描 | 默认不推送；失败先看真因，不要用 `--no-verify` 掩盖 |

> README 体量闸门：`≤500 行`（2026-12-17 改判，原 `<200`）。README 承载完整使用说明，
> 逐版本流水仍归 `CHANGELOG.md` 与 `docs/HISTORY-features.md`，不回到 README。

闸门红不等于网络问题。常见真因是根分区满、L0 出现 skip、或别人工作区的在途改动。
先看具体失败项，再决定是否只提交自己的文件。

## 二期候选（上游已有、本机未移植）

工作流 DAG 引擎（建议基于官方 `mcp` Python SDK 重写）、MCP 客户端、
Cloudflare Tunnel 发布、Skill 共享库、L1 自动提取（Hook 采集→LLM 提炼）。

## 安全边界（与上游的差异，均为有意设计）

1. **kill 的边界划在「谁的东西」上，不是「一律不做」**：
   - 端口枚举（`/api/ports`）**只读无 kill**——服务归 systemd/守护方管理，
     越权杀进程违反本机军规（`src/ports.py` 头注释即此意）。
   - 但**本机 Agent 自己的进程可一键结束**（`/api/resources/kill`，v0.13.52 起；v0.13.253 增强）：
     资源监控页列出运行中 Agent 的进程资源，支持 SIGTERM/SIGKILL 与批量结束。四道护栏：
     ① 只对画像归类为 Agent 的进程开放；② 杀前校 `/proc/<pid>/cmdline` 归属，
     不属于该 Agent 直接 404（v0.13.253 起与采集侧共用 `_proc_matches`/`_match_procs` 单一真源，
     并在杀前做一次新鲜 comm/cmdline 复核）；③ 目标进程**已不存在视为成功**（目标状态已达成，
     不是失败）；④ 前端二次确认 + 写端点鉴权（`writeauth`，fail-closed）。
     另：列表返回 `start_ticks`，kill 时携带则核对 `/proc/<pid>/stat` starttime，防 PID 复用误杀。
   - 一句话：**杀自己的 Agent 可以，杀别人的服务不行。**
2. **凭据不落前端**：凭据仅在 `.env`（0600）与被管 Agent 自己的 env 文件里，不引入机器名派生加密反模式；
   日志、导出、前端一律脱敏。
3. **写端点统一闸门**：未登录 401、用户库不可用 503；终端只认登录态；
   旧的 `TERM_TOKEN` / `HUB_PASSCODE` / `?token=` 一律不再接受。
4. **telemetry/hook 带鉴权选项**：`HOOK_AUTH_TOKEN` 留空时仅回环可写，对外接入必须设置——
   上游零鉴权的补课。

## 容易踩的旧口径

| 主题     | 旧口径（勿用）                            | 现行口径                                                     |
| -------- | ----------------------------------------- | ------------------------------------------------------------ |
| 记忆层级 | L1 / L2 / L3（2026-11-07 作废）           | M1 最近 / M2 库 / M3 画像                                    |
| 前端文件 | 直接改 `static/hub.js`                    | 改 `static/hub/*.js` 分片后跑 `scripts/build_hubjs.sh`       |
| 共享令牌 | `TERM_TOKEN` / `HUB_PASSCODE` / `?token=` | 登录会话 Cookie 或 HTTP Basic；旧令牌不再接受                |
| 进程管理 | pidfile                                   | `systemctl --user`；`status` 与 `is-active` 同口径           |
| 监听     | `--host 0.0.0.0`                          | `run_dualstack.py`（`V6ONLY=0` 双栈），退化由 `/health` 点名 |

## 纳管对象长什么样

实例侧栏的实体来自 `/api/agents` 实测，不是规划稿。按 `kind` 分为 Agent 与基础设施两组
（2026-12-17：31 个对象 = 23 个 Agent + 8 项基础设施）：

- **Agent（23）**：Claude Code、CloudCLI、Pi Agent、oh-my-pi、DSH、JCode、Codex CLI、Hermes、
  Grok CLI、Antigravity CLI、QwenPaw、CodeBuddy Code、QoderWake、OpenCode、PicoClaw、nanobot、
  ZCode、Kimi CLI、Cursor Agent、Goose、Reasonix、Prime Agent、Freehand。
- **基础设施（8）**：magpie 网关、Agent2API、Proxy Panel、Pi Web LAN relay、XERJ 文档检索节点、
  TDAI 记忆、文件管理、系统终端。

新装 Agent 不必改代码：把它放进画像扫描范围，`profiles` 会用 `/proc`、systemd、docker 三路判定
状态，`registry` 再决定它有哪些入口。判定失败时先看 `/api/agents` 的 `status` 与
`agentscan` 的探测结果，不要先怀疑前端。

## 知识索引

本仓的**施工判据与事故取证**沉淀在本机工作区的 `agent-knowledge/`（155+ 篇，本仓内无副本，
路径对本仓外部读者不可达——这是本仓的已知文档缺口，见 `docs/HISTORY-features.md` 顶部说明）。
下面按主题列出与本仓直接相关、且**结论可复用**的篇目（编号即文件名前缀）：

| 主题               | 篇目                                                                                                                                                                                                                                                          |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **架构与模块边界** | 157 静态服务深化（补成深模块）｜158 组装与领域路由分离（路由表不变量 + 惰性 include 的坑）｜169 纳管边界四维（只读须用负向测试兑换）                                                                                                                          |
| **测试与闸门**     | 92 两类测试假绿与派生检出判据失效｜101 e2e 试点的三个假绿与「API 先读」｜151 L0 依赖未跟踪文件该归 host_only｜152 ground truth 落进被测可读树 ⇒ 正对照恒真｜179 `setdefault` 撞 `override=True`：空操作伪装成夹具｜180 我报的隐患不存在（重复踩别人已修的坑） |
| **终端与 pty**     | 75 惯性尾巴被逐帧取整吞掉｜83 鼠标跟踪卡死与看门狗｜85/90 备用屏跨会话污染｜91 选不中/复制不动（鼠标回装清选区）｜96 OSC11 应答被pty 回显                                                                                                                     |
| **前端与界面判据** | 39 窄屏抽屉白遮挡与**分档偏好不变量**｜40 窄屏浮层残留与**浮层唯一性三条**｜100 flex 间距两个隐蔽来源｜153 换树未证明停稳 ⇒ 静态资源全 404 而 `/` 仍 200｜155 项目页 agent 下拉空框（同步渲染撞异步数据源）                                                   |
| **模型路由与网关** | 45 同 key 双网关冗余判定与 FCC 退役｜48 网关模型清单可观测化｜61 各 agent 模型统一设置口径｜69 模型设置持久化的三条调用通道与配置漂移｜161 pi provider 重名分叉｜177 HiRoute 融合报告的六处捏造（**外部评估不可轻信**的样本）                                 |
| **记忆与检索**     | 58 联邦化六批改造收口｜163 AMR 评估：格式契约 ≠ 检索系统｜172 D18 经验库接入记忆联邦                                                                                                                                                                          |
| **任务与闭环**     | 167 P0-2 成本度量（静默 0 即谎报）｜168 P0-4 证据分层（把「判不了」做成一等公民）｜170 P0-3 任务状态机｜171 P0-1 轨迹→数据集→经验库闭环｜174 经验抽取自动化与首次真实评估                                                                                     |
| **部署与运行**     | 41 自证层改内容指纹与四类静默失效｜72跨文件系统迁移（worktree 指针要改两处）｜94 单元改名：漏改不报错只静默变空｜160 停稳闸只认 inactive 而 SIGTERM 143 落 failed｜173 xray 无单元无自启致16h 空窗                                                            |
| **多会话与并发**   | 44 多会话编排审计与**单写者协议**｜120 并发写入取证与一次假红的自我拆穿｜72 迁移期的worktree 指针问题                                                                                                                                                         |
| **安全与鉴权**     | 37 写端点统一闸门与取证副作用纪律｜53 凭据闸门要「先取值再横扫」｜99 全仓密钥历史清理（改历史 ≠ 密钥安全）｜107 `.env` 覆盖致隔离失效的修法                                                                                                                   |

**读法建议**：先看本文的「安全边界」与 `docs/QUICKSTART.md`，再按上面的主题挑。
这些篇目的共同点是**每条都绑定取证日期与版本号**，改判时加横幅不删原文 —— 当结论与本机现状冲突时，
**以代码与实测为准**，不要照抄旧条目。

### 外部项目融合评估（结论摘要）

本仓的定位与边界是**逐份外部评估取证后裁定的**，不是拍脑袋。原文在 `docs/`：

| 上游                                             | 裁定                                                                                                                                                        | 原文                                                                                         |
| ------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| Zafer-Liu/Agent_Manager v0.3.0（Apache-2.0）     | **架构不融合**，只移植语义（数据模型/协议口径/交互），未复制源文件；桌面形态按 NAS 军规裁剪                                                                 | [`docs/Agent_Manager_融合评估报告.md`](docs/Agent_Manager_融合评估报告.md)                   |
| nathangtg/agent-hub @5bdc972（MIT）              | **赛道不同**（上游＝让 LLM 调工具的企业编排平台／本机＝管本机 CLI 的控制台），重叠 <15%。只取 2 个零依赖横切设施：熔断器 + 限流退避 ⇒ 落`src/resilience.py` | 本机工作区同名评估报告（本仓内无副本）                                                       |
| aliyun/ai-agent-handbook @e97f890d（Apache-2.0） | **文档站、代码层为零**（0 个 `.py`）⇒ 不能按组件融合，只能「方法论对标 + 知识通道」                                                                         | [`docs/AI-AGENT-HANDBOOK-融合评估-20261014.md`](docs/AI-AGENT-HANDBOOK-融合评估-20261014.md) |
| AgentMemoryRepo/agentmemoryrepo（MIT）           | **能融合但是格式层**，不是替换：它刻意不做检索层（SPEC 仅 1940 字节）⇒ 与本机 FTS/LIKE+TDAI 语义+RRF 不同层                                                 | [`docs/AGENT-MEMORY-REPO-评估-20261013.md`](docs/AGENT-MEMORY-REPO-评估-20261013.md)         |
| higress-group/HiRoute                            | **报告结论不可采信、不实施**：该报告对 hub 架构大面积凭空捏造，且 HiRoute 是替换网关的本地网关（接法在网关层，与本仓无关）                                  | 本机工作区 `agent-knowledge/177`                                                             |

> **一条元教训**（见 `agent-knowledge/177`）：LLM 生成的「本项目评估报告」可能整篇虚构本仓的类名与文件路径。
> 采纳任何外部评估前，先 grep 验证它提到的每个符号**确实存在**。

## 外部项目引入记录

（暂无。2026-11-20 删除 Filee v2.5.0「文件转换」子菜单，记录见 CHANGELOG v0.13.207。）
