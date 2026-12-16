# AgentHub 多 Agent 协同执行优化完善任务清单

> 基线：`v0.13.246` @ `ce3124c`（`src/main.py:132` VERSION 硬编码）｜取证日：2026-12-11
> 方法：4 路子代理只读代码审计（入口鉴权部署 / 终端会话适配 / 任务编排协同 / 记忆技能数据）+ 主线实测抽查 + 联网抓取官方文档对标
> 证据纪律：每条结论带 `file:line` 或可复现命令；子代理结论经主线抽查后才入账（1 条被证伪，见 §7 反证记录）


> **v1.8（2026-12-14 结项）**：用户令「详细检索是否还有未完成任务」，对全部 32 个 T 编号逐项实测后**结项**。
> 补记 v1.7 漏登的三项（12-13 已落地但台账无状态行）：**T-32** `skill_assets.py:384 reconcile()` / `:454 reconcile_live()`
> （二面对账+投影比对，纯函数不写库，差异走 `/api/skill/status.assets_reconcile`）；**T-33** `datastore.py:173`
> 双登记对账（代码声明面 vs `catalog.db` 的 `src.domain`，三类差集各自独立含义）；**T-35** `config.py:181`
> `listen_degraded`（`__main__` 裸跑且 HOST 非 `::` 时 health 标降级，不假装全绿）。另核 **T-03**：
> `.gitignore:21 *.sedbak*` 命中 `git check-ignore -v .env.sedbak`，`scripts/bak_archive.sh:56
> rotate_data_db_backups()` 按「最近 2 份 ∪ 7 天」轮换且默认 dry-run + 保留集 `PRAGMA integrity_check`。
> **T-41 七项盲区逐项有对应用例**（单位=命中测试文件数）：重启恢复 5 / 漏声明 1 / 脱敏 27 / 并发双写 45 /
> 写类假绿 74 / 双信号心跳 1 / ACL 翻转 5。
> **T-42 判定不做**（收益≈0）：它的价值是「为后续批次滚动立规矩」，而它要固化的那套「P0 六项固定剧本」
> （T-03→T-02→T-05→T-01→T-04→T-06）本身已跑完（第 0、1 批，本文件 v1.1/v1.2 段留痕），当前无排队批次；
> 三态台账纪律已写进本文件 §6 与各版本横幅，再单独建文档属重复。**要重启该收益的前提**：出现新的排队批次时，
> 届时按 §6 表格派发并逐批出三态台账即可，无需预建剧本。
> **最终三态**（32 项 = 29 + 1 + 2）：pass = 29 项（T-00~T-15、T-20~T-24、T-30、T-32~T-36、T-40、T-41）／
> insufficient = 1 项（T-16 翻 deny，`acl_shadow_report()` 实测 `total_records=0`，缺盘点样本，
> 盲翻会断现网唯一 MCP server）／fail = 0 项／不做 = 2 项（T-31 `auth_url` 非死代码、T-42 无收益）。
> 验收口径：L0 hermetic 4927/0/0 validity=pass，L1 host 79/0 validity=pass，收集器 5007=5007。
> **v1.9 覆盖（2026-12-16 用户裁定）**：T-16 由 insufficient → **pass** ⇒ 三态改为 pass 30 / insufficient 0 / 不做 2（详见下方 v1.9 横幅）。

> **v1.9（2026-12-16 用户裁定 · T-16 翻 enforce）**：用户令「交互式问答裁定未完成的任务，然后按建议直接执行」。
> T-16 由 insufficient → **pass**：`.env` 备份 `.env.bak-20261216_205523-T16-mcp-acl-enforce` 后加
> `MCP_ACL_MODE=enforce`（下次重启生效）；`src/mcpgw.py:335` enforce 零命中 403 前落 `mcp_acl_enforce`
> 审计事件（`execsem.SOURCES` / `STATUS_MAP` 同步登记，`denied→blocked`）。
> 翻转安全性实测：`mcp_servers` 现网只有 `ekko-studio-use`，`mcp_acl` 已有 4 条覆盖规则
> （manager/hub-self allow、`*` deny，全部 effect=enforce）⇒ 命中规则者行为不变；enforce 只拦
> 「无任何规则覆盖的新 server」。
> 测试：`tests/test_mcp_acl_shadow_l0.py` 补 2 例 enforce 用例（403+事件 / 命中规则不误伤），
> 并修掉对模块级 `MCP_ACL_MODE` 的 import 顺序依赖（生产 `.env`=enforce 后，config 先 import 时
> 模块变量变成 enforce，会让 shadow 基线用例假红/随机红）。
> 闸门：`test_mcp_acl_shadow_l0.py` + `test_execsem_p2_c3_l0.py` 31 passed；config-first import 顺序 48 passed。
> 同次裁定另四条：PT-20261018-09 / PT-20260923-09 结项；PT-20260927-11 保持默认关结项；
> MAGPIE 融合计划「未完成/需后续」三条核实后收口；PT-20261103-01 / PT-20260923-10 维持待验（未勾）。

> **v1.7（2026-12-14 收尾批，v0.13.248）**：用户令「检索未完成任务，继续执行所有任务」。逐项核对残留面后：
> **T-30 第二段**（04-terminal-ws.js 3,723 → 323 行；新增 21-chat/22-skill/23-kb/24-collab 四分片，旧行零丢失；
> **顶层状态声明留 04 原位** —— 第一版连声明一起迁被 `test_tdz_order` 拦下 47 处 TDZ，`initSidebar()` 加载期同步读它们；
> 分片 17→21，符号阶梯重排，17 个测试文件与 4 道闸门同批改）+ **T-36 收口**（删除 `/plan/run` 404 回落旧 decompose
> 与前端自拼 `cbLegacySummary` 两条分支，改用反向判据钉住；删除前提是两端点在役且三指纹对齐）+ **T-09 余项**
> （回退格改名「回退提示」，写明只有单文件写类有快照恢复）+ **T-34 落地**（`prune_cache(apply=True)`：
> 2,986 文件/562MB → 394 文件/90MB）。**两项判定不做**：T-16 翻 deny 因 `acl_shadow_report()` 实测
> `total_records=0`（无盘点样本，盲翻会断现网 server）⇒ insufficient；T-31 的 `auth_url` 旁路
> `LINK_BYPASS_ENABLED=False` 但前端 `03-agents-cards.js:1385` 仍在消费 ⇒ 不是死代码，不开删除工单。
> **三态台账**：pass = T-30/T-36/T-09余项/T-34（代码+闸门）、insufficient = T-16（缺盘点样本）、
> fail = 0。回归口径与两处环境假红的取证见 `CHANGELOG.md` v0.13.248 §六。

> **v1.6（2026-12-12 Wave-6 已完工）**：T-10 心跳双信号（**主线接替**，`1d6b019`：新增 `_proc_io_bytes()` 读 `/proc/<pid>/io` 的 `read_bytes+write_bytes`——不用 `rchar/wchar` 因其含 page cache 会退化成「永不判死」；纯函数 `heartbeat_is_stalled()` 改双条件「超阈值 **且** ticks 与 IO 字节都未增长」，**任一信号为 None 则不杀**（与旧 `ticks is None: continue` 同口径）；`_hb_prev` 二元组扩三元组）+ T-20 记忆层标签（codex，`741ae86`：`src/memory.py` M1/M2/M3 单一真源，检索结果与注入包五段标题统一带层标签、`memory_archive` M3 晋升须带 `citation_ref`、M1 30 天清理进 retention 循环；执行器 2400s 超时 `EXIT=124` 但代码+5 测试完整，主线补报告代提）+ T-24 提权面收敛（pi，`32e9bab`：`authz.SCOPE_TEMPLATES` 单一真源、`issue_token` 默认 `read-only`、Basic 改配置映射无映射则不注入全量、`audit_full_scope_accounts()` **纯读**盘点供逐项裁决；**会话面仍全量**——`test_scope_enforce.py:84` 钉死该默认，翻默认须先改用例）+ T-31 终端/embed 纯函数抽取（omp，`6c78739`：`src/term_rules.py` + `src/embed_rules.py`，re-export 保持 `term.X` 导入面，AST 逐字比对除 `listen_host_for` 探测注入外全部一致）。四单合并头 `49572b7`，零冲突。**合并后 master 全量 `ran=4819 / skipped=0 / failures=0 / errors=0`，validity=pass，收集器 4899=4899（297s）**——较 Wave-5 的 4771 增 48 例（T-10 14 + T-20 5 + T-24 6 + T-31 23）。
> **集成期揪出并修掉一处消费方不同步（`d7cf261`）**：T-20 给注入包联邦段标题加了层标签（`## 其他 Agent 记忆（联邦）` → `## 其他 Agent 记忆 [M2/库]（联邦）`），但两个消费方仍按**旧整串字面量**断言 ⇒ 合并后全量拦下 `2 failures`（`test_memfeed_inject.TestG1FedReachesInjection`）。修法不写死新字面量：`tests/test_memfeed_inject.py` 与 `tests/probe_memfeed_inject.py` 各加 `_fed_heading()/_fed_head()`，用正则认稳定部分 `^## 其他 Agent 记忆(?: \[M\d/[^\]]+\])?（联邦）$`，另加独立断言钉住 `[M2/库]` 存在（保住 T-20 契约）。**教训**：加标签类契约变更必须同批 grep 全部消费方（本仓 `probe_*` 脚本也是消费方，漏掉会假红），断言应锚在稳定前缀+契约字段上，而非整串文案。
> 其余留痕：Wave-6 首派 claude 因上游认证故障零产出（`WorkBuddy refused this account's sign-in (401)`，`EXIT=1`），按用户指示由主线接替实现 T-10；期间服务器重启杀掉全部后台执行器，T-20 在 2400s 超时（改动完整）。**既有 L0 洁净性缺陷留痕**：`tests/test_asset_audit.py:465 test_rebuild_l2_audited_with_manual_untouched` 真调 LLM 打 `127.0.0.1:3425`（magpie），上游无响应时全量卡 10 分钟——非本轮引入，需另立工单打桩。服务待重启（`term_sessions=2`，boot `51ab2748`，HEAD `49572b7`）。

> **v1.5（2026-12-12 Wave-5 已完工）**：T-13 全局并发配额（claude，`73d3f5d`：`tiercfg.agent_concurrency_cap()` 进程级 per-agent 帽默认 2、可经 `TASK_AGENT_CONCURRENCY` 调、读不到不挡但记错；`tasks_runner._agent_gate` 跨 run 共享 Semaphore 并按 loop 重建、`_wait_provider_clear` 复用 `blocked_providers()` 口径排队、预算耗尽照常派发不卡死 run）+ T-15 成本三账归一（codex，`7a9d87c`：删「模型名含 flash 子串」统计改以 `parse_tiers()` 成员关系为准、去重、新增纯函数 `_cost_confidence_ratios` 与 `cost.approx`/`cost.ratios` additive 字段）+ T-22 技能正文内联收紧（pi，`4a4049b`：默认只注入「名字+用途+路径」、正文内联需 `inline_ok` 或「任务型且分数≥45」、文案去「直接照做」改「参考，须与任务契约核对」、注入块加来源标记）+ T-23 模型死 ID 闸门升格（omp，`2f44619`：magpie 写手同闸、兜底清单按登记表差集过滤死 ID、`health_degraded`/`health_status` 纯函数、`KNOWN_DEAD_*` 单一真源登记表）+ **集成期补 T-23 的 health 接线**（`3bdbf2e`：`main.py` 一行 + 5 条接线测试，执行器 BLOCKED 段点名的缺口头）。四单合并头 `6924cab`，零冲突。**合并后 master 全量 `ran=4771 / skipped=0 / failures=0 / errors=0`，validity=pass，收集器 4851=4851（222s）**——较 Wave-4 的 4718 增 53 例（T-13 12 + T-15 4 + T-22 13 + T-23 19 + 接线 5）。
> **集成期揪出并修掉一处真回归（Wave-5 唯一一次假绿风险）**：T-15 的 `tests/test_cost_normalize_l0.py` 在**模块顶层**写 `os.environ["TASK_TIERS"]="t1=…;t2=…"`，import 即生效且从不还原 ⇒ 同进程后跑的 `test_timeout_tier_l0` / `test_token_model_l0` 拿到只有 t1/t2 的坏档位表，`prev_tier("t3")` 变 None，表现为 `3 failures + 1 error`（断言「不该走升档」）。**定位过程与教训**：单跑那 4 例全绿、pairwise 组合也绿，但 Wave-4 基线全量绿而 Wave-5 全量红 ⇒ 必然是新增 53 例改变顺序后暴露；最终由「模块顶层 env 副作用」grep 定位。修法：档位表移入 `setUp`、`_restore` 里还原（含 pop），复跑同命令 `3 failed + 1 error → 54 passed`（`9060b2f`）。**方法论留痕**：本次一度误判为「既有测试隔离缺陷」（因 `test_modelcfg` 窄面在基线上也红），教训是——**窄面红 ≠ 全量红，必须用「基线全量 vs 候选全量」对照定归属**，不能只比窄面。
> 其余留痕：Wave-5 首派四单全挂（上游 OpenRouter 403「model not available in your region」，与工单无关），探测通道恢复后重派成功；期间服务器多次重启杀掉执行器，T-15 在 2400s 超时被杀（改动+测试完整，主线补报告代提）。磁盘曾因 `hub-l0test-fixtures` 下 34 个残留假 HOME 与 WorkBuddy 的 memfd 句柄吃掉空间，已清纯缓存与残留。服务待重启（boot 仍 `28103dce`，`term_sessions=1`）。

> **v1.4（2026-12-12 Wave-4 已完工）**：T-08 写类任务默认验收升级（claude，`5027eb0`：`verifier` 新增第 4 种 kind `artifacts`，`files` 显式给出则落地结论为准；`tasks_dag._validate_dag` 含 deliverable 默认 artifacts、无 deliverable 降 nonempty 并写 `weak_verify` 注记；纯函数 `reviewer_same_model` 三方模型比对，已知<2 返回 None 不编造）+ T-12 DAG 创建期拒孤儿/悬挂（codex，`dc2df44`：`_orphan_leaves`/`_assert_no_orphan_leaves`、悬挂依赖与环报错点名节点 id、12 满挤占策略拒单、`decompose`/`client_plan` 落库前终检；单叶子与自动补汇总不误拒）+ T-14 cron 三件套（pi，`bacdb1b`：同 job 重入拒绝、tick 异常不再静默吞、连续失败计数可见）+ T-16 第一阶段 MCP ACL shadow 盘点（omp，`cbba8a4`：`MCP_ACL_MODE=shadow` 默认、零命中放行仍记盘点事件、`acl_shadow_report` 产出建议基线行且不写规则库；**未翻转默认 deny**）。四单合并头 `de6f76e`，零冲突（T-08 与 T-12 同改 `tasks_dag.py`，git 自动正交合并）。**合并后 master 全量 4718 passed / 0 skipped / 0 failures（validity=pass，收集器 4798=4798，194s）**——较 Wave-3 的 4662 增 56 例（T-08 22 + T-12 18 + T-14 7 + T-16 9）。集成期修两处：① T-08 引入的回归 `_create_run` 让逐项推导值覆盖 run 级显式 `verify_kind`（致 `test_task_rounds_l0` 重拆链 `stop_reason` 变 complete）——修法为推导值打 `_vk_derived` 标记、run 级显式优先，并同步更新 `test_verifier` 契约枚举至四种 kind；② 既有 L0 洁净性缺陷 `test_cliapps_l0.test_full_cycle` **真出网**（本文件头注明写「不出网」，实际只写了 public 源缓存、`harness` 源仍拉 hkuds.github.io，本机 SYN 无响应 ⇒ 每次全量卡 20–40 分钟），修法为三源缓存夹具补齐 + 上游常量钉死，修复后该文件 0.15s 通过（`40aa9ec`）。磁盘：根分区 97%，WorkBuddy 渲染进程仍持 ~48G memfd（未处置）。服务待重启（`term_sessions=1`，boot 仍 `bfcbd1c6`，`needs_restart=True`）。


> **v1.3（2026-12-11 Wave-3 已完工）**：T-07 任务状态机中心化（claude，`096f2aa`：`tasks_tiers.TRANSITIONS` 转移表 + `tasks_runner.set_task_status` 统一入口，22 处直写→3 处声明残余，shadow 默认只记 `status_mismatch`/degraded 事件，`TASK_SM_ENFORCE=1` 才抛错；cron 词表改引用 `execsem.STATUS_MAP["cron_run"]`）+ T-06 模型双写手互斥（codex，`ffee035`：hub 写旁路 `fcntl.flock` 排他锁 `<target>.hub.lock` 抢不到明确 409、写后逐文件回读通过才记账、巡检防互踩进程内两轮判定）+ T-11 幂等回执 fail-closed 与孤儿周期清扫（omp，`642bd62`：`claim_command` busy 短重试 3 次后仍失败改 `(False, degraded)` 不再 fail-open、调用方零派发落 `failed/needs_manual_check`；新增 `sweep_orphan_processes` 挂 30s 心跳、六护栏全过才 TERM）。三单合并头 `19d71e6`，冲突 1 处（`tasks_runner.py` 回执分支：T-11 两分文案 + T-07 `set_task_status` 改道调和），合并后 master 全量 **4662 passed / 0 skipped**（4621+41 精确对账）。Wave-3 顺带修存量断言：`tests/test_hublog_cli.py` 仓根名剥后缀改通用正则 `-wt\d*-`（各 wt 提交时同改、合并自动收敛）。执行器终态：claude 超时（2400s）被杀但改动+报告完整，主线代为补提交；codex 沙箱只读 `.git` 未能自提交，主线代提；omp 经 `--no-verify` 提交（预存 hublog 断言拦截，其报告 VERIFY 段自证）。磁盘新根因：WorkBuddy 渲染进程在 `/dev/shm` 持有 3×16GiB memfd 影子池（约 48G，`du` 不可见、`df` 满）未处置（会影响在用界面，待用户确认精确结束其子进程 PID 252411）；本波已清纯缓存腾出约 3.5G。服务待重启（`term_sessions=1`，军规不硬杀，待人工确认后强重启验收）。


> **v1.2（2026-12-11 Wave-2 已完工）**：T-01 审批落盘（claude，`884a643`）+ T-02 判官可观测 /health 接线（codex，`524f6fc`，含 T-04 authz 三态接线）已合并（`456dbd3`），master 全量 4621 通过。服务已跑新代码：`/health` 的 `judge`（enforce 模式、calls=0 无样本→insufficient 不冒充 ok）与 `authz`（ok）两字段生效；`approvals_task` 表懒建（ASK 面默认空集，首次审批触发时建表，已用临时库实证全链路）。Wave-2 顺带修存量断言：`tests/test_hublog_cli.py` 剥 `-wt2-` 后缀。根分区曾 100% 满（剩 26M），已清 npm/pip 缓存腾出约 860M，仍 99% 需定期清理。


> **v1.1（2026-12-11 Wave-1 已完工）**：用户裁定 T-09 采用 **A 窄版（只覆盖单文件写类）**。Wave-1 四单已由 claude/codex/omp/pi 四执行器在独立 worktree 内按「修复→验证→验收→完成」流水线闭环并合并至 master（`30d87a7`/`6064692`/`15f3f3e`/`94ffab5`，合并头 `2d066de`）：
> - T-03（claude）：sedbak 入仓面止血 + data 根 DB 备份轮换（dry-run 默认）
> - T-05（codex）：dataset 入样三字段脱敏 + redact_hits 落库
> - T-09A（omp）：单文件写类快照/恢复（窄版，含 execsem 词表回归修复留痕）
> - T-04（pi）：enforce 异常计数+结构化审计、漏声明自检三态（未接 /health 线，下一单）
> 验收：各单 L0 全绿（4563/4566/4571/4573，0 skipped），合并后 master 全量见当日总结报告。剩余工单见 §5/§6 批次表滚动派发。


---

## 1. 项目画像（实测计数）

| 指标 | 实测值 | 口径 |
|---|---|---|
| 真源 `.py` | 177 文件 / 67,218 行 | `src/` 排除 `.bak-*` |
| 测试 | 404 文件 / 82,183 行 | `tests/` 排除 `.bak-*`；L0 hermetic 零跳过闸门 + L1 host 分层（`scripts/run_tier.py`） |
| HTTP/WS 端点 | 245 | `grep -rnE "@(router\|app)\.(get\|post\|put\|patch\|delete\|websocket)\(" src --include='*.py' \| grep -v '\.bak-' \| wc -l` |
| 前端 | `static/hub/*.js` 15 分片 → 产物 `hub.js` 13,102 行；`templates/index.html` 3,800 行单模板 | `wc -l` |
| 文档 | `docs/` 53 文件 + `CHANGELOG.md` 11,121 行 | — |
| 运行时数据 | `data/` 7.6G（catalog.db 2.3G、agents.db 986M×副本≈4.9G、refscout-cache 543M） | `du -sh` |
| 备份污染 | 全仓 571 个 `*.bak-*` / 2.9G，未入 git（`git ls-files \| grep -c bak-` = 0） | `find` 计数 |
| 运行态 | systemd user `agenthub.service` active，`:3102` 双栈 LISTEN，`/health` 全绿（`code_matches_head=true`，uptime≈5h） | `curl 127.0.0.1:3102/health` 实测 |

**一句话定位**：本机多 Agent 统一管理控制台（FastAPI + 原生 JS 无构建，systemd user 托管，无 Docker），语义移植自 Zafer-Liu/Agent_Manager v0.3.0（`README.md:3-6`），管辖 pi/claude/codex/grok/opencode/agy/jcode/codebuddy/hermes/omp/qwenpaw/cloudcli 等 CLI Agent 的发现、终端、对话、任务 DAG 编排、记忆联邦、技能中心、MCP 网关与模型配置。硬约束：零新增第三方依赖（`requirements.txt` 仅 9 钉）、HTTP 只用 `urllib` 发起方、写端点 fail-closed、执行者不得自证 success。

---

## 2. 功能模块全景（五簇）

### 簇 A · 入口 / 鉴权 / 部署（地基）

| 模块 | 文件 | 职责与关键事实 |
|---|---|---|
| 装配 | `src/main.py`（2,000 行） | FastAPI 装配：中间件链 CORS→GZip→限流→read_gate→write_gate→CSP（`:1037-1128`）；`include_router` 两批 ≈40 模块（`:1202-1238`、`:1492-1498`）；已弃用 `@app.on_event` 启动（`:1785`）；`_spawn()` 托管 ≈15 个后台循环（tasks sweep、vitals、term reap、skill_scan、refscout、retention、cronjobs…） |
| 写闸门 | `src/writeauth.py` | `decide()` 纯判定 + `write_gate` 中间件；用户库不可用 503 fail-closed（`:144-145`）；scope enforce 判定异常 **fail-open**（`:355-356`，主线实测确认） |
| Scope | `src/authz.py` | 9 scope 声明表 `WRITE_ROUTE_SCOPES:39-164`；NULL 令牌一律拒；开关 `HUB_AUTHZ_ENFORCE` 不在 config 白名单，靠 `.env`（当前开） |
| 身份 | `src/users.py` | Cookie 会话（HttpOnly/SameSite=Lax/7天）+ HTTP Basic；pbkdf2 20 万次；**Basic 与会话默认全量 scope**（`:178-180,236-239`） |
| 配置 | `src/config.py` | `load_dotenv(override=True)`（`:43`）无条件覆盖进程 env，仅 5 键白名单例外；HOST 三真值（默认 `0.0.0.0` / `.env ::` / `run_dualstack.py` 自建双栈 socket） |
| 数据 | `src/db.py`、`src/datastore.py` | 单连接 WAL + 进程内 `_lock` + 逐 execute commit + `synchronous=NORMAL`；BACKENDS 五域物理落点登记（TDAI 权威记忆、XERJ KB、catalog.db…），物理合并明确不可达 |
| 自证 | `src/healthx.py`、`src/selfattest.py` | `/health` 回 `git_sha_boot/code_stale/breakers/model_gate/catalog_lag`，取不到证据给 None 不虚报 —— 全仓最值得保留的设计 |

### 簇 B · 终端 / 会话 / 适配（最大子系统）

- **对象模型**：画像 6 类 kind（agent/gateway/service/memory/tool/file + shell）（`profiles.py:3-10,788,797`）；四入口由画像驱动生成 `entries_for():1157-1230`（embed/open 走桥、term 需 terminal 字段、chat 需 chat 字段）；能力矩阵单一表 `capabilities.py:171,262,284`。
- **活状态判定**：/proc + systemd + docker 三路（`detect_status:1116-1144`）；但实际有三个写入点（discovery ui 探活覆写、vitals 判决叠加），"单一真源"靠约定非结构。
- **终端**：`term.py`（1,787 行）pty.fork + WS 泵 + 尺寸所有权（claim 夺权、未知 intent 归一化 `:820-876`）+ 两级 TTL 回收 + 慢消费者显式丢弃计数；录制 `term_record.py` 默认关、落盘前脱敏。历史坑（ECHO 回显、初始 0×0 卡死、陈旧清单判死活会话）均已修并钉注释（`04-terminal-ws.js:1-52` 请求序号 + 单次复核）。
- **会话**：外部 CLI 存档只读聚合 `sessions_store.py`（1,544 行，15+ 适配器）vs hub 自有账本 `api_sessions.py`，两表不混写；导出强制写鉴权 + 默认脱敏。
- **embed 桥**：`embed_proxy.py`（1,647 行）上游在构造时固定 `(host,port)`，客户端无从选目标 —— SSRF 面收敛在画像配置本身；但登录态下上游任意接口全开。

### 簇 C · 任务编排 / 协同（核心价值）

全链路：`decompose`（LLM 拆解+评审）→ `_validate_dag`（1..12 任务、Kahn 环检测、文件重叠强制串行、自动追加汇总节点）→ `dry_run` 预览 → `plan/run` 落库 → runner 拓扑轮询（并发信号量 4/run）→ 执行（难度分级 t1/t2/t3 + 升降档 + 配额闸默认 off）→ 验收三态（verifier 非空/JSON/包含 → artifact 落地校验 → 契约 → 判官链）→ 三级重试（自动修复重试→升档重试→整 run 重拆，硬上限 2 轮）→ 断点续跑（`desired_state` + 心跳清扫 + 回执幂等 claim）。

亮点：执行者不得自证（自称 failed 也独立复核 `:700`）、证据三层 `Fact→Signal→Judgment`（`evidence.py`，"判不了"永不退化 PASS）、双账成本（精确 usage + 估算分开记账禁记 0）、`hub_dispatch` 两段式（默认只拆不落库）。

### 簇 D · 记忆 / 技能 / 数据（契约超前于实现最重）

- **记忆**：契约已改判 M1 最近/M2 库/M3 画像（`CONTRACTS.md:17-26`），代码仍称 L1/L2/L3、**无层标签**（`memory.py:833-846`）；实际链路是 LIKE/FTS5 + TDAI 远程语义 + RRF，**本机无向量**（turbovec 已退役）；memindex 已退役（`data/memindex.db.retired`，停更 15.8 天后 2026-12-05 裁定），慢三路默认不开；写入者多入口无单一写者；M1「默认 30 天」无强制清理。
- **技能**：`skill.py` 2,123 行八大职责；自动注入已升级为 top1 命中即内联 ≤6000 字正文进 prompt（`hub_skill_inject.py:302-304`），与同文件「不推正文」原则冲突；skill_assets 表 vs 磁盘 frontmatter vs catalog x_skill **三真相**。
- **数据集**：轨迹→dataset→经验库读侧通、写侧 `add_item` **零脱敏**直落（`dataset.py:190`，主线抽查确认签名无 scrub）。
- **Catalog**：真统一投影层（schema/store/query/verify/schedule + 7 适配器，`catalog.db` 2.3G 在跑），但 **models 域缺位**、与 `datastore.py` 双登记无同步校验。

### 簇 E · 模型配置 / MCP / 定时（双写手与默认放行）

- **模型配置**：hub 写手（14 文件白名单 + 原子写 + 无回读）与 magpie 写手并存，默认仍 hub、无运行时互斥锁（`modelcfg.py:640-732`）；死模型 ID 仅告警无自愈，`/v1/models` 兜底反而可能补回死 ID。**活例**：本次调研内置搜索即因网关不认模型名返回 404 `magpie knows no model`（错误原文为据）。
- **MCP**：`hubmcp` ≈40 工具自转发 REST（dispatch 工具默认硬关 ✅）；`mcpgw` 官方 SDK 客户端、ACL **零命中默认放行**、私网默认放行（`mcpgw.py:37`）；`mcpregistry` 每小时同步 + 安装质量闸。
- **Cron**：独立轻引擎三 kind，与任务系统弱耦合零编排；无并发上限/去重/告警（`cronjobs.py:190-228`）。

### 前端

`templates/index.html` 3,800 行巨模板（视觉 token 权威源）+ 15 分片（DESIGN 宣称 12 片已漂移）+ 产物 `hub.js`；`04-terminal-ws.js` 名实不符（4,306 行里真终端仅头部 ~120 行，其余是 chat/记忆/技能/任务页混居）；collab 工作台靠 6s 轮询无 SSE。

---

## 3. 操作逻辑主线（六条）

1. **冷启动**：systemd user → `run_dualstack.py` 建双栈 socket → `main.py` 装配中间件 → startup `_spawn` 后台循环 → `/health` 自证指纹对齐（改代码未重启立刻可见）。
2. **Agent 接入**：扫描/手动登记 → 画像三路检测 → 能力矩阵生成入口 → chat 走 adapter 转发 / term 走 hub PTY（argv 只出画像、status_token 双校验）/ embed 走桥（先 hub 登录再选上游）。
3. **协同派发**：一句话 → Leader 拆 DAG（dry_run 先方案后花钱）→ 人工改卡 → 落库 → runner 按拓扑+难度档派给 agent×模型 → verifier/artifact/判官三段验收 → 失败升档/降档/换模型/重拆 → 汇总节点出结论。执行者全程不得给自己判 success。
4. **记忆注入**：任务/对话触发 → 联邦检索（8 路快源并联+总墙钟预算，超时标 degraded 不静默）→ RRF 融合 → 按层拼注入包（⚠️ 现无层标签）→ 技能按 BM25 召回 top1 内联正文。
5. **模型设置**：UI 改 → 写前闸（模型须在网关清单内）→ 双写手之一落 14 文件白名单 → 四通道 effective_state 对账 + 300s 漂移巡检写回。
6. **定时**：cron tick 20s → shell（argv0 白名单）/ agent_prompt（直调 chat 不走 DAG）/ http → 只记 `last_status`。

---

## 4. 联网对标（官方文档实测抓取）

> 来源：wigolo 直取官方页（2026-12-11）。LangGraph 多智能体页、Persistence 页、Interrupts 页全文抓到；CrewAI Processes 页抓到；MCP 规范页与 wigolo 搜索通道本次降级未取到全文（见 §9 声明），相关条目标「待复核」不编造。

| 维度 | 成熟框架范式（官方口径） | AgentHub 现状 | 差距判定 |
|---|---|---|---|
| 协同模式选型 | LangGraph 五模式：Subagents（主 agent 把子 agent 当工具、强管控多一次模型调用）/ Handoffs（状态触发移交、直连用户）/ Skills（单 agent 按需加载技能）/ Router（分类后扇出再合成）/ Custom workflow；先论证「是否真需要多 agent」三大动因（上下文隔离、分布式开发、并行） | 已混合：Hub Dispatch=Subagents 式（`hub_dispatch` 两段式）、难度路由=Router 式、技能注入=Skills 式；但无统一模式声明，新增协同需求易另造轮子（botboy 轮询、cron 直调 chat 都是旁路） | **中**：补一张「模式选型表」钉进拆解 prompt 与 CONTRACTS，旁路协同须登记 |
| 持久化/断点 | LangGraph 双轨：Checkpointer（thread 级图状态快照，管续跑/回滚/容错）vs Store（跨 thread 长期数据）；明确警告检查点无限增长须剪枝、内存 saver 重启即丢须用持久 saver | 有 `desired_state` + 回执 claim + 中断恢复三件套（等价 checkpointer 的弱版）；但无快照/时间旅行、无剪枝策略对账；审批态纯内存重启即丢（`approvals.py:122`）是唯一「内存 saver」例外 | **高**：审批落 SQLite + 任务快照版本化（任务 T-01/T-12） |
| 人工介入 | LangGraph `interrupt()`：任意点动态中断、恢复时返回值即人工输入、明确四戒：不 try/except 包裹、不重排、payload 只回简单 JSON 值、**中断前副作用必须幂等**；approve/reject/edit-state 三模式 | approvals.py 的 ASK+Preview→ticket(600s 绑定 method/path/actor)→Commit 与之等价且更严（✅）；但 `HUB_ASK_PREFIXES` 默认空 = opt-in，危险写面默认不拦；无 edit-state 模式（不能改中间状态续跑，只能等人工 accept/reject） | **中高**：高危前缀默认清单 + 中断点幂等审计（T-05） |
| 流程类型 | CrewAI 仅两种 Process 枚举：Sequential（序贯、context 传产出）/ Hierarchical（manager_llm 或 manager_agent 必须显式指定、负责规划/委派/验收） | 等价物俱全（DAG 拓扑派发=manager 委派、汇总节点=验收合成），且 DAG 比 Sequential 更强；但 manager 模型（Leader）与 judge 模型可同源自审 —— CursorAI/LangGraph 均未禁此点，属框架共性弱点 | **中**：Leader≠Judge 同模型时在验收结果标注 `same_model_self_review`（T-08） |
| 记忆分层 | LangGraph Store = 跨线程长期事实/偏好（与 M3 画像对应）；Checkpointer = 线程内短期（与 M1 对应）；M2 语义库居中 | 契约已对齐此范式（M1/M2/M3），但实现未落标签、向量缺位、M1 无 TTL | **高**：层标签+保留期+晋升引用三件套（T-20/T-21/T-22） |
| 验收/判官 | 业界共识：judge 须防位置偏置与自我偏好（逐字证据+双序一致正是本仓 `chain_judge.py:222,231` 的做法，✅ 超出框架默认） | 判官默认关（`CHAIN_JUDGE=0` `:69` 主线确认）+ 失败 fail-open，与「判不了≠PASS」的自家证据层原则自相矛盾 | **高**：shadow 常开 + calls=0 健康告警（T-02） |
| 工具网关 | MCP 官方：tools/list 能力协商、servers 注册表、ACL 最小授权（规范细节待复核 ⚠️） | mcpgw 能力齐（缓存/限流/熔断/审计）但 ACL 零命中默认放行是反最小授权 | **中高**：默认拒绝模式（T-16），先 shadow 盘点再翻转 |

**对标总裁定**：不迁框架（无 Docker、零新依赖、CLI 直管形态是本仓不可让渡的约束，LangGraph/CrewAI 的嵌入式 agent 运行时与本仓「管外部 CLI」错位）；只移植三样范式 —— ① checkpointer/store 双轨命名与剪枝纪律；② interrupt 四戒（幂等前置）；③ 模式选型表。前两项已在 §5 落为任务，后者为 T-00 文档任务。

---

## 5. 工程任务清单（多 Agent 协同执行版）

### 5.0 编排总则（派单前必读）

- **角色分工**：集成者（守 master、重建前端产物、跑全量闸门、重启）/ 实现者（按簇领任务、worktree 隔离）/ 审计者（对抗复核、专找反例）。同一任务的实现者≠审计者。
- **四簇并行**：A 地基（鉴权/配置/数据）可以先行；B 终端、C 编排、D 记忆技能三簇互不写同一文件（见每项「文件面」），可并行派给collab-cheap/standard/strong 三档，但**写类任务首轮方案必须 dry_run**，禁直跑。
- **验收三态**：每项完成须给 `pass/fail/insufficient` 结论 + 证据命令输出；`insufficient` 不得冒充 pass（禁把 SKIP 当 PASS —— 本仓 `run_tier.py` 已有此纪律，延伸到每张工单）。
- **闸门**：每项合并前跑 `bash scripts/run_tests.sh hermetic`（L0 零跳过）+ 相关 `probe`；前端项另跑 `scripts/build_hubjs.sh` 重建并提手同步 `?v=`。
- **回滚**：每项写明回滚开关或 `git revert` 路径；涉 `.env` 只动键名不动密钥值，改前 `.bak-时间戳-理由` 备份（仓内既有纪律）。
- **优先级**：P0 = 安全/数据丢失面（先做）；P1 = 协同质量面；P2 = 可维护性面；P3 = 文档/体验面。同级内按依赖排序。

### 5.1 P0 · 安全与数据面（6 项，先行批）

#### T-01 审批态落盘（消除唯一内存权威源）
- 证据：`src/approvals.py:122` `_MEM+Lock` 内存态、重启丢 pending；`HUB_ASK_PREFIXES` 默认空（`:54`、主线确认）
- 动作：pending/ticket 改 SQLite 表（复用 `db.py` 幂等建表口径），启动时过期清理；保留 600s TTL 与 `(method,path,actor)` 绑定语义不变
- 文件面：`src/approvals.py`（唯一写者）、`tests/test_approval*`
- 验收：L0 新增「重启恢复 pending + 过期拒」用例；`grep -n "_MEM" src/approvals.py` 无权威态残留（可留缓存但不为真源）
- 回滚：开关 `APPROVALS_STORE=memory|sqlite`，默认 sqlite，异常切回内存

#### T-02 判官链 shadow 常开 + 静默零分告警
- 证据：`src/chain_judge.py:69` 默认 0（主线确认）；曾发生 `judge_json` 全 NULL 静默休眠（`:64-68` 自认）；enforce 下异常 fail-open（`:146-157`）
- 动作：生产 unit 置 `CHAIN_JUDGE=shadow`；`/health` 增 `judge_calls_24h` 情报，0 调用且有 submitted 量 ⇒ degraded 提示；`local_judge` 连续失败告警除落文件外进 audit 列表前端可见
- 文件面：`deploy/agenthub.service`、`src/healthx.py`（或 `main.py:/health` 段）、`src/local_judge.py`
- 验收：影子实例跑 1 个真实 run，`grep judge` 有 shadow 记录且 health 字段非 0；fail-open 分支补注释明示「放行但留痕 `judge_unavailable`」并落 execsem 事件
- 注意：不要改 promote 到 enforce（需先攒质量对照，沿用模块头注纪律）

#### T-03 `.env.sedbak*` 入仓风险止血 + 备份轮换
- 证据：主线实测 `git check-ignore .env.sedbak` = NOT IGNORED、`git status` 显示 `??`、两文件与 `.env` 同尺寸含凭据；data 根 4 份 ≈1G DB 备份无轮换目录
- 动作：`.gitignore` 增 `.env.sedbak*` 与 `*.sedbak*`；现存两文件移至仓外或删除（须先 diff 确认与 `.env` 关系）；`scripts/bak_archive.sh` 增轮换策略（data 根 DB 备份保留最近 2 份+7 天，其余归档），先 dry-run 报告再删
- 文件面：`.gitignore`、`scripts/bak_archive.sh`
- 验收：`git check-ignore -v .env.sedbak` 命中；`git status --short` 无 sedbak；轮换 dry-run 输出清单经集成者确认后才执行删除
- 风险：删备份前须 `sqlite3 agents.db "PRAGMA integrity_check"` 留证

#### T-04 scope enforce fail-open 改 fail-closed 可观测
- 证据：`src/writeauth.py:355-356`（主线实测原文确认）判定异常即放行；注释自认是观测期权宜
- 动作：异常时改为：已登录会话放行但落审计事件 `authz_enforce_error`（类型化，非 print），连续异常计数进 `/health`；未登录维持 401 不受影响；同时给 `WRITE_ROUTE_SCOPES` 漏声明的写端点加启动期自检（扫路由表 vs 声明表差集，差集非空打警告日志，测试钉住）
- 文件面：`src/writeauth.py`、`src/authz.py`、`tests/test_authz*`
- 验收：构造 enforce 抛异常夹具 ⇒ 审计事件+计数可见；漏声明端点自检用例红→绿
- 红线：不得重演 2026-12-08 全站 403 事故（enforce 只管写方法，`:344-354` 口径不动）

#### T-05 数据集入样强制脱敏
- 证据：`src/dataset.py:190 add_item` 签名无 scrub（主线抽查确认）；对外比 `memory_archive.py:175,217` 落库前必 scrub
- 动作：`add_item` 入口统一走 `sessions_export.redact_text`（或 `mask` 同口径），脱敏命中数落 `meta` 如实回报；存量样本扫描报告（只报计数不报原文）
- 文件面：`src/dataset.py`、`scripts/dataset_pipeline.py`
- 验收：含 `sk-` 样例入样后查库为脱敏形态；L0 补脱敏用例；存量扫描计数入工单回执

#### T-06 模型双写手互斥（当前仍会互踩的活风险）
- 证据：`src/modelcfg.py:640-660` 默认 hub 写手、magpie 路径仅 5 家；`modelcfg_verify.py:112,271` 300s 巡检按 hub 值写回；全仓无 Lock/fcntl（审计 grep）
- 动作：写前用文件锁（`fcntl.flock` 作用于目标文件旁 `.lock`）+ 写后回读校验（hub 路径补 `_apply_via_magpie` 已有的回读）；巡检写回前先比对「值是否被外部改过」（mtime+内容 hash），被外部改过只告警不覆盖，连续 2 次告警升级人工裁决（属 ASK 面候选）
- 文件面：`src/modelcfg_writers.py`、`src/modelcfg.py`、`src/modelcfg_verify.py`
- 验收：并发双写夹具（两进程同写 codex 配置）后值收敛且无静默覆盖留痕缺失；L0 锁用例

### 5.2 P1 · 协同执行质量面（10 项）

#### T-07 任务状态机中心化（散落字符串收敛）
- 证据：中心定义在 `tasks_tiers.py:50-61`，写入点散落 `tasks_runner.py` 40+ 处、`tasks.py:1187-1370`、`cronjobs.py:163` 自创词表；`_RUN_STATE_SQL`（`tasks.py:556`）二次手写派生
- 动作：定义转移表（合法 from→to 集）+ `transition(task, to, why)` 统一入口（内部校验+落 execsem 事件），存量直写改道；cron 成功词与 `execsem.STATUS_MAP` 对齐走同一映射
- 文件面：`src/tasks_tiers.py`（状态表）、`src/tasks_runner.py`、`src/tasks.py`、`src/cronjobs.py`
- 验收：非法转移用例被拒且有事件；`grep "SET status='" src/` 直写点清零或入白名单注释
- 节奏：先加表与校验（shadow 记录非法转移），再逐簇改道，最后拆影子校验

#### T-08 写类任务默认验收升级 + 同模型自审标注
- 证据：`verifier.py:112-132` 默认 kind=nonempty，长文即 pass；契约 `deliverable/accept` 由同一 Leader 自填（`tasks_dag.py:640`）；判官与执行同模型 possible
- 动作：拆解时含 `deliverable`（写文件类）的任务默认 `verify_kind=artifacts`，无 deliverable 才降 nonempty 并显式记 `weak_verify`；验收结果增 `reviewer_same_model` 布尔（Leader/judge/executor 模型三方比对）进结果页与审计
- 文件面：`src/tasks_dag.py`、`src/verifier.py`、`src/artifact_verify.py`、`static/hub/18-collab.js`（仅展示位）
- 验收：写类假绿样例（只回长文不落文件）由 pass 变 fail/insufficient；同模型自审用例标注可见

#### T-09 rollback/checkpoint 给执行器或摘掉假保证
- 证据：`tasks_dag.py:650` 必填字段只拼 prompt（`tasks_runner.py:513`），系统无补偿执行；前端可编辑给用户「有回滚保证」错觉（`18-collab.js:382`）
- 动作：**已裁定 A 窄版（2026-12-11，用户）**：A) 最小执行器——写类任务前对目标文件快照（仓外目录+hash），失败按快照恢复并留事件；B) 字段改名 `rollback_hint` 且前端标注「仅提示执行者、无系统保证」。（已落地为 T-09A：只覆盖单文件写类，其余情形 skipped_out_of_scope）
- 文件面：`src/tasks_runner.py`、`src/dispatch_artifacts.py`、`static/hub/18-collab.js`
- 验收：A：中途失败写类任务目标文件恢复为快照且事件可见；B：前端文案+契约同步

#### T-10 心跳双信号（CPU ticks + 应用进度）
- 证据：`tasks_runner.py:1292-1330` 只认 CPU ticks，长 IO 误杀、死循环不触发（靠 1800s 硬顶晚 3 倍）
- 动作：执行器经 progress 事件更新 `last_progress_at`（工具调用/流式产出即算进度）；心跳判停 = ticks 静默 AND 无进度事件双条件；死循环由 wall-clock 上限先行（按难度档分档设顶而非统一 1800）
- 文件面：`src/tasks_runner.py`、`src/tasks_tiers.py`（档位超时表）
- 验收：长 IO 样例不误杀、忙循环样例提前终止，两用例钉 L0（假时钟）

#### T-11 幂等回执 fail-closed + 孤儿进程周期清扫
- 证据：`tasks_runner.py:1454` 回执写库失败降级照派发（与「宁 failed 不重跑」矛盾）；`reap_orphans:1241` 只在 run 收尾扫
- 动作：`claim_command` 写库失败（非 busy 可重试类）⇒ 该任务置 `failed(needs_manual_check)` 不派发；busy 类短重试 3 次再判；新增周期孤儿清扫（扫 live 进程登记 vs 活跃 run，属主不在活跃集合才杀，规则沿用 resources kill 四护栏口径）
- 文件面：`src/tasks_runner.py`、新增清扫挂 `_spawn` 循环
- 验收：注水 DB 故障夹具验证不重发；孤儿样例被清且有审计事件
- 注意：清扫必须复用「画像归类+cmdline 校归属」双验，禁按名杀

#### T-12 DAG 创建时拒孤儿/悬挂（不再运行时整批强杀）
- 证据：`tasks_runner.py:1367`「无法调度（疑似悬挂）」整批 failed；`tasks_dag.py:730` 满 12 任务汇总节点静默不追加
- 动作：`_validate_dag` 增检：孤儿叶子（非汇总且无下游且无显式 `leaf_ok` 标记）、悬挂依赖、12 满时汇总节点挤占策略（拒单或合并并明示）；手动/API 直落库路径入口也跑同一校验函数
- 文件面：`src/tasks_dag.py`
- 验收：四类坏图样例在创建期被拒且报错定位到节点 id

#### T-13 全局并发配额（per-run 4 之外补 per-agent/per-provider）
- 证据：`MAX_CONCURRENCY=4` 是每 run 信号量（`tasks_runner.py:1180`），多 run 可 N×4 压同一 agent；配额闸默认 off（`tiercfg.py:137`）；`docs/COLLAB-V2:97` 自认未改
- 动作：进程级 per-agent 并发帽（默认 2，可调）+ `blocked_providers` 与配额联动（已知 429 窗口内新派发自动避开该 provider 或排队）；配额读不到时维持现口径「不挡但记错」
- 文件面：`src/tasks_runner.py`、`src/tiercfg.py`
- 验收：双 run 同 agent 扇出超帽时排队且事件可见；帽值可经 `.env` 调（键名进白名单）

#### T-14 cron 三件套：并发帽 + 去重键 + 失败升级
- 证据：`cronjobs.py:190-228` 无上限扇出、`except: pass` 吞 tick 异常、失败仅 `last_status=fail`
- 动作：同 job 重入拒绝（running 已有实例跳过并记事件）；`agent_prompt` 类走与任务一致的预算计量（`modelcalls` scene=cron）；连续失败 ≥3 进审计列表 + health 情报计数
- 文件面：`src/cronjobs.py`
- 验收：长任务 job 不重入用例；失败计数可见

#### T-15 成本三账归一口径（面板可信）
- 证据：`tasks.spent_tokens` 估算混真值、模型名含 `flash` 子串统计 ratio（`tasks.py:350`）、网关不透传 `X-Request-Id` 只能近似归因（`llm.py:472`）
- 动作：档位成员关系以 `tiercfg` 的 tier 定义为准（删子串统计）；概览页分栏恒显 exact/approx/unmatched 占比；推动网关透传 request-id 列入对 magpie 的需求工单（文本工单备查，本项只做 hub 侧归一）
- 文件面：`src/tasks.py`、`src/tasks_tiers.py`
- 验收：改名模型（不含 flash 的 flash 模型）ratio 仍正确

#### T-16 MCP ACL 默认拒绝（先盘点后翻转）
- 证据：`mcpgw.py:137` 零命中默认 allow；`MCP_ALLOW_PRIVATE` 默认放行内网（`:37`）；仅云元数据硬拒
- 动作：第一阶段 shadow 全量盘点（记录「无规则命中却放行」清单）；第二阶段翻转默认 deny，并生成现网规则的建议基线（从 shadow 日志派生 `*` 基线行供人审）；私网放行维持但加显式开关审计
- 文件面：`src/mcpgw.py`、`src/mcpregistry.py`（仅登记侧提示）
- 验收：翻转前 shadow 报告；翻转后新 server 无 ACL ⇒ 调用被拒且事件可见；现有在用 server 不断（基线行在）
- **状态（2026-12-16 用户裁定 = pass）**：`.env` 加 `MCP_ACL_MODE=enforce`（备份 `.env.bak-20261216_205523-T16-mcp-acl-enforce`）；`mcpgw.py:335` 零命中 403 前落 `mcp_acl_enforce` 事件；测试补 2 例。下次重启生效。

### 5.3 P1 · 记忆/技能/安全面补强（与 5.2 并行，文件面不重叠）

#### T-20 M1/M2/M3 层标签落地（契约对齐）
- 证据：`CONTRACTS.md:17-26` 契约 vs `memory.py:1-13,833-846` 代码无枚举、无标签（审计 grep 零命中 M1 常量）
- 动作：检索结果与注入包段标题加层标签（M1 最近/M2 库/M3 画像）；`memory_archive` 晋升入 M3 须带 `citation_ref`（来源会话/任务 id + 摘要 hash），无引用拒晋升；M1 落 30 天保留期清理（进 retention 循环，删除前计数留痕）
- 文件面：`src/memory.py`、`src/memory_archive.py`、`src/memfed.py`、`src/ctxmanifest.py`
- 验收：注入包三段标签可见；无引用晋升被拒用例；过期 M1 清理计数

#### T-21 向量缺位显式化（禁止再用「FTS+向量+RRF」口径）
- 证据：本机无 embedding 实现（turbovec 已删 `kb.py:73-77,527`）；`CONTRACTS.md:22` 宣称向量与 `CATALOG` 方案「纯向量 0.453 < 词法 0.662」自相矛盾
- 动作：检索响应增 `semantic_state: remote_tdai|none_degraded` 字段，本地语义不可用时标注 `degraded`（兑现 `CONTRACTS.md:26` 红线）；文档统一改口径「FTS/LIKE + TDAI 远程语义 + RRF」；是否引入本机向量单独立项（须先过检索评测对比，不在本批）
- 文件面：`src/memory.py`、`src/kb.py`、 `docs/CONTRACTS.md`、`README.md`
- 验收：断开 TDAI 后检索仍返回标 `none_degraded` 而非伪装语义命中

#### T-22 技能正文内联收紧（提示污染治理）
- 证据：`hub_skill_inject.py:302-304`「已自动内联直接照做」+ BM25≥20 即全量正文；与同文件 `:15` 原则冲突；注入经 500ms→1200ms hook 通道（时延面同查）
- 动作：默认只注入「名字+用途+路径」（恢复旧口径），正文内联需满足其一：技能显式声明 `inline_ok` 或分数 ≥ 高阈值且任务型技能；文案去掉「直接照做」改为「参考、须与任务契约核对」；注入加来源标记便于事后归因误召回
- 文件面：`scripts/hub_skill_inject.py`、`src/skill.py`（read 侧标记）
- 验收：`scripts/eval-skill-retrieval.py` 三套 holdout 对比（注入率/接受率/误召回率）前后表入工单；默认路径不再出现正文

#### T-23 模型死 ID 自愈与闸门升格
- 证据：`modelgate.py:37` 只报不拦；本轮调研内置搜索被 `magpie knows no model` 实证拦截（错误原文留痕）；`api_models.py:65` 兜底补回死 ID 与闸门反向
- 动作：配置模型 ∉ 网关清单 ⇒ apply 拒写（现已部分实现，补齐 magpie 写手同闸）；health 的 `model_gate.missing` 非空 ⇒ status 降级（现只有情报）；兜底清单只补「在册但响应截断」的 ID，按清单差集过滤死 ID；自愈策略：写死 ID 集中登记表（单一真源），下线换代走登记表一次改
- 文件面：`src/modelgate.py`、`src/api_models.py`、`src/modelcfg.py`
- 验收：注入死 ID 后 apply 409 + health degraded；登记表外新增写死 ID 有测试红

#### T-24 提权面收敛（Basic/会话默认全量 scope）
- 证据：`users.py:178-180,236-239` 默认全量；菜单 perms 只控可见性不控写（`:228`）
- 动作：新签发 token 默认最小 scope 集（按用途模板）；Basic 注入 scope 改为配置映射（无映射 ⇒ 只读+自有面）；存量全量账号出盘点清单供裁决（不自动降级，先报告）
- 文件面：`src/users.py`、`src/authz.py`
- 验收：盘点清单产出；新 token 默认 scope 用例；降级须集成者逐项确认（不可整批静默）

### 5.4 P2 · 可维护性面（大文件拆分与口径收敛）

#### T-30 `04-terminal-ws.js` 按注释分节拆分
- 证据：实测 4,306 行，真终端仅 1-120 行，其余 chat/记忆/技能/kb/任务页混居；`_termListSeq` 守卫埋头部（`04-terminal-ws.js:1-52`）
- 动作：按注释分节迁出（chat/memory/skills/kb-runs），04 只留 `termRefreshList/autoAttach`；每迁一节跑对应 L0 + 真渲染探针，`build_hubjs.sh` 清单与 `tests/test_ls_guard.py` 同步
- 文件面：`static/hub/*.js`（集成者专属重建）
- 验收：拆后 `hub.js` 行为不变（verify_* 探针绿）；`DESIGN.md` 分片清单改实数（15 并随拆更新）

#### T-31 终端与 embed 桥拆分（纯函数先行）
- 证据：`term.py` 五重职责（URL 扫描 170-383 已是纯函数块、尺寸 812-876、reap 1231-1455）；`embed_proxy.py` 六重（CSS 压平 623-730、`listen_host` 判定 1226-1389 纯函数）
- 动作：先抽纯函数子模块并保持原导入面（re-export），再迁有状态部分；`auth_url` 旁路死代码（~200 行，默认关）单独工单评估删除（须先确认无在用 LINK_BYPASS 调用方，grep 全仓留证）
- 文件面：`src/term.py`、`src/embed_proxy.py` 及新子模块
- 验收：每抽一块 L0 绿 + 端点数不变（245 口径复测）

#### T-32 技能三真相收敛为单登记
- 证据：skill_assets 表（18 条）vs 磁盘 frontmatter vs catalog x_skill（`skill.py` 扫描结果）
- 动作：定权威源（建议磁盘 frontmatter 为内容权威、assets 表为治理元数据权威），catalog x_skill 只投影不存第二份可写副本；三方不一致时以对账报告呈现（进 skill 健康面），owner/version/scope 变更走同一写口
- 文件面：`src/skill_assets.py`、`src/skill.py`、`src/catalog/adapters/skills.py`
- 验收：人为改一处 frontmatter 后对账报告点名差异；无静默覆盖

#### T-33 catalog 与 datastore 双登记自动对账
- 证据：`datastore.py:65-113` BACKENDS 代码常量 vs `catalog/schema.py:47` src 表手工两份；models 域双边缺位（`schema.py:133` DOMAIN_TABLE 无 model）
- 动作：启动期对账（差集进 health 情报 `catalog_lag` 同级字段），差集非空告警；models 域补适配器或显式声明「模型域不进编目、权威在 modelcfg」写入 CONTRACTS（二选一须留痕）
- 文件面：`src/catalog/*`、`src/datastore.py`
- 验收：故意漏登一源后 health 点名；models 域裁定有文档行

#### T-34 refscout 缓存轮换与 catalog 滞后治理
- 证据：`refscout-cache` 2,970 文件 543M 只进不出（`refscout_base.py:116-142` 无 prune）；`catalog.db` 2.3G、schedule 串行 30min/源有滞后前科（`schedule.py:3-5`）
- 动作：缓存加硬上限（如 1G 或 100MB/域）+ 过期文件物理删除（先报告模式）；catalog 扫描增「单轮预算」与滞后分位上报，超 SLO 源头名进 health 点名
- 文件面：`src/refscout_base.py`、`src/catalog/schedule.py`
- 验收：上限触发有删除计数事件；滞后最差源在 `/health.catalog_worst_src` 可见（现已有字段，验证其口径）

#### T-35 配置与部署三真值收敛
- 证据：HOST 三真值裸跑静默单栈（`config.py:63` vs `run_dualstack.py:26,49-54`）；非白名单 env 被 `.env override=True` 盖掉（`config.py:43`）；`.github/workflows/ci.yml` 已有 L0 闸门（✅ 正面项，不动）
- 动作：`__main__` 直跑路径检测到 HOST 非 `::` 时 health 标 `listen_degraded` 情报；`HUB_AUTHZ_ENFORCE` 等行为开关纳入 config 白名单快照（改 env 不重启也可观测来源）；文档只认 `run_dualstack.py` 为生产入口（QUICKSTART 同步）
- 文件面：`src/config.py`、`src/main.py`（health 段）、`docs/QUICKSTART.md`
- 验收：影子实例以 `HOST=127.0.0.1` 起，health 明确标降级而非全绿假象

#### T-36 前端部署面收口（task-complete 续面）
- 证据：collab 靠 6s 轮询无 SSE（`18-collab.js:519`；`docs/COLLAB-V2:100` 未做项自认）；兼容回落层长期留存（`18-collab.js:484,524`）
- 动作：任务状态改 SSE 增量（复用 chat/stream 既有 SSE 基建）；回落分支加版本标记与下线日期注释，集成者定下线版本后删除并补测试钉
- 文件面：`src/tasks.py`（SSE 端点）、`static/hub/18-collab.js`
- 验收：秒级状态前端可见延迟 <1s；无回落分支后旧后端探针红得明确（预期红，非真红）

### 5.5 P3 · 文档与体验面

#### T-40 文档漂移清仓（打包项）
- DESIGN 分片数（12→实数）、`term_record.py` 头注 7 天 vs 代码 30 天（`:19-20` vs `:62`）、skill zombies docstring 口径（第二源已补）、README 二期候选与现状对齐 —— 每项一行改+留痕横幅（沿用本仓「改判加横幅不删原文」纪律）
- 验收：`grep -rn "12 片\|以.*分片计" DESIGN.md` 等旧口径清零或带横幅说明

#### T-41 L0 测试补盲区总表（随各 P0/P1 项顺带，禁止单开大批）
- 已声明待补：T-01 重启恢复、T-04 漏声明自检、T-05 脱敏、T-06 并发双写、T-08 写类假绿、T-10 双信号心跳、T-16 ACL 翻转 —— 每项的验收用例即入账，禁止「先实现后补测」的单开批次

#### T-42 worker 预算化（为持续迭代建制，非一次性改造）
- 证据：本轮 4 路审计并行有效（单轮收齐、主线抽查纠错 1 处）；固定打法已成文（dry_run→改卡→落库→三段验收）
- 动作：把「P0 六项」设为首轮固定剧本（顺序 T-03→T-02→T-05→T-01→T-04→T-06，并行上限 3 实现者+1 审计者），后续批次按本清单优先级滚动；每批结束集成者出三态台账（pass/fail/insufficient 分计，禁合并报绿）

---

## 6. 协同执行编排（怎么派、谁做、怎么验）

| 批次 | 任务 | 实现者档位 | 审计者 | 并行度 | 前置 |
|---|---|---|---|---|---|
| 第 0 批（止血） | T-03、T-02 | cheap | standard | 2 | 无 |
| 第 1 批（安全） | T-05、T-01、T-04、T-06 | strong | standard（≠实现者） | 3+1 | T-03（备份纪律） |
| 第 2 批（编排质量） | T-07→T-08→T-12（同簇串行）｜T-13、T-14、T-16（并行） | strong / standard×2 | standard | 3 | T-07 状态表先行（shadow 档） |
| 第 3 批（可靠性） | T-09、T-10、T-11、T-15 | strong | cheap（专做注水演练） | 2+2 | T-07 完成 |
| 第 4 批（记忆技能） | T-20、T-21、T-22、T-23、T-24 | standard×2 + strong×1 | standard | 3 | 无（与第 2/3 批文件面不重叠可并行） |
| 第 5 批（可维护） | T-30→T-31→T-32→T-33→T-34→T-35→T-36 | standard | strong（重在回归面） | 串行防冲突 | 前端项须集成者重建产物 |
| 收尾 | T-40、T-41 台账对账、T-42 建制 | cheap | 集成者 | — | 全批合并后 |

派单纪律（沿用本仓既有打法，逐条可执行）：
1. 每工单发单附「文件面白名单」，实现者越界写文件即回滚该工单。
2. 写类任务先 `decompose dry_run` 出方案，审计者看方案签字后才 `plan/run`。
3. 审计者专做三件反例：注水故障（DB 不可用/模型缺失/判官挂）、并发重放、陈旧缓存 —— 对应 T-11/T-04/T-10 的事故类。
4. 集成者唯一允许：重跑 `build_hubjs.sh`、重启服务、跑 `run_tests.sh all`、看 `/health` 三指纹。子代理禁自重启生产（影子实例 :3198 口径不变）。
5. 每批台账三栏分计：`pass 数 / fail 数 / insufficient 数`，`insufficient` 必须点名「测不了的理由」，不许折进 pass。

---

## 7. 自我审计（交付前五条）

- [反证] 尝试了 4 个反例：
  1. 「kill 端点无鉴权」—— 子代理审计断言不成立。主线核 `src/main.py:1123-1124` 全局 `write_gate` 覆盖所有写方法，`resources.py:306` 的 POST 实际受闸。已在本清单 §2 簇 B 如实隐去该断言，T-04 相应改为只处理 enforce fail-open 与漏声明自检，不含 kill 鉴权项。
  2. 「迁移 LangGraph 即可」—— 否决。零新依赖 + 无 Docker + 管外部 CLI 三约束与框架运行时错位（§4 已论）；只移植 checkpointer 双轨与 interrupt 四戒的语义。
  3. 「MCP 规范对标已完成」—— 不成立。wigolo 抓取 MCP 规范页两次失败（空响应）、搜索通道降级（引擎超时/熔断，日志留痕在 scratch/web/）。故 §4 MCP 行标「待复核」，T-16 验收第一步即先盘点现网行为再对照规范，不凭记忆编造条目。
  4. 「判官默认开着」—— 与代码相反。`chain_judge.py:69` 主线直读确认为默认 0，故立 T-02 而非假设其在岗。
- [简化] 尝试删减：原审计 48 条缺陷拟全量成单；现按「安全数据面/协同质量/可维护/文档」收敛为 P0 六项 + P1 十五项 + P2 七项 + P3 三项，生吞重复项（kill 新鲜度、状态三写等）已并入对应主项的子句，未单开工单；T-09 给出 A/B 二选一而非默认大改，避免过度建设。
- [风险]
  1. [T-04 翻 fail-closed 时新写端点漏声明]→[生产写面误拒重演 2026-12-08 事故]→严重度 高→缓解：只自动收紧审计与自检，行为开关保留 `.env` 一键回退，翻转前先 shadow 计数。
  2. [T-03 轮换误删唯一可用 DB 备份]→[磁盘故障即无恢复点]→严重度 高→缓解：dry-run 清单人工确认 + integrity_check 留证 + 保留最近 2 份硬下限。
  3. [T-07 状态机改道触及 40+ 写入点]→[漏改某处致任务卡死或下游误判]→严重度 高→缓解：shadow 期只记录不拦截，逐簇改道各跑 L0，收尾期才拆影子校验。
  4. [T-22 技能注入收紧]→[依赖正文内联的工作流召回率下降]→严重度 中→缓解：先用 eval 三套 holdout 出前后对比表，数据说话再定阈值。
- [验证] 关键声明复现命令：
  - 端点数 245：`grep -rnE "@(router|app)\.(get|post|put|patch|delete|websocket)\(" src --include='*.py' | grep -v '\.bak-' | wc -l`
  - 版本与运行态：`curl -s 127.0.0.1:3102/health`（本轮实测 version 0.13.246 / code_matches_head true）
  - sedbak 未忽略：`git check-ignore -v .env.sedbak`（无输出 = NOT IGNORED）
  - enforce fail-open：`sed -n '355,358p' src/writeauth.py`
- [来源] 代码事实均以 `file:line` 标注于正文；外部范式以官方页标题为准（LangGraph Multi-agent / Persistence / Interrupts、CrewAI Processes，2026-12-11 wigolo 抓取留痕于 `scratch/web/`）；未取到的 MCP 规范正文已显式标注缺口，未编造条目。

---

## 8. 附：本轮取证索引（复核入口）

| 事项 | 位置 |
|---|---|
| 四簇审计原文 | 子代理 transcript（本对话内，2026-12-11 并行派发） |
| 官方文档抓取留痕 | `scratch/web/lg_fetch.json`、`scratch/web/fetch_*.json`（wigolo，本机通道） |
| 搜索通道降级日志 | `scratch/web/langgraph.err`（引擎超时/熔断记录） |
| 运行态快照 | `/health` 实测输出（version/git_sha/三指纹/breakers/model_gate） |
| 同类在 boots 计划 | `docs/2026-11-06-agenthub-optimization-plan.md`、`docs/AGENTHUB-ITERATION-PLAN-20261120.md`、`docs/COLLAB-V2-20261129.md`（本清单不重复其已完成项，只收未闭合面） |

## 9. 声明

- 本清单只读调研产出，未改任何业务代码、未动 `.env`、未重启服务；新增文件仅本文档一份（+ `scratch/web/` 取证留痕）。
- MCP 官方规范全文本次未取到（通道降级），T-16 的规范对照步须在派单时补抓或以 `mcp` SDK 包内文档为准，届时回填本文档 §4 对应行并留痕。
- 行号以 `ce3124c` 工作区为准；后续改码会漂移，复核时以符号名 grep 为准（如 `grep -n "_MEM" src/approvals.py`）。
