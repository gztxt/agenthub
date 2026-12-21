# CONTRACTS — 可执行操作契约（v0.13.192 / 2026-11-07）

> 本文件只收录**仍然有效的契约**，每条标版本与取证日期。本机 155+ 篇施工判据不搬迁，
> 只在 `技术文档/agent-knowledge/` 留原文；引用前回原文核到 file:line。
> 与代码目录互校：凡本文点名的文件路径不存在，CI 失败（`tests/test_contracts_paths.py`）。

## 1. 任务状态机

`pending → running → verifying → submitted → success`；旁路 `failed → replan → running`、`blocked`、`cancelled`。

- `running` 只能由 runner 写（`src/tasks_runner.py`）。
- `submitted → success` 只有接受者（非执行者）可写：`src/tasks.py`（P1-4，见文件内 §P1-4 注释）。
  执行 Agent 的工具输出里出现 "done/success" 字样**不改变**状态。
- 终端态：`success / failed / blocked / cancelled`（`src/tasks_tiers.py`）。
- 失败必须带证据（日志尾/命令/判定理由）；无证据的失败显示「中断」而非「失败」。

## 2. 记忆层（M1/M2/M3，2026-11-07 起唯一口径）

| 层 | 名字 | 内容 | 写入者 | 现有模块 |
|---|---|---|---|---|
| M1 | 短期工作记录 | 会话摘录、终端摘要、任务轨迹（默认 30 天） | hub 自动 | `memory.py` / `sessions_store` / `term_record` |
| M2 | 长期知识经验 | **FTS/LIKE + TDAI 远程语义 + RRF**（2026-12-13 T-21 改判：本机无向量实现，turbovec 已删），可按 Agent/项目/任务过滤 | 归档任务或人工钉住 | `memindex` / `memfed` / `kb.py` |
| M3 | 稳定用户与环境画像 | 稳定偏好、环境事实、禁止项 | 仅人工或带引用的晋升 | `memory_archive` 晋升结果 |

- 外部 Wiki 仍是权威知识库；本模块只存引用与摘要，不复制 Wiki 正文、不建第二 Wiki。
- 检索结果必须带来源层标签（短期工作记录/长期知识经验/稳定用户与环境画像）。
- 无嵌入服务时 M2 退化为 FTS，界面标明「未启用语义」，不得声称 RRF 已融合。
> **2026-12-13 T-21 落地横幅**：`/api/memory/search` 与 `/api/kb/search` 回包新增
> `semantic_state`（`remote_tdai` / `none_degraded`）与 `semantic_note`，判据是「TDAI 这一路
> 真跑通」而非「结果非空」；前端两处检索提示行据此显示「未启用语义（仅词法）」。
> 判定实现 `src/memory.py:semantic_state_of()`（单一来源，`kb.py` 复用）。
>
> **2026-12-13 T-33 裁定 · 模型域不进编目**：`catalog` 的 `src.domain` 只有
> agent/doc/log/memory/project/session/skill/task 八个域，**不含 model**；
> 模型清单的权威是 `modelcfg`（配置）与网关 `/v1/models` 实时清单，
> 由 `modelgate.status()` 在 `/health` 报 `model_gate`。不补 `catalog` 适配器的理由：
> 编目是「内容可检索」层，模型 ID 不可检索、且每次网关变更都会让编目产生无意义的滞后告警。
> 对账口径见 `src/datastore.py:domain_drift()`（代码声明面 vs `src.domain`，
> 结果在 `/health.catalog_domains`）。
- 旧口径「L1 本地 / L2 FTS+向量+RRF / L3 压缩重建」与 DESIGN 旧 L1/L2/L3 已作废（加横幅不删）。

## 3. 鉴权档（两档，无完整 RBAC）

| 档 | 凭据 | 能力 |
|---|---|---|
| 本机操作者 | 登录会话 Cookie `hub_session` / 机器 HTTP Basic（用户名+密码） | 按用户 perms 授权 |
| 观察者 | 无凭据，且来源为回环（127.0.0.1 / ::1 / v4-mapped） | 读；非回环一律 401（v0.13.192 起） |

- 读门：`writeauth.read_gate`（v0.13.192）——回环匿名保持一个版本；`HUB_READ_TOKENS=0` 整门回滚。
- 写门：`writeauth.write_gate`（fail-closed；未配凭据 = 503 不放行）。
- 双栈 `HOST=::` 下 v4 回环连接的对端实测是 `::ffff:127.0.0.1`，回环判定必须含 v4-mapped 形式（v0.13.192 修复）。

## 4. 出站 HTTP

- 唯一入口目标：`outbound` 客户端（超时/重试上限/体大小/脱敏日志）。
- 现状（2026-11-07）：18 个模块各自 `urlopen`，收敛在 P3 批次，顺序 `hubmcp → vitals → gwprobe`。
- 新写接口必须声明：读或写、所需档位、是否进审计；缺声明在启动时拒绝注册（测试闸门，P4 落地）。

## 5. 重启护栏

- `term_sessions > 0` 时禁 `systemctl restart agenthub`；唯一入口 `scripts/hub-restart.sh`。
- 强杀在跑会话必须显式 `HUB_RESTART_FORCE=1`。

## 6. 版本与文档防漂

- `VERSION` 唯一在 `src/main.py`（v0.13.192）；文档引用版本号必须带取证日期。
- 本文点名的文件若失效，`tests/test_contracts_paths.py` 必须转红（只校文件名不校行号，行号漂移由 L0 测试钉）。
