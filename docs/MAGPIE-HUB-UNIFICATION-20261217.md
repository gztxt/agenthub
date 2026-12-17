# agenthub × magpie 统一融合落地方案（2026-12-17）

> 版本：v0.13.251｜关联：`docs/MAGPIE-HUB-FUSION-PLAN-20261120.md`、`docs/MAGPIE-INTEROP-20261127.md`

## 1. 定位与职责边界（统一口径）

| 维度 | agenthub（:3102 / :3103） | magpie（:3425 / :3430 / CLI） |
|---|---|---|
| 核心角色 | 运行面：Agent 画像/PTY 终端、协同 DAG、任务调度、知识库、技能中心（独有扫描/治理）、MCP 进程内聚合调用/ACL、统一鉴权/UI | 控制面：模型网关、provider/账号/额度、路由组、逐调用用量账本、记忆控制面、会话、Library（技能/MCP/指令向各 agent 分发） |
| 数据真源 | `data/agents.db`、`data/catalog.db`、hub 记忆/技能治理表 | `~/.config/magpie/library.json`、`usage.jsonl`、`memory/`、`settings.json` |
| 写面 | 模型配置写者（`MODELCFG_WRITER=magpie` 时委托 magpie；jcode 的 `providers.ccr` 由 hub 补写例外）、技能/MCP 治理与软链（magpie 托管技能委托 magpie CLI） | 模型/账号/路由/用量账本、库内技能/MCP 分发（唯一下发权威） |
| 重叠项选择 | 计量/成本：**选 magpie 账本**（hub 只聚合展示）；技能分发：**选 magpie Library**（hub 做列表/治理，写目标委派）；MCP：**两个执行面并存但职责分离**（hub 管进程内 `/mcp/*` 调用/ACL；magpie 管 agent 侧 router 分发），页面上并排可见并标重名 | 记忆：hub 联邦搜索只读 magpie 记忆并过滤 superseded/archived；不替代 magpie 记忆写入 |

## 2. 本轮改动（P0 → P1 → P2）

### P0-1 模型计量切 magpie 账本
- 新增 `src/magpie_usage.py`（纯聚合：`overview`/`recent`/`group_summary`，`source=magpie_usage`，`attribution=magpie_agent`）。
- `magpie_client.usage_rows()` 补 `duration_ms`、`cache_write_tokens`、`_cost_missing`。
- `modelcalls`、`/api/monitor/model-calls`、`runlog.runlog_cost` 改读 magpie usage；失败 fail-closed（`rows_ok=False` + note / 503），不写 0。
- 实测：1 天 1445 行，by_agent 含 Antigravity CLI / Pi Agent / oh-my-pi / CodeBuddy 等。

### P0-2 模型写者收敛
- `modelcfg.MAGPIE_WRITABLE` 扩为 9 家：claude/codex/pi/jcode/grok/hermes/opencode/dsh/codebuddy。
  留 hub 的 4 家：qoder（native 名）、cursor（magpie 拒 `magpie/` 形式）、omp（argv-only）、kimi（ccr 别名块需 hub 补 models 段）。
- `_magpie_cli_model()` 统一传 `magpie/<bare>`（临时 HOME 实测裸 ID 会被判定 disconnected；`magpie/group/*`、`magpie/auto/*` 可用；`[1m]` 后缀不传 CLI）。
- `modelcfg_shape`：`MODEL_ID_RE` 允许尾部 `[1m]`，新增 `strip_context_suffix`/`normalize_for_compare`/`models_equal`；`VALUE_PREFIX` omp/opencode 改 `magpie/`。
- `modelcfg_verify`、`modelgate.normalize` 统一归一后比较。

### P0-3 记忆联邦过滤
- `memfed._search_rg_text` 对 `magpie_memory` 源解析 frontmatter `status`，仅保留 active/candidate（实测 322 文件中 superseded 123、archived 7）。

### P1-1 技能分发收归 magpie
- `skill.MAGPIE_AGENT_ROUTES` 映射 7 家路径与 magpie home 一致的 agent（qoder 路径不同不映射）。
- `skill_install`/`skill_remove`：源技能 realpath 命中 `library.json` ⇒ 委托 `magpie_client.library_skill_set_agents()`（`magpie library skill agents <name> ...`），写后回读软链校验，失败 502 fail-closed，返回 `via: "magpie"`。
- 未托管/未映射路由保持 hub 软链路径；既有 L0 全过；新增 `tests/test_skill_magpie_delegate_l0.py`。

### P1-2 MCP 去重与职责边界
- `GET /mcp/servers` 新增只读 `magpie_library`、`duplicates`、`magpie_error`、`boundary`。
- MCP 页面新增只读「magpie Library · MCP 分发」表并标 `in_hub`。
- 新增 `tests/test_mcp_magpie_boundary_l0.py`。

### P1-3 UI 统一入口 / 清理 dead API
- 删除误标的 `_RETIRED_PREFIXES` + `retired_endpoint_headers`（`/api/memory` `/api/skill` `/api/mcp` `/api/monitor/model-calls` 仍在役）。
- 删除无调用方的 `/api/magpie/summary`；保留 `/api/magpie/ui`（回环或已登录用户可拿带 key URL）与 `/api/magpie/status`。

### P1-4 CCR 残留清理
- `api_models.py` 删除 `_CCR_CONFIG_DB`/`_ccr_display_names`/`_fallback_catalog`/`_merge_catalog`；`_fetch` 只认网关 `/v1/models`。
- `/health` 的 `ccr_gateway` 改名 `magpie_gateway`（`model_gate` 取数同步）；注释/gwprobe 文档同步。

### P1-5 magpie web 安全收口
- `magpie.service`：`--web=127.0.0.1:3430`（重启后 `ss` 实测仅回环；`:3425` 仍对外提供网关）。
- 源码不再硬编码 `MAGPIE_WEB_KEY`：`agenthub.service` 通过 0600
  `EnvironmentFile=/home/gztxt/.config/magpie/agenthub-web.env` 注入（值与 `magpie.service` 同，
  未打印/未轮换；`deploy/agenthub.service` 只镜像路径不含密文）；`api_magpie._key()` 读环境变量，未配 503；`profiles._panel_url()` 按 `panel_key_env` 运行时拼 `?k=`；`/api/magpie/ui` 保持回环地址（不再改写成请求 Host）。
- 实测：`web_keyed=303`、`web_nokey=401`、`3425/v1/models=200`；新增 `tests/test_magpie_security_l0.py`。
- 重启后实测补充：dual-stack 下 IPv4 客户端呈现为 `::ffff:127.0.0.1`，原 `ip_address(host).is_loopback`
  返回 False ⇒ `/api/magpie/ui` 对本机误判 403；已改为先解 `ipv4_mapped` 再判，并补 L0 用例。

### P2-1/2/3
- **成本精确化**：`cost_backfill.match_task` 支持任务带 `caller_key_name`/`gateway_key_name`/`key_name` 时按账本 `caller_key_name` 过滤收敛（唯一 exact ⇒ `exact`；同 key 多条仍 `approx` + `key_matched`）。
  - **2026-12-17 补：每任务短命 key（默认关闭）**。`COST_EXACT_KEYS=1` 时 `src/cost_keys.py`
    在派发 `task-<trace>-<task>` 时调用 `magpie gateway-key issue --ttl 6h --name hub-<tag> --json`，
    key 名写入 `tasks.caller_key_name`；TTL 到期自动失效，无需清理。
  - 逐家实机验证（caller 列出现 `hub-cost-probe`）：claude-code 用 `ANTHROPIC_API_KEY`；
    codex 用 `MAGPIE_RUN_KEY` + `-c model_providers.magpie.env_key="MAGPIE_RUN_KEY"`；
    dsh 用 `MAGPIE_GATEWAY_KEY`（settings.yaml `apiKeyEnv`）。
  - 排除：pi 的 env 不被采纳（只有 `--api-key`，密钥会进 argv）；omp/codebuddy/grok/hermes/cursor
    的鉴权来自静态配置。签发失败只记日志、不阻断派发；key 只进子进程 env，codex argv 只带变量名。
- **magpie 保留期**：`magpie settings set gatewayKeepDays 30`、`gatewayKeepMB 2048`（原 -1 无上限）。
- **配额闸门**：`recent_failures()` 尾读 `usage.jsonl` 最后 2MB（`MAGPIE_ERR_TAIL_BYTES`），截断半行丢弃；新增测试。

## 3. 验证与生效状态

- 定向测试：`tests/` 下相关 14 文件 322 passed + 15 subtests；cost/interop/plan 42 passed；安全/画像 37 passed。
- 前端重建：`bash scripts/build_hubjs.sh` → `static/hub.js` 14,024 行 md5 `bbbcbe8c`。
- 生产：`magpie.service` 已重启验证 `127.0.0.1:3430` + `:3425` 200；`agenthub.service` 已
  `daemon-reload`（新增 0600 `EnvironmentFile`，`deploy/agenthub.service` 镜像），但 hub 进程在
  本会话 cgroup 内且有活终端（`term_sessions=1`），按军规**未重启**，新代码待下次
  `term_sessions=0` 时执行 `bash scripts/hub-restart.sh --reason "v0.13.251 magpie 融合"` 后生效。
- L0：`ran=5023 skipped=0 failures=0 errors=0`（validity=pass，收集器 5103=5103）；
  L1 host：`ran=79 skipped=1 failures=0 errors=0`。

## 4. 回滚

- 代码：单 commit revert；各文件同目录 `.bak-20261217_*` 备份。
- 服务/配置：`~/.config/systemd/user/{magpie,agenthub}.service.bak-20261217_221615-*`；`~/.config/magpie/settings.json.bak-20261217_*-retention`。
