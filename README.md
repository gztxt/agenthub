# Agent Hub（智管 Web）

单机多 coding agent 管理控制台：Python FastAPI + 原生 JS（无构建框架），SQLite 单写者，
systemd user 守护（无 systemd 也可前台运行）。语义移植自
[Zafer-Liu/Agent_Manager](https://github.com/Zafer-Liu/Agent_Manager) v0.3.0（Apache-2.0）——
移植数据模型/协议口径/交互语义，未复制上游源文件。

版本历史见 [`CHANGELOG.md`](CHANGELOG.md)；快速上手见 [`docs/QUICKSTART.md`](docs/QUICKSTART.md)。

## 边界

- **不代理模型推理**：Hub 不含任何模型，对话/终端依赖被管理 agent 自己的安装与凭据。
- **不替你装 Agent**：纳管对象必须本机自己装好、自己鉴权；Hub 只探测、挂载与留痕。
- **不做多租户**：单机单写者，不适合平台化/水平扩展/容器化交付。

适合：本机装了多个编码 agent、想要统一入口与长期上下文的个人或小团队（Linux）。

## 功能

- **纳管与探测**：画像驱动（`src/profiles*.py`），靠 `/proc` + systemd + docker 判定状态，不靠端口猜；
  入口含原生会话、终端（服务端 argv 的 PTY + WebSocket + 本地 xterm）、对话与外部 UI 跳转。
- **任务编排**：声明式 DAG（`src/tasks_dag.py`）+ 执行引擎（`src/tasks_*.py` 职责模块），
  验收三态，执行者不得自证 success；含租约、心跳、结算、恢复与孤儿清扫。
- **记忆中心**：M1 最近 / M2 库（FTS/LIKE + TDAI 远程语义 + RRF）/ M3 画像（`src/memory*.py`、`src/memfed.py`）。
- **技能与 MCP**：技能扫描/注入/用量（`src/skill*.py`）、MCP 服务器管理页、模型计量页；
  模型配置与网关 catalog 对齐检查（`src/modelcfg*.py`），外部服务缺失时降级不崩。
- **知识与借鉴**：知识库跨源检索；借鉴台 `/api/borrow/*` 只读分析目标项目，不写目标。
- **自证与健康**：`/health` 报版本、启动提交、代码指纹与滞后、监听模式、DB 与下游状态；
  写鉴权只认登录 Cookie / HTTP Basic，用户库不可用时 503 fail-closed（`src/writeauth.py`）。
- **运维件入仓**：DB 定时备份、watchdog、wip 快照、数据集同步等 unit 模板在 `deploy/systemd/`，
  登记见 [`docs/EXTERNAL-JOBS.md`](docs/EXTERNAL-JOBS.md)。

## 架构

| 层 | 组成 |
| --- | --- |
| 访问层 | 浏览器控制台 `static/hub.js`（`static/hub/*.js` 分片拼接）+ `static/hub.css`，浅色主题 |
| 接入层 | FastAPI `src/main.py` 装配路由，`run_dualstack.py` 双栈监听，统一写鉴权 |
| 领域层 | profiles / term / memory / tasks / skill / modelcfg 等职责模块，门面 re-export |
| 数据层 | SQLite `data/agents.db`（单写者）+ catalog 索引库；日志与终端录制落盘 |

零新第三方依赖是硬约束：HTTP 只用 `urllib`，依赖钉版见 `requirements.txt`。

## 安装

要求：Python 3.11+；Linux。systemd user 可选（无则前台运行）。

```bash
git clone https://github.com/gztxt/agenthub.git && cd agenthub
./scripts/install.sh --non-interactive        # 建 venv/、装钉版依赖、生成 .env、渲染 unit
# 可选：--enable-timers 启用备份/watchdog 等 timer；--port N --superadmin NAME --workspace PATH
```

安装器幂等：已有 `venv/`、`.env` 不覆盖，unit 渲染前备份。systemd user 不可用时
只渲染 unit 不启用，并打印前台启动命令。

启动与自证：

```bash
systemctl --user enable --now agenthub.service   # 有 systemd user 时
# 或前台：venv/bin/python3 run_dualstack.py
curl -s http://127.0.0.1:3102/health
```

浏览器打开 `http://127.0.0.1:3102/`，首登设置超管密码（用户名见 `.env` 的 `AGENTHUB_SUPERADMIN`）。

监听：默认 `DUAL_HOST=::` 真双栈（v4/v6 同一 socket）；无 IPv6 的环境可
`DUAL_HOST=127.0.0.1 venv/bin/python3 run_dualstack.py` 按 IPv4 单栈绑定。
端口读 `.env` 的 `PORT`（默认 3102），环境变量可覆盖。

## 配置

`.env` 不入 git，全部键分级见 [`.env.example`](.env.example)（核心/可选/高级）。
新装至少确认：`AGENTHUB_SUPERADMIN`、`AGENTHUB_WORKSPACE`、`PORT`。
可选外部服务（模型网关、远程记忆等）缺失时自动降级，终端与本地功能不受影响。
凭据只放 `.env` 或环境变量，不要写进代码与文档。

## 测试

```bash
bash scripts/run_tests.sh pytest        # 全量
```

分层口径见 [`tests/README.md`](tests/README.md)。提交走 pre-commit 全量 L0 闸门，
push 走 prepush 闸门（含运行代码与磁盘一致性检查）。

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

## 许可

上游语义来源 Zafer-Liu/Agent_Manager 为 Apache-2.0，归属声明保留在本文件首段。
