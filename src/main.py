"""Agent Hub - 主入口（Agent_Manager 融合版 v0.3.0）

融合自 Zafer-Liu/Agent_Manager (Apache-2.0) 的设计与语义：
- Hook 遥测端点（agent_http.rs → src/hook.py）
- 三层记忆中心（memory 子系统 → src/memory.py）
- 端口管理（ports.rs → src/ports.py，只读，无 kill —— NAS 军规）
- 项目类型自动识别（agent_sources.rs → src/sources.py）
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

#: 诊断日志统一走这里；格式由 logjson.setup() 按 HUB_LOG_JSON 决定（默认纯文本＝原 print 口径）
log = logging.getLogger(__name__)

# 必须在导入 config 前加载 .env
from dotenv import load_dotenv
env_path = Path(__file__).parent.parent / ".env"
if env_path.exists():
    load_dotenv(env_path)
    print(f"[Agent Hub] 已加载 .env: {env_path}")

import aiohttp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.middleware.gzip import GZipMiddleware

sys.path.insert(0, str(Path(__file__).parent))
import csp
import db
import logjson

# ── 日志先于其它 src 模块配置（v0.13.186）──
# config / db / term 在 **import 期**就有诊断输出（.env 覆盖、WAL 检查点等）。
# 若等 app 组装完再 setup，这些记录在「无 handler」的 root 上会被静默丢弃 ——
# print 换 logger 之后它们不会自己冒出来。JSON 开关读进程环境；本文件已在上面
# load_dotenv 过 .env，因此 .env 里的 HUB_LOG_JSON 同样生效。
logjson.setup()
import modelcfg
from config import config, listen_state
from discovery import AgentDiscovery, AgentInfo
from ports import list_listeners, port_in_use
from sources import detect_project
import scanner
import writeauth
from writeauth import write_gate
from registry import build_adapters, get_adapter, dispatchable_ids
import hook as hook_mod
import memory as memory_mod
import memory_promote as memory_promote_mod
import memfed as memfed_mod
import kb as kb_mod
import knowledge_sync as knowledge_sync_mod
import event_api as event_api_mod   # T6-02：/api/events/timeline（只读事件时间线）
import cost_report as cost_report_mod   # T6-03：/api/costs/summary（成本管理汇总）
import quality_metrics as quality_metrics_mod   # T6-04：/api/quality/metrics（质量指标，只读）
import alerts as alerts_mod   # T6-05：/api/alerts（自动告警，只读）
import api_contract as api_contract_mod   # T7-02：/api/contract（统一 API 契约，只读）
import skill as skill_mod
import skill_store as skill_store_mod
import skill_direct as skill_direct_mod   # 第二数据源：从会话转录采集真实技能调用
import dataset as dataset_mod
import tasks as tasks_mod
import mcpgw as mcpgw_mod
import cronjobs as cronjobs_mod
import term as term_mod
import term_record
import profiles as profiles_mod
import vitals as vitals_mod
import embed_proxy as embed_proxy_mod
import selfattest
import staticguard
import tdai_client
import gwprobe                      # 上游网关（CCR）连通性 + 模型注册清单的缓存式体检
import modelgate                    # 配置模型 ⊂ 网关清单（2026-11-02 第 11 点：死 ID 闸门）
import modelcanary                  # 清单逐模型 1-token 真调用（model_canary 情报源，2026-12-22）
import modelhealth                  # registry × canary × L4 合成（model_health，2026-12-22）

#: 配置登记表快照（label → 模型 ID），启动时采集一次。理由：/health 被前端高频轮询，
#: 每轮都调 configured_models() 会把 9 类来源的 import 重复做一遍（纯浪费）；
#: 快照只在进程重启时更新，与 watch 的口径同源。
_WATCH_LABELS: Dict[str, str] = {}
import modelcalls as modelcalls_mod # 2026-11-07 模型调用计量（借鉴 LangChat）
import healthx                      # /health 派生量的纯函数层（L0 不 import src.main，故抽出来）
import memview                     # 内存三口径可观测（本体/托管子进程/cgroup 记账）
import retention                    # 保留期定时清理（term_recordings + profile_events）
import datastore                    # 五域物理落点登记（/api/datastore 与 /health 共用）
import resilience                   # 出站韧性层：退避重试 + 熔断（/health 的 breakers 字段）
import settings_bundle as settings_bundle_mod  # 配置包导出/导入（PT-20260927-15，JSON，不引 YAML）
import approvals as approvals_mod   # P1-2：审批三态（ASK + Preview-Approve-Commit-Verify）
import skill_assets as skill_assets_mod   # P1-5 其余四件：技能资产（owner/version/scope/状态机）
import actionplane as actionplane_mod     # P2 A10：统一 Action Plane（请求/裁决/结果 + 生命周期）
import admission as admission_mod         # P2 C7：外部资产准入六阶段
import borrow as borrow_mod               # 2026-12-13：借鉴台（跨项目解构/对标/落地方案，只读）
import tokenmon as tokenmon_mod           # 2026-12-21：Token 监控（token-monitor 只读桥）
import sessions_export as export_mod
import export_batch                   # 导出取消息的批量 IN（L0 可测的纯函数层，同 staticguard 范式）
import models_cache                   # 模型清单的成功路径缓存（同上，纯函数层）
import writeauth                    # 导出端点按写端点同等鉴权（复用 decide 的 fail-closed）
import audit as audit_mod           # 资产变更审计的只读查询门面（GET /api/audit/list）
import refscout as refscout_mod     # PT-20261021-04：参考情报（GitHub 借鉴源采集 + 三轴打分）
import intake as intake_mod         # PT-20261022-01：接单前置（四查一简报）
import users as users_mod           # 2026-11-07 用户与按功能授权模块
import runlog as runlog_mod         # 运行日志：三中心检索留痕 + GET /api/runlog 查询门面
import cloudcli as cloudcli_mod     # CloudCLI 项目直达：项目清单（直读 auth.db）+ 会话启动代理
import localprojects as localprojects_mod  # 本机项目清单（多根 git 扫描 + cloudcli 合并）
import resources as resources_mod          # 资源监控：Agent 进程资源列表 + 一键结束
import githubprojects as github_mod  # GitHub 远端仓库清单 + 即时克隆（本机项目页的远端半程）
import projectshub as projectshub_mod  # B4/T4：Project Hub（项目模型/上下文/链路/工作流/交付中心）
import prefs as prefs_mod           # 应用级偏好 KV（v0.13.36）：两项目页收藏/隐藏落服务端
import api_apps as apps_mod          # 2026-11-25：/api/apps（CLI Apps 应用功能模块，vendored nanobot/apps）
import modelcfg as modelcfg_mod     # 各 Agent 默认模型统一设置（v0.13.41：设置→模型子菜单）
import ghsettings as ghsettings_mod  # GitHub 地址/key/落点（v0.13.42：设置→GitHub 子菜单）
import hublog as hublog_mod        # 日志中心（v0.13.46：设置→日志子菜单，journald + 操作事件聚合）
import api_dataset as api_dataset_mod  # P0-1：数据集/经验库只读门面（无写端点）
import botboy as botboy_mod         # v0.13.170：DS Bot 团队只读概览（读 ~/.dsh/bot/state.json）
import meta as meta_mod             # P4：GET /api/meta 协议能力协商（只读）
import api_magpie as api_magpie_mod # 2026-11-20：/api/magpie/ui（前端映射 magpie 页面）

# C2（2026-10-12）：领域路由从本文件抽成独立 module —— main 只留组装职责。
import appstate                     # 组装方写、领域方读的共享可变状态（discovery）
from api_agents import router as agents_router, _chat_dispatch   # 启动期 chat_fn 回调仍要它
import api_events as api_events_mod   # P3 v1：/api/agents/{id}/chat/events（SSE）+ /interrupt
from api_sessions import router as sessions_router
from api_models import router as models_router
from api_vitals import router as vitals_router, agent_profs_for_vitals
from api_summarize import router as summarize_router   # 2026-10-23：本机摘要提炼
from api_system import router as system_router   # 系统级：前端「需重启」按钮的自重启端点

log.info(f"[agenthub] 配置: PORT={config.port}, HOST={config.host}")

# 单一版本源：/health、FastAPI 元数据、启动横幅与页脚都取这里
VERSION = "0.13.264"
# ── v0.13.264（2026-12-29）ref_jobs 启动回收 + DESIGN 历史注记 ──
# 来源：合并后非阻塞项逐项确认（用户拍板推荐口径）。
# 改动：refscout_base.recover_stale_jobs 启动时把 queued/running 残留标 failed
#   （治本防陈旧 running 再积累，存量 12 条随本次重启收口）；DESIGN Phase 表
#   改历史注记、漂移数字加日期口径，新增无未勾选项结构闸门测试。
# 验证：新增 ref 回收与 DESIGN 闸门用例；L0 全量零跳过。
# ── v0.13.263（2026-12-29）embed 桥未登录回跳保留 query + 探活不当文档 ──
# 来源：合并 master 前全仓审计，CHANGELOG 2026-12-25「未做/留待下次」两项同链路问题。
# 改动：embed_proxy 新增 _req_target（path+query 只用于 302 的 next= 回跳，日志仍去
#   query 防 ?k= 进审计）与 _is_fetch_probe（sec-fetch-dest: empty 的 no-cors 探活
#   不再被 doc_like 当文档，未登录回小体积 401 而非 302+整份登录页）。
# 验证：test_embed_proxy_basic_gate 新增回跳/探活判据用例；L0 全量零跳过。
# ── v0.13.262（2026-12-23/29）Token 监控口径与看板重排 ──
# 来源：用户令优化 token 监控前后端（数据准确、agent/工具对账、看板排版）。
# 改动：tokenmon 口径修复（agents/tools/models 同源总量对齐、magpie 网关账仅并列对账
#   禁止相加）、26-tokenmon.js 三视图同源拆分 + scope/sort、index.html 看板排版规则；
#   提交时还原 <style> 整块去缩进并上调前端体积预算（理由见 test_frontend_budget）。
# 验证：test_tokenmon_l0/frontend_budget/hubjs_split 等定向用例；L0 全量零跳过。
#   服务未重启（term_sessions 守卫），口径改动待下次合法重启上线。
# ── v0.13.261（2026-12-22）model_health.problems 接入自动告警（第 10 条规则） ──
# 来源：用户令「把 model_health.problems 接进现有告警」。
# 根因：模型健康三层（watch/canary/L4）只在 /health.model_health.problems 里可见，要人主动去看；
#   旧 9 条告警规则不覆盖它 ⇒ 「在册但调不通」（如 raccoon 积分耗尽、dumate 403）不进告警面。
# 改动：alerts 新增第 10 条规则 model_health_degraded（severity=warning）：
#   verdict=degraded 且 problems 非空 ⇒ 触发；reason 按层汇总（在册缺失 N / 调不通 N /
#   L4 被拒 N 个 agent），details 给 registry_missing/canary_failed/l4_rejected 各前 5 条
#   与 problems_total；字段缺失时写「未评估」，不把取不到当正常、也不乱报。
# 验证：tests/test_alerts_l0.py 19 例绿；L0 全量零跳过；重启后 /api/alerts 的
#   model_health_degraded 与 /health.model_health 同口径（当前 19 条 canary 失败）。
# ── v0.13.260（2026-12-22）watch 配置驱动 + 逐模型 canary + model_health 合成 ──
# 来源：用户令「修复 watch；对清单做批量 1-token 调用（88 模型 × 每天一次）；优化组合 watch 和 L4」。
# 根因：① watch 只硬编 manager + vitals_rt 两键（9 类 16 处写死模型只盖 2 处）；
#   ② MAX_IDS=60 把 88 个模型的清单截断后喂给 model_gate ⇒ 在册却报缺失的假红；
#   ③ 网关不可达时 watch 回成空字典 ⇒ 「没有这个键」与「红」读混。
# 改动：① gwprobe 增 models_total/models_truncated，取不到清单时 watch 一律 None + watch_known，
#   status() 的 watch 键以当前配置为准重建；② modelgate.gateway_watch_ids 由配置登记表生成
#   watch（归一/去死/去网关前缀/去免费池）；③ 新增 modelcanary：清单每模型每天一发
#   max_tokens=1（TTL 24h、并发 4、单飞、可关，非 chat 模型归 soft 不判死）；
#   ④ 新增 modelhealth 纯函数：registry × canary × L4 → problems/verdict；
#   ⑤ /health 增 model_canary 与 model_health，均只兑情报、不改 status。
# 验证：定向用例；L0 全量零跳过；重启后 models 长度与 models_count 一致（不再截断），
#   model_canary 出 checked_at，model_health 三层可见（watch 不再是两键）。
# ── v0.13.259（2026-12-22）工作流快捷条从侧栏迁到总览页 ──
# 来源：用户令「菜单栏显示的项目/任务/Agent/记忆知识/自动化/治理没有实际作用，就是一个
#   快捷方式，还占用菜单栏空间，请全部迁移到总览页面」。
# 改动：`#wfNav` 容器由侧栏（#navTree 上方）移入 `#page-classroom` 的 `.home-intro`，
#   六个芯片与点击行为（go(page) / 展开 AGENTS 组）一字不改，只换落点；侧栏回收
#   ~24px 手风琴可见高度。CSS 未新增（沿用 .wf-nav/.wf-row/.wf-chip）。
# 闸门：test_workflow_nav_l0 增「容器必须在 #page-classroom 内且全站唯一」判据，
#   防止以后被顺手挪回侧栏。
# 验证：hub.js 重建（25 分片注释变更 ⇒ ?v= 由内容哈希自动更新）；L0 全量零跳过。
# ── v0.13.258（2026-12-22）L4 探针执行者由 jcode 换为 omp ──
# 来源：用户令「不要使用 jcode，更换使用 omp 执行」。
# 改动：`profiles.AGENT_PROBE` 删 `jcode` 项、加 `omp` 项
#   （`omp -p --model {m} {p}`，非交互；实测 hy4flash-dev 数秒回「好」rc=0）。
# 语义：**不伪造**——jcode 失去 verify_argv ⇒ 健康页显示「未实测应答」（skipped），
#   而不是拿 omp 的回答冒充 jcode 可用；omp 从此有真探针（此前它停在 L2）。
# 成本：仍受 RT_TTL 24h / RT_MAX_TRIES 约束，不新增频率。
# 验证：omp 手工同命令 rc=0 回「好」；L0 全量零跳过；重启后 sweep 记录 omp。
# ── v0.13.257（2026-12-22）L4 探针模型换更便宜档：workbuddy/hy4flash-dev ──
# 根因：v0.13.256 接入 Token 监控后，页面出现「jcode 今天 16k」——定位为 vitals L4
#   每 24h 一次的**探针**真请求（RT_PROMPT「只回复一个字：好」）。数值真实，但默认
#   模型 workbuddy/glm-5.3-flash 的输入侧 ~16k tokens 属可省成本。
# 改动：RT_MODEL 默认 → workbuddy/hy4flash-dev（magpie 在册、jcode 实测 3s 应答）；
#   env VITALS_RT_MODEL 仍可覆盖，VITALS_RT_SWEEP=0 可整体关掉 L4。
# 注意：RT_MODEL 同时是 `/health` magpie_gateway.watch 的**幂等键**，换名后 watch
#   列表同步换新；验证要看新键为 true，而不是只看 state=ok（F3 教训）。
# 验证：jcode 手工同命令 rc=0 回「好」（tokens 16102/17）；重启后 /health watch 含新键。
# ── v0.13.256（2026-12-21）系统菜单接入「Token 监控」：token-monitor 只读桥 ──
# 来源：用户令「分析理解评估 Javis603/token-monitor 并把它集成到 agenthub 的系统菜单栏，
#   建立子菜单」。
# 取舍（为什么是桥不是重写）：token-monitor 是本地优先采集器（Electron + Node Hub，MIT），
#   界面在渲染进程里、没有可嵌入的 Web 前端 ⇒ hub 只做展示层：① 读桌面版 Data export 的
#   导出文件 token-monitor-export.json（snapshot/daily/monthly）；② 读自建 Hub 的
#   Hub API（GET /api/health、/api/stats、/api/history，Bearer 密钥）。不重写采集，避免
#   两套统计口径漂移。
# 隐私：Hub 记录里的 accountKey / 邮箱 / 设备名等**身份字段**一律不返回，只留 provider、
#   窗口百分比与重置时间；密钥只进请求头，不回显、不落库。
# 未接入时页面如实显示空态，不把「没数据」画成「零用量」；后端改动需下次 term_sessions=0
#   经 scripts/hub-restart.sh 重启生效。
# 验证：新增 tests/test_tokenmon_l0.py（解析/聚合/身份字段剥离/出站准入/路由声明）+ L0 全量。
# ── v0.13.255（2026-12-19）GitHub 项目页持久缓存：拉取一次跨重启/重开页面不重拉 ──
# 根因：v0.13.254 修完拉取链路后，列表缓存仍只在进程内存（`_cache["by"]`）——
#   服务每次重启/部署后缓存归零，用户再打开 GitHub 项目页就重新整表拉 GitHub
#   （页面先卡在「拉取 GitHub 仓库清单…」再出结果）；另外 `_assemble` 的 `age_s`
#   用刚写入的 `_cache["at"]` 算恒为 0，前端总像刚拉取。修法：
#   ① 新增 SQLite `github_repo_cache` 表（sid + api_base/git_host/owner + token 指纹，
#      token 原文永不落库）：`_list_one` 内存未命中时回读，半成功也落盘；只有
#      force=1（页面「刷新」）或设置变更（`invalidate_cache`）才重拉/清表；
#   ② `_assemble` 按分组真实 age 汇总，`age_s` 反映距上次拉取的时间；
#   ③ `ghsettings.list_status` 内存空时回落持久缓存摘要，重启后设置页也报「有缓存」；
#   ④ 本地仓库 remote 扫描结果加 10s 短缓存（按 host+ROOTS，force/设置/克隆后清），
#      缓存命中时页面返回从 ~400ms 降到毫秒级。后端需重启后生效，详见 CHANGELOG.md。
# 验证：L0 新增重启后命中持久缓存 / force 重拉 / token 变更失效 / invalidate 清表用例。
# ── v0.13.254（2026-12-19）GitHub 项目页拉取修复：gzip + 超时 + 断流重试 + 分页并行 + 半成功缓存 ──
# 根因（实测，2026-12-19 01:10）：设置「测试连接」只拉 per_page=1（几十 KB）正常，但
#   GitHub 项目页 /api/github/repos 每页 100 条：`/user/starred` 未压缩一页 550KB，本机慢链路
#   ~15KB/s 要 13-15s；旧 `_fetch_page` 15s 超时且不请求压缩 ⇒ 频繁 IncompleteRead。
# 修复：
#   ① `_fetch_page_parts` 带 `Accept-Encoding: gzip` 并解压（实测 550KB→66KB / 4s），
#      超时提到 GH_HTTP_TIMEOUT_S=30s；
#   ② `resilience.is_retryable/classify_error` 把 IncompleteRead / RemoteDisconnected /
#      ConnectionResetError / BrokenPipeError 归为可重试的瞬态 network 错误（旧判定：不重试
#      且计入熔断，一次截断就把整个 host|gh_repos 熔断器打挂，star 与仓库清单一并失败）；
#   ③ 按 Link rel="last" 在第 1 页后**并行**拉后续页（4 页串行 17s→并行 4.8s）；
#   ④ `_list_one` 改半成功缓存：仓库/star 两路各自缓存，star 失败不再丢掉已成功仓库列表，
#      下次非 force 只补失败的那一路。后端改动需下次 term_sessions=0 经
#      scripts/hub-restart.sh 重启生效。
# 验证：L0 新增 gzip/Link/并行分页/半成功缓存/截断重试用例；实机直拉四路 API
#   user/repos 81 条 1.8s、user/starred 324 条 7.95s、users/openai/repos 283 条 3.45s，errors
#   全为 None（详见 CHANGELOG.md）。
# ── v0.13.253（2026-12-19）资源页 Argus 式增强（Linux 原生实现，不搬 AGPL 源码） ──
# 根因：① 用户要求按 Ray-lea/Argus 的进程页思路升级资源模块；Argus 是 Windows/GPUI 原生
#   桌面任务管理器（Win32/NT API + DirectX），本机 Debian Linux 无法直接运行 ⇒ 只借鉴交互
#   与数据模型（进程树/排序搜索/详情/批量结束），在 agenthub 做 Linux 原生实现，不复制其
#   AGPL-3.0 代码；② 采集侧与 kill 侧各有一份 /proc 匹配逻辑（MainThread 佐证缺失曾致误杀）
#   ⇒ 收口到 `_proc_matches` / `_match_procs` 单一真源；③ kill 缺 PID 复用防线 ⇒ 列表带
#   start_ticks，kill 前核对 start_ticks + 新鲜 comm/cmdline 复核；④ 新字段 ppid/threads/
#   fd_count/io/exe/cwd/start_time/state 的 /proc 详情读取走 asyncio.to_thread，不阻塞
#   事件循环（P0-5）。前端静态产物已重建；后端改动需下次 term_sessions=0 经
#   scripts/hub-restart.sh 重启生效。
# 验证：L0 资源/版本/分片闸门 + 实机 /api/resources 读取核对（详见 CHANGELOG.md）。
# ── v0.13.252（2026-12-18）P0 事故修复：/health 不再阻塞事件循环；catalog WAL 收口 ─
# 来源：12-18 双事故（判例 agent-knowledge/912）。实测证据：
#   ① /health 是 async def 但整段同步（DB/目录遍历/git 子进程/网关探针），盘一慢全站假死：
#      故障期响应 39.19s（另一次 20s 超时，connect 仅 0.46ms），且日志里 6 个请求在同秒批量返回。
#      ⇒ 整段搬进 asyncio.to_thread(_health_body, request)，路由签名与返回体零改动；
#   ② catalog.db-wal 停在 1.56GiB 一整天不回落（mtime 14:02）：自动检查点只在「后续还有写」时
#      触发，扫描一停没人写就永远不收口，之后每次读都要穿巨大的 wal-index。
#      ⇒ CatalogWriter.close() 增加 PRAGMA wal_checkpoint(TRUNCATE)（try/except，有活跃读者返回
#      busy 而不阻塞、不抛错）。
# 验证：py_compile 通过；pytest test_catalog / test_health_selfattest /
#      test_health_verdict_single_source / test_catalog_drift_l0 → 102 passed + 28 subtests。
# ── v0.13.251（2026-12-17）agenthub × magpie 统一融合：P0 数据源/写者/记忆 + P1 边界/安全 + P2 成本/保留期/性能 ─
# 根因：magpie 已接替 CCR 成为模型网关/用量账本/技能分发/记忆控制面，但 hub 仍读退役 CCR 账本
# （静默 0）、模型写者双写且 [1m] 后缀比较不等、联邦记忆混入 superseded/archived、技能增删绕过
# library 双写软链、MCP 两执行面不可见、/api/magpie/ui 等被误标退役且 key 硬编码、usage.jsonl
# 每次整文件扫。逐项修法（均有 L0 单测/实测证据）：
#   ① 数据源/写者/记忆（P0）：P0-1 模型计量切 magpie_usage（magpie usage --csv 逐调用明细）
#     + 成本聚合/回填 fail-closed；
#   · P0-2 模型写者收敛：MAGPIE_WRITABLE 扩 9 家 + _magpie_cli_model 传 magpie/<bare>（剥 [1m]）
#     + models_equal 归一；omp/opencode 前缀改 magpie/；
#   · P0-3 memfed magpie_memory 源按 frontmatter status 过滤 superseded/archived；
#   ② 模块边界（P1-1/P1-2/P1-3）：P1-1 技能安装/卸载对 magpie 托管技能委托
#     library_skill_set_agents（回读校验，失败 502）；
#   · P1-2 GET /mcp/servers 并排暴露 magpie_library/duplicates + 前端只读展示（边界：hub=进程内
#     编排/ACL，magpie=向 agent 分发）；
#   · P1-3 撤销 /api/memory|/api/skill|/api/mcp|/api/monitor/model-calls 的误标退役与 Deprecation
#     头；删除无调用方的 /api/magpie/summary；
#   ③ CCR 残留与 web 安全（P1-4/P1-5）：P1-4 删 api_models 的 CCR config.sqlite 兜底/合并/显示名；
#     /health 的 ccr_gateway 改名 magpie_gateway；
#   · P1-5 magpie web 收口 127.0.0.1:3430；MAGPIE_WEB_KEY 从源码移除、改由 systemd 环境变量注入
#     （profiles panel_key_env / api_magpie._key，未配置 503 fail-closed）；
#   ④ 成本/保留期/性能（P2）：P2-1 cost_backfill 支持 caller_key_name 精确过滤钩子
#     （per-run key 接通后自动 exact）；
#   · P2-2 magpie gatewayKeepDays=30 / gatewayKeepMB=2048；
#   · P2-3 recent_failures 改尾读 usage.jsonl（默认 2MB），不再每次读整份 21MB 文件。
# 生产生效：magpie.service 已重启并实测 3425/3430；agenthub 代码需下次 term_sessions=0 时经
# scripts/hub-restart.sh 安全重启后生效（本会话有活终端，未强杀）。
# ── v0.13.250（2026-12-17）协同 A/B 批：把「声明了但没接线」的护栏接上 ────────────
# 根因一（心跳死代码）：`_execute_run` 引用了**未定义**的模块级 `_hb_prev`，整段被
#   `except Exception: pass` 吞掉 ⇒ TASK_HEARTBEAT_STALL_S 自 T-10 起从未生效，
#   `last_progress_at` 也永远停在派发时刻。改为 run 内局部状态，首采样只建基线，
#   异常限流记日志；并用 AST 用例钉住「不得再出现未定义全局名」。
# 根因二（预算没落库）：前端预算与 v3 重试余量闸都读 `task_run_budgets`，而生产代码
#   从未调用 `set_run_budget`（实测该表 0 行）⇒ 预算完全没生效。现在 `_create_run`
#   同批落 run 级预算，任务级上限保留。
# 根因三（交付口径分叉）：调度把 `submitted` 当已交付，拼 prompt 时只取 `success`
#   ⇒ 判官拦下的上游会被下游空手消费。两个口径统一，并给未复核块加显式标记。
# 根因四（计划凭空造路径）：12/36 条任务因 notion 的 package.json/pyproject.toml 等不存
#   在路径被人工结项。拆解时注入仓库快照，并把 `files` 拆成 `reads`/`writes`：
#   reads 缺失阻断、writes 父目录只提示；严格验收只看 writes/deliverable。
# 根因五（run 无截止）：实测 15 天 waiting / 14h52m 墙钟。新增 deadline 与 parked_at，
#   默认 TASK_RUN_DEADLINE_S=7200、TASK_RUN_PARKED_MAX_S=3600，超时写 stop_reason。
# 其余：摘要落 summary_kind（不再把产物路径当结论）、token 三态回填与历史分位估算、
#   判官 off_topic 带 why、/accept 禁止自报 by=auto、结果页轮询 + 去 flash 子串 KPI。
# ── v0.13.249（2026-12-14）静默失效收口：opencode 原生界面 + 测试环境串味 ────────────
# 根因一（在役静默失效）：opencode 升 v2.5.0 后卡片起法仍写 `opencode web` ⇒ 点「启动原生界面」
#   必报 `Unrecognized flag: --hostname`（`web` 不是子命令，整条当顶层参数）。ac6f847 只把
#   子命令名换成 `serve`，**仍不能起**：v2 `serve` 强制要服务端口令且默认每次随机生成、
#   只印横幅 ⇒ 桥代发不了，嵌页稳定 401、重启即失效。修法＝起法改脚本
#   `scripts/opencode-ui-start.sh`（固定口令文件 0600 + 显式导出 + 起后自证），
#   桥侧配 `bridge_secret` / `bridge_basic_user=opencode`（v2 的 Basic 用户名固定 opencode），
#   并在 `start` 上加 `bind: 0.0.0.0`（起法改成 bash 脚本后 cmd 里看不到监听旗标，
#   不声明会让桥退回运行时探测 ⇒ 停着时永久锁回环）。
# 根因二（19 条假红）：生产 unit 设 `MODELCFG_WRITER=magpie`，hub 拉起的 shell 全在该
#   cgroup 内 ⇒ 裸跑 `pytest tests/` 继承到 magpie，而 test_modelcfg 的 134 条断言的是
#   **hub 写手**行为 ⇒ 成批红。run_tier.py 早已 pop，pytest 直通档没有 ⇒ 同一批假红
#   在历史台账里被反复记成「既存红灯」。修法＝tests/conftest.py 加同一 pop。
# 边界（不冒充完成）：opencode 的 Web UI 鉴权仍是上游 Basic（浏览器会在首帧弹一次
#   原生认证框），未做成 hub 单点登录 —— 与 proxy-panel 同一形态，如实标注。
# 文案面（T-09 余项）：回退格改名「回退提示」，写明系统只对单文件写类做快照恢复。
# ── v0.13.247（2026-12-13）借鉴台：跨项目解构/对标/落地，全程只读 ─────────────
# 根因一（自己踩的）：阶段记录被覆盖 —— 首版 _stage_mark 吃调用方局部字典，第二阶段写回
#   把 survey 整条覆盖，而 stage 列仍停在 survey，阅读侧看不出丢过 ⇒ 改为从库里读、合并、写回。
# 根因二（自己踩的）：module_key 把 pkg/ 当包装目录剥掉，pkg/*.py 全并进 (root) ⇒
#   只剥 src/lib/app/source（internal 是 Go 作用域标记，pkg 是真实模块名）。
# 外部事实：Claude Explore（2026-12-10 上线）是 Artifacts 二创页、无公开 API，
#   故 explore 引擎固定 no_public_api 降级，只做导入式解构，不伪造接口。
# 口径：compare 单目标记 skip(need_two_targets) ⇒ 整单 partial —— skip 不许写成 pass。

# v0.13.246（2026-12-05 用户裁定）：全面体检后的「减负 + 补漏」批 —— 不动架构，只砍无收益成本。
#   ① **memindex 投影退役**：停在 11-19（15.8 天）而 MEMINDEX_MAX_AGE_DAYS=3 ⇒ 三路早已全部回退 rg，
#      贡献为 0 却占 5.78GB ⇒ marker 显式退役（检索走 rg + TDAI），页面记 info 而非故障；
#   ② **日志降噪**：99.5% 的日志是 `[writegate][dryrun]` 一行一请求（含 GET /health），
#      实测降到 1.3%；interesting 判据是 would_deny / error / **写方法的** unscoped；
#   ③ **轮询减负**：catalog 延迟读数 60s 缓存、哨兵健康轮询 5s→30s、
#      `wb-summary?bits=tasks` 切面（1.22s → 9ms，不再重复跑 discover_all）；
#   ④ **静默失效修正**：memvitals timer 恢复（健康页曾停在 11-20）、`HUB_PI_SYNC=0`（报错 113 次/24h）。
#   判据：tests/test_memindex_retired_l0.py + tests/test_writegate_log_l0.py（红向都对实测过的错）；
#   全量 L0 4513 passed / 0 failed；复验见 scripts/post-restart-verify.sh。

# v0.13.245（2026-12-03 用户裁定）：删除终端空态覆盖层 —— 它遮挡终端界面，且一旦出现就不再消失。
#   ① 用户报障：「还没有 oh-my-pi (omp) 的终端会话 ＋ 启动新会话」提示点按钮后不消失，
#      要刷新才见终端；并明确要求删除该提示，问它是否遮挡终端界面；
#   ② 遮挡：覆盖层是 `position:absolute;inset:0;z-index:2` 铺在 `.term-body` 上，整块盖住 xterm；
#   ③ 不消失的根因：建层时写了行内 `display:flex`，撤层只设 `el.hidden = true` ——
#      行内样式赢过 UA 的 `[hidden]{display:none}` ⇒ 层永远可见（刷新=重建 DOM 才消失）；
#   ④ 改法（全链路删除，不是修 hidden）：`04-terminal-ws.js` 删 termEmptyShow/termEmptyHide
#      及刷新/收尸分支的调用，`03-agents-cards.js` 删 termConnect 与 4403/4404/4410 的调用；
#      无会话的可见提示只剩状态栏「无会话」（termConnecting 按 termSid 派生，不遮挡画面）；
#   ⑤ 判据：终端页无 #termEmpty 节点；点「启动新会话」后终端立即可见、状态栏「已连接」；
#      静态改动，hub.js 由 build_hubjs.sh 重建。

# v0.13.244（2026-12-02）：点「新建会话 / 历史会话」后仍显示「还没有…的终端会话」——
#   轮询清单的**陈旧响应**把刚连上的会话判成「已回收」。
#   ① 红基线（worktree = 80a1426 / v0.13.242，影子实例 :3198，注入「POST 之后到达一次陈旧空清单」）：
#      点新建会话后 termSid=null、覆盖层常驻、chips 直到 5.5s 才出现 ⇒ 与用户现象一致；
#   ② 机制：6s 轮询 / applyChatMode / termNew / termResume 并发发同一 GET，先发晚到的
#      那次会把 POST 之后的状态倒回空清单 ⇒ termRefreshList 判「termSid 不在清单里」→
#      termDetach()（并自 v0.13.242 起铺空态覆盖层）⇒ 用户看到「点了新建会话，还是没会话」；
#   ③ 改法：清单请求带 `_termListSeq` 序号，只允许最后发起的那次响应驱动状态；「不在清单」改为**单次复核**
#      后才判死（采样偏差 ≠ 会话结束）；非空清单到达时 termEmptyHide() 自愈误铺的覆盖层；
#   ④ 判据：同一注入脚本下 HEAD 全程 sid 保持 + ws=1 + 无覆盖层（242 为 sid=null + 覆盖层常驻）。
#   静态改动，hub.js 由 build_hubjs.sh 重建（md5 f0e39bae）。


# v0.13.243（2026-12-02）：窄屏点 agent 行后抽屉不收起 —— 「点了没反应 / 刷新才出来」
#   ① 用户报「点 agent 后无反应、刷新后显示出来」（pi 报成「无法连接」）；
#   ② 真 chromium（390×844，生产 :3102）复现：点 oh-my-pi 后 termSid/ws 已连上、终端就在
#      工作台里，但抽屉仍 236px 展开在 236/390=60% 的位置盖住终端，且无遮罩 ⇒ 观感=无反应；
#      F5 后按偏好收起 ⇒ 观感=「刷新后正常」；
#   ③ 根因一行：`if (narrow() && !histOpen) apply(true)` —— histOpen 刚在上文被设成 aid，
#      条件恒假 ⇒ 点任何实体行都不收抽屉；13 个 TERM_HIST_AGENTS 全中；
#   ④ 改法：窄屏点实体行一律 apply(true)（导航即清浮层）。历史展开态照旧写盘，
#      重开抽屉仍看到 15 条 —— 交互分支不再由「存量 hub.hist」决定（§4.1⑤）。
#   静态改动，hub.js 由 build_hubjs.sh 重建（md5 50007374）。


# v0.13.242（2026-12-02）：第三根因 —— 「状态字由调用点决定」而不是由绑定事实派生 ——
#   ① 用户报「点 agent 后右侧黑屏 / 出现『还没有…的终端会话』，等一下刷新才正常」；
#   ② 影子实例（:3199，隔离 DATA_DIR）+ 真 chromium 实测红基线：点侧栏 ▶ 启动 omp 后
#      t=1587ms 时 `termSid=null`、`termWs=null`，状态栏却是「已连接」（termConnecting(false)
#      无条件写 st-ok）⇒ 用户看到「黑屏 + 已连接」；
#   ③ 另两处同源缺口：轮询发现「正在看的会话已被回收」走 termDetach，只往 xterm 写提示
#      （canvas 渲染器零像素），不铺覆盖层；4403/4404/4410 收尸路径同样只 detach；
#   ④ 改法：termConnecting 的第三态按 `termSid` 派生（无绑定 ⇒ st-off / 「无会话」）；
#      termRefreshList 的回收分支与 4403/4404/4410 收尸分支 detach 后补 termEmptyShow；
#      termAutoAttach 的 400ms 守卫由「套接字已开」改为「已绑定 sid」（CONNECTING 不该被当空态）；
#   ⑤ 判据：同一眼本下的三态时间线可断言（无会话 → 无会话；连上 → 已连接；收尸 → 无会话 + overlay）。
#   静态改动，hub.js 由 build_hubjs.sh 重建；不动生产运行时，无需重启。

# v0.13.241（2026-12-02）：pi 在 hub 里「打不开」的第二根因 —— 无会话时终端全黑 + 状态骗人 ——
#   ① 用户二次报障「重启后还是打不开」；实测真 chromium：名下没有活会话时
#      `.xterm canvas` 非黑像素 0/1068600、状态栏却写「已连接」（termDetach→termConnecting(false)）；
#   ② 原实现的提示走 `term.write('\x1b[90m提示…')`，**canvas 渲染器上一个像素都不出**
#      （resize 也不补），所以用户只能看到一块黑屏 —— 与「打不开」不可区分；
#   ③ 改为 DOM 覆盖层（#termEmpty，JS 建在 .term-body 里，零模板/CSS 预算改动）：
#      「还没有 X 的终端会话」+「＋ 启动新会话」按钮；状态栏同步改「无会话」；
#      挂 400ms 延迟 + 活线守卫，避免刷新时闪一下；termConnect 处撤层。
#   ④ 判据：真 chromium（LAN origin）三态实测 —— 有活会话 overlay=false；删光后 overlay=true + 无会话；
#      点覆盖层按钮拉起后 overlay=false + 已连接；hub.js 由 build_hubjs.sh 重建（md5 07b24ef6）。

# v0.13.240（2026-12-02）：pi 续聊命令用错选项 —— `--resume` 是无参开关 ——
#   ① 用户报障「pi agent 无法在 agenthub 中正常运行，在浏览器运行正常」；
#   ② 实测 pi 0.85.1 的 `--resume,-r` 原文是「Pick a session to resume」（无参数），
#      续接指定会话的选项是 `--session <path|id>`。session_store 写的是
#      `pi --resume {id}` ⇒ id 变位置参数，pi 进 Resume Session 选择器：列表停在
#      Loading 且每帧全量重绘（80×24 pty 实测 6s 759 行 / 8s 3541 行），hub 里就是
#      「点了没反应、满屏乱码」；`pi --session <uuid>` 9 行内直接进会话（同机实测）；
#   ③ omp 的 `--resume=<value>` 是真带值的另一套 CLI，逐家按 `--help` 取证，不照抄。

# v0.13.239（2026-12-02）：层级收敛 —— 最上级只给**主任务结果**，过程一律折叠 ——
#   ① 用户令：「协同子任务执行过程和执行情况不需要在最上级显示，点击详细任务详情再展示；
#      最上级只需要显示主任务执行结果；失败的任务就是没有结果，成功的任务才有结果；
#      所有子任务执行过程和结果是折叠的」；
#   ② 行头只留「主任务 + 状态 + 成功/失败 + 结论摘要」，子任务规模/轮次/耗时/执行者/模型/
#      run_id/创建时间 全部进 `details.run-proc`（`runProcCache` 持有，收起时看不见）；
#   ③ 每条子任务改成 `details.run-sub`（默认收起），点开才见指令/重试历史/结果/失败原因；
#      结果块由 `st === 'success'` 守卫 —— 失败的任务没有结果，只有原因；
#   ④ 同时修一个实测 bug：先点「查看」再展开行时，旧 `loadRunSubs` 命中缓存直接 return，
#      永远停在「展开后加载…」的旧占位上。

# v0.13.238（2026-12-02）：总结摘要「看得见 + 不被空归档锁死」（用户报「是否前端没展示」）——
#   ① 缺口一：历史列表早就拿到 `/api/tasks/runs` 的 280 字摘要，但行渲染没用 `r.summary`
#      ⇒ 用户必须逐行展开才知道结论；现在行内给 2 行预览（全文进 title）；
#   ② 缺口二：「运行」卡只显示计数行，结论正文只在「结果」页签里 —— 用「查看」打开详情的
#      人会以为没总结；新增 `loadRunDetailSum()` 写入 `#runDetailSum`，与历史展开区同源同值；
#   ③ 缺口三（真缺陷）：`stored()` 把「有 summary_at、正文为空」也当已归档，`persist()` 在
#      正文为空时照样盖 summary_at ⇒ 实测 run acfcc06995 被**永久锁死在空归档**上，
#      之后真跑出结论也永不补写；现在空正文不盖时间戳，并把旧行清成未归档（自愈）。

# v0.13.237（2026-12-01）：Leader 拆解 502「Expecting ',' delimiter」—— 预算与解析双缺 ——
#   ① 现场：生产 502 连报，报错只有位置（line 7 column 416 / char 2676），**原文一个字没留**；
#   ② 根因一：全局 `MAX_TOKENS=4096` 对「多任务 × 多字段」的 DAG 太紧，输出截断在半个对象上时
#      json 的报错正是「缺逗号」—— 文案把「预算不够」伪装成「模型写错了」；
#   ③ 根因二：`_extract_json_array` 是裸 `json.loads` + `rfind("]")`（正文里的 `a[0]` 会叼走尾巴），
#      漏逗号/裸换行/尾逗号任一就把整个计划打死；
#   ④ 修法：`PLAN_MAX_TOKENS`（默认 8192）只给 JSON 产物场景；解析三档降级
#      （原样 → 修词法 → 截断回收），失败原文落 `work/collab/badjson/`；
#      截断回收时「丢了 N 条」进 plan `warnings`（静默少任务比报错更危险）。

# v0.13.236（2026-11-30）：提醒分两档 —— 阻断型 vs 评审建议（否则闸门=死锁）——
#   ① 实测：把评审意见一并当阻断项喂回去，提醒数 6→3→6（每轮都是新计划新 nit），
#      「零提醒才能启动」在开放集合上永远不可达；
#   ② 口径：`warnings` = 可机械判定且可修（并行度/文件重叠/执行者/线索不可用/评审未跑完）；
#      `advisories` = 评审员对计划的文字意见（单独展示、不拦启动，但仍回写给下一轮）；
#   ③ 前端：`cbPlanClean()` 只看 warnings + review.ok；建议块与阻断块分开展示。

# v0.13.235（2026-11-30）：让「零提醒」真的可达（用户令的收尾段）——
#   ① 契约机械补齐 `autofill_contracts`：写类任务缺 deliverable/accept 时按 `files` 首项补，
#      放在**评审之前**；旧状下这类 issue 每次重生成都会重现，闸门永远清不了零；
#   ② 客户端提交的计划**也评审**（旧实现 `tasks` 非空就跳过）⇒ 用户改完卡片能「仅重新评审」；
#   ③ 前端新增「仅重新评审」按钮（不重新拆解、不落库），`cbPlanClean()` 仍是唯一闸门。

# v0.13.234（2026-11-30）：评审模型换掉「最便宜的 t1」（`TimeoutError` 的真根因）——
#   ① 实测：旧实现固定用 `tiers['t1'][0]` = `workbuddy/hy4flash-free`，同一份 7 任务计划
#      评审要 **237s**（首轮 120s 超时、第二轮才回）⇒ 界面「评审未完成：TimeoutError」；
#   ② 修法：默认走全局模型（与拆解同一条通道，同一计划实测 **21.4s** 且拿到 4 条 issue），
#      `PLAN_REVIEW_MODEL` 可显式覆盖；超时 120s + 第二次机会保持不变；
#   ③ 教训：评审是**一次性短任务**，「用最便宜的档省成本」会把它变成长期卡死的闸门 ——
#      需要便宜档的是执行期（tiers 路由），不是评审期。

# v0.13.233（2026-11-30）：计划评审超时修复 + 「重新生成」自动消除提醒（用户令）——
#   ① 病根一：`PLAN_REVIEW_TIMEOUT_S` 默认 45s 对多任务计划太短 ⇒ 界面显示
#      「评审未完成：TimeoutError」，评审等于没跑；
#   ② 修法一：默认 120s + 第二次机会（brief 减半），两次都失败才 ok=False，并报 attempts；
#   ③ 病根二：同一 goal 连拆两次结果几乎逐字相同，`并行度偏低` 这类结构性提醒永不消失；
#   ④ 修法二：`DecomposeIn.fix_warnings` 把上一轮提醒写回 Leader 提示当硬约束；
#      前端「重新生成」最多自动迭代 3 轮，只保留提醒最少的一份；
#   ⑤ 闸门：`warnings>0` 或 `review.ok===false` ⇒ 禁用「确认启动」并在方案头写明原因。

# v0.13.232（2026-11-30）：协同总结摘要**归档**（用户令「存档到历史任务的总结摘要」）——
#   ① 病根：汇总一直是现算（/summary 每次聚合），结果页关掉就散，历史列表看不到任何结论；
#   ② 修法：`src/run_summary.py` 是唯一口径（挑出口 + 算摘要 + 落库），
#      `task_runs` 新增 `summary_text/summary_task_id/summary_at`（幂等 ALTER）；
#   ③ runner 在 run 收敛时写一次；`/summary` 对存量 run 懒补写（ensure）；
#   ④ 历史列表 `/api/tasks/runs` 直接读归档列给 280 字摘要，展开行首块显示全文；
#   ⑤ 超长摘要截断并带 `已截断` 显式标记（不静默丢内容）。

# v0.13.231（2026-11-30）：协同「结果」页的汇总答案不再空白（用户问「总结在哪看」）——
#   ① 病根：结论出口由**前端猜**（只认 `t_sum*` / `role=synthesize`），而 Leader 自己写的
#      聚合节点实测是 `t7`（role=implement）⇒ run 全绿，结果页仍写「还没有汇总产物」；
#   ② 修法：`/api/tasks/{id}/summary` 新增 `synthesize_task_id` + `summary_text`（后端唯一口径：
#      显式汇总 → 唯一叶子且 deps 非空 → 最后一个 success）；前端只读这两个字段；
#   ③ 汇总不是持久化文件，是现算聚合 + 汇总任务本身的 output；导出/存档仍需另做。

# v0.13.230（2026-11-30）：产物校验支持「子仓根」相对路径（实测 run f5ab16d2f5 的 t6）——
#   ① 病根：派发 cwd = 工作区根 `/fs/1000/ftp/技术文档`，而任务/执行者把
#      `docs/<草稿>.md` 当**仓根**相对路径写进 `技术文档/agenthub/docs/`
#      （文件真实存在 34KB）⇒ 旧实现只认根下一条路径 ⇒ `missing` + repairable
#      ⇒ 重试升档 + 下游 blocked，这是第三类假红；
#   ② 修法：根下不在 ⇒ 在工作区根的直接子目录里找同一相对路径（上限 200 个、只 stat
#      不递归）；恰好命中 1 处 ⇒ 采信；≥2 处同名 ⇒ `ambiguous` + insufficient（不拿歧义当失败）。
#      越界检查仍在**回落之前**做，不会 stat 到工作区外。

# v0.13.229（2026-11-30）：适配器超时透传 + runner 静默死亡自愈（实测 run f5ab16d2f5）——
#   ① 根因一：`main.py` 的 chat_fn lambda 没声明 `timeout_s` ⇒ `_accepts_kwarg` 判 False
#      ⇒ 适配器一律回落内置 600s，v0.13.226 的外层 1800s 墙钟永远轮不到（死代码），
#      长任务在第 600s 被拦腰砍断（t2 两次 `timeout(600s)`）；
#   ② 修法：两处 lambda 补 `timeout_s=None` 并透传，`_call_chat` 改传本次派发的真实
#      墙钟 `_tout` + 60（adapter 必须晚于外层，归因才落在「超时熔断」而不是 adapter）；
#   ③ 根因二：`_execute_run` 是 fire-and-forget 协程，一次未捕获异常就静默死掉，
#      `desired_state=running` 仍在却无人重拉 ⇒ 用户侧「不自动继续」；
#   ④ 修法：`sweep_stale_tasks` 每 30s 用 `runs_needing_runner()` 自愈重拉，事件 `runner_revive`；
#   ⑤ 根因三：`/retry`、`/resume`、等待态唤醒只改 status 不动 attempts ⇒ `_command_id_for`
#      不变 ⇒ 命中上次派发回执 ⇒ 0 秒变 failed（人工重跑被幂等闸吞掉）；
#   ⑥ 修法：新增 `tasks.dispatch_seq`，人工/唤醒路径 +1 并进 command_id（重启恢复不动它）；
#   ⑦ 根因四：blocked 复活循环在「全终态 ⇒ return」之后 ⇒ 上游恢复恰是本轮最后动作时就
#      永远不执行，t6/t7 在 t2 成功后再也不动；
#   ⑧ 修法：复活前移到收敛判定之前（事件 `blocked_revive`），并让 `runs_needing_runner()`
#      按数据现状找到「已收敛但 blocked 依赖已全部交付」的 run，每 30s 重拉（paused/cancelled 除外）。

# v0.13.228（2026-11-30）：只读任务的“读目标不存在”不再判失败（实测 run f5ab16d2f5）——
#   ① artifact 验收新增 strict 口径：写类 / 意图未知（prompt 空）仍按旧严格判定；
#      明确只读且声明目标一个都不在 ⇒ `insufficient`（判不了），交回文本判据；
#   ② 根因：拆解 LLM 把本仓不存在的路径（pyproject.toml / src/agenthub/*）当读目标，
#      旧实现一律 `missing` 判 fail ⇒ t1/t3 交了完整报告仍被判死，下游全 blocked；
#   ③ 假红比假绿更烧钱：它触发重试 + 升档 + 下游阻塞，且用户侧看到的就是“任务中断”。

# v0.13.227（2026-11-30）：判官升级 + 执行者自愈（用户令「换更大判官 agent 和模型选择也要自愈、智能重试」）——
#   ① 判官模型标签与实体统一：`chain_judge.MODEL` 从 `remote_judge.MODEL` 派生（旧值
#      `qwen2.5:1.5b` 是 Ollama 时代死标签，线上 judge_json 与实际判官分叉）；
#   ② 判官**自愈升级** `CHAIN_JUDGE_ESCALATE`：只在 `off_topic`（拦人）方向换更强模型重判，
#      任一档摘到证据即放行；`completed` 不重判（单向，不白烧钱）；
#   ③ 主模型改 `workbuddy/deepseek-v4-pro`（`.env` JUDGE_MODEL）；
#   ④ 执行者**自愈**：`_schedule_exec_retry` 发现 agent 不在派发池就换人，不占 attempts；
#      阶梯与换人按 `tier_perf.agent_perf()` 的 Wilson 下界排序，不靠写死顺序。

# v0.13.226（2026-11-30）：协同 run **自动续跑**（用户报「派发任务不自动继续执行 / 中途中断」）——
#   ① 依赖交付口径：`submitted` 有产物即算交付（DEP_OK_STATUSES），下游照常派发；
#      旧口径只认 success ⇒ 一次 off_topic 误判（run acfcc06995 的 t7/t8）让整条 run 停摆；
#   ② **blocked 自动复活**：上游恢复（accept / retry / 自动重试成功）后，依赖满足的
#      blocked 行回 pending 继续跑；旧实现只有 POST /retry 能解，且 blocked 属终态；
#   ③ submitted 不再把 run 置 waiting（重启恢复只续 desired_state=running ⇒ 等于永久停摆）；
#      只剩待复核产物时收敛 done，产物仍留给人工 accept/reject；
#   ④ 墙钟兜底 `TASK_HARD_TIMEOUT_S`=1800s：无显式 max_minutes 时超时取 max(档位, 该值)，
#      主止损仍是**心跳判据**（CPU ticks 不增长 120s 才杀）；sweep 兜底同步放宽。

# v0.13.225（2026-11-29）：协同 v2（用户令 A1/B1/C1/D1/E1）——
#   ① Plan 对象：dry_run 预览 → 可编辑任务卡 → /api/tasks/plan/run 确认后落库（不重拆）；
#   ② 任务契约：title/action/role/deliverable/accept/rollback/checkpoint/model_class/max_minutes；
#   ③ 执行证据：accept 检查 artifact/text/json，失败走统一重试；D2 单叶子不再无脑钉顶档；
#   ④ 成本：改 magpie usage CSV 逐调用 cost_usd/credits，三态 exact/approx/unmatched；
#   ⑤ 运行：desired_state 重启续跑；每 agent 并发与 run 截止仍在既有 runner 上逐步接；
#   ⑥ 路由：magpie routing groups（collab-cheap/standard/strong/synth），静态档位只作兜底；
#   ⑦ 前端：方案/运行/结果/历史/汇总五段；计划卡片可编辑；结果页逐任务证据。
# v0.13.224（2026-11-28）：画像驱动三处热点缓存（PT-20261128-02 B 路）——
#   build_index 语料指纹单槽 / /api/ports 3s TTL / profiles.which 2s TTL；
#   零新依赖，画像证据见 CHANGELOG v0.13.224 条。
# v0.13.223（2026-11-27）：未闭合两项收口 —— .env 兜底位换非 workbuddy 源；
#   派发产物落点三层强制（TMPDIR 指向 work/ + prompt 契约 + /tmp 事后搬运记账）。
# v0.13.222（2026-11-27）：协同故障复盘 —— 模型级 provider 回退 / 熔断键按 provider /
#   CLI 失败文本不再被 stderr 提示独占 / 执行者无产物时不再跑复核。
# v0.13.222（2026-11-27）：修用户报三问题 —— 历史被裁/手机看不到底部/执行摘要不显眼。
# v0.13.221（2026-11-27）：协同收尾 —— 自动打开非终态 run、成本×成功率、技能双源口径。
# v0.13.220（2026-11-27）：波3 S4 —— magpie 长期记忆进入 hub 联邦检索（第 8 路）。
# v0.13.219（2026-11-27）：波3 S3 —— 技能清单挂 magpie 托管关系（只读，判明无需写代理）。
# v0.13.218（2026-11-27）：波3 S2 —— agent 模型配置写者收敛（magpie 写 / hub 回读验证）。
# v0.13.217（2026-11-27）：协同工作台前端改版 —— 左参数 / 右看板 + 三 tab + Agent 多选 + 成本列。
# v0.13.216（2026-11-27）：协同波2 后端 —— force_agents / spread / overview / run 详情带成本。
# v0.13.215（2026-11-27）：协同改造波1 —— flash 倾斜 / 实时错误窗 / 成本自动回填 / 观测内联。
# v0.13.214（2026-11-27）：agenthub × magpie 只读互调（模型池派生 / 额度闸门 / 成本回填）。
# v0.13.213（2026-11-25）：按用户令「nanobot 的应用功能模块 整个模块字节级复制到 agenthub
#   的基础设施」，把 nanobot 0.4.2 的 `apps`（agent-app.v1 / CLI Apps，MIT）**逐字节**搬进
#   `src/vendor/cli_apps/`（md5 由 tests/test_cliapps_l0.py 钉死），配一层适配：
#   ① `src/cliapps.py` 注入 workspace/data、装完把技能软链进 `技术文档/skills/`（让全部 agent
#      的技能发现点看得到）、把 300/600s 子进程甩出事件循环；
#   ② `src/api_apps.py` 七个端点（目录/已装/自检/install/update/uninstall/test/run/bridge）；
#   ③ MCP `hub_apps_list` / `hub_apps_run`（默认）+ install/uninstall（HUB_MCP_ALLOW_WRITE=1）；
#   ④ 前端系统菜单「应用」页（17-apps.js）+ shell 兜底 `scripts/hub-apps.sh`。
#   关键词锚：agent-app.v1 / CLI Apps / cli-app- / 17-apps.js / hub_apps_list / vendor/cli_apps。
# v0.13.212（2026-11-22）：按用户令「系统菜单里面的积分签到 彻底删除 包括所有相关数据」
#   删除范围：菜单叶子 / 前端页面与分片 / 后端路由与鉴权声明 / 模块与 L0 测试 / 库表
#   （checkin_machines、checkin_runs）与 menu_items 行。历史版本注释保留在下方作归档。
#   关键词锚：彻底删除 / 17-checkin.js / checkinmgr / checkin_machines / checkin_runs。
# v0.13.210（2026-11-21）：协同派发实测闭环 —— 用户令「调用所有正常使用 rtk 的 agent 测试
#   任务派发与执行；如果协同的 agent 模型不能正常使用，就自动切换调用可用模型」。
#   ① 实测六家（claude-code/codex/pi/omp/codebuddy/cursor）：直连全通；DAG 混排 4 成功、
#      pi/omp 因 `No API key found for vercel-ai-gateway` 失败、汇总被上游失败阻塞；
#   ② 新增模型不可用自动切换：显式报错/空输出/通道无凭据 ⇒ 按「同档→高→低→agent 默认」
#      换模型重试（models_tried/model_fallbacks 落库，独立于 attempts），通道故障优先回默认；
#   ③ 修三处派发链路缺陷：tag 没传到适配器（心跳判死永远采不到 pid）、取消不杀 CLI 进程组
#      （重试期间两个进程并发）、回执键缺 model（换模型被当成重启重放直接判 failed）；
#   ④ 闸门：tests/test_task_model_fallback.py 18 例（含真进程取消回收）。
#   关键词锚：model_fallback / AGENT_DEFAULT_MODEL / models_tried / _command_id_for / tag。
# v0.13.209（2026-11-20）：设置→关机 —— 用户令「在设置菜单新建子菜单 关机 可以彻底关闭本机」。
#   ① 菜单/页面：SET_PAGES + templates + users.MODULE_SET 四处同步，settings-shutdown 叶子可授权；
#   ② 后端：POST /api/system/shutdown 必须带 confirm=poweroff，有活终端会话默认 409、force=1 才放行；
#   ③ 执行者：user unit 无 poweroff 权限，`systemctl poweroff` 不在 NOPASSWD 白名单，改走
#      `sudo -n /usr/bin/loginctl poweroff`，由 systemd 瞬态单元 sleep 1 后派发（脱离 agenthub cgroup）；
#   ④ 闸门：authz 声明 hub.ops.write + 副作用集合，路由/路径计数与 tests 基线同步，新增 4 例端点测试。
#   关键词锚：settings-shutdown / confirm=poweroff / loginctl / ah-poweroff / hub.ops.write。
# v0.13.205（2026-11-16）：多账号三个实测缺陷修复（用户试运行后报「导入失败 / WorkBuddy 是扫码」）。
#   ① account-import 被错误附加 --stdin（只有 send/add/remove 接受），远端 argparse 以
#      exit 2 退出，hub 归类成 ssh-failed ⇒ 修正参数并补测试；
#   ② WorkBuddy 登录实际是微信扫码，新增「导入扫码后的客户端登录态」：读 desktop.info →
#      WorkBuddy.exe 内存解密 accessToken/refreshToken → 落 auths；手机号+短信保留为备用；
#   ③ 解密 helper 的字段路径原先写死 auth.accessToken，导入 refreshToken/nickname 全拿回
#      accessToken ⇒ 改按点路径解密，导入后 refreshToken 与 accessToken 实为不同值（已验）。
#   业务失败（客户端未登录）改用 reason=account-error，不再伪装成通道故障。
#   关键词锚：account-error / 扫码登录态 / auth.refreshToken / 点路径。
# v0.13.204（2026-11-16）：积分签到多账号 —— 用户报「只能签到当前登录的账号」的正面修复。
#   根因不是签到引擎不支持：上游 WorkBuddy/TraeWork 早已支持 auths/ 逐账号展开，但凭据库为
#   空时会回退桌面单账号，而此前只有 Windows CLI 能添加账号 ⇒ hub 侧没有入口，用户看到的就是
#   「只能签当前登录的账号」。本版把账号列表 / 短信添加 / 导入本机登录态 / 删除搬进积分签到
#   页（WorkBuddy 手机号+短信码；TraeWork 导入本机登录态），凭据库为空时明确告警；敏感参数
#   （手机号、短信码、UID）走 bridge stdin，不进远端进程命令行，bridge 只回传脱敏 UID。
#   关键词锚：多账号 / auths/ / --stdin / 凭据库。
# v0.13.203（2026-11-14）：积分签到 A 机改走「经 B 跳板」relay 通道。
#   根因终局（用户判断正确：A 机确实在线）：token 未过期（提取口径纠正后 tsv==最新上报）、
#   A 机 serve/sshd 正常（B→A tailcat 数据面 21s 实测通），唯独 NAS→A 的 DERP 拨号
#   Dial timeout ⇒ 新增 channel=relay：外层 LAN SSH 到 B、内层 B 上 tailcat ProxyCommand
#   到目标（EncodedCommand 避开 cmd 引号嵌套）。连带实修 _extract_reported_token 两行
#   文件口径、_consume_fresh_token 用 --add 覆盖注册 + 失败自愈重试一次。
#   端到端：A 机 probe relay 通道 reachable 20.8s（原 NAS 直连恒 offline）。
#   关键词锚：relay / 经 B 跳板 / EncodedCommand / DERP 绕行。
# v0.13.202（2026-11-14）：积分签到「探测失败」全链路修复（用户报 A 机无法通过隧道连接）。
#   根因分层取证：A 机 tailcat ping 控制面通（pong 3.4s via DERP）、但单次 ssh 数据面
#   `Dial: context deadline exceeded` / `kex_exchange_identification` / UNKNOWN port 65535
#   ⇒ ping 通 ≠ ssh/22 可转发，属 A 机 Windows 侧 tailcat --serve=22 / sshd 未就绪（基础设施层）。
#   代码层 4 个真 bug 把「可诊断的失败」压成「一个笼统 timeout」：
#   ① probe 竟跑 python aia_bridge.py（A 机未部署 bridge 必失败）⇒ 改轻量 echo 单次探测；
#   ② do_connect 8 次重试 ~181s > hub _RUN_TIMEOUT=120 ⇒ 先 kill 吞错误 ⇒ 探测绕过重试、
#      单次 ProxyCommand，_RUN_TIMEOUT 提到 200 覆盖执行重试预算；
#   ③ 失败一律 offline ⇒ 加控制面 ping 分层 + reason 归类（data-plane-down / control-plane-down
#      / bridge-missing / timeout）+ 回传底层 stderr；
#   ④ overview.last 不带 error、前端不显示 ⇒ 带出 error/payload.reason + 可操作指引。
#   关键词锚：数据面 / DERP / data-plane-down / 单次探测 / reason。
#   端到端实测：B 机 ok=True reachable 0.5s；A 机 reason=data-plane-down 21.5s（原 timeout 120s+）。
#   诚实边界：A 机数据面本身仍不通（基础设施层），hub 侧可诊断但修不了，需 A 机操作控制台。

# v0.13.201（2026-11-14）：系统菜单新增「积分签到」子页，远程管理 A/B 两机 AIAutomator。
#   根因与已定判：AIAutomator 是 Windows 专用（登录态取自官方桌面客户端登录态文件、
#   调度走 PowerShell 计划任务），本机 Linux 实跑 `run daily --dry` 5/5 failed ⇒ Linux 只作
#   管理面、A/B 作执行面。机器清单只读投影 tailcat connect-targets.tsv，不复制不改写
#   （281 卡：只读不是客气，是正确性，另立写者会造漂移）。数据面走 Windows 侧
#   contrib/aia_bridge.py：engine.run_task() 本就返回结构化 dict，bridge 用 sentinel 包
#   JSON 输出、ensure_ascii=True 绕开 Windows OEM/GBK 控制台乱码，hub 解析 JSON 而不正则
#   解析人读文本。三态（offline / unreadable / ok-空）分开渲染，绝不把故障吞成空列表。
#   通道 LAN SSH 主 + tailcat 兜底，执行一律串行（tailcat --serve 单连接争用）。凭据只在
#   各 Windows 机本地，hub 不回传不落库。关键词锚：积分签到 / connect-targets.tsv /
#   ensure_ascii / 三态。
#   实测边界：B 机（DESKTOP-QUU9CJT）全链路打通（源码分发 + bridge probe + dry-run +
#   计划任务 Ready）；A 机（WIN-20260130XPI）tailcat 隧道连续 3 轮 banner timeout，
#   属基础设施瞬态，按「探活最多 2 次」停手标注，未假绿。
# v0.13.200（2026-11-10）：系统菜单「工具」改名并扩为「MCP服务器」统一管理页
#   （用户：按任务在源里搜合适的 MCP 服务器 → 添加 → 测试 → 调用，只要结果）。
#   ① 根因：hub 的 6 家 chat adapter 全无 tools 参数，`/mcp/call` 此前只被前端
#      手工调试调用 ⇒ 「agent 自动发现并调用第三方 MCP」这条链路根本不存在。
#      正解是 `POST /mcp/run` 服务端编排（进程内复用 select_tools/_call_one），
#      不改任何 agent 原生配置、不引入 LLM tool 环、不产生扣费。
#   ② 源：新增 `mcpregistry.py` 管官方 Registry 抓取（游标分页 + updated_since
#      增量）与 server.json → 安装规格映射；源/目录/安装/编排共 9 条路由仍挂在
#      mcpgw.py，故 main.py 的 include_router 与 startup 接线基本不动。
#   ③ 凭据：`environmentVariables[].isSecret` 只回名字；高德 `?key=` 拆成 `${VAR}`
#      占位、值走调用时注入 ⇒ 凭据不落库、不进 url 列、不被 GET /mcp/servers 回显。
#   ④ 发现层复用 `skill_relevance.rank`（词法 BM25F，确定零费用）+ 中文别名扩展；
#      中文 task ↔ 英文 server 名跨词表原理不可达，硬召回已实测否决，别再试。
#   关键词锚（版本钉 test_term_scroll_sensitivity 用）：MCP服务器 / 源 /
#   mcpregistry / 凭据不落库

# v0.13.199（2026-11-09）：codebuddy 模型清单**双落点**（用户：设置页选了
#   openrouter/stealth/crouton-alpha 却不能用）。根因：hub 终端跑独立 CLI
#   ~/.local/bin/codebuddy（2.181.0），它只读 ~/.codebuddy/models.json；旧写手只落
#   ~/.workbuddy/models.json（判例 321 验的是 WorkBuddy 包内 CLI）⇒ 设置页「已保存」、
#   终端注入 --model 时报 `400 model [...] service info not found`。
#   修法：两套产品都写——独立 CLI 那份按原形状（对象），桌面端那份恒数组；
#   读侧 catalog_ids 取两文件并集，漂移判据「任一落点在册」。
#   关键词锚（版本钉 test_term_scroll_sensitivity 用）：双落点 / custom-local /
#   service info not found / ~/.codebuddy/models.json

# v0.13.198（2026-11-09）：仓库源改「标签页」呈现（用户：设置 github 和 github 项目都要是标签页分组，
#   例如仓库名 gztxt 作为标签页名）。两处同源改动：
#   ① 设置·GitHub 的「仓库源」由竖排清单改为 tab 条 + 单源详情面板（tab 名＝归属账号）；
#   ② 项目页由「多组上下堆叠」改为同一 tab 条 + 只渲染当前源（自建/fork/star 三段不变）。
#   两条口径：tab 名取 owner（空则 label / host，再空写「默认」）；当前 tab 只存内存，
#   不落 localStorage（偏好不得改变交互分支，见 AGENTS.md 4.1 ⑤）。
#   关键词锚（版本钉 test_term_scroll_sensitivity 用）：标签页 / 归属账号 / 仓库源 / 分页

# v0.13.197（2026-11-09）：设置维护多仓库源 → 项目页按源分组（含 fork / star）。三处口径 A/A/A：
#   ① 分组单位 = api_base + owner；② star = 该 owner 的公开 star（/users/<owner>/starred）；
#   ③ 全源共用一个 token（零新增凭据）。两个真坑：
#   ① **公开仓 ≠ 私有仓**：/users/<name>/repos 只回公开仓（实测 own 9 而非 40），自有账号须走
#      /user/repos?affiliation=owner 才拿得到私有仓；判据是 token 的 /user.login 是否等于 owner。
#   ② **同 URL 并发会 IncompleteRead**：两源并行打同一份 starred 列表，一路 199 一路 99 并报错；
#      修法是单飞锁 + 单次拉取内 memo（按 URL+token 指纹），不是重试。
#   关键词锚（版本钉 test_term_scroll_sensitivity 用）：多仓库源 / 公开仓 / IncompleteRead / 单飞 / 私有仓

# v0.13.196（2026-11-08）：两件用户报障——
#   ① 嵌入式终端对标 pi-web：手机没有 ESC/TAB/方向键 ⇒ 连上 TUI 也进不了菜单。
#      13-term-touch.js 增移动端键栏（ESC/TAB/^C/粘滞 CTRL·ALT/方向键/HOME/END/PGUP/PGDN），
#      长按连发、按 xterm 的 DECCKM 在 CSI/SS3 间切换；只在 pointer:coarse 建 DOM。
#   ② 设置·模型计量 Agent 列显示的是 CCR 凭据名（aoto / Local Gateway…），不是 agent 名。
#      CCR 的 client = 显式 x-ccr-client 头 > 凭据名 > UA 猜测，而全机共用一把 key
#      ⇒ 账本层面分不出 agent。现按 profiles 映射成 agents 清单名，判不出的显式
#      「未归属」并回带原始凭据名；要逐 agent 精确归因须给每个 agent 配 x-ccr-client 头。

# v0.13.195（2026-11-07）：读令牌门前端闭环——「报 token 错误却无弹窗可输」的根因与修法：
#   P0 的 read_gate 只拦服务端，前端 api() 的 401 重试分支原本只对写方法生效，
#   读 401 直接抛错且无人调 termToken() 弹窗 ⇒ 非本机访问满屏 401 且无路可输令牌。
#   ① api()：读/写 401 统一先注入已存 token，仍 401 且（写 或 401 体带 read_auth_required）
#      才清掉重问一次（只重试一次不循环）；
#   ② 15-workbench 横幅：/health.read_auth.state!=ok 且当前 host 非本机 ⇒ 顶行红条
#      +「输入令牌」按钮（复用 03 分片 termToken() prompt），输入后随下次 /health 消失。

# v0.13.194（2026-11-07）：方案 AgentHub优化设计方案.md P0/P1/P2/P3 四连：
#   P0 读端点令牌门（writeauth.read_gate：非回环 GET 须凭据，回环匿名一版本；HUB_READ_TOKENS=0 可回滚）；
#   关键词锚（版本钉 test_term_scroll_sensitivity 用）：非回环 GET 须凭据 / 回环匿名一版本 / 读令牌门 / writeauth.read_gate
#   P1 文档口径 M1/M2/M3 统一 + docs/CONTRACTS.md 六节契约与路径互校 CI；
#   P2 工作台注意力排序（P2 工作台注意力排序 / 15-workbench.js：陈旧码/待验收 > 异常 > 终端等待 > 运行中 > 已停止折叠）；
#   P3 wb-summary 只读聚合端点（api_agents.wb_summary：agent 面 + 任务计数，任务面不可用回 null+reason）。
#   判据：tests/test_readtoken_l0.py 11 例 / test_wb_summary_l0.py 3 例 / test_contracts_paths.py。

# v0.13.191（2026-11-03）：混排没有优势不是「模型不够强」，是拆解层缺一整个字段。
#   ① 病：同一条 UI 需求被拆给 4 家 agent 并行，`files` 全是同一两个文件，后写覆盖先写
#      ⇒ 落盘两套并存实现。拆解层**没有任何字段能表达「这两个任务会碰同一份文件」**，
#      所以连告警都给不出来；而上一版刚加的并行度闸门反过来在**鼓励**并行（"能并行就别串"）。
#      同批取证：30 天 90 任务里 blocked 17 条全是「上游失败」；codex 吃 80.8% 的 token
#      却在改文件类任务上 6 次秒挂（平均 2.5s）。选型层一处都没读过历史成绩。
#   ② 药：LEADER_PROMPT 加**必填** `files`；`serialize_file_overlaps()` 在拆解后自动把
#      「文件相交且无依赖」的兄弟任务改成串行（只从后往前加边 ⇒ 不可能造环），先做传递
#      归约再连边（否则 3 个任务同文件会白等 t1）。刻意串行与「退化单链」在告警里分开写，
#      否则修好覆盖问题又被读成拆解退化。
#   ③ 分桶：`files` 落库（`tasks.files`）—— 复盘要能回答「这次为什么串行」而不必重跑拆解；
#      新增 `dispatch_weights` 三维尺子（质量=Wilson 下界 / 效率=p50 / 成本=每成功一次 token）
#      与 `/api/tasks/weights`，**只读建议不改派发**（直接接管需先 A/B，已登记待办）。
#   ④ 判据：`tests/test_dag_file_overlap_l0.py` 18 例（含"部分重叠只串那一对"、
#      "已声明依赖不重复加边"、"跨 agent 同文件照样串行"）；`tests/test_dispatch_weights_l0.py`
#      25 例（含"2/2 不许排第一"、"600s 超时不许拉爆 p50"、"干得多但失败多不显得便宜"）。
#   ⑤ 未闭合：权重尚未接管选型；孤儿子进程仍未回收；本轮联网搜索接口返垃圾（fetch 可用）。

# v0.13.190（2026-11-03）：协同看板从「有容器」到「有内容」—— 静态测试全绿，页面却是一块空白。
#   ① 病：`#statsAgents` 与整套 `.stat-pill` CSS 早已写进模板，JS 里却**从未渲染过它**
#      ⇒ 「执行结果汇总」卡主体就是空白，只剩折叠区里的原始表。pytest 查的是「选择器在
#      不在 DOM」，判不了「渲染了没有」：容器在、渲染没写，闸门全绿。
#   ② 药：按 agent 分组的可展开列表真正落地（成功率徽章必须带 `n=` 样本量；失败+阻塞
#      多的排最前）；协同历史行头补状态徽章与「失败 N / 阻塞 N」显式计数（原来只有
#      0/5 这种比值，得自己算才知道挂了几项）；状态筛选从下拉换成带计数的芯片，计数
#      用**同一个列表接口** +limit=1 取 total，不另开口径（两套 SQL 各算一次必然漂移）。
#   ③ 展开态分桶：`statsOpen` 与 `runOpenSet` 各自成套，点开一个 agent 不会把协同历史里
#      已展开的 run 收起 —— 那个症状看起来像"随机失灵"。
#   ④ 判据：`tests/probe_collab_board.py` 真渲染五条（有行/带样本/单开/计数/行头徽章），
#      实测读数 claude-code 成功率 56%·n=45；三条静态闸门（hubjs_split / sys_pages_layout /
#      html_js_escape_depth）照旧全绿。
#   ⑤ 未闭合：这只是「看得见」。配色与信息密度属端侧判据，本机只证到 DOM 层。

# v0.13.189（2026-11-03）：协同页四框改版 —— 参数可干预，但**统计口径比功能更容易骗人**。
#   ① 用户裁定「轮次是预算不是契约」：`ROUNDS_CEILING=5`，`MAX_ROUNDS` 降级为「调用方没给
#      值时的默认值」，老调用方行为逐字不变；`task_runs.max_rounds` 落库，子 run 继承父 run
#      （否则界面选 3 轮、实际只跑 2 轮）。
#   ② 钉模型必须在 `_plan_tiers` **之后**：分档层会 `promote_agent`，先钉再抬就把模型钉到
#      模型域不是 CCR 的 agent 上（回 `unrecognized_model`）。清单可取而 ID 不在册 ⇒ 400，
#      清单不可取 ⇒ 不拦（网关抖动不得阻塞施工），非 CCR 域 agent 跳过并点名。
#   ③ 交付前三个实盘缺陷，全是「读数看着对」：`GROUP BY round` 被 SQLite 绑到源列
#      `r.round` ⇒ NULL 与 1 分成两组、两行都显示「第 1 轮」；`_days_ago` 用本地无时区
#      时间与落库的 `+00:00` 比大小 ⇒ 窗口边界差 8 小时，本地比 UTC 快 8 小时所以当时
#      读数全对；stats 的 run 侧漏时间窗 ⇒ `days=7` 时「run 15」与「轮次表 14 两个窗口」
#      同屏。修法各留一条断言，判据写成行数/相等，不写「数字看着对不对」。
#   ④ 未闭合：页面渲染与窄屏属**端侧判据**，本机只证到接口层与静态标记。

# v0.13.188（2026-11-02）：桥的监听面不再由「hub 启动那一刻上游活没活」决定。
#   ① 病：v0.13.187 的 listen_host_for 用运行时探测判可达面，而按需拉起的 agent 常态是
#      停着的 ⇒ hub 启动时 dsh 没跑，桥 :3202 被永久锁在 127.0.0.1；局域网嵌页
#      `192.168.5.102:3202` 恒 ERR_CONNECTION_REFUSED，而 /ui-status 判的是上游 3080
#      （活着）⇒ 前端认为就绪、不挂覆盖层，用户只看到一张裸的拒绝连接页。
#   ② 药：静态可达面优先、探测兜底 —— 声明地址是具体网卡（dsh 192.168.5.102）或起法写了
#      --host 0.0.0.0（opencode/zcode/reasonix）⇒ 桥绑宽；两者都没有（claude-mem/qoder）
#      才实测，仍是回环。

# v0.13.187（2026-11-01）：跨源嵌页的 ⌘/Ctrl+K 打通 + 左栏搜索框下线（PT-20261101-09）。
#   ① 病：v0.13.186 只修了父页。会话页「原生界面」是**跨源 iframe**（各占一个端口），
#      帧内 keydown 不冒泡 ⇒ 必须先点页面最顶部（父页外框）再按键才唤起。
#   ② 药：复用 embed_proxy 的字节级注入点，给每个 embed 目标各起一个只注入 <script> 的
#      本地注入代理（3200 起），嵌页捕获阶段接键 → postMessage → 父页 openCmd。
#      父页收端校验 e.source === embedFrame.contentWindow（别让任意窗口替你开面板）。
#      URL 改写保留 path/query/fragment：dsh 的 token 在 query、reasonix 的在 fragment。
#   ③ 左栏搜索框删除（用户裁定）：检索统一走命令面板，「/」也直接开面板；总览文案同步改。
#   ④ 边界：动态扫描出来的 agent（如 reasonix）不在 PROFILES 里 ⇒ 拿不到桥端口，
#      仍直连；EMBED_KEYS=0 可整段关掉桥（qwenpaw 的外框注入不受影响）。
#   判据：work/probe-bridge/probe_bridge.py 红/绿各一次真鼠标+真按键，8 条全绿；
#      tests/test_embed_keys_bridge.py 14 条 L0 契约（注入形状 / URL 保真 / 来源校验）。

# v0.13.186（2026-11-01）：⌘/Ctrl+K 全局化 ——「会话页有时唤不起命令面板」的根因是输入位早退。
#   ① 病：Ctrl+K 分支排在 `if (editing) return` 之后，而会话页默认焦点就在 #chatInput
#      （发完消息焦点不离框）⇒ 按了什么都不发生；点一下页面空白处焦点回 body，同一个键
#      立刻能用 ⇒ 用户报的正是「有时行、有时不行」，不是键没绑上。
#   ② 药：单开一个**捕获阶段**监听只接 ⌘/Ctrl+K（preventDefault + stopPropagation）。
#      必须捕获：xterm 把 keydown 挂在自己的 helper textarea 上，冒泡阶段拦已经晚了 ——
#      键先送进 pty（\x0b）、面板再跟着开，等于"删掉半行 + 弹出面板"。IME 组字中不抢。
#   ③ 代价（已当场告知用户）：终端里 bash/zsh 的 kill-line、vim 的 digraph 归面板；
#      要把 Ctrl+K 还给 pty 只需在捕获监听里对 `.xterm` 早退，但那正是本次报障的复现条件。
#   ④ 边界：内嵌「原生界面」是**跨源 iframe**（12 个不同端口）⇒ 帧内按键父页面收不到，
#      本轮不修；要覆盖那一层得各嵌页自己把按键 postMessage 给父页面（另立任务）。
#   判据：work/probe-ctrlg/probe_ctrlg.py 红/绿对照（红况用 Fetch 拦截把 HEAD 版 hub.js
#      灌回页面），7 条断言全绿；红况必须复现「chatInput 打不开 / body 能打开」。

# v0.13.185（2026-10-31）：四件基础设施小改，来源是对《AgentHub 全面升级方案.docx》的
#   逐条实测复核（旧《AgentHub 全面升级方案》复核）。其中两项文档说"完全缺失"、
#   实测**已存在**（⌘K 命令面板、toast + boxBusy 三态），故本轮是扩展不是新建。
#   ① 命令面板三类目（页面/实体/动作）+ ↑↓ 选择；页面按 `#page-<id>` 运行时过滤
#      （静态清单会指向已删页，而 go() 对未知页静默退回 classroom ⇒ "点了没反应"）。
#   ② toast 可选第三参（ttl / action）；前两参不动 ⇒ 134 处旧调用零改动。
#      Hub 不可达时不再 4 分钟堆 12 条同样的字。
#   ③ CSP **先 Report-Only**：模板仍有 inline onclick、xterm 有 new Function 路径，
#      直接强制会以"终端黑屏/按钮没反应"炸且服务端零错误。HUB_CSP=enforce 才收紧。
#   ④ JSON 日志**不接管 root/uvicorn**：接管会把访问日志也改 JSON，
#      `journalctl -u agenthub | grep GET` 这类既有用法全废。73 处 print 不迁移。

# v0.13.184（2026-10-30）：judge 加概率闸 —— 「问到了但没把握」不再伪装成一次判定。
#   ① 病：`choice` 的 probabilities 归一化成和=1 ⇒ **必然有 argmax**；0.40/0.35/0.25 时
#      `choice="第一个"` 读起来像「模型选了它」，实际是掷硬币。`noul=0.52` 同罪。
#      vitals 拿 choice 直接映射「已安装/未安装」，/relevant 拿 choice 当「选中了谁」。
#   ② 药：`remote_judge.apply_gate()`，`max_p < JUDGE_MIN_P(默认0.6)` ⇒ 清空决策字段
#      （choice→None / noul→None），原始值存 would_choose/p_model，另加 max_p/decided/gate。
#      score 无最大概率 ⇒ decided=None（不适用），不编假刻度。
#   ③ 位置：闸在 `local_judge.judge()` 门面（唯一汇聚点），raw 层不过闸 ⇒ 缓存里存原始
#      分布，改阈值重启即按新阈值重判，不必清缓存。幂等由 `tests/test_judge_gate_l0.py` 守住。
#   ④ 消费端：vitals 拿 None 退回硬证据/unknown；/relevant 的 judge_block 回传 decided/max_p。

# v0.13.183（2026-10-30）：dsh 嵌页 401「authentication required」—— token 必须属于当前进程。
#   ① 根因在**取地址**不在鉴权：`profiles._dsh_web_url` 取 journal 最后一条 token 行，
#      而 dsh 的 token 是进程级随机、重启后要 4~8s 才打印 ⇒ 这段窗口「最后一条」仍是
#      上一个进程的 token；死 token 换 cookie 必 401，且地址被缓存 30s、嵌页不重载。
#   ② 修法：`journalctl _PID=<MainPID>` 就地按字段过滤 + 三态 ok/pending/unknown；
#      pending 只缓存 1s，ok 命中也要复核 PID；`/ui-status` 的 pending 一律 ready=false
#      （前端继续停「正在拉起…」），unknown 明确降级不拦。
#   ③ 前端补恢复面 `syncEmbedUrlIfChanged`：loadAgents 拿到新地址就 applyChatMode。
#   判据：tests/test_dsh_token_pid.py 15 例；影子 + 真重启实测 pending(裸地址)→ok(新 token)。

# v0.13.182（2026-10-30）：定点写铺开到剩下四家写手（opencode / qoder / cursor / hermes）。
#   ① opencode / qoder / cursor 从「json.loads → 改 → 整份 dumps」改成区间定点写：
#      opencode.json 官方**允许 JSONC 注释**，整份重写会把用户的注释与 4 空格缩进一起抹掉；
#   ② 全链路：这三家的**读侧**也换 JSONC 解析（原先遇到注释就显示"解析失败"）；
#   ③ hermes 的 YAML 定点改会连值带行内注释一起替换 ⇒ 现在注释原样留住；
#   ④ jsonspan 补 set_value（布尔/数字标量）与 append_member（往对象里插键）。
#   判据：test_jsonspan 25（+9）/ test_modelcfg 124（+4 条逐字节保留）。

# v0.13.181（2026-10-30）：借 magpie 的写入纪律（不装本体，见 agent-knowledge/76 改判横幅）。
#   ① 原子落盘：apply_model 原先是 write_text（先截断再写），读方有读到半截 JSON 的窗口；
#      现走 `_atomic_write`（mkstemp → fsync → os.replace）；
#   ② JSON 定点改：claude settings.json 是 4 空格缩进，旧写手按 indent=2 整份重排；
#   ③ 撤销上次保存：把「刚写的那次」记账，一键逐字节还原（原来要人挑 .bak 再 cp）；
#   ④ 出站可逆脱敏：密钥换占位符出门、回包填真值（同值同符 / 只在内存 / HUB_MASK_OUTBOUND=0 可关）。
#   判据：95 + 15 + 8 例新用例，L0-hermetic 3390 ran / 0 failures。

# v0.13.180（2026-10-30）：dsh 卡片地址恢复自适应 —— 判例 255 的复发形态。
# 用户报障「tailscale 打不开 dsh，net::ERR_CONNECTION_TIMED_OUT」。
#   ① 复发的不是监听层而是寻址层：v0.13.15x 为躲「127.0.0.1 打开 hub 时 lanUrl 把卡片
#      地址改写成回环、而 dsh 只绑 192.168.5.102 ⇒ ERR_CONNECTION_REFUSED」，给 dsh 卡
#      标了 ui_pin_host，那是**把整个自适应关掉**。副作用：tailnet 用户永远拿到
#      `192.168.5.102` 字面量，而本机 tailscale 只广告 0.0.0.0/0（exit node 用途）、
#      **没有 192.168.5.0/24 子网路由** ⇒ 该网段在 tailnet 上不可达，超时是必然。
#   ② 正解是让「改写出来的地址一定连得上」，而不是禁止改写：新增 `dsh-lo.service`
#      （socat 127.0.0.1:3080 → 192.168.5.102:3080，PartOf/WantedBy=dsh.service），
#      与既有 `dsh-ts4`/`dsh-ts6` 同形 ⇒ 回环 / LAN / Tailscale 三网各有一层转发，
#      三处 localhost 语义一致，dsh 本体绑定一动不动。`ui_pin_host` 置 False。
#   ③ 判据：四地址（127.0.0.1 / 192.168.5.102 / 100.117.232.62 / [fd7a:…]）×
#      单元 + HTTP 全绿（`~/bin/service-health-check.sh` 新增 dsh-lo 两条）；
#      影子实例 `/api/agents` 的 dsh entry 不再带 pin_host、self_addrs 含三网地址。
#      回归 `tests/test_net_url.py::DshCardAddressAdaptiveTest` 两例钉住防回退。

# v0.13.179（2026-10-30）：历史会话行的日期——**绝对字面 + 每行同一列**。纯前端（无后端改动）。
# 用户令：「日期要全部靠最右对齐，不能每行都不同位置，另外就是使用日期，例如 10-30」。
#   ① 对齐错在布局而非数据：`.hh-t` 是 `flex:0 1 auto`，短标题行内容总宽小于卡片宽，
#      flex 从行首排 ⇒ 日期随标题长度漂；改 `flex:1 1 auto` 吃满剩余宽度，`.hh-ts` 补
#      `margin-left:auto`（标题为空时也贴右）。
#   ② 「今天/昨天」每天翻一次字面宽度（2 字 ↔ 5 字），与「同一列」直接冲突 ⇒ 取消，
#      一律 `MM-DD`，跨年补两位年（`YY-MM-DD`），否则去年同月同日与今年不可分。
#   ③ 闸门 `work/probe/verify_hist_date_align.py`：真浏览器量五个样本行右边界极差 = 0.00px；
#      同一判据对还原成旧样式的负例量出 121.58px —— 判据本身能报出差异，绿不是自证。

# v0.13.176（2026-10-29）：难度→档位（**只决定起点，只升不降**）。
# 联网调研后刻意没做成"难度表直接当路由器"（那是 router 文献里的"信心剧场"）：
#   · scixa《Model Tier Switching》把「用模型自评的 difficulty 做路由信号」列为头号病害；
#     arXiv 2605.24299（20 模型×6 基准）实测置信度与表现基本无关 ⇒ 自评只能当起点先验。
#   · TokenTrim 在 RouterArena 的消融：把难度信号整条拿掉，成本-准确率前沿几乎不动
#     ⇒ 难度不产生收益，收益必须由 verdict 与升档承担。
# 所以本版只做两件**能验证**的事：
#   ① 模型档位：t1/t2/t3（`tiercfg.py`），只填空、不覆盖 Leader 显式选择、失败按档位上一档。
#   ② 执行者档位：`promote_agent()` 在难度 3 时抬到工具环最完整的 a3（claude-code/codex），
#      **只升不降**——
#      降级要结果证据，自评不配。汇总节点（自动补的与 Leader 自写的）一律钉顶层。
# ③ 同时暴露一个会打脸的指标 `model_tier_effective`：本机实测 5 个模型 ID 全被
#    网关改写为 agnes-2.5-flash ⇒ 模型档位当前**不影响能力**，只有执行者档位有效。
#    这个数不报，"档位映射"就是自我感觉良好。

# v0.13.178（2026-10-29）：项目清单精度——**后缀式**备份目录与 `<根>/work/` 中间产物不是项目。
# 触发：v0.13.177 推送被 L1 精度闸拦下（51 > 50）。根因不是那五个提交的回归（它们没碰
# localprojects.py），而是排除口径只认「段名 ∈ 精确集合」（git-backups / snapshots）与
# "ARCHIVED" 前缀：`cloudcli.bak-20261005_141214-升1.37.3前` 这类后缀式备份名永远对不上，
# 整仓拷贝就被当成项目；`<根>/work/` 里的克隆与发布副本同型。
# 判据三条（都写进了 L0 夹具闸）：
#   ① bak 必须是独立词元 —— `foo.bak-*` / `foo_bak` 命中，`bakery` / `backup-notes` 不命中；
#   ② work 只认**根的直接子目录** —— `<根>/code/work/foo` 仍算真项目，不许误杀；
#   ③ 排除闸排在点名根豁免**之前** —— v0.13.131 的次序教训：豁免先跑会把整支放过。
# 复验：本机 51 → 48（dropped 97 → 151，剔除量照实上报），L1 精度闸转绿。
#
# v0.13.177（2026-10-29）：跑通一次真 e2e 才看得见的四处断点。
# 判据不是读代码，是真跑 run 看它卡在哪：`import tiers` 改名残留让
# `/api/tasks/pool` 直接 500；池子靠「port 非空」收人 ⇒ 5 个 systemd-service
# （`scan-*`）混成可派发目标；执行者自身失败（429/超时/异常）**不重试**，
# 绕过 `should_retry` ⇒ 汇总结点永远跑不到；升档后不写回 `agent_id` ⇒
# 展示面与归因错位；`escalate_target()` 三处调用都没传 `catalog` ⇒
# 档位升档**运行时永不生效**（claude-code 超时后换成了 codex，而不是升到 t2 模型）。
# 修完实测：t1–t4 全 success，产物为真值（zzst / Xeon E3-1226 v3 / 91%），
# `model_tier_effective` 的 `effective_rate` = 1.0 —— CLI 直传时档位是真的
# （v0.13.176 那条「网关全改写成 agnes」只对 claude/jcode 端点成立，本版修正）。

# v0.13.175（2026-10-29）：派发扩池 2 → 11 + 失败重试改升档（cascade）。
# ① 扩池：新增 9 个带工具环的 CLI 执行者（claude-code/codex/dsh/pi/codebuddy/grok/
#    hermes/omp/cursor），全部走 `adapters/cli_agent.py` 的无头调用。**注册不等于可用**：
#    `dispatchable_ids()` 逐家过 `available()`（二进制/凭据），不可用的挡在池外。
#    判据来源：此前 `chat()` 不带 tools ⇒ 文件类子任务会编造（/etc/hostname 真值 zzst，
#    端点回 AGNES-2.5-FLASH 且 verdict=pass）。实测 claude-code/codex/omp 均能把真值取回。
# ② 无头模式的假绿：CLI 遇工具调用会停下要审批、退出码仍为 0 ⇒ 现在带各家免审批旗标
#    （`TASK_CLI_YOLO=0` 可关），并把「请允许…/需要授权」判成 `needs_approval` 失败。
# ③ 升档重试：第 N 次重试换一档 —— 模型优先（同域才换），否则换 agent（默认阶梯
#    claude-code,codex）；换不动写 `no_escalation_path`，不假装升过。
#    升档来源落 `escalated_from_agent/model` 两列，复盘才分得清「升档后又败」与「同档又败」。
# ④ pi 从「恒失败桩」转正（`pi -p --model` 实测可用；默认模型返回空响应，故内置兜底）。

# v0.13.174（2026-10-29）：派发三补——强制汇总节点 / 超时口径统一 / 拒答识别补说法。
# 为什么：影子实弹 5 条跑出两处「结构上就不该靠提示词」的洞。
# ① 汇总节点：Leader 提示词只说「聚合类任务要 deps 列全上游」，**没有任何机制保证它写**⇒
#    多叶子全 success、run 收敛、却没有结论。现在由 `ensure_synthesis` 在代码里补，并给
#    Leader 的条数上限预留一格（`LEADER_MAXN = MAX_TASKS - 1`）。
# ② 超时口径：adapter 写死 120s 而外层闸门是 600s ⇒ 长任务一律记成「执行者失败」，
#    归因错一层。现在 `timeout_s` 由调用方传，取值 = TASK_TIMEOUT_S + 30（外层先触发）。
# ③ 拒答说法：「我无法直接读取…没有可用的文件系统访问工具」不被旧正则覆盖，判 pass。
#    补两条说法级正则；同批钉死「第二人称的操作建议不算拒答」。
# ④ 口令桥首行加机器键 `[hub:<run>/<task>]`：C 的幂等键，不让它去解析人话。

# v0.13.173（2026-10-29）：技能中心**归档根**补两仓 —— show-me 与 frontend-design。
# 为什么需要：两个技能按归档军规 clone 在 `技术文档/<仓>/`，软链进四个发现点；
# 而 `_inside()` 按 realpath 判越界，仓不在 `ARCHIVE_ROOTS` 里 ⇒ 四个发现点全部
# **静默拒读**，技能中心搜不到、`hub_skill_invoke` 也点不到（与 10-27 `i-have-adhd`
# 同一种失败形态：文件在盘上、路也在扫，只是被自己的闸门挡掉，且不报错）。
# 逐个仓登记而不是把 `技术文档/` 整体放宽：后者会把 snapshots / 全量备份 /
# EXCLUDED_DIRS 里的四个桶一起放进来，等于用一条 FAIL 换一条已定结论。
# 判据：`tests/test_archive_roots.py` 的集合断言 + `_allowed_roots()` 逐根 subTest。

# v0.13.172（2026-10-28）：Hub MCP **出口面**收窄 —— 白名单 + 派发闸门（PT-20261028-01 D 步）。
# 为什么需要：把 hub MCP 挂给别的 agent 会话（dsh 的 Bot）后，「默认全给、再想扣哪个」是错的
# 默认值 —— 每上线一个新工具就自动多一个出口，没人会发现。`HUB_MCP_ALLOW_TOOLS` 把默认反过来：
# 设了就只留列出的名字，新工具上线不会自动外泄。
# 派发类（`hub_dispatch`/`hub_replan`）**默认仍开**：它是已上线能力，默认摘掉＝静默少功能；
# 要硬关用 `HUB_MCP_ALLOW_DISPATCH=0`，关掉的场景必须出现在审计行的「扣掉」里。
# 两道闸的顺序是**先扣派发、再套白名单**：反过来的话「白名单里写了 dispatch」就能把它顶回来，
# 安全默认被一份手写清单推翻。冲突记 `blocked`、拼错记 `unknown` —— 静默少一个工具最难查。
# 这一刀防的是「Bot → hub → 多 agent → 回 Bot」的**自指闭环**（且能顺带烧钱）。

# v0.13.171（2026-10-28）：口令桥 —— hub 子任务 → DS Bot 的**人工搬运**（不自动 send）。
# 为什么只做复制：hub 的 chat() 是纯文本无工具，DS Bot 的 Bot 才有文件/命令能力；但 `send`
# 是**不可重试**的 mutation（ds-harness-remote protocol.md §16.4），超时重发就是**重复派活**。
# 文本不含 bot 名：本机未装 ds-bot，团队不存在，写死名字就是假信息。
# 子任务正文取 `/api/tasks/{run}` 的 `prompt`（SELECT * 里本来就有），缺失时显式说明，
# 不许把 undefined 渲染给用户。按钮走 `data-bb-copy` 委托（禁 inline onclick），
# 并明写「hub 不会代发」，否则用户以为点了就派发出去了。

# v0.13.170（2026-10-27）：Botboy —— DS Bot 团队的**只读投影**（系统菜单第十项）。
# 为什么读文件而不调 `POST api/bot`：dsh 按 10-24 裁定按需拉起、常态 inactive，而 dsh web
# 的鉴权 token 是进程级随机值；ds-bot 自己把 roster / rooms / exchange 写在
# `$DSH_HOME/bot/state.json`（其 store.js 头注释明写）。
# 不写盘是硬边界：ds-bot 用 `state.lock` 保证同一份数据只有一个写者，hub 越权改写
# 会制造「另一个 dsh 正在编辑」的假锁冲突 ⇒ 建 Bot / 发消息回 dsh 原生界面。
# 三种「没有」分开渲染：`ok=false`（文件在但坏 = 不可判定）/ `found=false`（没装没建）/
# 真·空团队 —— 前两种被渲染成空团队，用户会以为团队被清空（本仓最禁的静默不可用）。

# v0.13.169（2026-10-27）：v0.13.168 的**实弹复验** —— 三处「测试全绿、线上必挂」的假绿点。
# ① 装配层调 `AgentDiscovery.all_configs()`（该类从无此方法）⇒ 每次拆解 500。单测全程
#    注入假 ctx，`agent_ids_fn=` 那一行从未被执行 ⇒ 33 例全绿也照样线上必挂。
#    现改为 `registry.dispatchable_ids()`，并新增「拿真类校验源码引用的属性」闸门。
# ② 派发池原本取全量画像（20 张 agent 卡），而真正能跑 `chat()` 的只有 claude/jcode
#    （pi 需 Web UI、TDAI 不是对话 Agent、其余无适配器）⇒ Leader 抽中 dsh/cloudcli 就是
#    一条注定「无可用适配器」的失败任务（实跑 239b4d553a：0 产出）。
# ③ 验收 `nonempty` 把「我没权限，你把输出粘贴给我」与「User Safety: safe」（免费池路由
#    到审核模型）都判 **pass** ⇒ 零产出以 `complete` 收敛。verifier 增 `refusal` /
#    `not_a_product` 两类 FAIL：非空只证明模型说了话，不证明活干了。

# v0.13.168（2026-10-27）：全链路派发 —— 拆解 → 选型 → 派发 → 验收 → **最多 2 轮**。
# 此前链路三分五裂：技能 `agent-dispatch` 只有手册无编排；`tasks.py` 有 DAG 但**只选
# agent 不选模型、没有第二轮**；`hubmcp.py` 零 tasks/dispatch 入口。
# 新增：① DAG 项 `difficulty`(1~3) + `model`（白名单校验，非法降级不报错）；
# ② `task_runs` 表（轮次/血缘/stop_reason/child_run_id）；③ `replan_gate()` 六态闸门
# （unfinished/complete/max_rounds/budget/same_failure/go）；④ `/replan` + `auto_rounds`；
# ⑤ MCP `hub_dispatch`（默认 dry_run 不花钱）/`hub_run_status`/`hub_replan`；
# ⑥ 技能 §1.4 把五段、停止条件与三条诚实边界写死。
# 口径分离：`model_choice`=拆解意图 vs `model`=回包实发；`round`=整条 run 重拆 vs
# `attempts`=同一子任务重跑。闸门 `tests/test_task_rounds_l0.py`（33 例）。

# v0.13.167（2026-10-27）：设置 → 模型的**执行逻辑**。此前"已生效"的唯一依据是
# HTTP 200 —— 那只证明写进去了，不证明会用上、更不证明那个模型现在还存在。
# 新增：① `catalog_ids()`（网关在册清单，同步+TTL）；② `effective_state()` 把
# 「会用什么/从哪来/哪几条通道生效/有什么风险」算成一份可渲染的结构；
# ③ `verify_model()` 四条判据 + 可选真实调用；④ 保存前用清单拦死 ID（409）；
# ⑤ 页面加「验证生效 / 真实验证」两个按钮，保存后自动自证。

# v0.13.166（2026-10-27 重启后验收发现）：第二数据源只接在了没人看的那个函数上。
# 症状：scan 事件已落库（7 天 180 条 `skill.invoke`，agent-dispatch 单名 42 条），
#   `/api/skill/usage` 仍报 explicit=0——**页面上的技能调用榜完全看不到 agent 直读**。
# 根因：`skill_usage.counts()` 已改 `source IN ('rest','scan')`，但该函数只被 `/zombies`
#   用；前端 `hub.js` 读的 `/api/skill/usage` 走的是 `skill_weights.load()`，那里
#   硬编码 `WHERE source = 'rest'`（`SOURCE` 常量）。**两套并行实现，只有一套被接了新源。**
# 修复：`skill_weights.SOURCES = ('rest','scan')`；`classify()` 识别 scan 的
#   `mode=direct_read`——只有 `evidence=skill_tool` 才算「拿走正文去执行」(explicit=2)，
#   读 SKILL.md / 命令行命中按 read=1，否则 180 条读盘会被当 360 分计。
# 闸门：`tests/test_skill_weights.py::test_scan_source_counted_and_direct_read_is_read`。

# v0.13.165（2026-10-27 用户复查三缺口）：补三家转录 + 补一个 subject 生产者 + 补四个 UI 入口。
# ① skill_direct 扩到 **7 家**：grok（chat_history.jsonl 的 assistant.tool_calls[]）、
#    jcode（~/.jcode/sessions/*.json 的 messages[].content[].tool_use）、
#    opencode（opencode.db 的 part.data type=tool）。三种存储形态各自的增量口径：
#    JSONL 字节 offset / JSON 消息数（末条重读）/ SQLite rowid 水位；共用去重键。
#    grok 只扫 chat_history.jsonl——events/updates 会重复记同一次调用。
# ② `skill.inject` 从此**有生产者**：注入链 `/api/skill/relevant?via=hook` 且有候选时，
#    runlog 改落 skill.inject（以前落 skill.relevant+auto_inject ⇒ inject 恒 0，
#    只剩桶标签）。人工查询仍落 skill.relevant，同一请求只落一种，不双记。
#    usage / 权重榜 / `/invocations.auto` 同步认这个 subject。
# ③ 四个「后端有、页面零入口」的端点接上：`GET /api/skill/catalog`（L1 目录抽屉）、
#    `DELETE /api/skill/remove`（抽屉逐路「卸载软链」，判据来自新增的 item.links）、
#    `POST /api/skill/store/acquire`（按任务自动取技能，默认 dry_run 预演）、
#    `GET /api/skill/store/auth`（刷新账号态，can_check=false 显示原因）。
# 闸门：tests/test_skill_direct.py（15 例）、test_skill_center_ui（四入口）、
#       test_skill_invoke（subject 改判）、test_skill_weights（inject 计入曝光）。

# v0.13.164：技能调用记账补上第二数据源（2026-10-27 用户令「调用记录没显示所有技能调用，
# 每次都只修被点出来的那个错」）。根因：记账点只挂 hub 三个显式路由，而真实使用发生在
# agent 自己 Read 磁盘的 SKILL.md——那一步不经过 hub；注入链只推名字、只打 skill.relevant。
# 判例 228 补的是 401 文案与空状态，**数据生产者一个字没动**，所以看起来「修过了还是 0」。
# ① skill_direct：扫 pi/claude/codebuddy/codex 会话转录，认 Skill 工具与「读 SKILL.md」，
#   落 source='scan' 的 skill.invoke；grep/ls/find/写盘一律不计（防把检索当使用）。
# ② 按文件增量（byte offset）+ 去重键(caller+call_id) ⇒ 幂等，文件截断重写也不重复记。
# ③ skill_usage 口径改 source IN ('rest','scan')，DIRECT_SOURCE=transcript；
#   置信度**仍封顶 medium**（覆盖只到读取，写盘与纯提及仍不计）。
# ④ runlog.SUBJECTS 补 skill.invoke（原先在运行日志页筛这个 subject 直接 400）。
# 闸门：tests/test_skill_direct.py、tests/test_skill_usage.py、test_execsem_p2_c3_l0。

# v0.13.163: pi/omp 历史会话接入
# 根因：SESSION_STORES 与 TERM_HIST_AGENTS 不同步，新增 agent 必须两边一起改
# SESSION_STORES / TERM_HIST_AGENTS / pi_jsonl / omp_jsonl / 同构
#   v0.13.161：记忆中心统一化（2026-10-25 用户令「所有 agent 能够使用统一接口自动调用
#   记忆中心记忆数据；所有 agent 的记忆数据统一归档；数据无需重复保存，按既有数据统一
#   归档；前端 UI 重设计为看板 + 手动记忆提交框」）。
#   ① **统一写入口** `POST /api/memory/archive` + MCP `hub_memory_archive`：agent 身份
#      必填（body.agent 或 X-Agent-ID），过质量门——scrub 脱敏 → 精确 hash 去重 →
#      simhash 近似 supersede（64 位海明 ≤10，同 agent 同 category）→ 每 agent 活跃
#      上限 1000（超限最旧软删可审计）。零第三方依赖（blake2b 稳定哈希）。
#   ② **不重复保存**：新提交落 hub sqlite 的 layer='ARCH' 单一存储；既有 13 路 agent
#      记忆源仍由 memfed 只读抽取、各自权威。ARCH 登记为第 14 个联邦源（weight 0.7，
#      manual 行源内优先），自动进 FED_FAST_SOURCES / 注入包 / 白名单。
#   ③ **看板矩阵** `GET /api/memory/archive/matrix`：agent ×（既有源/读写状态/归档
#      计数/MCP 接线现探）零内容拷贝；`GET /api/memory/archive` 列表回 total/truncated。
#   ④ **UI 重设计**：记忆中心改看板——运行逻辑状态（源健康/接入矩阵/投影/质量门计数）
#      + 统一检索 + 手动补齐框；旧层 L1/L2/L3 收进归档抽屉。P1 判据不变（首屏 0 按钮）。
#   ⑤ 取证：性能基线（影子 :3210 共享生产投影只读）search P50 16.4ms / vitals 23.9ms /
#      context 83.2ms；改后同法 A/B 配对差复测。
#   闸门：tests/test_memory_archive_l0.py、scripts/build_hubjs.sh。
#   v0.13.160：记忆存储并入记忆中心（2026-10-25 用户令「设置菜单中的记忆存储模块合并融合
#   到系统的记忆中心；优化完善操作逻辑、完善功能、优化前端 UI」）。
#   ① **入口合并**：「设置 · 记忆存储」整页移入 #page-memory 的「本机旧层」折叠块，侧栏
#      设置组不再有这一项。读（vitals/联邦检索）与写（L1/L2/L3）同页，折叠态保住
#      P1 判据「进页 1 个请求、首屏 0 个按钮」，展开时才拉旧层数据。
#   ② **操作逻辑**：L1 支持就地编辑（新增 `PUT /api/memory/l1/{id}`；旧版改一个字要删了
#      重加，而删除是软删 ⇒ 审计上看起来像"删一条又加一条"）；新增时可选分类（旧版写死
#      fact）；列表回 `total/truncated`（旧版只回 count，50 条上限截断得静默）；保存/重建
#      按钮带进行中态；`loadMemories` 不再写 CENTER_HEALTH（体检态只归 memVitals，旧写法
#      会把侧栏健康点洗成"上次列表查询是否成功"）。
#   ③ **顺带修掉的既有缺陷**（都是"改到这里才发现，且都能确定性复现"）：
#      · `list_l1` 的 LIKE 未转义 —— 查 `50%` 命中全表，与 `_local_l1` 的转义口径分叉；
#      · `previewCtx` 引用早已删除的 `#ctxPanel` —— 点「注入预览」必抛 TypeError；
#      · `loadDoc` 的 catch 注释是「首次为空」—— 读失败与真空看起来一样，用户保存就覆盖；
#      · `.sp-card` 是 display:flex，Chrome 对这类 `<details>` 不再隐藏闭合内容 ⇒
#        「折叠」只是视觉错觉（实测 mvToolsBox 的 16 个按钮仍有布局、可聚焦）。
#   闸门：`tests/test_center_ui_l0.py::TestMemoryLegacyMerged`、`scripts/build_hubjs.sh`。
#   v0.13.158：dsh 原生界面「起不来」（2026-10-25 用户报「之前都能正常启动运行，现在故障」）。
#   两层根因，都在 v0.13.153 引入的 `ui-status` 上：
#   ① **判活漏了绑定地址**：dsh 拒绝通配地址，只 `--host 192.168.5.102`，其 3080
#      **不监听回环**；而 `_ui_port_open()` 只探 `127.0.0.1`/`::1` ⇒ 恒 `ready=false`
#      ⇒ 覆盖层永远盖着「原生界面未运行，正在拉起…」，服务其实 active、iframe 也是 200。
#      修法：`_ui_targets()` 先按**画像/配方声明的绑定地址**探，再回环双栈兜底；配方里的
#      `probe` 优先于 `url`（qwenpaw 的 url 是 hub 注入代理 :3103，拿它判活永远假活）。
#   ② **token 缓存不随进程失效**：`_dsh_web_url()` 有 30s 缓存，拉起后前端复取 entries
#      仍是旧 token ⇒ 嵌页 401 白屏。修法：`POST /ui-start` 成功后立刻
#      `profiles.invalidate_ui_url()`（dsh 的 30s + capabilities 的 10s 一起丢）。
#   另：新增 `ui_pin_host`（dsh 专用）——前端 `lanUrl()` 会把卡片地址改写成"当前访问名"，
#      用 127.0.0.1 打开 hub 时就变成 `http://127.0.0.1:3080` ⇒ 连接被拒（影子实测）。
#      绑定具体网卡的入口一律原样给出。闸门 `tests/test_ui_probe_targets.py`。
#   v0.13.157：v0.13.156 上线后复验，线上点 reasonix「启动原生界面」报 `binary_not_found`。
#   根因：ui-start 只补 `~/.npm-global/bin`、`~/.local/bin`，而 reasonix 装在 **nvm** 的
#   `~/.nvm/versions/node/*/bin`；影子实例从交互 shell 起、PATH 自带 nvm 所以一直是绿的
#   （**开发环境假绿**），只有 systemd 拉起的生产进程才暴露。修法：`_ui_spawn_env()`
#   把 `profiles.extra_path_dirs()`（nvm 新版优先 + bun）**前置**进子进程 PATH，再补
#   用户级 bin，与 `term.child_env()` 同口径；`exe` 用 `profiles.which()` 解析成绝对路径。
#   必须前置而非追加：这类 CLI 的 shebang 是 `#!/usr/bin/env node`，子进程自己还要再
#   找 node，PATH 尾部同样会拿系统 node 跑 Node22+ 的 bundle。
#   v0.13.156：**能力矩阵**（2026-10-25 用户第三次报同一事：「新增 agent 后没有原生界面
#   按钮，设置项也不同步；每次都是发现问题再修」）。机制上不是某处写错，而是空白的
#   `ui 写死 None`：`agentscan.registered_profiles()` 与 `profiles._dynamic_cli_agents()`
#   两条自动注册路径都写 `"ui": None` ⇒ 凡不是手写静态卡的 agent 永远没有原生界面按钮，
#   且**不报错**（配合手工 `UI_START` 白名单与手工 `modelcfg.SPECS`，一共四张表）。
#   修法：新增 `capabilities.py` 作唯一真相源 —— `UI_RECIPES`（地址/端口/探针/起法）、
#   `UI_TUI_ONLY`（显式判无界面）、`UI_DECIDED`（探测命中但人工判定不是网页）、
#   `probe_web()`（`--help` 三态：missing_recipe / tui_only / probe_failed）。
#   结论随扫描落 `custom_agents.caps` 列（带 `v` 口径版本，改判据就 +1 重探）；
#   读路径纯查库。闸门 `tests/test_registry_capability_matrix.py`：静态卡必须
#   `ok|tui_only` 二选一，缺声明即红；`探测失败` **不许当没有界面**（记 probe_failed）。
#   顺带：`reasonix web` 实测是真 Web UI（`/` text/html），token 进程级随机 ⇒ 地址
#   从 ui-start 日志捞 `#token=`（与 dsh 同手法）；`goose serve` 是 ACP 端点，判 tui_only。
#   v0.13.154：拉起成功后嵌页仍是**空白**（2026-10-25 复验 v0.13.153 时实测）。
#   根因：`applyChatMode()` 只在 `dataset.src != url` 时才给 iframe 赋值，而启动前后
#   URL 没变 ⇒ 启动前那次「连接被拒」的失败导航一直留在框里；探活与标题都显示活的，
#   用户看到的还是一片白。修法：就绪分支里显式 `f.src = f.src` 重载一次
#   （dsh 那种 token 随启动变化的场景，applyChatMode 已换新 URL，多刷一次无害）。
#   同批：`cmd` 式拉起不回收子进程，停掉 opencode 后进程表留 [defunct] 僵尸
#   （hub 自己不退、没人 wait）⇒ 加 daemon 线程 wait + 关日志句柄。
#   v0.13.153：**点「原生界面」没有拉起，只弹「目标界面未响应 / 启动失败：缺少凭据」**
#   （2026-10-25 用户报「有 web ui 原生界面的 agent 点击原生界面应该是正常拉起并运行，
#   但是现在点击原生界面没有拉起 显示错误」）。三层根因：
#   ① 只给按钮不给动作：v0.13.152 的「启动原生界面」要用户点第二次，点「原生界面」
#     先看到的是错误覆盖层 ⇒ 改为**点开即拉起**：用户明确的进入动作（点菜单行/模式
#     按钮）置一次性 `_embedAutoStartPending`，由本次探活消费；后台轮询不会顺手起服务。
#   ② 凭据弹两次 + 原始 401：调用处传 `termHeaders()` 会先 prompt 一次，`api()` 再
#     prompt 一次；两次取消即回 401「缺少凭据」⇒ 用户看到的就是「启动失败」。
#     改为由浏览器会话 Cookie 鉴权（api() 同源自动带），401 时弹登录框。
#   ③ 判活口径错两层：浏览器侧探活对 IPv6-only 后端永远假死（qwenpaw 只监听
#     `[::]:8088`，UI 走 hub 注入代理 :3103）；服务端单栈 `port_open` 同样判死。
#     新增 `GET /api/agents/{id}/ui-status`，由 hub **双栈**判定就绪，前端只读结论。
#   另两处必修：hub 的 PATH 只有 /usr/*bin（实测 /proc/<pid>/environ），`opencode`
#   装在 ~/.npm-global/bin ⇒ `cmd` 式拉起直接 FileNotFoundError，按用户级 bin 补 PATH；
#   并发探活会在 await 后各 append 一层，实测叠出**两个 .embed-dead**（同文案两个
#   按钮）⇒ 加探活序号闸，只让最后一次挂覆盖层。
#   v0.13.152：**设置子菜单「上下布局」根因＝模板多一个 </div>**（用户 2026-10-25
#   报「设置菜单的子菜单点开后应该是左右布局，不是上下布局；所有子菜单页面
#   布局应该是同一套，只是右边内容不一样」）。
#   真渲染取证：点「设置→模型」后 #page-settings-model 的父节点是 <body> 而不是
#   #mainWrap，坐标 [0,404,1440,…] —— 渲染在菜单**下方**、整宽压住侧栏。
#   根因：2026-10-20 的 37fdd382 在技能中心 .sp 收尾处多写了一行 </div>，浏览器
#   解析时把 <main> 提前关闭 ⇒ 该行之后的知识库/资产/设置五页全部掉到 body 下
#   （共 7 页错位 5 天）。删掉这一行即恢复：7 页全部回到 main 内，桌面在菜单
#   右侧、窄屏在图标条右侧（同一套 .sp/.sp-card 骨架，只换内容）。
#   为什么一直没被发现：HTML 不报错，既有测试只读字符串/接口/点击态，没有一条
#   断言父子关系。新增 tests/test_dom_structure.py（标准库 html.parser 模拟可选
#   结束标签），对旧版实测 4 条结构错误 + 7 个 section.page 在 main 外，修复后全绿。
#   v0.13.151：**按需拉起下原生界面按钮复还 + 模型设置自动发现**（用户 2026-10-25
#   报两事：「dsh的原生界面按钮也没有了」「模型设置页面也没有自动发现并添加
#   dsh omp 等agent，应该是自动发现并添加」）。
#   ① 按钮消失的根因是 v0.13.149 与 v0.13.149 的按需令**自相矛盾**：前者给
#     agent string-ui 的 embed/open 带 probe_port、按端口活性过滤（「死面板不出
#     按钮」扩展到 agent ui），后者把全部 Web UI agent 改成常态 stopped ⇒ 每个
#     Web UI agent 的原生界面按钮在**正常状态**下被删。改判：agent 入口不再带
#     probe_port（只 panel 类保留），停着的服务由前端 probeEmbed 出「目标界面
#     未响应」覆盖层（含切模式/重试），按钮本身必须在。同因修 dict-ui 注入
#     （cloudcli 原先端口死连原生会话都不注入）。
#   ② defaultModeOf 的 EMBED_FIRST 加 has('embed') 前置：改前它无条件返回
#     'embed'，而 applyChatMode 回落默认时又问一次它 ⇒ embed entry 缺失时两步
#     都落 embed，用户点开的是一张 url 为空的空白嵌页且出不去（同源第二道闸）。
#   ③ 模型设置页（modelcfg）原只列 SPECS+UNSUPPORTED 两张硬编码表 ⇒ 画像里
#     新登记的 agent 在页面上零存在感。改为合并 profiles 注册表自动发现；
#     omp 入 SPECS（argv-only：实测 `omp --help` 有 --model、配置根是 sqlite
#     无明文模型字段；且实测 --model 收 `ccr/<id>` 前缀形状，裸 ID 会被解析成
#     provider=openrouter 报 No API key ⇒ VALUE_PREFIX 补 omp）；dsh 入
#     UNSUPPORTED（实测 `dsh --profile tui --help` 仅 --resume/--agent-preset）。
#     ⚠ 2026-11-04 改判：dsh 移出 UNSUPPORTED 并入 SPECS —— 无 --model 不等于
#     不可设置，真源是 profile 的 cordis.patch.yml（见 modelcfg_writers._dsh_write）。
#   红向自证三破坏点各自精确变红：加回 probe_port / 去掉 has('embed') /
#   去掉注册表合并段。
#   v0.13.150：**补登 QoderWake 长驻缺口**（用户 2026-10-24 报「不是所有 agent
#   都按需拉起，还有几个在长驻」）。实测：`qoderwake __daemon`（845MB）+
#   `qodercli-wake --sdk`（205MB）两进程长驻，QoderWake.service enabled+
#   Restart=always，而本仓画像零登记 ⇒ v0.13.149 的全军整改没覆盖它。
#   本版只改画像层一件事：profiles.py 加 qoder 静态卡（kind=agent，
#   ui :19820 + qodercli 终端入口，desc 写按需启动命令）。
#   宿主侧配套（随用户裁定执行，不在本仓）：QoderWake.service stop+disable。
#   两个实现陷阱：
#   ① 静态卡 id 必须取 `qoder` —— CLI watchlist 已有同 id 动态卡（qodercli
#      已安装），covered 机制靠 id 相同才压得住；test 钉「动态卡不得含 qoder」。
#   ② detect.systemd 单元名大小写敏感（`u in units` 精确匹配）⇒ 必须写
#      `QoderWake` 不能写 `qoderwake`；proc 两条兜底 daemon/SDK 两进程。
# ── v0.13.148 及更早的逐版根因已于 2026-10-24 归档至 ──
# ── CHANGELOG.md（脚本 scripts/extract_changelog.py + scripts/extract_changelog_newfmt.py 逐字搬运）──
# 此处**只保留当前版本**的根因，避免两份会各自漂移的副本。
_bg_tasks: set = set()


def _spawn(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    return t


app = FastAPI(title="Agent Hub", version=VERSION)


@app.exception_handler(RequestValidationError)
async def _intake_validation_hint(request: Request, exc: RequestValidationError):
    """422 原文是 pydantic 的 `{"type": "string_too_short", "min_length": 2}`，
    MCP / 非 MCP 消费方拿到它只知道"参数错了"，不知道"该怎么办"（2026-10-22 实测：
    `hub_intake(task="")` 把 pydantic 错误体原样透给调用方）。

    只给 `/api/intake*` 补一句人话（`ok`/`error`），`detail` 原样保留 ⇒ 既有按
    `detail` 解析的调用方不受影响；其它端点的 422 形状一个字不动（避免面太大）。
    口径与文案在 `intake.validation_body()`（可单测，不必拉起整个 app）。
    """
    content = intake_mod.validation_body(request.url.path, jsonable_encoder(exc.errors()))
    return JSONResponse(status_code=422, content=content)


#: `/api/models` 的成功缓存，按 adapter 分桶（claude / jcode / …）。
#: 模块级 = 跨请求存活，这是缓存的本意；不随 app 重启清空是刻意的
#: （模型清单重启后立刻重取一次即可，不需要持久化）。


def _parse_cors_origins() -> list:
    """CORS_ORIGINS 逗号分隔解析；异常/为空时退化为仅回环来源（不放松默认安全）"""
    # 原默认值写死了三个内网 IP。换个网段（Tailscale 重新分配、或搬到别的 LAN）就静默失效：
    # 页面能开但所有写端点 400 CORS，用户只会看到「按钮点了没反应」。
    # 改为 env 驱动、**默认只给回环**（更严，且本机自用不受影响），跨网访问显式配 CORS_ORIGINS。
    # 绝不放宽到 "*"：allow_credentials=True 时浏览器会直接拒绝通配来源。
    raw = os.getenv("CORS_ORIGINS", "http://127.0.0.1:3102,http://localhost:3102,http://[::1]:3102")
    try:
        origins = [o.strip() for o in raw.split(",") if o.strip()]
        for o in origins:
            if not (o.startswith("http://") or o.startswith("https://")):
                raise ValueError(f"invalid origin scheme: {o}")
        if not origins:
            raise ValueError("empty CORS_ORIGINS")
        return origins
    except Exception as e:  # noqa: BLE001
        log.warning(f"[Agent Hub] CORS_ORIGINS 解析失败（{e}），退化为仅回环来源")
        return ["http://127.0.0.1:3102", "http://localhost:3102", "http://[::1]:3102"]


app.add_middleware(CORSMiddleware, allow_origins=_parse_cors_origins(),
                   allow_methods=["*"], allow_headers=["*"], allow_credentials=False)

# ── 全局响应压缩（2026-10-30）──────────────────────────────────────────
# 此前只有 /static/ 由 staticguard 逐文件 gzip，**HTML 与 JSON 全是明文**：
# 首页 265KB 未压缩，在 440ms 的 Tailscale DERP 链路上实测要 8s（约 33KB/s 有效带宽）。
# 这里补一层统一压缩 ⇒ 首页与 /api/agents（52KB）等一起受益。
# 排除项用 starlette 默认表：text/event-stream 已在其中 ⇒ SSE 不会被缓冲住；
# 已自带 Content-Encoding 的响应（/static/）中间件会跳过，不二次压缩。
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

# ── 非 MCP 写路径按 IP 滑动窗口限流（风格对齐 mcpgw._check_rate）──────
API_RATE_PER_MIN = int(os.getenv("API_RATE_PER_MIN", "60"))
# v0.13.192（P0 读令牌门）：非回环 GET 读端点须带凭据；HUB_READ_TOKENS=0 可整门关闭
# （回滚开关，行为等同门不存在；豁免前缀逐条注入，同 CSP_REPORT 纪律）。
if os.getenv("HUB_READ_TOKENS", "1") == "0":
    writeauth.READ_TOKEN_DISABLED = True
# 无凭据也放行的读前缀：设置页模型目录（只读公共清单）；逐条写明理由，勿顺手加白。
writeauth._READ_TOKEN_ALLOW.add("/api/settings/model/catalog")  # 模型目录是公共清单，无会话面
writeauth._READ_TOKEN_ALLOW.add("/api/users/whoami")            # 2026-11-07：身份/模块查询须无凭据也能读（回环匿名，非回环由 read_gate 判）
# 2026-11-07 登录：POST /api/users/login 是写方法不走 read_gate，但必须走 write_gate 的
# **豁免**（它自己验密码 + 限速；若被 write_gate 当普通写端拦掉，未登录用户永远进不来＝自锁死）。
# 豁免理由写死在 writeauth.EXEMPT_PREFIXES。
_api_rate: Dict[str, deque] = defaultdict(deque)
_RATE_EXCLUDED_PREFIXES = ("/telemetry/events/", "/health", "/mcp", "/api/csp/report")
_RATE_WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
#: P0-6：_api_rate 是进程级字典，每个见过的 IP 留一个 deque **永不删除**。
#: 唯一来源是内网/反代，但 IP 会随设备休眠、DHCP 续租、容器重建不断变化 ⇒ 长时间运行
#: 内存单调增长（mcpgw 同型缺陷）。上限按「记住多少个 IP 还在限流窗口内」取，
#: 超出就整条丢弃（该 IP 下次请求会以 0 计数重新开始，等价于放过一次，超了仍会 429）。
_RATE_MAX_IPS = int(os.getenv("API_RATE_MAX_IPS", "4096"))


def _rate_prune(now: float) -> None:
    """回收 _api_rate 里已经过窗口的 IP 条目（每个 IP 至少来过一次才会被记）。"""
    if len(_api_rate) <= _RATE_MAX_IPS:
        return
    cut = now - 60
    stale = [ip for ip, w in _api_rate.items() if not w or w[-1] < cut]
    for ip in stale:
        _api_rate.pop(ip, None)
    # 极端情况：所有 IP 都在窗口内（真实 DDoS 或超大 NAT）⇒ 超额部分按最旧的整条丢，
    # 保证表本身有硬上界，不因来客太多而无限长。
    while len(_api_rate) > _RATE_MAX_IPS:
        oldest = min(_api_rate, key=lambda ip: _api_rate[ip][-1])
        _api_rate.pop(oldest, None)


#: 2026-11-20 曾把 /api/memory /api/skill /api/mcp /api/monitor/model-calls 标成「退役」
#: 并加 Deprecation 头；2026-12-17 实测这些端点仍被 hub 前端（记忆/技能/MCP/模型计量页）
#: 和独有扩展功能持续使用 ⇒ 撤销误标，不再向活跃端点注入 Deprecation/Link 头。


@app.middleware("http")
async def api_rate_limit(request: Request, call_next):
    # 只拦写方法；GET（前端 30s 轮询）与外部推送/健康检查/MCP（自带限流）不拦
    if request.method in _RATE_WRITE_METHODS:
        path = request.url.path
        if not any(path.startswith(p) for p in _RATE_EXCLUDED_PREFIXES):
            ip = request.client.host if request.client else "unknown"
            _rate_prune(time.monotonic())
            window = _api_rate[ip]
            cut = time.monotonic() - 60
            while window and window[0] < cut:
                window.popleft()
            if len(window) >= API_RATE_PER_MIN:
                log.warning(f"[rate] 429：{ip} 超过 {API_RATE_PER_MIN}/min（{request.method} {path}）")
                return JSONResponse(
                    {"detail": f"API 限流：超过 {API_RATE_PER_MIN}/min"}, status_code=429)
            window.append(time.monotonic())
    return await call_next(request)


# ── P1-7 扩展：写端点鉴权闸门（实测 34 条写路由里 32 条此前不设防，6 条对匿名写回 200）。
#    Starlette 里后注册的中间件在最外层 ⇒ 本闸门先于 api_rate_limit：被拒的请求既不该占限流预算，
#    更不该走到 handler 里产生副作用（rebuild 重写记忆就是这类副作用）。 ──
#    csp.middleware 注册在 csp 头之前、read_gate 之后 ⇒ 401 也带同一套安全头。
app.middleware("http")(writeauth.read_gate)
app.middleware("http")(write_gate)

# ── v0.13.185：CSP / 安全响应头（默认 Report-Only，见 src/csp.py 头注释）──
# 挂在这里 = 最外层 ⇒ 401/429 与 SSE 也带同一套头，不会出现「被拒的响应没有安全头」。
app.middleware("http")(csp.middleware)

# ── F1（2026-10-31）：CSP 违规报告出口（report-uri）──────────────────────
# Report-Only 只报告不拦截，但报告必须有去处：CSP 的 report-uri 只接受浏览器
# 自动 POST 的 JSON，且浏览器**不会**带自定义头 ⇒ 不能走 write_token 闸门，
# 否则报告全变 401、观察窗口等于没开。端点只记日志、不落库、无副作用：
#   · 64KB 上限（浏览器单条报告通常 <2KB，超限直接丢弃）；
#   · 非 JSON / 超大 / 解析失败一律 204，不让上报端重试风暴；
#   · 内容截断到 2000 字符再打，避免一条报告把 journal 刷爆。
# 策略本体仍在 src/csp.py（单一真相源）；这里只在响应返回后**追加** report-uri，
# 所以 csp.py 与强制/关断开关（HUB_CSP）行为完全不变。
CSP_REPORT_PATH = "/api/csp/report"
_CSP_REPORT_MAX = 64 * 1024
writeauth.EXEMPT_PREFIXES[CSP_REPORT_PATH] = (
    "浏览器 CSP 上报无法携带自定义凭据头（规范不允许）；端点只写日志、"
    "不落库、不产生副作用，且有 64KB 上限与非 JSON 丢弃 ⇒ 与 /telemetry/events/ 同口径。")


@app.middleware("http")
async def csp_report_uri(request: Request, call_next):
    # 2026-12-13：改走 csp.call_next_guarded —— 本闸门在最外层，浏览器断连时
    # call_next 会抛 RuntimeError("No response returned.")（cause 是 anyio.EndOfStream），
    # 原先直接冒泡成 ERROR + 全栈 traceback（实测 2 次/天）。断连收敛成 499。
    resp = await csp.call_next_guarded(call_next, request)
    for name in ("Content-Security-Policy-Report-Only", "Content-Security-Policy"):
        val = resp.headers.get(name)
        if val and "report-uri" not in val:
            resp.headers[name] = f"{val}; report-uri {CSP_REPORT_PATH}"
    return resp


@app.post("/api/csp/report")
async def csp_report(request: Request):
    raw = await request.body()
    if len(raw) > _CSP_REPORT_MAX:
        print(f"[csp] 报告超限丢弃：{len(raw)}B > {_CSP_REPORT_MAX}B")
        return Response(status_code=204)
    try:
        data = json.loads(raw or b"{}")
    except Exception as e:  # noqa: BLE001
        print(f"[csp] 非 JSON 报告丢弃（{e}）：{raw[:200]!r}")
        return Response(status_code=204)
    src = request.client.host if request.client else "?"
    print(f"[csp] 违规报告 来源={src} " + json.dumps(data, ensure_ascii=False)[:2000])
    return Response(status_code=204)

# ── v0.13.185：JSON 行日志（新增通道，不接管 uvicorn 的访问日志）──
# 实际配置点在文件上方 import 区（必须早于 config/db/term 的 import 期日志）；
# 这里不再重复调用 —— setup() 虽幂等，但两处调用点会让「谁先决定格式」难以追。

templates_dir = Path(__file__).parent.parent / "templates"
static_path = Path(__file__).parent.parent / "static"
templates = Jinja2Templates(directory=str(templates_dir))

# v0.5.2.7 自定义静态资源路由（替代原 StaticFiles mount）；v0.12.4 改口径：
# 原来是 no-store ⇒ 浏览器每进一次终端页都要重下 290KB 的 vendor/xterm.js，而且从不压缩。
# 现在 no-cache（每次仍回源校验）+ 自己处理 If-None-Match ⇒ 文件没变只回 304 空响应，
# 文件一改 ETag 就变 ⇒ 拿不到旧 JS（当初写 no-store 就是怕这个，304 同样防得住）。
if static_path.exists():
    @app.get("/static/{file_path:path}")
    async def _static_no_cache(file_path: str, request: Request):
        # 整条策略（判据 + 组装 + 发射）2026-10-12 已收进 src/staticguard.py —— 此前只抽了判据、
        # 组装内联在这里，⇒「静态资源怎么正确地服务」的 interface 横跨两处且组装不可测。
        # 现在路由退化为一次调用；行为逐字节冻结，不变量见 staticguard.serve 的 docstring，
        # golden 矩阵见 tests/test_staticguard_serve.py（L0）与 verify_static_headers_matrix.py（L2）。
        plan = staticguard.serve(
            static_path, file_path,
            (request.query_params.get("v") or "").strip(),
            request.headers.get("accept-encoding") or "",
            request.headers.get("if-none-match") or "",
        )
        if plan.status == 404:
            raise HTTPException(404)
        return staticguard.to_response(plan)
    # 不再 mount StaticFiles；自定义路由接管 /static/

# 子路由（Hook / 记忆 / 指挥官）
app.include_router(hook_mod.router)
app.include_router(memory_mod.router)
app.include_router(memory_promote_mod.router)
app.include_router(memfed_mod.router)
app.include_router(kb_mod.router)
app.include_router(knowledge_sync_mod.router)
app.include_router(event_api_mod.router)        # T6-02：统一事件时间线（只读）
app.include_router(cost_report_mod.router)      # T6-03：成本管理汇总（只读）
app.include_router(quality_metrics_mod.router)  # T6-04：质量指标（只读）
app.include_router(alerts_mod.router)           # T6-05：自动告警（只读）
app.include_router(api_contract_mod.router)     # T7-02：统一 API 契约（只读）
app.include_router(skill_mod.router)
app.include_router(skill_store_mod.router)   # PT-20261020-02：商店搜索/安装（写侧独立模块）
app.include_router(tasks_mod.router)
app.include_router(mcpgw_mod.router)
app.include_router(cronjobs_mod.router)
app.include_router(term_mod.router)
app.include_router(audit_mod.router)
app.include_router(api_dataset_mod.router)   # P0-1：/api/dataset/* + /api/experience/*（只读）
app.include_router(runlog_mod.router)
app.include_router(cloudcli_mod.router)
app.include_router(localprojects_mod.router)
app.include_router(resources_mod.router)
app.include_router(botboy_mod.router)          # v0.13.170：/api/botboy/overview（只读）
app.include_router(github_mod.router)
app.include_router(projectshub_mod.router)     # B4/T4：/api/projects/*（Project Hub）
app.include_router(prefs_mod.router)
app.include_router(modelcfg_mod.router)
app.include_router(ghsettings_mod.router)
app.include_router(settings_bundle_mod.router)   # PT-20260927-15：/api/settings/export|import
app.include_router(approvals_mod.router)         # P1-2：/api/approvals（ASK 审批队列与决定端）
app.include_router(skill_assets_mod.router)      # P1-5：/api/skill-assets（资产登记与状态机）
app.include_router(actionplane_mod.router)       # P2 A10：/api/actions（行动台账，只读为主）
app.include_router(meta_mod.router)              # P4：GET /api/meta 协议能力协商（只读）
app.include_router(api_magpie_mod.router)         # 2026-11-20：/api/magpie/ui（前端映射 magpie 页面）
app.include_router(admission_mod.router)        # P2 C7：/api/admission（外部资产准入六阶段）
app.include_router(borrow_mod.router)           # 2026-12-13：/api/borrow/*（四阶段借鉴评估，只读）
app.include_router(tokenmon_mod.router)         # 2026-12-21：/api/tokenmon/*（只读桥，导出文件/Hub）
app.include_router(hublog_mod.router)
app.include_router(refscout_mod.router)          # PT-20261021-04：/api/ref/*（情报卡）
app.include_router(intake_mod.router)            # PT-20261022-01：/api/intake/task（四查一简报）
app.include_router(apps_mod.router)              # 2026-11-25：/api/apps（CLI Apps 目录/安装/运行/技能桥）
app.include_router(users_mod.router)             # 2026-11-07：/api/users（用户/按功能授权）
app.include_router(modelcalls_mod.build_router())   # 2026-11-07：/api/monitor/model-calls/*（模型调用计量）
if os.getenv("HUB_CATALOG", "0") == "1":
    import api_catalog as api_catalog_mod
    app.include_router(api_catalog_mod.router)    # PT-20261025-12：统一编目只读门面

# D2：Hub MCP Server —— 把本机事实源以 MCP 暴露给 Hermes 等外部 Agent。
# 端点为 /hub-mcp/mcp（streamable_http_app 自带 /mcp 子路由，故挂在 /hub-mcp 下，避免与 mcpgw 的 /mcp/* REST 冲突）。
# 用 try 包裹：挂载失败不得影响主服务启动。
try:
    import contextlib

    import hubmcp

    # session_manager 是懒创建的：必须先 build_app() 再取。
    _mcp_app = hubmcp.build_app()
    _mcp_sm = hubmcp.server.session_manager

    # Starlette 不会自动运行 mount 子应用的 lifespan，需手动并入主应用 lifespan，
    # 否则报 "Task group is not initialized. Make sure to use run()."
    _orig_lifespan = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def _hub_lifespan(app_):
        async with _mcp_sm.run():
            async with _orig_lifespan(app_):
                yield

    app.router.lifespan_context = _hub_lifespan
    app.mount("/hub-mcp", _mcp_app)
    log.info("[Agent Hub] Hub MCP server 已挂载：/hub-mcp/mcp（lifespan 已并入）")
    # v0.13.172：出口面审计一行入日志 —— 谁被扣、白名单拼错、dispatch 是否开
    _scope = hubmcp.TOOL_SCOPE
    log.info("[Agent Hub] Hub MCP 出口：%d 个工具%s%s%s" % (
        len(_scope.get("kept") or []),
        "，扣掉 %s" % ",".join(_scope["removed"]) if _scope.get("removed") else "",
        "，dispatch 闸门挡下 %s" % ",".join(_scope["blocked"]) if _scope.get("blocked") else "",
        "，白名单里不存在 %s" % ",".join(_scope["unknown"]) if _scope.get("unknown") else "",
    ))
except Exception as e:  # noqa: BLE001
    log.warning(f"[Agent Hub] Hub MCP server 挂载失败（主服务不受影响）：{type(e).__name__}: {e}")


def _read_auth_of(request: Request) -> dict:
    """读门状态（/health 与 read_gate 同口径）：Cookie 会话 / Basic 命中即 ok。
    非回环 + 无凭据 ⇒ locked（前端据此显示「登录」横幅）。"""
    host = request.client.host if request.client else ""
    try:
        ur, _up, _how = users_mod.identity_of(request)
        if ur:
            return {"state": "ok", "reason": None}
    except Exception:  # noqa: BLE001
        pass
    try:
        import db as _db_b
        ready = _db_b.is_open()
    except Exception:  # noqa: BLE001
        ready = False
    return writeauth.read_banner_state(host, "/", False, ready)


def _health_user_of(request: Request) -> dict:
    """当前请求的身份（只读投影）。匿名 ⇒ username=None。

    2026-11-07：共享 token 兼容面删除后不再有「legacy 全模块」这个身份；
    原先对匿名回 legacy/is_admin=True 会让探针把未登录当成管理员。
    """
    try:
        u, perms, _how = users_mod.identity_of(request)
        if u:
            return {"username": u["username"], "is_admin": bool(u.get("is_admin", 0)),
                    "user_perms": sorted(perms) if perms is not None else None}
    except Exception:  # noqa: BLE001
        pass
    return {"username": None, "is_admin": False, "user_perms": None}


#: health 里 catalog 延迟读数的缓存（2026-12-05）。
#: 为什么缓存：catalog 延迟是**慢变量**（源 SLO 15min~24h），而 /health 是本机最高频
#: 端点（哨兵 5s + 前端 15s + 局域网探针 ⇒ 实测 10 分钟 172 次）。原实现每次新开一次
#: catalog.db（0.58ms/次，含 open+query），给一个 2.3GB 的库制造无谓读。
#: 口径不变：只读、不改 status、异常给 null。60s 相对 SLO 有 15× 以上余量。
_HC_TTL_S = float(os.getenv("HUB_HEALTH_CATALOG_TTL_S", "60"))
_hc_cache: Dict[str, object] = {"ts": 0.0, "lag": None, "worst": None,
                                "domains": None, "err": None}


def _health_catalog_cache() -> Dict[str, object]:
    """返回 {lag, worst, domains}；TTL 内直接复用，过期才去读库。

    **返回浅拷贝**：调用方只读它，不能顺手改缓存本体。
    """
    import time as _time
    now = _time.monotonic()
    if _hc_cache["ts"] and (now - float(_hc_cache["ts"])) < _HC_TTL_S:
        return {"lag": _hc_cache["lag"], "worst": _hc_cache["worst"],
                "domains": _hc_cache["domains"],
                "fresh": True, "err": _hc_cache["err"]}
    lag, worst, domains = _read_catalog_lag()
    _hc_cache.update(ts=now, lag=lag, worst=worst, domains=domains, err=None)
    return {"lag": lag, "worst": worst, "domains": domains,
            "fresh": True, "err": None}


def _read_catalog_lag():
    """真读 catalog.db 的 src.last_ok_at，返回 (max_lag_s, worst_src)。

    adapter='migrate' 是 schedule.MANUAL_ADAPTERS 的一次性迁移快照（memindex.fed_proj），
    无周期入口、last_ok_at 冻结在迁移日 —— 计入只会常态假告警，与调度口径同源排除。
    """
    import sqlite3 as _sq
    from datetime import datetime as _dt, timezone as _tz
    from pathlib import Path as _P
    _cp = _P(__file__).resolve().parents[1] / "data" / "catalog.db"
    _con = _sq.connect(f"file:{_cp}?mode=ro", uri=True, timeout=2)
    try:
        _rows = _con.execute(
            "SELECT src_id,last_ok_at,domain FROM src WHERE enabled=1 "
            "AND (adapter IS NULL OR adapter != 'migrate')").fetchall()
    finally:
        _con.close()
    _now = _dt.now(_tz.utc)
    _max = None; _worst = None
    #: T-33：同一次读库顺带取域名集合（不另开一次 2.3GB 的库）。
    _doms = sorted({str(_r[2]) for _r in _rows if _r[2]})
    for _sid, _ts, _domain in _rows:
        if not _ts:
            continue
        try:
            _t = _dt.fromisoformat(str(_ts).replace("Z", "+00:00"))
            if _t.tzinfo is None:
                _t = _t.replace(tzinfo=_tz.utc)
            _lag = (_now - _t).total_seconds()
        except (ValueError, TypeError):
            continue
        if _max is None or _lag > _max:
            _max = _lag; _worst = _sid
    return (int(_max) if _max is not None else None), _worst, _doms


@app.get("/health")
async def health(request: Request):
    """自证端点（P0-2）：不只看活没活，还要能看出「跑的是哪份代码」。

    旧口径只回 {status,service,version,port} ⇒ 版本漂移（进程报 0.13.2 / HEAD 已 0.13.3）
    与「对话端点必 500」这类**静默不可用**全都看不见。
    新增字段全 additive；前端 pollHealth 只读 status，不会被改坏。
    code_stale 只兑情报、不改 status：代码改了没重启不等于服务坏了。
    """
    # 2026-12-18 事故修复：本函数整段是**纯同步**实现（DB 查询 / 目录遍历 /
    # git 子进程 / 网关探针）。原来直接跑在事件循环里，盘一慢就全站假死：
    # 实测 /health 39.2s，且日志里 6 个请求在同一秒批量返回（队列全堵住）。
    # 挪进线程池后响应体与语义完全不变，但不再阻塞其它协程。
    return await asyncio.to_thread(_health_body, request)


def _health_body(request: Request) -> dict:
    try:
        db.query("SELECT 1 FROM sqlite_master LIMIT 1")
        db_ok = True
    except Exception as e:  # noqa: BLE001
        db_ok = False
        log.warning(f"[health] db 自检失败：{type(e).__name__}: {str(e)[:120]}")
    out = {"status": "ok", "service": "agenthub", "version": VERSION, "port": config.port,
           "db_ok": db_ok,
           "term_sessions": term_mod.alive_count(),
           "term_idle_max_s": term_mod.idle_max_s(),
           # v0.13.192（P0）：读令牌门状态 —— 工作台据此渲染红色横幅「非本机读需凭据」。
           # 2026-11-07：用户会话 token 也算有效凭据（与 read_gate 同口径），否则登录后横幅不消失。
           "read_auth": _read_auth_of(request),
           # 2026-11-07 用户授权：当前请求身份（前端据此隐藏无权限菜单）。
           # 浏览器带 Cookie / 脚本带 Basic 时据实回传；匿名（含回环）按旧口径 legacy 全模块。
           "user": _health_user_of(request),
           }
    # 内存三口径（PT-20261024-08 B5）：**本体 / 托管子进程 / cgroup 记账**。
    # 为什么必须分开：2026-10-24 实测同一服务三个口径差 7 倍（判例 agent-knowledge/259）
    # ——进程 RSS 232MB、cgroup 进程合计 753MB、cgroup 记账 1.4~2.0GB（差额是 page cache）。
    # 只报一个数必然误导：按进程口径低估（漏掉托管的 agent CLI 与文件缓存），
    # 只看 cgroup 总量又看不出「是本体大还是被托管的进程大」。
    # ⚠ 三个字段都是**读数**不是常量；用它们做告警判据前必须先量自己的方差
    #   （判例 259：轮间极差 < |两读数之差| 才是「有差异」的前提）。
    # ⚠ 拿不到一律是 null（不是 0）：0 与「测不到」是两件事。
    try:
        out["memory"] = memview.memory_snapshot()
    except Exception as e:  # noqa: BLE001
        out["memory"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    out.update(selfattest.snapshot())
    # 记忆后端体检（P0-6）：权威库在 TDAI，它挂不挂必须从 /health 能看出来。
    # 旧态是「/api/memory/search 永远回 count:0 且无任何错误字段」——全绿而功能层已死。
    # 纯读缓存不起网络（见 tdai_client.backend_status 注释），且**不改 status**：
    # 记忆后端不可用不等于 hub 坏了，同 code_stale 只兑情报的设计意图。
    out["memory_backend"] = tdai_client.backend_status()
    # 上游网关（CCR）连通性 + 模型注册清单 —— 0924 方案档 §三「health 增强（运维 P3→P2）」收口。
    # 为什么必须有：本机三次同源事故都是**模型 ID 失效而 /health 全绿**（09-06 `minimax-m3:free`
    # HTTP 400、09-19 `'ultra'` 无效、09-23 `qwen3.8-flash` 缺 provider 前缀）——即 09-22 定名的
    # 「静默不可用」家族。现在 watch 里的每个写死 ID 是否仍在册，直接是 /health 的可断言字段。
    # 纯读缓存（gwprobe 自己 stale-while-revalidate，TTL 300s），**不改 status**：
    # 上游网关不可达不等于 hub 坏了，与 code_stale / memory_backend 同一设计意图。
    out["magpie_gateway"] = gwprobe.status()
    # 配置模型 ⊂ 网关清单（2026-11-02 第 11 点）。为什么加：11-02 实测又一个死模型
    # （`agnes/agnes-2.5-flash` 整族被上游扁掉）—— 拆解 100% 400、后台压缩静默返空，
    # 而 /health 全绿 —— 这是 09-06 / 09-19 / 09-23 之后的**第四次同源事故**。
    # 前三次都只改那一行，所以第四次照发；这一层不改 ID，只让「配置里的 ID 不在清单里」自己报出来。
    # 口径：纯读（清单来自 gwprobe 缓存，不额外发网络），**不改 status**（网关不可达 ≠ hub 坏了），
    # 取不到清单时报 unknown（`checked:false`），不判死 —— 与 intake 的 count=0 口径同源。
    # 覆盖 9 类 16 处写死模型，明细见 src/modelgate.py 模块头。
    out["model_gate"] = modelgate.status(catalog=out["magpie_gateway"].get("models") or [])
    # 逐模型 1-token canary（2026-12-22 用户令）：gwprobe 只证「在册」，证不出「能出话」。
    # 纯读缓存（TTL 24h、并发 4、单飞），冷缓存只排队不阻塞；88 个模型/天 ≈ 几毛钱。
    # 只兑情报、不改 status：模型调不通 ≠ hub 坏了（同 code_stale / memory_backend）。
    out["model_canary"] = modelcanary.status(
        catalog=out["magpie_gateway"].get("models") or None)
    # 三层合成（registry × canary × L4）：把「在册 / 能出话 / agent 端到端」一次说清，
    # problems 逐条落层与模型，读的人不必自己在三处字段间拼。纯函数、不改 status。
    try:
        out["model_health"] = modelhealth.build(
            watch=out["magpie_gateway"].get("watch"),
            canary=out["model_canary"],
            l4=vitals_mod.vitals.snapshot(),
            labels=dict(_WATCH_LABELS))
    except Exception as e:  # noqa: BLE001  # 情报字段不得把 /health 打挂
        out["model_health"] = {"verdict": "unknown",
                               "error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # 保留期清理状态：最近一轮删除数、完成时间与异常。
    # 只读进程内状态，不触发清理，也不改 status（无清理读数 ≠ hub 已坏）。
    try:
        out["retention"] = retention.last_sweep_status()
    except Exception as e:  # noqa: BLE001  # 情报字段不得把 /health 打挂
        out["retention"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # catalog 源延迟（2026-11-05 P2）：只读 catalog.db 的 src.last_ok_at，报 max lag + 最慢源。
    # 为什么必须有：2026-11-05 实测 docs lag 13.3h 而 /health 全绿——「静默不可用」家族又一例。
    # 纯读、不改 status（源延迟 ≠ hub 坏了），异常不得把 /health 打挂；取不到一律 null。
    try:
        _hc = _health_catalog_cache()
        out["catalog_lag_s"] = _hc["lag"]
        out["catalog_worst_src"] = _hc["worst"]
        # T-33（2026-12-13）：双登记对账 —— 代码声明的域 vs 编目 `src.domain`。
        # 差集非空必须能从这里点名，否则「编目已启用」与「该域其实没进编目」长得一样。
        out["catalog_domains"] = datastore.domain_drift(_hc["domains"])
    except Exception as e:  # noqa: BLE001 — 自证端点不许被情报字段打挂
        out["catalog_lag_s"] = None
        out["catalog_worst_src"] = None
        out["catalog_domains"] = None
        out["catalog_lag_error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
    # 监听面（T-35，2026-12-13）：裸跑 = 单栈风险，必须能从 /health 看出来。
    # 只报事实、不改 status：入口走错不等于 hub 坏了，但「连不上 v6」必须可归因。
    try:
        out["listen"] = listen_state()
    except Exception as e:  # noqa: BLE001
        out["listen"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # 出站熔断器状态（PT-20260927-12 A 档）：只列**开着的**闸 + 冷却剩余秒。
    # 为什么必须有：熔断一开，那些调用点会在**毫秒内**返回（不发网络）。
    # 没有这个字段，用户看到的是「GitHub 项目页空了」而没有任何原因字段——
    # 正是本仓反复治理的「静默不可用」家族，且它比网络故障更难自查。
    # 纯读、不改 status（熔断 ≠ hub 坏了），异常不得把 /health 打挂。
    try:
        out["breakers"] = resilience.instance.snapshot()
        # 2026-10-22 PT-13：免费模型重排的成功率必须可观测。
        # 免费池实测成功率 34~44%（会把请求路由到审核模型），不报出来就只能靠人工复现。
        try:
            import skill_rerank
            out["rerank"] = skill_rerank.stats()
            # 2026-10-22：判定缓存必须可观测 —— 否则「有缓存」与「缓存从没命中」长得一样。
            import judge_cache
            out["judge_cache"] = judge_cache.stats()
        except Exception as e:  # noqa: BLE001 — 自证端点不许被情报字段打挂
            out["rerank"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    except Exception as e:  # noqa: BLE001  # 情报字段不得把 /health 打挂
        out["breakers"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # 画像最近检测时间（同属「health 增强」的另一半：CCR 连通性 + 画像检测时间 + DB 状态）。
    # 只给 last_sweep 会被「新一轮扫了 6 家、漏了第 7 家」骗过 ⇒ 必须给最坏值 oldest_check_age_s
    # 与 unchecked（在册却从没被扫到的家数，正是 09-22「在册却静默不可用 21 天」的形态）。
    try:
        out["profiles_last_check"] = healthx.profiles_last_check(
            vitals_mod.vitals.snapshot(), vitals_mod.vitals.last_sweep, vitals_mod.SWEEP_EVERY)
    except Exception as e:  # noqa: BLE001  # 情报字段不得把 /health 打挂
        out["profiles_last_check"] = {"state": "error",
                                     "error": f"{type(e).__name__}: {str(e)[:120]}"}
    # 判官可观测（T-02）：calls 计数进 /health，静默零判定报 degraded。
    # mode 只读 chain_judge.MODE（模块级常量，读它不要调判定函数）；
    # submitted_24h = tasks.submitted_at 近 24h 行数（submitted_at 在过
    # verifier 时写，AUTO_ACCEPT 时同写 accepted_at；取不到传 None 不编造）。
    # 纯读、不改 status，异常不得把 /health 打挂。
    try:
        import chain_judge as _chain_judge_h
        import local_judge as _local_judge_h
        _judge_stats = _local_judge_h.stats()
        _submitted_24h = None
        _submitted_err = None
        try:
            from datetime import timedelta as _td
            _cutoff = (datetime.now(timezone.utc) - _td(hours=24)).isoformat()
            _rows = db.query(
                "SELECT COUNT(*) AS n FROM tasks WHERE COALESCE(submitted_at,'') >= ?",
                (_cutoff,))
            _submitted_24h = int((_rows[0] if _rows else {}).get("n") or 0)
        except Exception as _e_sub:  # noqa: BLE001
            _submitted_err = f"{type(_e_sub).__name__}: {str(_e_sub)[:120]}"
        _judge = healthx.judge_health(
            _judge_stats, _submitted_24h, mode=getattr(_chain_judge_h, "MODE", None))
        if _submitted_err and _judge.get("submitted_24h") is None:
            _judge["submitted_query_error"] = _submitted_err
        out["judge"] = _judge
    except Exception as e:  # noqa: BLE001  # 情报字段不得把 /health 打挂
        out["judge"] = healthx.judge_health(
            None, None, mode=None)
        log.warning(f"[health] judge 字段组装失败：{type(e).__name__}: {str(e)[:120]}")
    # authz 三态接线（T-04 已落地纯函数，本单只接线）：路由表来源为
    # app.routes 现枚举 (method,path)（main.py 无现成枚举口径可复用；
    # Route.methods/path 即 Starlette 的声明模板，与 declaration_gaps 约定一致）。
    # 纯读、不改 status，异常给 insufficient 不许缺省 ok。
    try:
        import authz as _authz_h
        _routes = []
        for _r in app.routes:
            _methods = getattr(_r, "methods", None) or ()
            _path = getattr(_r, "path", None)
            if not isinstance(_path, str):
                continue
            for _m in _methods:
                _routes.append((_m, _path))
        out["authz"] = healthx.authz_health(
            _authz_h.declaration_gaps(_routes), writeauth.enforce_error_count())
    except Exception as e:  # noqa: BLE001  # 情报字段不得把 /health 打挂
        out["authz"] = healthx.authz_health(None, None)
        log.warning(f"[health] authz 字段组装失败：{type(e).__name__}: {str(e)[:120]}")
    if not db_ok:
        out["status"] = "degraded"
    # T-23（Wave-5 集成接线）：`model_gate.missing` 非空 ⇒ 配置里有网关不认识的
    # 模型 ID（写下去 agent 只会报 unknown model）。原先只有情报字段、status 仍 ok；
    # 这里升格为降级——「情报说有问题、总闸说没事」就是假绿。
    # 判据是纯函数（modelgate.health_degraded，missing 口径与 check() 同源）：
    # unknown/disabled（清单取不到）时 missing 为空 ⇒ 不降级，维持 fail-open。
    try:
        if modelgate.health_degraded(out.get("model_gate")):
            out["status"] = "degraded"
    except Exception as e:  # noqa: BLE001  情报字段不得把 /health 打挂
        log.warning(f"[health] model_gate 降级判定失败：{type(e).__name__}: {str(e)[:120]}")
    return out


# T6-05：告警复用 /health 同口径快照（memory_backend / authz / 自证字段）
alerts_mod.set_health_provider(_health_body)


@app.get("/api/datastore")
async def datastore_describe():
    """五域物理落点登记：统一入口、数据库路径与延迟。

    只读描述，不触发索引构建、清理或任何写操作；异常只返回结构化错误。
    """
    try:
        return datastore.describe()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503,
                            detail="%s: %s" % (type(e).__name__, str(e)[:160]))


# ── 领域路由（C2：已从本文件抽成独立 module，见 src/api_*.py）──
app.include_router(agents_router)
app.include_router(api_events_mod.router)    # P3 v1：事件流 SSE + interrupt（与 pty 终端并列）
app.include_router(vitals_router)
app.include_router(summarize_router)
app.include_router(sessions_router)
app.include_router(models_router)
app.include_router(system_router)


# ── ⚙设置（口令保护的敏感配置查看）────────────────────────




# ── 端口管理 ──────────────────────────────────────────────────────────

# ── 只读发现扫描（S2）────────────────────────────────

class ScanIn(BaseModel):
    auto_register: bool = True


@app.post("/api/scan/run")
async def scan_run(body: ScanIn):
    """发现源扫描（docker/systemd/CLI 名单，全部只读探测）

    2026-09-24：扫描收尾补一次「定向重判」。原实现只跑 scanner.run_scan，
    而它「仅报告安装状态（不注册）」（见 scanner.py 顶部注释），卡片补发由
    profiles._dynamic_cli_agents 负责，其闸门读的是**上一轮 vitals 结论**
    ⇒ 点「自动扫描」永远刷不动一枚陈旧 not_installed，新装 CLI 出不来（opencode 实例）。
    重判只走 L1/L2（which / --version / --help），不碰模型、不烧 token。"""
    result = await asyncio.to_thread(scanner.run_scan, body.auto_register, db)
    rejudge: dict = {}
    try:
        rejudge = await asyncio.to_thread(
            vitals_mod.vitals.rejudge_stale, agent_profs_for_vitals())
    except Exception as e:  # noqa: BLE001  重判挂了不能把扫描本身弄失败
        rejudge = {"error": "%s: %s" % (type(e).__name__, str(e)[:160])}
    result["vitals_rejudge"] = rejudge
    need_reload = bool(rejudge.get("changed")) or bool(
        body.auto_register and result.get("added"))
    if need_reload and appstate.discovery:
        if rejudge.get("changed"):
            profiles_mod.invalidate_cli_cache()   # 30s 候补缓存不得压住刚翻案的卡
        appstate.discovery.reload()
    return result


@app.get("/api/ports")
async def api_ports():
    rows = list_listeners()
    # 标注归属已知 Agent
    known = {}
    if appstate.discovery:
        for a in await appstate.discovery.discover_all():
            if a.port:
                known[a.port] = a.id
    for r in rows:
        r["agent"] = known.get(r["port"])
    return {"listeners": rows, "count": len(rows)}


@app.get("/api/ports/{port}")
async def api_port_detail(port: int):
    return {"port": port, "in_use": port_in_use(port)}


# ── Dashboard ─────────────────────────────────────────────────────────

_HTML_BR_CACHE: dict = {}   # ETag -> brotli 字节；模板一改 ETag 就变 ⇒ 天然失效


def _html_br_cached(body: bytes, etag: str):
    """首页动态体的 brotli 缓存（q9 实测 265KB 约 15ms，缓存后 O(1)）。"""
    hit = _HTML_BR_CACHE.get(etag)
    if hit is None:
        hit = staticguard.br_compress(bytes(body))
        if hit is None:
            return None
        if len(_HTML_BR_CACHE) > 8:
            _HTML_BR_CACHE.clear()
        _HTML_BR_CACHE[etag] = hit
    return hit

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    resp = templates.TemplateResponse(request, "index.html", {"version": VERSION})
    # 2026-09-26：HTML 原先不带任何缓存头/验证器 ⇒ 浏览器与已开标签页长期不自愈，
    # 部署新版后用户看到的仍是旧 UI。no-cache = 可存，但每次导航必须回源校验。
    # 2026-10-30：**no-cache 却没有任何校验器 = 每次导航全量重下 265KB**（440ms 链路上
    # 实测约 8s）。补 ETag（渲染结果哈希）⇒ 没改版只回 304 空响应；带 Vary 是因为同一
    # ETag 对应 gzip / 明文两种表示，共享缓存不得互串。
    body = resp.body if isinstance(resp.body, (bytes, bytearray)) else b""
    etag = '"' + hashlib.sha256(bytes(body)).hexdigest()[:32] + '"'
    if (request.headers.get("if-none-match") or "").strip() == etag:
        return Response(status_code=304,
                        headers={"Cache-Control": "no-cache", "ETag": etag,
                                 "Vary": "Accept-Encoding"})
    resp.headers.update({"Cache-Control": "no-cache", "ETag": etag})
    # 2026-10-30：brotli 只有 HTTPS 下浏览器才要（明文 HTTP 不发 br）。命中就自己压，
    # 压过的响应带 Content-Encoding ⇒ GZipMiddleware 会跳过，不会二次压、也不会重复加 Vary。
    # 明文/gzip 路径不加 Vary，交给中间件补，避免出现两个 Accept-Encoding。
    if staticguard.accepts(request.headers.get("accept-encoding") or "", "br"):
        packed = _html_br_cached(body, etag)
        if packed is not None:
            resp.body = packed
            resp.headers["Content-Encoding"] = "br"
            resp.headers["Vary"] = "Accept-Encoding"
            resp.headers["Content-Length"] = str(len(packed))
    return resp


# ── 兼容旧端点：/api/memory（别名到 L1 列表）──────────────────────────

@app.get("/api/memory")
async def get_memory_alias(request: Request, query: Optional[str] = None, limit: int = 10):
    """旧端点别名。**无 query** 时回本地 L1 列表；**有 query** 时转发到 /api/memory/search。

    ⚠ 2026-10-24 修一处现网 500：`GET /api/memory?query=x&limit=5` 实测返
    `AttributeError: 'Query' object has no attribute 'split'`。
    根因：本函数**位置传参** `search_memory(query, limit)`，而 search_memory 的签名是
    `(request, q, limit, sources, episodic)`（src/memory.py）⇒ query 落到 request 位、
    limit 落到 q 位、**sources 落到 limit 位**，拿到的是 FastAPI 的 `Query(default=…)`
    对象而不是字符串 ⇒ `_split_sources(sources)` 调 `.split()` 炸。
    引入于 v0.13.27~29 给 search_memory 加 request 参数时 alias 未同步；
    之所以一直没被发现，是因为**没有任何测试覆盖本 alias 的带 query 路径**
    （`grep -rn 'api/memory"' tests/*.py` 空）。
    修法：**改关键字传参**，并显式带 request。
    """
    if not query:
        rows = db.query("SELECT * FROM memories WHERE status='active' ORDER BY id DESC LIMIT ?",
                        (limit,))
        return {"memories": rows, "count": len(rows)}
    return await memory_mod.search_memory(request=request, q=query, limit=limit)


_embed_proxy = None      # 外框注入代理句柄（EMBED_UNIFY=0 时保持 None）
_embed_bridges = []      # ⌘K 桥：每个 embed 目标一个注入代理（PT-20261101-09）


async def prov_loop():
    """代码溯源刷新：每 30s 一次 git status（走线程，不进任何请求路径）。

    为什么不搭 vitals 的慢拍：VITALS_SWEEP_SEC 默认 900s，而“工作区改了没”是
    健康台账里最想要分钟级响应的字段；搭慢拍会让它在 15 分钟里拿着旧值讲现测。
    """
    while True:
        try:
            await asyncio.to_thread(selfattest.refresh)
        except Exception as e:  # noqa: BLE001
            log.warning("[prov] 溯源刷新异常（下轮重试）%s: %s" % (
                type(e).__name__, str(e)[:160]))
        await asyncio.sleep(float(os.getenv("HUB_PROV_SEC", "30")))


#: WAL 周期检查点（2026-10-11）。默认 120s；置 0 关闭本条后台循环。
#: 背景：SQLite 的**自动**检查点是「每积满 wal_autocheckpoint（默认 1000）页，就在
#: 触发它的那条写语句里同步 checkpoint」。而 term_record 的逐帧写（每个按键 / 每帧
#: 输出一条 INSERT+commit）正落在这条路上 ⇒ 每 ~180 帧就有一帧被同步 checkpoint
#: 拖住。本机实测（100 万行真库副本，4000 帧）：
#:   wal_autocheckpoint=1000（默认）⇒ 每 183 帧一次尖峰，单帧 p99 6.9ms / max 116ms
#:   wal_autocheckpoint=0（关自动）  ⇒ 尖峰 0 次，单帧 p99 0.17ms / max 16ms
#: 而 checkpoint 本身**不是正确性前提**（WAL 本就是崩溃安全的），它只是防止 -wal
#: 无限增长。所以把它从「逐帧同步」挪到「后台定时」：事件循环不再被逐帧路径独占，
#: 总 fsync 次数不变（只是换了执行位置），WAL 也不会失控。
#: 为何不把默认值写进 db.py 的 PRAGMA：那是**全局**连接语义，别的库/别的连接
#: （engine 侧、MCP 侧）不该被本模块的取舍顺带改掉；改在 hub 自己的后台循环里，
#: 影响面就是「hub 主连接」这一个对象。成本 / 收益与 term_record 的预算修复同源：
#: 都是「一个同步动作挂在高频写路径上」。
HUB_WAL_CHECKPOINT_SEC = int(os.getenv("HUB_WAL_CHECKPOINT_SEC", "120"))


async def wal_checkpoint_loop():
    """定期在 to_thread 里 checkpoint（见 HUB_WAL_CHECKPOINT_SEC 的取证注释）。

    异常不打死循环：checkpoint 是优化，失败（被写者占着）下一轮再来。
    """
    if HUB_WAL_CHECKPOINT_SEC <= 0:
        return
    while True:
        await asyncio.sleep(HUB_WAL_CHECKPOINT_SEC)
        try:
            await asyncio.to_thread(db.checkpoint)
        except Exception as e:  # noqa: BLE001
            log.warning(f"[db] WAL 检查点异常（下轮重试）{type(e).__name__}: {str(e)[:160]}")


#: 技能调用转录采集周期（秒）。默认 600；≤0 关闭本条循环。
#: 为什么不做成「打开页面时现扫」：首次全扫 800+ 个转录文件要几秒到十几秒，
#: 挂在 GET 上等于用一个仪表盘拖住主线程；后台慢拍 + 页面读现成账，互不干扰。
HUB_SKILL_SCAN_SEC = int(os.getenv("HUB_SKILL_SCAN_SEC", "600"))


async def skill_scan_loop():
    """第二数据源：从 pi/claude/codebuddy/codex 的会话转录里补采真实技能调用。

    背景（根因）：hub 只在自己那三个显式路由上记账，而 agent 真实用技能的动作是
    「自己 Read SKILL.md」——完全不经过 hub。只补文案不改生产者，面板永远只有测试
    caller（判例 228）。本循环按文件增量扫，只认读取类动作与 Skill 工具调用。

    首轮延后 30s：先让 hub 开接请求；异常不打死循环（否则一次偶发采集永久停摆）。
    """
    if HUB_SKILL_SCAN_SEC <= 0:
        return
    await asyncio.sleep(30)
    while True:
        try:
            r = await asyncio.to_thread(skill_direct_mod.scan)
            if r.get("events"):
                log.info("[skill-scan] 采到 %s 条调用 %s（扫 %s 文件，跳过 %s）" % (
                    r.get("events"), r.get("by_caller"),
                    r.get("files"), r.get("skipped")))
        except Exception as e:  # noqa: BLE001
            log.warning(f"[skill-scan] 采集异常（下轮重试）{type(e).__name__}: {str(e)[:160]}")
        await asyncio.sleep(HUB_SKILL_SCAN_SEC)


MODEL_DRIFT_SWEEP_SEC = int(os.getenv("HUB_MODEL_DRIFT_SWEEP_SEC", "300"))
#: 漂移写回开关（用户 09-28 授权默认开；置 0/false/no ⇒ 退回 v0.13.50 的只读告警）
MODEL_DRIFT_REPAIR = os.getenv("HUB_MODEL_DRIFT_REPAIR", "1") not in ("0", "false", "no")


def _drift_tick() -> dict:
    """一轮「体检 +（授权时）写回」，返回值即证据。纯同步，跑在 to_thread 里。"""
    out: dict = {"repaired": [], "skipped": [], "drift": modelcfg.drift_report()}
    if MODEL_DRIFT_REPAIR:
        out.update(modelcfg.repair_drift())
    return out


def _drift_log(out: dict, where: str) -> None:
    for _d in out.get("drift") or []:
        _bad = "，".join(f"{k}={v}" for k, v in (_d.get("owned") or {}).items())
        log.warning(f"[modelcfg] {where} 配置漂移：{_d['id']} 持久化={_d['hub_model']} 但文件里 {_bad}")
    for _x in out.get("repaired") or []:
        log.info(f"[modelcfg] {where} 漂移已写回：{_x['id']} → {_x['model']}"
                 + (f"（备份 {len(_x['backups'])} 份）" if not _x.get("dry_run") else "（dry-run）"))
    for _x in out.get("skipped") or []:
        log.warning(f"[modelcfg] {where} 漂移未写回：{_x['id']} —— {_x['reason']}")


async def model_drift_loop():
    """配置漂移巡检。为什么不能只靠启动那一次：CCR 与 hub 都在开机时起来（今日实测
    同秒），CCR 落笔改写 claude 的 env 三兄弟可能**晚于** hub 的启动修复 ⇒ 修完又被
    盖回去。所以按 MODEL_DRIFT_SWEEP_SEC（默认 300s）定期复检并写回。异常不打死循环。"""
    while True:
        await asyncio.sleep(MODEL_DRIFT_SWEEP_SEC)
        try:
            _drift_log(await asyncio.to_thread(_drift_tick), "巡检")
        except Exception as e:  # noqa: BLE001
            log.warning(f"[modelcfg] 巡检异常（下轮重试）{type(e).__name__}: {str(e)[:160]}")


async def catalog_sync_loop():
    """CCR 模型清单 → 各 agent 的静态目录（dsh 2026-11-04 / pi 2026-11-05）。

    首轮延后 20s：CCR 与 hub 开机同秒起来，太早拉清单会拿到空/不全的结果。
    只在 diff 时写盘（_dsh_sync_models / _pi_sync_models 内部判），因此每轮成本
    ≈一次本地 /v1/models 请求。两家各用各的周期开关，异常都不打死循环。"""
    await asyncio.sleep(20)
    while True:
        for where, fn in (("dsh", modelcfg.sync_dsh_catalog),
                          ("pi", modelcfg.sync_pi_catalog)):
            try:
                r = await asyncio.to_thread(fn)
                if r.get("changed"):
                    log.info("[modelcfg] %s 模型目录已同步：%d 个文件，新增 %d，移除 %d"
                             % (where, r["changed"], len(r.get("added") or []),
                                len(r.get("removed") or [])))
                elif r.get("ok") is False and not r.get("skipped"):
                    log.warning("[modelcfg] %s 模型目录同步失败：%s"
                                % (where, r.get("errors") or r.get("error")))
            except Exception as e:  # noqa: BLE001
                log.warning(f"[modelcfg] {where} 同步异常（下轮重试）"
                            f"{type(e).__name__}: {str(e)[:160]}")
        await asyncio.sleep(min(modelcfg.DSH_SYNC_SEC, modelcfg.PI_SYNC_SEC))


async def vitals_loop():
    """可用心跳慢周期：首轮延后 2s（先让 hub 开接请求），之后每 VITALS_SWEEP_SEC 一轮。
    只跑 L1/L2（which / 文件头 / --version / --help / 端点探活），不碰模型；
    任何异常都不打死循环（否则一次偶发就把菜单永久冻在旧结论上）。"""
    await asyncio.sleep(2)
    while True:
        try:
            r = await asyncio.to_thread(vitals_mod.vitals.sweep, agent_profs_for_vitals())
            log.info("[vitals] sweep %s" % r)
        except Exception as e:  # noqa: BLE001
            log.warning("[vitals] sweep 异常（下轮重试）%s: %s" % (
                type(e).__name__, str(e)[:160]))
        await asyncio.sleep(vitals_mod.SWEEP_EVERY)


@app.on_event("startup")
async def startup():
    global _embed_proxy, _embed_bridges
    db.init_db(config.db_path)
    # 2026-12-21：/health 整段在 asyncio.to_thread 里跑（见 health()），工作线程没有
    # running loop，tdai_client 的后台探针必须靠主循环兜底调度（否则 memory_backend 恒 unknown）
    try:
        tdai_client.bind_loop(asyncio.get_running_loop())
    except Exception as e:  # noqa: BLE001 —— 绑不上只影响 /health 的记忆后端状态，不得拖垮启动
        log.warning(f"[tdai] 主循环绑定失败（memory_backend 可能停在 unknown）：{type(e).__name__}: {str(e)[:120]}")
    # 关掉 hub 主连接的**自动**检查点，改由 wal_checkpoint_loop 定时做（见该循环注释：
    # 自动检查点每 1000 页就在「触发它的那条写语句」里同步 fsync，而 term_record 的
    # 逐帧写正是高频写路径 —— 实测每 183 帧一次 ~90ms 尖峰，全部落在事件循环里）。
    # 放在这一行是因为它必须紧跟 init_db：PRAGMA 是连接级状态，换连接就失效。
    try:
        db.execute("PRAGMA wal_autocheckpoint=0")
    except Exception as e:  # noqa: BLE001 —— 关不掉只是保留旧行为（有尖峰），不该拖垮启动
        log.warning(f"[db] 关闭自动检查点失败（保留默认行为）：{type(e).__name__}: {str(e)[:120]}")
    # v0.13.101：录制预算的计数表播种（存量库升级后计数从0 起跳会让预算判据失真）。
    # 幂等且只在计数行缺失时才做那一次全表 SUM；播种失败不许拖垮启动——
    # 计数表缺失时 total_bytes() 返回 0，代价是预算偏松（多录一点），
    # 而代价反过来（启动失败）要大得多。
    try:
        term_record.ensure_counted()
    except Exception as e:  # noqa: BLE001
        log.warning(f"[term_record] 计数表播种跳过：{type(e).__name__}: {str(e)[:160]}")
    # v0.13.191：启动先收孤儿子进程。顺序不能与下面的恢复颠倒 —— 恢复会把 `running`
    # 拉回 `pending` 并重派，旧进程没清掉就会与新进程同时写同一批文件。
    # 只杀「自有子进程 + 独立进程组 + 存活超 120s」，不碰任何别人家的进程。
    try:
        import adapters.cli_agent as _cli
        _killed = _cli.reap_orphans(os.getpid())
        if _killed:
            log.warning(f"[reap] 启动回收孤儿子进程 {len(_killed)} 个：{_killed[:8]}")
    except Exception as e:  # noqa: BLE001 —— 回收失败不得拖垮启动
        log.warning(f"[reap] 启动孤儿回收跳过：{type(e).__name__}: {str(e)[:120]}")
    appstate.discovery = AgentDiscovery(config, db=db)
    build_adapters(config)
    # v0.13.50 起的漂移体检 + v0.13.51 的授权写回：启动先修一轮（CCR 可能还没改写，
    # 所以另有定期巡检兜底）。写回属共享配置写入 ⇒ 落笔前时间戳备份，见 repair_drift。
    try:
        _drift_log(_drift_tick(), "启动")
    except Exception as e:  # noqa: BLE001 —— 体检/写回出岔子不许拖垮整个启动
        log.warning(f"[modelcfg] 启动漂移处理异常：{type(e).__name__}: {str(e)[:160]}")
    # 上游网关注入（/health 的 magpie_gateway 情报源）。watch 自 2026-12-22 起由
    # **配置登记表驱动**（modelgate.gateway_watch_ids）：此前只硬编 manager + vitals_rt 两键，
    # 覆盖不到 tier / agent_probe / memory / judge / refscout 等 9 类 16 处写死模型 ——
    # 那些位置改名/下架仍静默。过滤口径（归一化/去死 ID/去非网关前缀/去免费池）见该函数文档。
    _WATCH_LABELS.clear()
    _WATCH_LABELS.update(modelgate.configured_models())
    _watch_ids = modelgate.gateway_watch_ids(_WATCH_LABELS)
    gwprobe.configure(config.manager_llm_base, config.manager_llm_key, watch=_watch_ids)
    # 逐模型 canary（2026-12-22 用户令）：清单每个模型每天打一发 max_tokens=1，把
    # 「在册但不可调用」（11-02 `alibaba/decision-model-preview` 在册却每次 400）从
    # 「等用户撞上」提前到当天可见。TTL 24h、并发 4、纯读缓存；HUB_MODEL_CANARY=0 可关。
    modelcanary.configure(config.manager_llm_base, config.manager_llm_key)
    # 预热网关清单缓存（2026-11-02）：`/health` 的 `model_gate` 需要清单才能比对，
    # 而 gwprobe.status() 是「只读缓存 + 缺缓存时**后台**发探」⇒ 启动时调一次只是把探针排上，
    # 不阻塞启动；不排的话第一次 /health 的 model_gate 恒是 unknown（读的人会当成没配置）。
    try:
        gwprobe.status()
    except Exception as e:  # noqa: BLE001 —— 预热失败不许影响启动
        log.warning(f"[gwprobe] 预热失败（不影响启动）：{type(e).__name__}: {e}")
    tasks_mod.ensure_schema()
    # P0-1：数据集/评估/经验库四表（幂等建表，切片 A）
    dataset_mod.ensure_schema()
    # P1-5：技能资产表（幂等建表；与 skill.py 的整包摘要一起构成 A9 的资产准入）
    skill_assets_mod.ensure_schema()
    # P2 A10：行动三表（requests/decisions/results），幂等建表
    actionplane_mod.ensure_schema()
    # PT-20261021-04：情报卡与采集任务两表（幂等建表）
    refscout_mod.ensure_schema()
    modelcalls_mod.ensure_schema()   # 2026-11-07 模型调用计量表（幂等）
    users_mod.ensure_superadmin()   # 2026-11-07 内置超管 gztxt（幂等；pw 走 HUB_SUPERADMIN_PW env）
    users_mod.seed_menu_items()     # 2026-11-07 菜单配置表首灌（幂等；只插不存在的行）
    # ⚠ `timeout_s` 必须显式声明并透传（2026-11-30）：`tasks_runner._call_chat` 用
    # `inspect.signature` 判「这个 chat_fn 收不收 timeout_s」。旧 lambda 没收这个键 ⇒
    # 判 False ⇒ 适配器一律回落内置 600s ⇒ 外层 1800s 墙钟（v0.13.226）永远轮不到，
    # 长任务在第 600s 被拦腰砍断（实测 run f5ab16d2f5 的 t2 两次都是 timeout(600s)）。
    tasks_mod.set_context(
        chat_fn=lambda a, m, s=None, mo=None, tr=None, tag=None, trace_id=None, timeout_s=None:
            _chat_dispatch(a, m, s, mo, tr, trace_id=trace_id, tag=tag, timeout_s=timeout_s),
        # 派发目标取**可执行池**而非菜单：① `AgentDiscovery` 从来没有
        # `all_configs()`（2026-10-27 实弹 500 的根因，单测因注入假 ctx 全绿）；
        # ② 菜单里 20 张卡只有 claude/jcode 能真跑 chat()，把菜单当池子
        # ⇒ Leader 抽中 dsh/cloudcli 就是必失败任务（同日实跑 239b4d553a 取证）。
        agent_ids_fn=dispatchable_ids)
    _spawn(tasks_mod.sweep_stale_tasks())
    _spawn(vitals_loop())
    _spawn(model_drift_loop())   # 配置漂移巡检（CCR 重启会把模型改回旧值）
    _spawn(catalog_sync_loop())  # CCR 模型清单 → dsh/pi 静态目录（2026-11-04/05）
    _spawn(prov_loop())   # 代码溯源（工作区脏度）刷新
    # P0-4：终端会话回收必须有独立心跳，不能寄生在前端轮询上
    _spawn(term_mod.reap_loop())
    # PT-20260929-02 补做：零输出即死的子进程没有任何 IO 事件可监听，
    # 只能靠定期 waitpid 探活发现。缺这条快车道，reap_loop 的 60s 间隔
    # 就是「前端空白最长 60 秒」的同义词。
    _spawn(term_mod.fast_reap_loop())
    _spawn(wal_checkpoint_loop())   # WAL 周期检查点（把自动检查点从逐帧写路径挪走）
    _spawn(skill_scan_loop())   # 技能调用第二数据源（转录采集，补 hub 看不到的直读）
    _spawn(refscout_mod.refresh_loop())   # 情报卡到期自动重跑（30 天/次，REF_AUTO_REFRESH=0 可关）
    # PT-20261024-08 B3/B4：保留期清理必须有独立心跳。
    # 为什么必须有（实测）：`term_recordings` 258.7 万行 / 597MB，而 `sweep()`
    # **只在 `Recorder.close()` 里调** ⇒ 长开会话 ⇒ 录像只增不减
    # （src/main.py 原注释自己写着「⚠ 未治本：sweep() 只在会话 close 时跑，
    #   表一天长 44 万行」）；`profile_events` 3,250 行/天且**全仓无 DELETE**。
    # ⇒ 不寄生在任何会话生命周期上，自带 1 小时心跳。
    _spawn(retention.retention_loop())
    # PT-20261025-12 P1 遗留：编目扫描必须有周期心跳，否则库停在旧快照
    # （实测 10 天没人跑）。到期判据复用 verify.LAG_SLO，改动只此一处。
    if os.getenv("HUB_CATALOG", "0") == "1" and os.getenv(
            "HUB_CATALOG_SCAN", "1") != "0":
        from catalog import schedule as catalog_schedule
        _spawn(catalog_schedule.scan_loop())
    mcpgw_mod.ensure_schema()
    # PT-20261110-01：官方 Registry 要求聚合器「定期但不频繁地抓取」（约每小时）。
    # HUB_MCP_AUTO_SYNC=0 可关；同步在 to_thread 里跑，不堵事件循环。
    _spawn(mcpgw_mod.mcpregistry.sync_loop())
    cronjobs_mod.ensure_schema()
    cronjobs_mod.set_context(
        chat_fn=lambda a, m, s=None, mo=None, tr=None, tag=None, trace_id=None, timeout_s=None:
            _chat_dispatch(a, m, s, mo, tr, trace_id=trace_id, tag=tag, timeout_s=timeout_s))
    cronjobs_mod.start_engine()
    # 外框统一注入代理（用户 09-20 方案 b）：:3103 → qwenpaw :8088，HTML 出栈前插 <style>。
    # 起不来也不能影响 hub 本体：裹 try/except，顶多外框不统一（嵌入视图仍直连可用）。
    # 2026-11-11：所有原生界面的唯一鉴权面 = hub 会话。桥的监听面与放行判据同源，
    # 统一读一次，避免 EMBED_UNIFY 代理与各 ⌘K 桥各读一次 env 造成口径漂移。
    _embed_hub_auth = (os.getenv("EMBED_HUB_AUTH", "1") == "1")
    if profiles_mod.EMBED_UNIFY:
        try:
            qp = next((p for p in profiles_mod.PROFILES if p.get("id") == "qwenpaw"), None)
            if qp and qp.get("port"):
                _embed_proxy = embed_proxy_mod.EmbedProxy(
                    "QwenPaw", "127.0.0.1", qp["port"],
                    listen_host=os.getenv("EMBED_PROXY_HOST", config.host),
                    listen_port=profiles_mod.EMBED_PROXY_PORT,
                    hub_auth=_embed_hub_auth,
                    hub_port=config.port, perm="qwenpaw")
                await _embed_proxy.start()
        except Exception as e:
            log.warning(f"[Agent Hub] 注入代理启动失败（不影响其他功能）：{type(e).__name__}: {e}")
            _embed_proxy = None
    # ⌘/Ctrl+K 桥（PT-20261101-09）：跨源嵌页收不到父页按键，只能由嵌页自己接键
    # postMessage 回来。逐家改 12 个宿主不现实 ⇒ 复用上面那个代理，给每个 embed 目标
    # 各起一个只注入 <script> 的实例，端口 3200 起顺序分配（EMBED_KEYS=0 可整段关掉）。
    # 起不来／端口被占：该 id 不进 EMBED_PROXY_MAP ⇒ 该卡回落直连（等于没有桥，
    # 至少不比改前更差）。
    _embed_bridges = []
    if profiles_mod.EMBED_KEYS:
        try:
            port = profiles_mod.EMBED_KEYS_BASE
            for t in profiles_mod.embed_proxy_targets():
                if port == profiles_mod.EMBED_PROXY_PORT:
                    port += 1
                # 监听面：所有浏览器入口的桥都由 hub 会话把门 ⇒ 必须能在用户实际访问
                # 的网卡上被连到（手机/局域网/Tailscale）。旧判据跟上游绑定位对齐，
                # 会把只绑回环的面板（qoder/claude-mem）的桥永久锁在 127.0.0.1，
                # 前端再把回环换成当前主机 ⇒ 恒 ERR_CONNECTION_REFUSED。
                # 放开的是「可达面」，不是「鉴权」：hub_auth=0 时 helper 自动退回保守判据。
                px = embed_proxy_mod.EmbedProxy(
                    "桥:%s" % t["id"], t["host"], int(t["port"]),
                    listen_host=embed_proxy_mod.listen_host_for_browser(
                        t, os.getenv("EMBED_PROXY_HOST", config.host), _embed_hub_auth),
                    listen_port=port, keys=True,
                    auth_secret=str(t.get("secret") or ""),
                    basic_user=str(t.get("basic_user") or "hub"),
                    session_cookie=str(t.get("session_cookie") or ""),
                    upstream_cookie_file=str(t.get("upstream_cookie_file") or ""),
                    bearer_state_file=str(t.get("bearer_state_file") or ""),
                    upstream_state_file=str(t.get("upstream_state_file") or ""),
                    title=str(t.get("name") or t["id"]),
                    rewrite_authority=bool(t.get("rewrite_host")),
                    hub_auth=_embed_hub_auth,
                    hub_port=config.port,
                    # agent 级授权：普通用户必须被勾选该模块，否则 403（管理员放行）。
                    perm=str(t["id"]))
                if await px.start():
                    _embed_bridges.append(px)
                    profiles_mod.EMBED_PROXY_MAP[str(t["id"])] = "http://127.0.0.1:%d" % port
                    port += 1
                else:
                    log.warning("[Agent Hub] ⌘K 桥 %s 起不来（端口 %d），该卡回落直连", t["id"], port)
                    port += 1
            log.info("[Agent Hub] ⌘K 桥就绪 %d 个：%s", len(_embed_bridges),
                     ", ".join(sorted(profiles_mod.EMBED_PROXY_MAP)))
        except Exception as e:
            log.warning(f"[Agent Hub] ⌘K 桥启动失败（嵌页内快捷键不可用，其余功能不受影响）："
                        f"{type(e).__name__}: {e}")
    sa = selfattest.boot()   # 记下启动那一刻的 sha，供 /health 判 code_stale
    log.info(f"[Agent Hub] 启动完成 v{VERSION} sha={sa['git_sha_boot'] or '?'}，"
             f"监听 {config.host}:{config.port}")
    log.info(f"[Agent Hub] 网关: {config.gateway_url} | pi: {config.pi_url} | "
             f"jcode: {config.jcode_url} | TDAI: {config.tdaI_url}")
    log.info(f"[Agent Hub] LLM（记忆 L2 重建 / DAG 拆解）: {config.manager_llm_base} "
             f"model={config.manager_llm_model}")
    # 启动时就把「配置模型是否还在网关清单里」说一遍（2026-11-02 第 11 点）。
    # 为什么必须在启动时就打：死 ID 的形态是「服务全绿、功能静默死」，
    # 只写进 /health 的话照样没人看（11-02 实测：watch 里早就写了 false，没人用）。
    # 这里只兑情报、不拦启动：网关没起来时本次报 unknown，不阻断 hub。
    try:
        modelgate.log_summary(modelgate.check(), log)
    except Exception as e:  # noqa: BLE001 —— 闸门自身出错不得阻断启动
        log.warning(f"[modelgate] 启动自检异常（不阻断启动）：{type(e).__name__}: {e}")


@app.on_event("shutdown")
async def shutdown():
    for t in list(_bg_tasks):
        t.cancel()
    if _bg_tasks:
        await asyncio.gather(*_bg_tasks, return_exceptions=True)
        _bg_tasks.clear()
    if _embed_proxy is not None:
        await _embed_proxy.stop()
    for _px in _embed_bridges:
        await _px.stop()
    term_mod.kill_all()
    # 关停也必须收：`start_new_session` 的子进程不属于 systemd 的 cgroup 收尸范围之外
    # 那部分行为不可依赖，显式杀一次最省事（2026-11-03 实测有 43 分钟孤儿）。
    try:
        import adapters.cli_agent as _cli
        _left = _cli.kill_all_live()
        if _left:
            log.warning(f"[reap] 关停回收子进程 {len(_left)} 个：{_left[:8]}")
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("src.main:app", host=config.host, port=config.port, log_level="info")
