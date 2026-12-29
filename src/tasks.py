"""任务 DAG 协同引擎（部署方案 S3 的 Python 落地：SQLite 状态机 + asyncio）

对应上游 workflow.rs 的核心语义，砍掉 Redis/petgraph：
- 状态持久化：tasks 表（服务重启不丢，running→启动时标记 failed 由用户重试）
- 拓扑执行：依赖满足即并发派发（每 run 并发上限 4）
- 超时熔断：单任务默认 600s（asyncio.wait_for）+ 后台 sweeper 兜底
- 上下文传递：上游 output 注入下游 prompt（临时记忆区语义，限长防爆炸）
- Leader 拆解：LLM 产出受校验的 JSON DAG（环检测/引用检测/数量与深度限制）

2026-10-31 片3 文件级拆分后的分层：
`tasks_tiers`（纯逻辑/配置）← `tasks_runner`（执行/验证/结算）← `tasks_dag`（拆解）
← `tasks_replan`（重拆）← **本文件（run CRUD + 路由）**。本文件只剩 run 生命周期与
HTTP 出口；`tasks.X` 一律是门面重导出，改实现请去对应层。
"""
import asyncio
import json
import os
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

# `json` / `db` / `verifier` 必须留：测试直接打到 `tasks.json`、`tasks.db`、
# `tasks.verifier.verify` 上；它们是**同一个模块对象**，删了就是静默改打桩面。
import db
import verifier
import run_summary as _run_summary   # 2026-11-30：run 级总结的唯一口径 + 持久化

router = APIRouter()


# ── 片3 文件级拆分：tiers ← runner ← dag ← replan 的显式门面 ─────────────
# 为什么要「显式重新导出 + 本文件内一律写 `_x.X`」：`from m import X` 会把名字拷进
# 本模块命名空间，之后在别处 `patch("m.X")` 对拷贝无效 —— 那是片1 踩过的静默假绿。
# 所有历史入口（`tasks.X`，含 main.py 与测试）继续可用，但内部一律走模块属性。
import tasks_tiers as _tiers
from tasks_tiers import (  # noqa: F401  —— 对外门面
    UPSTREAM_TRIM, UPSTREAM_HEAD, UPSTREAM_TAIL,
    TASK_STATUSES, TERMINAL_STATUSES, PARKED_STATUSES, SUBMITTED_STATUSES,
    TASK_RETRIEVAL, RETRIEVAL_TRIM, RETRIEVAL_TIMEOUT_S,
    TASK_SKILL_INJECT, TASK_SKILL_MAX_CHARS, TASK_SKILL_TIMEOUT_S,
    TASK_TIMEOUT_S, MAX_CONCURRENCY, MAX_TASKS, COLLAB_MAX_TASKS, LEADER_MAXN,
    LOOP_SLEEP_S, AUTO_ACCEPT,
    MAX_AUTO_RETRY, MAX_ROUNDS, WAIT_RESUME_S, MAX_WAKES,
    # 2026-11-21 模型不可用 → 自动换模型（用户裁定）
    MAX_MODEL_FALLBACK, is_model_failure, parse_models_tried, model_fallback_target,
    is_channel_failure, AGENT_DEFAULT_MODEL,
    is_agent_catalog_miss, prefers_agent_default,
    # 2026-11-03 协同页四框：轮次上限与配置模型归因（纯函数，测试直测）
    ROUNDS_CEILING, ROUND_CHOICES, clamp_rounds, error_bucket,
    set_context, budget_exceeded, set_run_budget, run_spent, run_budget_exceeded,
    format_upstream, compact_handoff_blocks, run_budget_allows,
    can_accept, should_retry, escalate_target,
    retrieval_block, skill_inject_block,
    # 私有名也导出：外部（测试/runner）历史上直接读它们，删掉就是**静默少符号**
    _now, _ctx, _known_agent_ids, _next_escalation_note, _csv_env,
    _ccr_model_agents, _catalog_snapshot, _plan_tiers, _schedule_exec_retry,
    _skill_inject_for, _retrieval_for,
)

import tasks_runner as _runner
import tasks_dag as _dag
import tasks_replan as _replan
from tasks_runner import (  # noqa: F401
    _runners, _start_runner, _chat_arity, _accepts_kwarg, _call_chat,
    _prepare_prompt, _resolve_exec_target, _attach_retrieval,
    _settle_self_failure, _verify_and_settle, _run_task, _execute_run,
    sweep_stale_tasks, resume_expired_waits,
)
from tasks_dag import (  # noqa: F401
    LEADER_PROMPT, DecomposeIn, _agent_model_block, _extract_json_array,
    _model_allowed, _clamp_difficulty, _validate_dag, _create_run,
    _allowed_models_for, _model_choices, _apply_pinned_model, decompose,
    SYNTH_ID, SYNTH_TASK, _leaves, ensure_synthesis,
)
from tasks_replan import (  # noqa: F401
    REPLAN_PROMPT, ReplanIn, run_meta, _ensure_run_row, _replan_digest,
    _replan_once, _maybe_replan, replan_run, failure_signature, replan_gate,
)

#: 子模块自带 router（拆解/重拆各一条）—— 路径与挂载顺序都不变
router.include_router(_dag.router)
router.include_router(_replan.router)
_TASK_COLUMNS = (
    ("verify_kind", "TEXT NOT NULL DEFAULT 'nonempty'"),  # 产物由哪个验证 kind 判
    ("verify_expect", "TEXT"),                            # contains 类判据（写在任务定义里，不由执行者给）
    ("budget_ms", "INTEGER"),                              # 单任务耗时预算（毫秒）
    ("budget_tokens", "INTEGER"),                          # 单任务 token 预算
    ("spent_ms", "INTEGER"),                               # 实测耗时
    ("spent_tokens", "INTEGER"),                           # 实测 token
    # P0-a：实发模型（取 adapter 回包的 data.model，不是我们请求的值 —— 上游可能改写）
    ("model", "TEXT"),
    # P0-b：验收裁决。三态照 verifier.STATUS_*；NULL = 未走到验收这一步。
    ("verdict", "TEXT"),
    ("verify_reason", "TEXT"),
    # 2026-11-01：重启恢复注记（派发时拼进 prompt 最前，拼完即清空）
    ("recovery_note", "TEXT"),
    # 2026-11-03：拆解声明「会碰哪些文件」。文件重叠闸门（tasks_dag.serialize_file_overlaps）
    # 靠它把并行的同文件子任务强制串行；空数组 = 纯推理/检索类（不含文件读写）。
    # 之所以落库而不是只存在内存里：复盘要能回答「这次为什么串行」而不必重跑拆解。
    ("files", "TEXT"),
    # 2026-12-17（B2）：输入/产物分开（旧 `files` 保留兼容）。严格验收只看 writes。
    ("reads", "TEXT"),
    ("writes", "TEXT"),
    # §7-①：让「正在验」可被外部读到并**可度量**（旧实现是同一协程内的瞬时态）
    ("verify_started_at", "TEXT"),
    ("verify_ms", "INTEGER"),
    # §7-②：等待态的期限与唤醒计数（无此二列则「等多久」不可知、不可自愈）
    ("wait_until", "TEXT"),
    ("wake_count", "INTEGER"),
    # P1-4：提交/接受分离。submitted_at = 产物过 verifier 的时刻；
    # accepted_at/accepted_by = 被接受的时刻与主体（'auto' = 自动接受）。
    ("submitted_at", "TEXT"),
    ("accepted_at", "TEXT"),
    ("accepted_by", "TEXT"),
    # P0（2026-11-28）：人工结项的产物指针（路径/URL/台账条目）。空 = 未提供证据。
    # 为什么单列而不塞 verify_reason：verify_reason 是**验收方的判据说明**，
    # 证据指针是**结项方的举证**；两者同列会让「谁说了算」不可分辨（正是假绿成因）。
    ("accept_proof", "TEXT"),
    # 2026-10-22 批 B1/B2：把「子任务执行前检索到了什么」落库。
    # 为什么必须落库：拆解→检索→验证 三段此前**根本没串起来**（tasks.py 零引用
    # skill/relevant/intake/memory），而一旦串起来，「这个子任务拿到的线索是什么」
    # 就变成了复盘的唯一入口 —— 不存下来，出错只能重跑。
    ("retrieval_json", "TEXT"),
    # B3：自动重试计数（上限 MAX_AUTO_RETRY，防验证失败→重跑→再失败→无限循环）。
    ("attempts", "INTEGER"),
    # 2026-10-29 升档重试：记**从哪一档升上来**。不记的话，一次"升档后又失败"在库里
    # 与"同一档又失败"长得一模一样，复盘必然把"升档无效"读成"能力不足"。
    ("escalated_from_agent", "TEXT"),
    ("escalated_from_model", "TEXT"),
    # 2026-10-23：主链判定附注（三态 completed/partial/off_topic + ok/ms/model/cached）。
    # 为什么留原文 JSON 而不是拆列：它是**判定证据**，字段还会随判定原语演进；
    # 而处置只依赖 `label` 一个字段（off_topic ⇒ 不自动接受），拆列没有收益。
    ("judge_json", "TEXT"),
    # 2026-10-27 全链路编排：拆解时的**选型意图**与**难度分**。
    # `model_choice` 与 `model` 必须是两列、两个口径：
    #   · model         = 执行后 adapter **回包**里的实发模型（观测值）；
    #   · model_choice  = Leader 拆解时**请求**的模型（意图值，可能被上游改写/回落）。
    # 合成一列就再也分不清「选了没生效」与「选了但网关换了」——正是 v0.13.167 那条的病根。
    ("model_choice", "TEXT"),
    # difficulty 1~3（1 简单/2 普通/3 困难），只用于**起始档位与复盘**，不参与预算与判活：
    # 拿它当阈值就是拿模型的自评当事实（`tiercfg.py` 顶部有两条文献判据）。
    ("difficulty", "INTEGER"),
    # 2026-10-29 难度→档位：`tier` / `model_planned` 是**拆解时的决议**，与 `model`
    # （执行后回包里的实发模型）三列三个口径。不记 `model_planned` 就分不清
    # 「按档位发的」与「Leader 显式点的」；不记 `tier` 就没法算难度到底有没有用。
    ("tier", "TEXT"),
    ("model_planned", "TEXT"),
    # 2026-12-17（P2-1）：该次派发使用的 magpie gateway key 名（成本精确归因）。
    # 空 = 未启用/CLI 不支持；cost_backfill 用它把账本收敛到唯一调用。
    ("caller_key_name", "TEXT"),
    ("tier_reason", "TEXT"),
    # 执行者被难度地板抬上来的来源（空 = 没动）。与 `escalated_from_*` 是两个阶段：
    # 这里发生在**拆解期**（还没花钱），escalated 发生在**失败后**（已经花过一次）。
    ("agent_promoted_from", "TEXT"),
    # 2026-12-16（协同收益评估 907）：token 记账三态精确来源（exact/estimated/unknown）。
    # tokens_estimated 也在这里补：/api/tasks/stats 会读它，空库若只等 runner 补列，
    # 首次打开统计页会 500（shadow 实测）。
    ("tokens_estimated", "INTEGER DEFAULT 0"),
    ("tokens_source", "TEXT"),
    # T5-02：乐观锁版本号（借鉴 ai-os-v1；每次 UPDATE 由触发器自增）
    ("version", "INTEGER NOT NULL DEFAULT 1"),
)


SCHEMA_TASKS = """
CREATE TABLE IF NOT EXISTS tasks (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    trace_id TEXT,
    goal TEXT,
    prompt TEXT NOT NULL,
    agent_id TEXT,
    deps TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',  -- TASK_STATUSES（P0-3 起含等待态/verifying）
    output TEXT,
    error TEXT,
    -- 2026-11-01 重启恢复注记（正文见 tasks_runner.RECOVERY_NOTE）。NULL = 正常派发；
    -- 非空 = 上次被服务重启打断，派发时拼进 prompt 最前面，**拼完即清空**（单次使用）。
    recovery_note TEXT,
    verify_kind TEXT NOT NULL DEFAULT 'nonempty',  -- 产物由哪个验证器判（P0-3）
    -- P0-a：把「任务 → Agent → 模型 → token」变成可 JOIN 的记录。
    -- 数据本来就在 adapter 返回里（openai_compat.py 返回 model+usage），此前被丢弃。
    model TEXT,                                  -- 实发模型（上游回包，非我方请求值）
    -- P0-b：验收裁决落库。verdict 三态照 verifier.STATUS_*，
    -- NULL = 未走到验收（等待/预算/自称失败/超时）—— 与 'fail' 语义不同，不可混同。
    verdict TEXT,
    verify_reason TEXT,
    -- P1-4：提交≠接受。submitted_at 在过 verifier 时写；accepted_at/by 在被接受时写。
    submitted_at TEXT,
    accepted_at TEXT,
    accepted_by TEXT,
    started_at TEXT,
    finished_at TEXT,
    duration_ms INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (run_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_run ON tasks(run_id, status);
-- T6-02（2026-12-21）：按 trace_id 还原任务时间线（sync_trace_tasks）走索引
CREATE INDEX IF NOT EXISTS idx_tasks_trace ON tasks(trace_id);
-- §7-③：run 级预算（一个 run 一行；不设的行不存在 ⇒ 不设限）
CREATE TABLE IF NOT EXISTS task_run_budgets (
    run_id TEXT PRIMARY KEY,
    budget_ms INTEGER,
    budget_tokens INTEGER,
    created_at TEXT NOT NULL
);
-- 2026-10-27 全链路编排：run 级血缘与轮次（一个 run 一行）。
-- 为什么轮次必须落在**表**里而不是 tasks 的列：轮次是 **run 的属性**（一条 run = 一轮），
-- 写进 tasks 就是同一份事实存 N 份，任何一次漏改都会让两处口径漂移。
CREATE TABLE IF NOT EXISTS task_runs (
    run_id TEXT PRIMARY KEY,
    parent_run_id TEXT,                 -- 上一轮 run（首轮为 NULL）
    round INTEGER NOT NULL DEFAULT 1,   -- 第几轮（1 起）
    goal TEXT,
    origin TEXT NOT NULL DEFAULT 'api', -- api / replan / auto
    auto_rounds INTEGER NOT NULL DEFAULT 0,  -- 1 = 本轮跑完自动重拆（受 MAX_ROUNDS 约束）
    -- 2026-11-03（协同页轮次框）：本轮声明的**总轮次上限**。NULL = 存量行/老调用方
    -- ⇒ 重拆层回落 `TASK_MAX_ROUNDS`（默认 2），行为与改版前逐字一致。
    -- 单轮 run 也存 1：那张 run 的 LEFT JOIN 自然属于它自己。
    max_rounds INTEGER,
    child_run_id TEXT,                  -- 已重拆出的下一轮（幂等占位，防空转重拆）
    stop_reason TEXT,                   -- complete / max_rounds / same_failure / budget / unfinished
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_runs_parent ON task_runs(parent_run_id);
-- T2-02：Task Attempt 明细（一次派发 = 一行，保留历史；tasks.attempts 聚合列语义不变）。
-- 写入方：tasks_runner._attempt_start / _attempt_finish（每次派发/重试各写一行，只插不改）。
CREATE TABLE IF NOT EXISTS task_attempts (
    attempt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    agent_id TEXT,
    model TEXT,
    prompt_hash TEXT,
    started_at TEXT,
    finished_at TEXT,
    status TEXT,                  -- running / success / submitted / waiting_* / retry / failed / cancelled
    execution_result TEXT,        -- 执行结果摘要（JSON 文本，截断）
    verification_result TEXT,     -- 验收结论/原因
    tokens INTEGER,
    cost REAL,                    -- 派发时未知，留 NULL 由成本回填侧补
    artifact_refs TEXT,           -- 文件快照引用（JSON 数组文本）
    error TEXT,
    retry_reason TEXT,            -- 本次 attempt 触发重试的原因（空 = 未触发重试）
    external_run_id TEXT          -- 外部执行侧 run id（如上游 API 的 response id，用于关联）
);
CREATE INDEX IF NOT EXISTS idx_task_attempts_task ON task_attempts(run_id, task_id);
"""

# T2-02：旧库上 `CREATE TABLE IF NOT EXISTS` 不会加新列 ⇒ 幂等补列清单（与建表定义一致）。
_ATTEMPT_COLUMNS = (
    ("run_id", "TEXT"),
    ("task_id", "TEXT"),
    ("agent_id", "TEXT"),
    ("model", "TEXT"),
    ("prompt_hash", "TEXT"),
    ("started_at", "TEXT"),
    ("finished_at", "TEXT"),
    ("status", "TEXT"),
    ("execution_result", "TEXT"),
    ("verification_result", "TEXT"),
    ("tokens", "INTEGER"),
    ("cost", "REAL"),
    ("artifact_refs", "TEXT"),
    ("error", "TEXT"),
    ("retry_reason", "TEXT"),
    ("external_run_id", "TEXT"),
)

# T5-02：乐观锁触发器 —— 任何 UPDATE 未显式改 version 时自动 +1。
_VERSION_TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_tasks_version
AFTER UPDATE ON tasks
FOR EACH ROW
WHEN NEW.version = OLD.version
BEGIN
    UPDATE tasks SET version = OLD.version + 1
    WHERE rowid = NEW.rowid AND version = OLD.version;
END;
"""


def ensure_schema():
    db.execute_script(SCHEMA_TASKS)
    # P0-3：幂等 ALTER 补建新列（存量库不动既有行；旧行 verify_kind 取 DEFAULT、预算 NULL）。
    # 整段检查+ALTER 在 db.add_missing_columns 的锁内完成，防并发补列撞 duplicate column。
    db.add_missing_columns("tasks", _TASK_COLUMNS)
    # 2026-11-03：`task_runs.max_rounds` 同样幂等补列。存量库上 `CREATE TABLE IF NOT EXISTS`
    # 不会改已存在表，不补这一步新列就永远不存在 ⇒ 新建 run 的轮次上限落不了库。
    db.add_missing_columns("task_runs", (("max_rounds", "INTEGER"),))
    # T2-02：task_attempts 幂等补列（与补 tasks 同机制；重复执行不报错）。
    db.add_missing_columns("task_attempts", _ATTEMPT_COLUMNS)
    # T5-02：版本号触发器必须在 tasks.version 补列之后建（旧库先补列再建触发器）。
    db.execute_script(_VERSION_TRIGGER_SQL)


class RetryIn(BaseModel):
    task_id: Optional[str] = None
    # 2026-11-28（用户令）：「重新执行」不要沿用上次失败的 agent/模型。
    # `reassign=True` ⇒ 由 `tasks_tiers.reassign_for_retry` 换人换模型后再入队；
    # 缺省 False = 旧行为（同一个 agent/模型原地重跑），MCP/脚本调用逐字不变。
    reassign: bool = False


class AcceptIn(BaseModel):
    """P1-4：接受已提交的产物。`task_id` 缺省 = 接受该 run 下**全部** submitted。

    P0（2026-11-28）：人工接受**必须给 `proof`**（产物指针：文件路径 / URL / 台账条目）。
    事故背景：11-28 两轮 run 的 15/18「成功」里有 9 条是绕过系统直接写库回填的
    `manual: 主会话完成`，`verify_reason` 写着完成、`accept_proof` 空、产物无指针 ⇒
    成功率 100% 假绿。判据：**没有产物指针的人工结项不计入 success**。
    """
    task_id: Optional[str] = None
    by: Optional[str] = Field(default=None, max_length=64)
    proof: Optional[str] = Field(default=None, max_length=500)


class RejectIn(BaseModel):
    """P1-4：驳回已提交的产物（→ failed，下游按「上游失败」阻塞）。"""
    task_id: Optional[str] = None
    reason: Optional[str] = Field(default=None, max_length=300)


class ReceiptCheckIn(BaseModel):
    """T2-04：非幂等外部操作的人工核对入口（unknown → completed/failed）。"""
    command_id: str = Field(min_length=1, max_length=300)
    decision: str = Field(min_length=1, max_length=20)
    by: str = Field(min_length=1, max_length=64)
    note: str = Field(min_length=1, max_length=500)


class ControlIn(BaseModel):
    """T2-06：run/单任务 取消与暂停的可选原因（缺省按范围给默认值）。"""
    reason: Optional[str] = Field(default=None, max_length=300)


@router.get("/api/tasks/pool")
async def dispatch_pool():
    """当前**真能派活**的 agent 与各自被挡在池外的原因（v0.13.175 扩池的可视面）。

    为什么要这个端点：池子从 2 家扩到 10 家之后，「为什么 Leader 没选 dsh」必须
    能一眼回答 —— 是二进制不在、凭据缺、还是它根本不在池里。模块里的
    `adapter_status()` 是同一份判定，这里只做出口。
    """
    import registry, tiercfg as tierlib
    status = registry.adapter_status()
    # 2026-11-27（T4）：协同页一次取齐 —— 网关模型数/各 provider 额度/被挡原因/
    # 档位来源都随池子下发，前端不必再发 3 个请求去拼。读不到时带 error 字段，
    # 不用空对象冒充「一切正常」。
    try:
        import magpie_client
        mstatus = magpie_client.status()
        magpie = {"models": mstatus.get("models"),
                  "models_error": mstatus.get("models_error") or "",
                  "providers": mstatus.get("providers") or {},
                  "blocked": mstatus.get("blocked") or {},
                  "error": mstatus.get("quotas_error") or ""}
    except Exception as e:  # noqa: BLE001 —— 观测段失败不得让池子 500
        magpie = {"error": "%s: %s" % (type(e).__name__, e)}
    # 2026-11-29（A1）：把「这一档现在会走哪个 magpie 组」随池子下发。
    # 组不可用时前端能看到「静态成员兜底」，不让用户以为组路由生效了。
    try:
        ms, _merr = magpie_client.models()
        mids = {str(m.get("id")) for m in (ms or [])}
    except Exception:  # noqa: BLE001
        mids = set()
    groups = {"enabled": tierlib.routing_groups_enabled(),
              "map": dict(tierlib.GROUP_TIERS),
              "available": sorted(g for g in mids if g.startswith("group/"))}
    return {"ids": registry.dispatchable_ids(), "agents": status,
            "tiers": tierlib.parse_tiers(),
            "tiers_source": tierlib.tiers_source(),
            "groups": groups,
            "magpie": magpie,
            # 2026-11-03：轮次档位与硬上限的**唯一真值**（前端下拉只渲染这份，
            # 不另存 [1,2,3,5]，否则后端调上限时前端仍挂旧档）。
            "rounds": {"choices": list(_tiers.ROUND_CHOICES),
                       "ceiling": _tiers.ROUNDS_CEILING,
                       "default": 1},
            "escalate": {"models": _tiers._csv_env("TASK_ESCALATE_MODELS"),
                         "ladder": _tiers._csv_env("TASK_ESCALATE_LADDER", "claude-code,codex")}}


@router.get("/api/tasks/overview")
async def tasks_overview(days: int = Query(default=1, ge=1, le=90)):
    """协同工作台的一屏数据（T5，2026-11-27）。

    为什么单开一个端点：工作台顶部要同时显示「网关还能用哪些 provider / 今天花了多少
    credits / flash 占比 / 失败前五」，原来是 4 个端点各取一段，前端拼 4 次、口径也容易漂。
    这里一次给齐，并**明确标出不可用的那一路**（`*_error` 字段），不用空对象冒充正常。
    """
    import magpie_client
    import tiercfg as _tierlib

    win = int(days)
    magpie: Dict[str, Any] = {}
    try:
        st = magpie_client.status()
        magpie = {"models": st.get("models"), "providers": st.get("providers") or {},
                  "blocked": st.get("blocked") or {},
                  "error": st.get("models_error") or st.get("quotas_error") or ""}
    except Exception as e:  # noqa: BLE001 —— 观测段失败不得让整页 500
        magpie = {"error": "%s: %s" % (type(e).__name__, e)}

    def _scalar(sql: str, args=(), key: str = "v"):
        try:
            rows = db.query(sql, args)
            return rows[0][key] if rows else 0
        except Exception:  # noqa: BLE001
            return None

    # 时间窗一律 UTC（与 tasks.created_at 同口径；本地时差 8 小时会把边界任务算错）
    runs_running = _scalar(
        "SELECT COUNT(DISTINCT run_id) v FROM tasks WHERE status IN"
        " ('running','pending','verifying','submitted')")
    runs_window = _scalar(
        "SELECT COUNT(DISTINCT run_id) v FROM tasks WHERE created_at > datetime('now', ?)",
        ("-%d day" % win,))
    cost_row = {}
    try:
        cost_row = db.query(
            "SELECT COALESCE(SUM(credits),0) credits,"
            " COALESCE(SUM(cost_usd),0) cost_usd,"
            " SUM(CASE WHEN cost_confidence='exact' THEN 1 ELSE 0 END) exact_n,"
            " SUM(CASE WHEN cost_confidence='approx' THEN 1 ELSE 0 END) approx_n,"
            " SUM(CASE WHEN cost_confidence IN ('exact','approx') THEN 1 ELSE 0 END) costed,"
            " COUNT(*) total"
            " FROM tasks WHERE created_at > datetime('now', ?)", ("-%d day" % win,))[0]
    except Exception:  # noqa: BLE001 —— 存量库还没补列时不让整页挂
        cost_row = {}

    plan_tiers = _tierlib.parse_tiers()
    planned_members = {m for ids in plan_tiers.values() for m in ids}
    planned_flash = len(planned_members)
    obs = []
    try:
        obs = db.query(
            "SELECT COALESCE(NULLIF(model,''), NULLIF(model_planned,'')) m, COUNT(*) n"
            " FROM tasks WHERE created_at > datetime('now', ?)"
            " AND COALESCE(model,model_planned,'')<>'' GROUP BY m", ("-%d day" % win,))
    except Exception:  # noqa: BLE001
        obs = []
    obs_total = sum(int(r["n"] or 0) for r in obs)
    obs_flash = sum(int(r["n"] or 0) for r in obs if r["m"] in planned_members)

    fails = []
    try:
        fails = db.query(
            "SELECT error_bucket k, COUNT(*) n FROM tasks WHERE created_at > datetime('now', ?)"
            " AND status='failed' AND COALESCE(error_bucket,'')<>''"
            " GROUP BY error_bucket ORDER BY n DESC LIMIT 5", ("-%d day" % win,))
    except Exception:  # noqa: BLE001
        fails = []

    return {"ok": True, "window_days": win,
            "magpie": magpie,
            "tiers_source": _tierlib.tiers_source(),
            "groups": {"enabled": _tierlib.routing_groups_enabled(),
                       "map": dict(_tierlib.GROUP_TIERS)},
            "tiers": plan_tiers,
            "runs": {"running": int(runs_running or 0), "window": int(runs_window or 0)},
            "cost": {"credits": round(float(cost_row.get("credits") or 0), 4),
                     "usd": round(float(cost_row.get("cost_usd") or 0), 4),
                     "costed": int(cost_row.get("costed") or 0),
                     "exact": int(cost_row.get("exact_n") or 0),
                     "approx": int(cost_row.get("approx_n") or 0),
                     "unmatched": int(cost_row.get("total") or 0) - int(cost_row.get("costed") or 0),
                     "ratios": _cost_confidence_ratios(
                         int(cost_row.get("exact_n") or 0),
                         int(cost_row.get("approx_n") or 0),
                         int(cost_row.get("total") or 0) - int(cost_row.get("costed") or 0))},
            "flash": {"planned": {"n": planned_flash, "total": len(planned_members),
                                  "ratio": round(planned_flash / len(planned_members), 3)
                                           if planned_members else None},
                      "observed": {"n": obs_flash, "total": obs_total,
                                   "ratio": round(obs_flash / obs_total, 3) if obs_total else None}},
            "failures": fails}


def _artifacts_enabled() -> bool:
    """产物落地校验的开关（默认开）。取不到模块 ⇒ False（不假装开了）。"""
    try:
        import artifact_verify
        return artifact_verify.enabled()
    except Exception:  # noqa: BLE001
        return False


def _cost_confidence_ratios(exact: int, approx: int, unmatched: int) -> dict:
    total = int(exact or 0) + int(approx or 0) + int(unmatched or 0)
    if not total:
        return {"exact": None, "approx": None, "unmatched": None}
    return {"exact": round(int(exact or 0) / total, 3),
            "approx": round(int(approx or 0) / total, 3),
            "unmatched": round(int(unmatched or 0) / total, 3)}


@router.get("/api/tasks/tiers")
async def dispatch_tiers():
    """难度→档位的**配置**与**证伪数据**（v0.13.176）。

    为什么要第二个接口：档位顺序（t1<t2<t3）是**声明**不是测量。
    没有这个接口，`difficulty` 就只是个"看着很聪明"的字段 ——
    判断它有没有用，只能靠 `audit` 里 difficulty 与首轮成功率的关系。
    样本不足 10 条时**不给结论**：5 条样本算出来的比率是噪声，不是证据。
    """
    import tiercfg as tierlib
    cfg = tierlib.parse_tiers()
    mapping = tierlib.parse_mapping()
    try:
        import modelcfg
        cat = modelcfg.catalog_ids()
        ids = {str(x) for x in (cat.get("ids") or set())}
        checked = bool(cat.get("checked")) and bool(ids)
    except Exception:  # noqa: BLE001
        ids, checked = set(), False

    import registry
    pool = set(registry.dispatchable_ids())
    a_cfg = tierlib.parse_agent_tiers()
    a_floor = tierlib.parse_agent_floor()
    # 2026-11-28（用户令 B）：档内顺序已按实测成功率接管 ⇒ 这个接口必须能自证，
    # 否则「实测排序」又是一句看不见的话。perf 同时作为 first_usable 的排序输入，
    # 页面看到的 model 就是派发时真的会先试的那个。
    try:
        import tier_perf
        perf = tier_perf.model_perf()
    except Exception:  # noqa: BLE001
        perf = {}
    resolved = []
    for d in (1, 2, 3):
        t = tierlib.tier_for(d, mapping, tierlib.DEFAULT_FLOORS, cfg)
        gid = tierlib._group_for(t, {"role": "implement"})
        if gid and checked and gid in ids:
            m, why = gid, "group:%s" % t
        else:
            m, why = tierlib.first_usable(t, cfg, ids, checked, perf=perf)
        # 用默认执行者（最常见的 jcode）走一遍地板，让"难度 3 会被抬到谁"直接可读。
        prom, frm, ar = tierlib.promote_agent("jcode", d, pool, a_cfg, a_floor)
        resolved.append({"difficulty": d, "tier": t, "model": m, "reason": why,
                         "agent_default": "jcode", "agent": prom,
                         "agent_promoted_from": frm, "agent_reason": ar})

    rows = db.query(
        "SELECT difficulty, COUNT(*) n,"
        " SUM(CASE WHEN status='success' AND COALESCE(attempts,0)=0 THEN 1 ELSE 0 END) first_pass,"
        " SUM(CASE WHEN COALESCE(attempts,0)>0 THEN 1 ELSE 0 END) retried,"
        " SUM(CASE WHEN COALESCE(escalated_from_agent,'')<>''"
        "           OR COALESCE(escalated_from_model,'')<>'' THEN 1 ELSE 0 END) escalated,"
        " COALESCE(SUM(spent_tokens),0) tokens,"
        " COALESCE(SUM(spent_ms),0) ms"
        " FROM tasks WHERE difficulty IS NOT NULL GROUP BY difficulty ORDER BY difficulty")
    # 模型档位**到底生效没有**：计划模型 ≠ 回包模型 ⇒ 网关改写了（本机 2026-10-29 实测
    # 5 个 ID 全回 agnes-2.5-flash）。这个数不报，"档位映射"就是自我感觉良好。
    mt = db.query("SELECT COUNT(*) n,"
                  " SUM(CASE WHEN COALESCE(model,'')<>'' THEN 1 ELSE 0 END) observed,"
                  " SUM(CASE WHEN COALESCE(model_planned,'')<>'' AND COALESCE(model,'')<>''"
                  "           AND model_planned<>model THEN 1 ELSE 0 END) mismatch"
                  " FROM tasks WHERE COALESCE(model_planned,'')<>''")[0]
    mt_n, mt_o, mt_m = int(mt["n"] or 0), int(mt["observed"] or 0), int(mt["mismatch"] or 0)
    # 分母只用**有观测值**的样本：`model` 为空说明回包没带模型，那不是"生效"，是"没观测"。
    # 把没观测算进分母＝制造一个好看的 100%，正是本模块要防的假绿。
    model_eff = {"planned": mt_n, "observed": mt_o, "rewritten": mt_m,
                 "effective_rate": round(1 - mt_m / mt_o, 3) if mt_o else None,
                 "note": ("回包模型≠计划模型 ⇒ 网关改写了 ID，档位不影响能力"
                          if mt_o else "无观测值（回包未带 model）⇒ 判不了，不是 0% 也不是 100%")}

    audit = []
    for r in rows:
        n = int(r["n"] or 0)
        fp = int(r["first_pass"] or 0)
        audit.append({"difficulty": r["difficulty"], "n": n,
                      "first_pass_rate": round(fp / n, 3) if n else None,
                      "retried": int(r["retried"] or 0), "escalated": int(r["escalated"] or 0),
                      "tokens": int(r["tokens"] or 0), "ms": int(r["ms"] or 0)})

    verdict = "样本不足：无法判断难度与结果是否相关"
    big = [a for a in audit if a["n"] >= 10]
    if len(big) >= 2:
        rates = [a["first_pass_rate"] for a in big if a["first_pass_rate"] is not None]
        spread = round(max(rates) - min(rates), 3) if len(rates) >= 2 else None
        if spread is not None and spread < 0.1:
            verdict = ("难度与首轮成功率无显著关联（极差 %.3f < 0.1）⇒ "
                       "该映射没有证据支持，应考虑删掉而不是继续调阈值" % spread)
        elif spread is not None:
            verdict = "难度与首轮成功率极差 %.3f（n≥10 的各档），映射值得保留并继续观察" % spread

    return {"ok": True, "order": tierlib.order(cfg), "tiers": cfg,
            # 2026-11-27（magpie 互调 P1）：「这六条是写死的还是从网关派的」必须可读，
            # 否则调了 TASK_TIERS_SOURCE 也看不出到底生效没有。
            "tiers_source": tierlib.tiers_source(),
            "mapping": {str(k): v for k, v in sorted(mapping.items())},
            "floors": {str(k): v for k, v in sorted(tierlib.DEFAULT_FLOORS.items())},
            "catalog": {"checked": checked, "size": len(ids)},
            "routing_groups": {"enabled": tierlib.routing_groups_enabled(),
                               "map": dict(tierlib.GROUP_TIERS),
                               "available": sorted(g for g in ids if g.startswith("group/"))},
            "agent_order": sorted(a_cfg.keys()),
            "agent_tiers": a_cfg,
            "agent_floor": {str(k): v for k, v in sorted(a_floor.items())},
            "model_tier_effective": model_eff,
            # 2026-11-28（用户令 B）：档内顺序由实测接管后，把表也放出来 ——
            # 「按实测排序」必须能在页面上被核对，否则又是一句看不见的话。
            "model_perf": {m: v for m, v in
                           sorted(perf.items(), key=lambda kv: -kv[1].get("n", 0))[:12]},
            "verify_artifacts": _artifacts_enabled(),
            "resolved": resolved, "audit": audit, "verdict": verdict}


#: run 聚合的**唯一 SQL 口径**（列表 / 汇总 / 筛选三处共用）。
#: 拆成常量而不是写三遍：三份 GROUP BY 各自漂移过一次（「列表说失败、筛选说部分」）。
#: `agents` / `models` 用 GROUP_CONCAT 去重后供「按组合筛」用；`COALESCE(model, model_planned,
#: model_choice)` 的优先级是**观测值优先**（`model` 是回包真实模型，2026-10-29 网关改写
#: 的证据就在这个差异里）。
_RUN_AGG_SQL = """
    SELECT t.run_id, MIN(t.trace_id) trace_id, MAX(t.goal) goal, COUNT(*) total,
           SUM(CASE WHEN t.status='success' THEN 1 ELSE 0 END) success,
           /* P0（2026-11-28）：成功按取证来源拆三桶，与 /stats 的 summary 同一口径。
              事故：11-28 的 15/18 里 9 条是直写库回填 `manual: 主会话完成`，
              accepted_by 空、无产物指针，与机器验收的成功混成一个 success 数。 */
           SUM(CASE WHEN t.status='success' AND COALESCE(t.accepted_by,'')='auto'
                    THEN 1 ELSE 0 END) success_auto,
           SUM(CASE WHEN t.status='success' AND COALESCE(t.accepted_by,'') NOT IN ('','auto')
                    THEN 1 ELSE 0 END) success_manual,
           SUM(CASE WHEN t.status='success' AND COALESCE(t.accepted_by,'')=''
                    THEN 1 ELSE 0 END) success_unattributed,
           SUM(CASE WHEN t.status='failed' THEN 1 ELSE 0 END) failed,
           SUM(CASE WHEN t.status='blocked' THEN 1 ELSE 0 END) blocked,
           SUM(CASE WHEN t.status='running' THEN 1 ELSE 0 END) running,
           SUM(CASE WHEN t.status='pending' THEN 1 ELSE 0 END) pending,
           SUM(CASE WHEN t.status IN (%(parked_in)s)
                    THEN 1 ELSE 0 END) waiting,
           SUM(CASE WHEN t.status='submitted' THEN 1 ELSE 0 END) submitted,
           MIN(t.created_at) created_at, MAX(t.finished_at) finished_at,
           MAX(COALESCE(r.round,1)) round, MAX(r.parent_run_id) parent_run_id,
           MAX(r.child_run_id) child_run_id, MAX(r.stop_reason) stop_reason,
           MAX(r.max_rounds) max_rounds, MAX(r.auto_rounds) auto_rounds,
           /* 2026-11-28：主任务的**权威源**是 task_runs.goal（创建时原样落库），
              tasks.goal 只是同一次写入的副本。两者都带出去，让上层能判来源。 */
           MAX(r.goal) run_goal, MAX(r.origin) run_origin,
           GROUP_CONCAT(DISTINCT t.agent_id) agents,
           GROUP_CONCAT(DISTINCT COALESCE(NULLIF(t.model,''), NULLIF(t.model_planned,''),
                                          NULLIF(t.model_choice,''), '')) models,
           COALESCE(SUM(t.duration_ms),0) duration_ms,
           COALESCE(SUM(t.spent_tokens),0) tokens,
           MAX(t.updated_at) updated_at
    FROM tasks t LEFT JOIN task_runs r ON r.run_id = t.run_id
    GROUP BY t.run_id
""" % {"parked_in": ",".join("'%s'" % s for s in _tiers.PARKED_STATUSES)}

#: run 状态判定（唯一定义处，同 `_RUN_AGG_SQL`）。
_RUN_STATE_SQL = """CASE WHEN a.running > 0 THEN 'running'
      WHEN a.success = a.total THEN 'success'
      WHEN a.submitted > 0 THEN 'awaiting_accept'
      WHEN a.waiting > 0 THEN 'waiting'
      WHEN a.failed > 0 AND a.pending = 0 AND a.running = 0 THEN 'failed'
      WHEN a.pending = a.total THEN 'pending'
      ELSE 'partial' END"""

#: **会话（chain）归并**：把「重拆/自动续轮」产生的一串 run 收成 1 条主标题记录。
#:
#: 2026-11-03 实盘缺陷：`_replan_once` 每重拆一轮就新建一个 run_id（parent_run_id 指回上一轮），
#: 目标是同一个，历史列表却按 `GROUP BY t.run_id` 一行一条 ⇒ 用户看到「同一条需求重复出现」，
#: 误以为成功和失败被拆成了两条记录。真实数据里 `e04a438732→5666103ba6`、
#: `810a64086f→c8e00ac6bc` 都是同一条会话的两轮。
#:
#: 为什么去重键必须是**链根 run_id**而不是 goal：
#: 实盘有 3 条互不相干的 run 共用 goal「读取 /etc/hostname 并只返回其内容」，
#: 按 goal 合并会把 3 个独立会话吞成 1 条（那是删数据，不是去重）。
#: 为什么不是「最新 run_id」：链根才稳定 —— 重拆一轮后 key 不变，前端的展开态/缓存不会失配。
#:
#: 环/脏数据硬上限 10 跳，同 `/api/tasks/{id}/chain` 的 guard；深度走到哪算哪，不把接口拖死。
_CHAIN_ROOT_SQL = """
    up(run_id, root_id, depth) AS (
        SELECT a.run_id, a.run_id, 0 FROM a
        UNION ALL
        SELECT up.run_id, p.parent_run_id, up.depth + 1
          FROM up JOIN task_runs p ON p.run_id = up.root_id
         WHERE p.parent_run_id IS NOT NULL
           AND p.parent_run_id <> up.root_id
           AND up.depth < 10
    ),
    root AS (
        SELECT run_id, root_id FROM (
            SELECT run_id, root_id,
                   ROW_NUMBER() OVER (PARTITION BY run_id ORDER BY depth DESC) rn
              FROM up)
         WHERE rn = 1
    )
"""

#: 每一轮 run 的归属会话号 `sid`。没有 `task_runs` 行的存量 run 走 `LEFT JOIN` ⇒ `root_id` 为 NULL ⇒
#: 回落成自己的 run_id（自己就是链根），不会被吞进别人的会话里。
_CHAIN_ST_SQL = """SELECT a.*, COALESCE(root.root_id, a.run_id) AS sid, %s AS state
      FROM a LEFT JOIN root ON root.run_id = a.run_id"""

#: 会话级汇总：把同一条链的所有轮次加总，**状态取最后一轮**。
#:
#: 为什么状态不按「加总后的成败比」重算：第 1 轮 5 条全败、第 2 轮 5 条全成，加总后
#: success=5/total=10，套 `_RUN_STATE_SQL` 会判成 `failed` —— 明明最后跑成了。
#: 会话的「现在怎么样」只能看链尾；成败条数则是全链累计（第 1 轮挂过几次，用户要能看到）。
_CHAIN_SESS_SQL = """
    sess AS (
        SELECT sid, COUNT(*) rounds,
               SUM(total) total, SUM(success) success, SUM(failed) failed,
               SUM(success_auto) success_auto, SUM(success_manual) success_manual,
               SUM(success_unattributed) success_unattributed,
               SUM(blocked) blocked, SUM(running) running, SUM(pending) pending,
               SUM(waiting) waiting, SUM(submitted) submitted,
               MAX(created_at) created_at, MAX(updated_at) updated_at,
               MAX(finished_at) finished_at,
               SUM(duration_ms) duration_ms, SUM(tokens) tokens,
               GROUP_CONCAT(DISTINCT agents) agents,
               GROUP_CONCAT(DISTINCT models) models
          FROM st GROUP BY sid
    ),
    pick AS (
        SELECT sid, run_id, round, state, goal, max_rounds, auto_rounds,
               stop_reason, parent_run_id, child_run_id,
               ROW_NUMBER() OVER (PARTITION BY sid
                                  ORDER BY COALESCE(round,1) DESC, created_at DESC) rn
          FROM st
    )
"""

#: 会话一行的最终投影（列表 / 计数共用同一份，避免「两套口径必漂移」判例 316）。
#: `root_run_id` = 稳定的去重键；`run_id` = 链尾（「查看 / 续跑 / 重拆」指向最新一轮）。
_CHAIN_SEL_SQL = """
    SELECT s.sid AS root_run_id, p.run_id AS run_id,
           COALESCE(NULLIF(r0.run_goal,''), p.goal) AS goal,
           /* 2026-11-28（用户报「主任务显示的不是我输入的那条」）：把**目标来源**显式带出去。
              权威源是 root run 的 `task_runs.goal`（创建时原样落库、此后无任何 UPDATE
              路径）；只有老数据缺 task_runs 行时才退回 tasks.goal。
              两个来源都不存在 ⇒ 空串（前端写「目标未记录」，不猜）。 */
           CASE WHEN COALESCE(r0.run_goal,'') <> '' THEN 'task_runs'
                WHEN COALESCE(p.goal,'') <> '' THEN 'tasks'
                ELSE '' END AS goal_source,
           COALESCE(r0.run_origin,'') AS goal_origin,
           s.rounds AS rounds, COALESCE(p.round,1) AS round, p.state AS state,
           s.total AS total, s.success AS success, s.failed AS failed,
           s.success_auto AS success_auto, s.success_manual AS success_manual,
           s.success_unattributed AS success_unattributed,
           s.blocked AS blocked, s.running AS running, s.pending AS pending,
           s.waiting AS waiting, s.submitted AS submitted,
           s.created_at AS created_at, s.updated_at AS updated_at,
           s.finished_at AS finished_at, s.duration_ms AS duration_ms,
           s.tokens AS tokens, s.agents AS agents, s.models AS models,
           p.max_rounds AS max_rounds, p.auto_rounds AS auto_rounds,
           p.stop_reason AS stop_reason, p.parent_run_id AS parent_run_id,
           p.child_run_id AS child_run_id
      FROM sess s
      JOIN pick p ON p.sid = s.sid AND p.rn = 1
      LEFT JOIN st r0 ON r0.run_id = s.sid
"""


@router.get("/api/tasks/runs")
async def list_runs(limit: int = Query(default=20, ge=1, le=100),
                    offset: int = Query(default=0, ge=0),
                    q: str = Query(default="", max_length=120),
                    state: str = Query(default="", max_length=24),
                    agent: str = Query(default="", max_length=64),
                    model: str = Query(default="", max_length=120),
                    days: int = Query(default=0, ge=0, le=3650)):
    """协同历史（2026-11-03）：搜索 / 状态 / agent / 模型 / 时间窗 / 分页。

    为何改成 CTE 两层：`state` 是聚合出来的派生列，SQLite 不允许在 WHERE 里引用 SELECT 别名；
    原实现是在 Python 里逐行补 `state` 后直接返回 20 条——那样「按状态筛」只能筛前 20 条，
    等于给了个只能看到最近 20 条的筛子。现在过滤与分页都在 SQL 里做，`total` 是同口径计数。

    **一条会话 = 一条记录**（2026-11-03 需求②）：重拆/自动续轮每轮都新建 run_id，列表原来
    按 run_id 出 20 行，用户看到「同一条需求重复出现，成功和失败各占一行」。现在先按
    `sid`（链根 run_id）归并成会话，主标题取链根的 goal，成败条数为全链累计，
    状态取**最后一轮**（`pick`）——第 1 轮挂、第 2 轮跑成的会话必须显示成功。
    `root_run_id` 是稳定去重键（重拆后不变），`run_id` 是链尾，查看/续跑/重拆都指向它。
    """
    where, args = [], []
    if q.strip():
        # 会话级搜索：链上任一轮的 run_id 或 goal 命中都算 —— 用户搜的是「那条需求」，
        # 不是「第几轮」。只在链尾的 goal 上找，会让「第 1 轮标题」搜不到。
        where.append("s.sid IN (SELECT sid FROM st WHERE run_id LIKE ? OR goal LIKE ?)")
        like = "%" + q.strip() + "%"
        args += [like, like]
    if state:
        where.append("p.state = ?")
        args.append(state)
    if agent.strip():
        where.append("COALESCE(s.agents,'') LIKE ?")
        args.append("%" + agent.strip() + "%")
    if model.strip():
        where.append("COALESCE(s.models,'') LIKE ?")
        args.append("%" + model.strip() + "%")
    if days:
        # 会话的时间锚是**最近一轮的创建时间**：一条 40 天前开的会话昨天重拆过，
        # 应当出现在「最近 7 天」里（用户的「最近」= 最近动过，不是最早开始过）。
        where.append("s.created_at >= ?")
        args.append(_days_ago(days))
    w = (" WHERE " + " AND ".join(where)) if where else ""
    cte = ("WITH RECURSIVE a AS (%s),%s, st AS (%s),%s"
           % (_RUN_AGG_SQL, _CHAIN_ROOT_SQL, _CHAIN_ST_SQL % _RUN_STATE_SQL, _CHAIN_SESS_SQL))
    total = db.query(cte + " SELECT COUNT(*) c FROM sess s JOIN pick p"
                     " ON p.sid = s.sid AND p.rn = 1" + w, tuple(args))[0]["c"]
    rows = db.query(cte + _CHAIN_SEL_SQL + w +
                    " ORDER BY s.created_at DESC, s.sid DESC LIMIT ? OFFSET ?",
                    tuple(args) + (limit, offset))
    for r in rows:
        # 跨轮拼接会把同一 agent/model 重复列出来（GROUP_CONCAT(DISTINCT) 只去重整串），
        # 这里按元素再去一次，顺序保持首次出现。
        for k in ("agents", "models"):
            seen, out = set(), []
            for v in str(r.get(k) or "").split(","):
                if v and v not in seen:
                    seen.add(v)
                    out.append(v)
            r[k] = ",".join(out)
    # 2026-11-30（用户令「存档到历史任务的总结」）：历史列表直接读归档列。
    # 不逐条回算：一页 20 条就是 20 次全表聚合，且未收敛的 run 现在也该显示空。
    ids = set()
    for r in rows:
        for k in ("run_id", "root_run_id"):
            v = r.get(k)
            if v:
                ids.add(v)
    sums = {}
    if ids:
        ph = ",".join("?" * len(ids))
        try:
            # 2026-12-17（B3）：summary_kind 是新列；老库先幂等补列，否则整段被 except 降级成无摘要。
            _runner.ensure_run_columns()
            for s in db.query("SELECT run_id,summary_text,summary_task_id,summary_at,summary_kind"
                              " FROM task_runs WHERE run_id IN (%s)" % ph, tuple(ids)):
                sums[s["run_id"]] = s
        except Exception:  # noqa: BLE001 — 列未补（老库）：不给摘要也不报错
            sums = {}
    for r in rows:
        s = sums.get(r.get("run_id")) or sums.get(r.get("root_run_id")) or {}
        txt = " ".join(str(s.get("summary_text") or "").split())
        r["summary"] = txt[:280]
        r["summary_task_id"] = s.get("summary_task_id") or ""
        r["summary_at"] = s.get("summary_at") or ""
        r["summary_kind"] = s.get("summary_kind") or ""
    return {"runs": rows, "total": total, "limit": limit, "offset": offset,
            "has_more": offset + len(rows) < total,
            "filters": {"q": q, "state": state, "agent": agent, "model": model, "days": days}}


def _days_ago(days: int) -> str:
    """**UTC** 的 `days` 天前，与 `tasks.created_at`（`datetime.now(timezone.utc).isoformat()`）
    同口径、可字符串比大小。

    2026-11-03 实盘缺陷（不是隐患）：初版用了 `datetime.now()`（本地无时区），
    而落库值是 `...+00:00` 的 UTC ⇒ 两者相差 8 小时，窗口边界上的任务会被错判进出。
    当时实盘看着“对”只是碰巧（本地比 UTC 快 8 小时，边界误差落在没人看的那一侧）；
    不能用“数字对得上”当通过。
    """
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=int(days))).replace(
        microsecond=0).isoformat()


@router.get("/api/tasks/weights")
async def task_weights(days: int = Query(default=30, ge=1, le=3650)):
    """派发权重排名（2026-11-03）：agent × 模型 的质量 / 效率 / 成本三维。

    为什么单独一个端点、而不是塞进 `/api/tasks/stats`：stats 是**看过去**（发生了什么），
    这里是**定未来**（下次派谁）。两者口径不同 —— stats 的取消/阻塞要计入「发生过」，
    权重只该按「值不值得再派」算（成本按每成功一次 token，失败任务不进效率分母）。

    ⚠ 本端点**只读建议，不改派发**：选型仍走 `tasks_tiers` 的档位层。
    权重直接接管选型需要先跑 A/B，已登记 PENDING-TASKS，别在这里偷偷改行为。
    """
    import dispatch_weights
    return dispatch_weights.compute(days=days)


@router.get("/api/tasks/stats")
async def task_stats(days: int = Query(default=30, ge=0, le=3650),
                     top: int = Query(default=5, ge=1, le=20)):
    """执行结果汇总（2026-11-03）：「哪套 agent×模型 真能跑成、跑不成是因为什么」。

    三块，每块都带**样本量**：没有 n 的比率不许上屏（本仓假绿判例反复昭昭）。
      · summary  —— run 级分布 / 成功率 / 耗时 / token；
      · combos   —— agent × 模型（观测优先）的成败、重试、升档、均耗时；
      · failures —— 失败原因归因桶（`error_bucket`）+ 每个桶的代表 agent 与样例。
    样本不足 10 条时 `verdict` 明写「样本不足」，不拿 3 条样本算百分比当结论。
    """
    since = _days_ago(days) if days else ""

    def _win(col: str = "created_at") -> str:
        """时间窗子句（`col` 供 JOIN 时加表别名）；空窗返回空串 —— 不拼半截 WHERE。"""
        return (" WHERE " + col + " >= ?") if since else ""

    def _win_and(col: str = "created_at") -> str:
        return (" AND " + col + " >= ?") if since else ""

    targs = (since,) if since else ()

    # 时间窗必须与任务侧**同一个**：初版漏了这一句，于是 days=7 时「run 15 个」与
    # 「轮次表 14 个 run」同时上屏（同一份数据的两个窗口，2026-11-03 实盘）。
    # 会话级归并（2026-11-03 需求②）：这里必须与 `list_runs` 的 sid 口径一致，否则
    # 汇总卡写「run 26 个」而历史列表写「共 12 条」——同一份数据的两个数字自相矛盾（判例 316）。
    run_rows = db.query(
        "WITH RECURSIVE a AS (%s),%s, st AS (%s),%s"
        " SELECT p.state state, COUNT(*) n FROM sess s"
        " JOIN pick p ON p.sid = s.sid AND p.rn = 1" % (
            _RUN_AGG_SQL, _CHAIN_ROOT_SQL, _CHAIN_ST_SQL % _RUN_STATE_SQL, _CHAIN_SESS_SQL)
        + _win("s.created_at") + " GROUP BY p.state", targs)
    state_counts = {r["state"]: int(r["n"] or 0) for r in run_rows}
    runs_total = sum(state_counts.values())
    ok = state_counts.get("success", 0)

    agg = db.query(
        "SELECT COUNT(*) n,"
        " SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) ok,"
        # P0（2026-11-28）：成功按**取证来源**拆三桶——系统自证 / 人工举证 / 无归属。
        # 事故：11-28 的 15/18 里有 9 条是直写库回填的 `manual: 主会话完成`，
        # accepted_by 为空、产物无指针，却与自动验收的成功混在同一个 `ok` 里。
        # 三桶分开后，「成功率 100%」必须能回答「其中多少是机器验过的」。
        " SUM(CASE WHEN status='success' AND COALESCE(accepted_by,'')='auto'"
        "          THEN 1 ELSE 0 END) ok_auto,"
        " SUM(CASE WHEN status='success' AND COALESCE(accepted_by,'') NOT IN ('','auto')"
        "          THEN 1 ELSE 0 END) ok_manual,"
        " SUM(CASE WHEN status='success' AND COALESCE(accepted_by,'')=''"
        "          THEN 1 ELSE 0 END) ok_unattr,"
        # 人工结项但没产物指针 ⇒ 不算有证据的成功（不计入 ok_auto/ok_manual 的「可信」口径）
        " SUM(CASE WHEN status='success' AND COALESCE(accepted_by,'') NOT IN ('','auto')"
        "           AND COALESCE(accept_proof,'')='' THEN 1 ELSE 0 END) ok_noproof,"
        " SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failed,"
        " SUM(CASE WHEN status='blocked' THEN 1 ELSE 0 END) blocked,"
        " SUM(CASE WHEN COALESCE(attempts,0)>0 THEN 1 ELSE 0 END) retried,"
        " COALESCE(SUM(duration_ms),0) ms, COALESCE(SUM(spent_tokens),0) tokens,"
        # token 三态拆开：estimated 不得与 exact 混在同一个总数里冒充实测成本。
        " SUM(CASE WHEN COALESCE(tokens_source,'')='unknown' THEN 1 ELSE 0 END) tokens_unknown,"
        " SUM(CASE WHEN COALESCE(tokens_source,'')='estimated'"
        "           OR (COALESCE(tokens_source,'')='' AND COALESCE(tokens_estimated,0)=1)"
        "          THEN 1 ELSE 0 END) tokens_est_tasks,"
        " SUM(CASE WHEN COALESCE(tokens_source,'')='estimated'"
        "           OR (COALESCE(tokens_source,'')='' AND COALESCE(tokens_estimated,0)=1)"
        "          THEN COALESCE(spent_tokens,0) ELSE 0 END) tokens_est,"
        " SUM(CASE WHEN COALESCE(tokens_source,'')='exact'"
        "           OR (COALESCE(tokens_source,'')='' AND COALESCE(tokens_estimated,0)=0)"
        "          THEN COALESCE(spent_tokens,0) ELSE 0 END) tokens_exact,"
        " AVG(duration_ms) avg_ms"
        " FROM tasks" + _win(), targs)[0]
    n = int(agg["n"] or 0)
    # 中位数：SQLite 没有 median，取排序后两条中间值（偶数取平均）。样本少时同一份算法。
    dur = [r["duration_ms"] for r in db.query(
        "SELECT duration_ms FROM tasks WHERE duration_ms IS NOT NULL"
        + _win_and() + " ORDER BY duration_ms", targs)]
    p50 = None
    if dur:
        mid = len(dur) // 2
        p50 = int(dur[mid]) if len(dur) % 2 else int((dur[mid - 1] + dur[mid]) / 2)

    combos = db.query(
        "SELECT agent_id,"
        " COALESCE(NULLIF(model,''),NULLIF(model_planned,''),NULLIF(model_choice,''),'')"
        "   AS model_eff, COUNT(*) n,"
        " SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) ok,"
        " SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failed,"
        " SUM(CASE WHEN status='blocked' THEN 1 ELSE 0 END) blocked,"
        " SUM(CASE WHEN COALESCE(attempts,0)>0 THEN 1 ELSE 0 END) retried,"
        " SUM(CASE WHEN COALESCE(escalated_from_agent,'')<>''"
        "           OR COALESCE(escalated_from_model,'')<>'' THEN 1 ELSE 0 END) escalated,"
        " COALESCE(SUM(duration_ms),0) ms, COALESCE(SUM(spent_tokens),0) tokens,"
        " AVG(duration_ms) avg_ms"
        " FROM tasks" + _win() + " GROUP BY agent_id, model_eff ORDER BY n DESC", targs)
    for c in combos:
        c["model_eff"] = c["model_eff"] or "(未指定)"
        c["rate"] = round(int(c["ok"] or 0) / int(c["n"] or 1), 3)
        c["avg_ms"] = int(c["avg_ms"] or 0)

    fail_rows = db.query("SELECT agent_id, error FROM tasks WHERE status IN ('failed','blocked')"
                         + _win_and(), targs)
    buckets: dict = {}
    for r in fail_rows:
        b = _tiers.error_bucket(r["error"])
        e = buckets.setdefault(b, {"bucket": b, "n": 0, "agents": {}, "sample": ""})
        e["n"] += 1
        e["agents"][r["agent_id"] or "-"] = e["agents"].get(r["agent_id"] or "-", 0) + 1
        if not e["sample"]:
            e["sample"] = str(r["error"] or "")[:160]
    failures = sorted(buckets.values(), key=lambda x: -x["n"])[:top]
    for f in failures:
        f["agents"] = sorted(f["agents"].items(), key=lambda kv: -kv[1])[:3]

    rounds = db.query(
        "SELECT COALESCE(r.round,1) round, COUNT(DISTINCT t.run_id) runs,"
        " COUNT(*) n, SUM(CASE WHEN t.status='success' THEN 1 ELSE 0 END) ok"
        " FROM tasks t LEFT JOIN task_runs r ON r.run_id=t.run_id" + _win("t.created_at") +
        # 必须 GROUP BY **表达式**，不能写 `GROUP BY round`：SQLite 同名时会优先绑到
        # 源列 `r.round`，于是「无 task_runs 行的存量 run（NULL）」会与「round=1」分成
        # 两组，两行都经 COALESCE 显示成「第 1 轮」（2026-11-03 实盘：1 组 3 条 / 1 组 35 条）。
        " GROUP BY COALESCE(r.round,1) ORDER BY COALESCE(r.round,1)", targs)

    verdict = "样本不足（%d 条任务）：不给结论，继续观察" % n if n < 10 else (
        "成功率 %.1f%%（%d/%d 个 run 全绿）；%d 条任务里 %d 条失败"
        % (100.0 * ok / runs_total if runs_total else 0.0, ok, runs_total,
           n, int(agg["failed"] or 0)))
    n_ok = int(agg["ok"] or 0)
    n_auto = int(agg["ok_auto"] or 0)
    n_manual = int(agg["ok_manual"] or 0)
    n_unattr = int(agg["ok_unattr"] or 0)
    n_noproof = int(agg["ok_noproof"] or 0)
    # 成功必须能追溯到取证方式；拆不开时明说，不拿总成功率顶替。
    if n_ok:
        verdict += ("｜成功取证：机器验收 %d / 人工举证 %d / 无归属 %d"
                    % (n_auto, n_manual, n_unattr))
        if n_unattr:
            verdict += "（无归属 = accepted_by 空，多为绕过 /accept 直写库，不计入机器验收）"
        if n_noproof:
            verdict += "；其中 %d 条人工结项无产物指针" % n_noproof
    return {"ok": True, "days": days, "window_from": since or None,
            "summary": {"runs": runs_total, "runs_success": ok,
                        "runs_rate": round(ok / runs_total, 3) if runs_total else None,
                        "states": state_counts, "tasks": n,
                        "success": int(agg["ok"] or 0), "failed": int(agg["failed"] or 0),
                        "blocked": int(agg["blocked"] or 0),
                        "retried": int(agg["retried"] or 0),
                        # 成功三桶（P0）：机器验收 / 人工举证 / 无归属；附「人工无指针」计数。
                        "success_auto": n_auto, "success_manual": n_manual,
                        "success_unattributed": n_unattr, "success_manual_no_proof": n_noproof,
                        "duration_ms": int(agg["ms"] or 0), "p50_ms": p50,
                        "tokens": int(agg["tokens"] or 0),
                        "tokens_exact": int(agg["tokens_exact"] or 0),
                        "tokens_estimated": int(agg["tokens_est"] or 0),
                        "tokens_estimated_tasks": int(agg["tokens_est_tasks"] or 0),
                        "tokens_unknown_tasks": int(agg["tokens_unknown"] or 0)},
            "combos": combos, "failures": failures, "rounds": rounds,
            "verdict": verdict}


@router.get("/api/tasks/{run_id}/events")
async def run_events(run_id: str, limit: int = Query(default=200, ge=1, le=1000)):
    """run 的执行时间线（派发/升档/验证/重拆）。

    数据源是 `profile_events`：`_create_run` 把 `trace_id` 直接写成 `run_id`，
    所以这里零迁移就能取到整条链——新建一张事件表反而会变成第二份同义记录。
    """
    rows = db.query("SELECT id,source,subject,status,duration_ms,detail,created_at"
                    " FROM profile_events WHERE trace_id=? ORDER BY id DESC LIMIT ?",
                    (run_id, limit))
    return {"run_id": run_id, "events": rows}


# ── T-36：任务状态 SSE（2026-12-13）─────────────────────────────────────
#: 背景：tasks 页原先靠 `setInterval(pollPageBits, 6000)` 每 6s 打 3 个端点，
#: 只为确认「跑着的 run 有没有前进」；空闲时也照打（后台标签已用 document.hidden 早退，
#: 但前台闲置时纯属白烧）。改成服务端每 `HUB_TASK_STREAM_TICK_S` 读一次库、
#: **判据变化才推**，其余时间只发心跳。
#:
#: 判据为什么不含 `duration_ms`：跑着的 run 时长每秒都在变，把它算进指纹等于每 tick
#: 都推一次，SSE 就退化成「服务端代轮询」——省的是前端请求，不是真事件驱动。
TASK_STREAM_TICK_S = float(os.getenv("HUB_TASK_STREAM_TICK_S", "2") or 2)
TASK_STREAM_HB_S = float(os.getenv("HUB_TASK_STREAM_HB_S", "15") or 15)
TASK_STREAM_LIMIT = int(os.getenv("HUB_TASK_STREAM_LIMIT", "20") or 20)

_STREAM_SQL = """
SELECT r.run_id, r.desired_state, r.round, r.stop_reason, r.child_run_id,
       COUNT(t.task_id) AS total,
       COALESCE(SUM(CASE WHEN t.status='success' THEN 1 ELSE 0 END), 0) AS success,
       COALESCE(SUM(CASE WHEN t.status='failed'  THEN 1 ELSE 0 END), 0) AS failed,
       COALESCE(SUM(CASE WHEN t.status='blocked' THEN 1 ELSE 0 END), 0) AS blocked
  FROM task_runs r LEFT JOIN tasks t ON t.run_id = r.run_id
 GROUP BY r.run_id
 ORDER BY r.created_at DESC
 LIMIT ?
"""


def stream_rows(limit: int = None) -> list:
    """取「会给指纹贡献变化」的那几列。读不了库就返回 []（流不因此中断）。"""
    try:
        return db.query(_STREAM_SQL, (int(limit or TASK_STREAM_LIMIT),))
    except Exception:  # noqa: BLE001
        return []


def runs_digest(rows) -> str:
    """把 run 摘要压成稳定指纹：只有**用户看得见**的变化才改变它。

    刻意排除时长类字段（见上方注释）；`child_run_id` 要算：重拆后链尾换了，
    列表里那一行的「查看/续跑」指向就该变。
    """
    keys = ("run_id", "desired_state", "round", "stop_reason", "child_run_id",
            "total", "success", "failed", "blocked")
    return "|".join("~".join(str((r or {}).get(k) if (r or {}).get(k) is not None else "")
                            for k in keys) for r in (rows or []))


@router.get("/api/tasks/stream")
async def tasks_stream(request: Request):
    """任务状态变更流（SSE，只读）。

    事件：`event: tasks` + `data: {digest, active, rows, ts}`；客户端据此决定是否重拉。
    心跳：`: ping`（15s，防反代/浏览器把空闲连接掐掉）。
    **不用** write_gate：GET 只读；也不占限流预算（限流只拦写方法）。
    """
    async def gen():
        last = None
        last_hb = 0.0
        yield ": connected\n\n"
        while True:
            if await request.is_disconnected():
                return
            rows = await asyncio.to_thread(stream_rows)
            digest = runs_digest(rows)
            now = time.monotonic()
            if digest != last:
                last = digest
                last_hb = now
                payload = {"digest": digest, "rows": len(rows),
                           "active": sum(1 for r in rows
                                         if (r.get("desired_state") or "") in
                                         ("running", "pending", "waiting")),
                           "ts": int(time.time())}
                yield "event: tasks\ndata: %s\n\n" % json.dumps(payload, ensure_ascii=False)
            elif now - last_hb >= TASK_STREAM_HB_S:
                last_hb = now
                yield ": ping\n\n"
            await asyncio.sleep(TASK_STREAM_TICK_S)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@router.get("/api/tasks/{run_id}/chain")
async def run_chain(run_id: str):
    """轮次链：往上游找 parent，往下游找 child，按 round 排序返回每一轮的汇总。

    用于「继续执行」：看到第 N 轮的 `stop_reason`（`max_rounds`/`same_failure`/`complete`）
    才知道下一步该点「续跑」还是「重拆」。链深度硬上限 10：环/脏数据不得把接口拖死。
    """
    seen, order = set(), []

    def _node(rid: str):
        r = db.query("SELECT * FROM task_runs WHERE run_id=?", (rid,))
        meta = dict(r[0]) if r else {"run_id": rid, "round": 1, "auto_rounds": 0,
                                     "parent_run_id": None, "child_run_id": None,
                                     "stop_reason": None, "max_rounds": None,
                                     "goal": None, "created_at": None}
        agg = db.query("SELECT COUNT(*) total,"
                       " SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) success,"
                       " SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failed,"
                       " SUM(CASE WHEN status='blocked' THEN 1 ELSE 0 END) blocked"
                       " FROM tasks WHERE run_id=?", (rid,))
        a = dict(agg[0]) if agg else {}
        meta.update({k: int(v or 0) for k, v in a.items()})
        return meta

    cur, guard = run_id, 0
    while cur and cur not in seen and guard < 10:
        seen.add(cur)
        node = _node(cur)
        order.append(node)
        cur = node.get("parent_run_id")
        guard += 1
    order.reverse()
    cur, guard = (order[-1].get("child_run_id") if order else None), 0
    while cur and cur not in seen and guard < 10:
        seen.add(cur)
        node = _node(cur)
        order.append(node)
        cur = node.get("child_run_id")
        guard += 1
    order.sort(key=lambda x: (x.get("round") or 1, x.get("created_at") or ""))
    return {"run_id": run_id, "chain": order, "rounds": len(order),
            "ceiling": _tiers.ROUNDS_CEILING}


# ── 2026-11-27：magpie 互调（成本回填 + 反查）──────────────────────────────
# 数据真源：magpie 的 usage.jsonl（账本）。hub 只读、只回填，不写 magpie。
# 计划与执行日志：docs/archive/MAGPIE-INTEROP-20261127.md / docs/archive/MAGPIE-INTEROP-LOG-20261127.md

@router.post("/api/tasks/{run_id}/cost-backfill")
async def cost_backfill_run(run_id: str):
    """把 magpie 账本里的真实成本回填到该 run 的 tasks。

    为什么不做成「run 结束自动回填」：账本写入与 hub 记账有秒级错位，
    自动回填会把「暂时还没落账」写成 `none`，此后不会重试。手动/定时回填可重跑。
    """
    import cost_backfill
    row = db.query("SELECT 1 FROM tasks WHERE run_id=? LIMIT 1", (run_id,))
    if not row:
        raise HTTPException(404, "run not found")
    out = cost_backfill.backfill_run(db, run_id)
    return out


@router.get("/api/tasks/costs")
async def task_costs(run_id: str = Query(default=""),
                     group_by: str = Query(default="run")):
    """任务成本反查：run / agent / model / provider 四个维度。

    只报**已回填**的成本；`cost_confidence` 原样带出（exact / approx），
    不把近似值当精确值展示。未回填的任务不计入分母，另报 `unmatched`。
    """
    import cost_backfill
    cost_backfill.ensure_schema(db)
    key = (group_by or "run").strip().lower()
    if key not in ("run", "agent", "model", "provider"):
        raise HTTPException(400, "group_by 只支持 run|agent|model|provider")
    model_expr = "COALESCE(NULLIF(t.model,''), NULLIF(t.model_planned,''), '')"
    if key == "run":
        sel = "t.run_id AS k"
    elif key == "agent":
        sel = "COALESCE(NULLIF(t.agent_id,''), '?') AS k"
    elif key == "model":
        sel = model_expr + " AS k"
    else:
        sel = ("CASE WHEN instr(" + model_expr + ", '/') > 0 THEN"
               " substr(" + model_expr + ", 1, instr(" + model_expr + ", '/') - 1)"
               " ELSE '?' END AS k")
    where = "WHERE t.cost_confidence IN ('exact','approx')"
    args = []
    if run_id:
        where += " AND t.run_id=?"
        args.append(run_id)
    rows = db.query(
        "SELECT " + sel + ", COUNT(*) n,"
        " SUM(COALESCE(t.credits,0)) credits,"
        " SUM(COALESCE(t.cost_usd,0)) cost_usd,"
        " SUM(CASE WHEN t.cost_confidence='exact' THEN 1 ELSE 0 END) exact_n,"
        " SUM(CASE WHEN t.cost_confidence='approx' THEN 1 ELSE 0 END) approx_n,"
        " SUM(COALESCE(t.spent_tokens,0)) tokens,"
        " CAST(AVG(t.ttft_ms) AS INTEGER) ttft_avg_ms,"
        " SUM(COALESCE(t.duration_ms,0)) ms"
        " FROM tasks t " + where + " GROUP BY k ORDER BY credits DESC, n DESC", tuple(args))
    unmatched = db.query(
        "SELECT COUNT(*) n FROM tasks t WHERE COALESCE(t.cost_confidence,'')=''"
        + (" AND t.run_id=?" if run_id else ""), tuple(args))[0]["n"]
    exact_total = sum(int(r["exact_n"] or 0) for r in rows)
    approx_total = sum(int(r["approx_n"] or 0) for r in rows)
    return {"ok": True, "group_by": key, "run_id": run_id or None,
            "rows": rows, "unmatched": int(unmatched or 0),
            "cost": {"exact": exact_total, "approx": approx_total,
                     "unmatched": int(unmatched or 0),
                     "ratios": _cost_confidence_ratios(exact_total, approx_total,
                                                       int(unmatched or 0))},
            "note": "credits 来自 magpie 账本；exact=时间窗内唯一同模型调用，approx=多条或后缀匹配"}


@router.get("/api/tasks/{run_id}")
async def get_run(run_id: str):
    rows = db.query("SELECT * FROM tasks WHERE run_id=? ORDER BY created_at, task_id", (run_id,))
    if not rows:
        raise HTTPException(404, "run not found")
    for r in rows:
        r["deps"] = json.loads(r["deps"] or "[]")
    return {"run_id": run_id, "goal": rows[0]["goal"], "tasks": rows,
            "run": _replan.run_meta(run_id),
            # 界面上「第 N/M 轮」用这个 M：run 落库值优先，存量 run 回落全局默认。
            "max_rounds": (_replan.run_meta(run_id).get("max_rounds")
                           or _tiers.MAX_ROUNDS),
            "rounds_ceiling": _tiers.ROUNDS_CEILING}


def _pick_synthesis(rows: list):
    """结论出口的唯一口径 —— 实现在 `run_summary.pick_synthesis`（run 归档与这里同源）。

    保留这个名字是为了既有单测/调用点不漂移；逻辑**不再**在本文件重复一份。
    """
    import run_summary as _rs
    return _rs.pick_synthesis(rows or [])


@router.get("/api/tasks/{run_id}/summary")
async def run_summary(run_id: str):
    """一条 run 的收尾口径：进度 / 三桶成功 / 成本三态 / 证据 / 失败桶。

    为什么单开：工作台要同时画「进度、谁成谁败、钱花在哪、有没有证据」。
    旧前端要 `/tasks/{id}` + `/stats` + `/costs` + `/events` 四次拼，口径还会漂。
    这里只做聚合，不新增事实源。
    """
    rows = db.query("SELECT * FROM tasks WHERE run_id=? ORDER BY created_at, task_id", (run_id,))
    if not rows:
        raise HTTPException(404, "run not found")
    counts = {}
    evidence = []
    failures = []
    credits = cost_usd = 0.0
    exact = approx = unmatched = 0
    flash_n = 0
    # 2026-12-17（B6/T-15 遗留）：旧实现按模型名含 "flash" 子串计数，改名模型就失真，
    # 且与「档位成员关系」口径相矛盾。改为按 tiercfg 的档位成员判定；读不到档位表
    # ⇒ 只认 tier='t1'（不编造比例）。
    try:
        import tiercfg as _tierlib
        _cheap_models = set(_tierlib.parse_tiers().get("t1") or [])
    except Exception:  # noqa: BLE001 — 档位表读不到：退回只认 tier
        _cheap_models = set()
    tok_exact = tok_est = tok_est_n = tok_unknown_n = 0
    # 2026-11-30：优先读**归档**（run 收敛时落库）；存量 run 首次访问时补写。
    try:
        _runner.ensure_run_columns()   # 老库没有 summary_* 列：先幂等补齐再读
    except Exception:  # noqa: BLE001 — 补列失败就让 ensure() 走现算
        pass
    _arch = _run_summary.ensure(run_id, rows)
    synth_id = _arch.get("summary_task_id") or ""
    synth_text = _arch.get("summary_text") or ""
    for r in rows:
        st = str(r.get("status") or "")
        counts[st] = counts.get(st, 0) + 1
        conf = str(r.get("cost_confidence") or "")
        if conf == "exact":
            exact += 1
        elif conf == "approx":
            approx += 1
        else:
            unmatched += 1
        try:
            credits += float(r.get("credits") or 0)
            cost_usd += float(r.get("cost_usd") or 0)
        except (TypeError, ValueError):
            pass
        m = str(r.get("model") or r.get("model_planned") or "")
        if str(r.get("tier") or "") == "t1" or (m and m in _cheap_models):
            flash_n += 1
        src = str(r.get("tokens_source") or "")
        if src == "unknown":
            tok_unknown_n += 1
        elif src == "estimated" or (not src and int(r.get("tokens_estimated") or 0) == 1):
            tok_est += int(r.get("spent_tokens") or 0)
            tok_est_n += 1
        else:
            tok_exact += int(r.get("spent_tokens") or 0)
        ev = {"task_id": r["task_id"], "status": st,
              "title": r.get("title") or "", "agent_id": r.get("agent_id") or "",
              "model": m, "deliverable": r.get("deliverable") or "",
              "accept": r.get("accept_json") or "",
              "verify_reason": r.get("verify_reason") or "",
              "accepted_by": r.get("accepted_by") or "",
              "accept_proof": r.get("accept_proof") or "",
              "cost_confidence": conf,
              "credits": r.get("credits"), "cost_usd": r.get("cost_usd"),
              "duration_ms": r.get("duration_ms"), "spent_tokens": r.get("spent_tokens"),
              "tokens_estimated": int(r.get("tokens_estimated") or 0),
              "tokens_source": src or ("estimated" if int(r.get("tokens_estimated") or 0) else "exact")}
        evidence.append(ev)
        if st in ("failed", "blocked"):
            failures.append({"task_id": r["task_id"], "status": st,
                             "error": (r.get("error") or r.get("verify_reason") or "")[:300]})
    ok = counts.get("success", 0)
    auto = sum(1 for r in rows if r.get("status") == "success"
               and (r.get("accepted_by") or "") == "auto")
    manual = sum(1 for r in rows if r.get("status") == "success"
                 and (r.get("accepted_by") or "") not in ("", "auto"))
    unattr = sum(1 for r in rows if r.get("status") == "success"
                 and (r.get("accepted_by") or "") == "")
    no_proof = sum(1 for r in rows if r.get("status") == "success"
                   and (r.get("accepted_by") or "") not in ("", "auto")
                   and not (r.get("accept_proof") or ""))
    total = len(rows)
    done = sum(counts.get(x, 0) for x in ("success", "failed", "blocked", "cancelled"))
    run = _replan.run_meta(run_id)
    spent_ms = sum(int(r.get("spent_ms") or 0) for r in rows)
    spent_tok = sum(int(r.get("spent_tokens") or 0) for r in rows)
    budget = None
    try:
        brows = db.query("SELECT budget_ms,budget_tokens FROM task_run_budgets"
                         " WHERE run_id=?", (run_id,))
        if brows:
            b = brows[0]
            budget = {"ms": b.get("budget_ms"), "tokens": b.get("budget_tokens")}
    except Exception:  # noqa: BLE001 —— 老库无预算表：按未设预算返回
        budget = None
    spent = {"ms": spent_ms, "tokens": spent_tok,
             "tokens_ratio": (round(spent_tok / budget["tokens"], 3)
                              if budget and budget.get("tokens") else None),
             "ms_ratio": (round(spent_ms / budget["ms"], 3)
                          if budget and budget.get("ms") else None)}
    # 2026-12-17（B6）：run 级状态与墙钟。`_RUN_AGG_SQL` / `_RUN_STATE_SQL` 是唯一定义处，
    # 这里复用它们算单条，不再在 Python 里写第二套判据。
    state, wall_ms = None, None
    try:
        srow = db.query("WITH a AS (%s) SELECT %s state,a.created_at,a.finished_at"
                        " FROM a WHERE a.run_id=?" % (_RUN_AGG_SQL, _RUN_STATE_SQL),
                        (run_id,))
        if srow:
            state = srow[0]["state"]
            from datetime import datetime as _dt, timezone as _tz
            try:
                c0 = _dt.fromisoformat(str(srow[0]["created_at"]))
                c1 = (_dt.fromisoformat(str(srow[0]["finished_at"]))
                      if srow[0]["finished_at"] else _dt.now(_tz.utc))
                wall_ms = int((c1 - c0).total_seconds() * 1000)
            except (TypeError, ValueError):
                wall_ms = None
    except Exception:  # noqa: BLE001 — 聚合失败不得带倒摘要
        pass
    return {"ok": True, "run_id": run_id, "goal": rows[0].get("goal"),
            "budget": budget, "spent": spent,
            "state": state, "wall_ms": wall_ms, "active_ms": spent_ms,
            "active_basis": "sum(tasks.spent_ms)，含重试与并行，可大于墙钟",
            "run": run, "total": total,
            "counts": counts,
            "progress": {"done": done, "total": total,
                         "ratio": round(done / total, 3) if total else None},
            "success": {"n": ok, "auto": auto, "manual": manual, "unattributed": unattr,
                        "manual_no_proof": no_proof},
            "cost": {"credits": round(credits, 4), "usd": round(cost_usd, 4),
                     "exact": exact, "approx": approx, "unmatched": unmatched,
                     "ratios": _cost_confidence_ratios(exact, approx, unmatched)},
            "tokens": {"total": tok_exact + tok_est, "exact": tok_exact,
                       "estimated": tok_est, "estimated_tasks": tok_est_n,
                       "unknown_tasks": tok_unknown_n, "tasks": total},
            "flash": {"observed": flash_n, "total": total,
                      "ratio": round(flash_n / total, 3) if total else None},
            "failures": failures, "evidence": evidence,
            "synthesize_task_id": synth_id, "summary_text": synth_text,
            "summary_kind": _arch.get("summary_kind") or "",
            "summary_at": _arch.get("summary_at") or "",
            "max_rounds": (run.get("max_rounds") or _tiers.MAX_ROUNDS),
            "rounds_ceiling": _tiers.ROUNDS_CEILING}


@router.post("/api/tasks/{run_id}/start")
async def start_run(run_id: str):
    n = db.query("SELECT COUNT(*) c FROM tasks WHERE run_id=?", (run_id,))[0]["c"]
    if not n:
        raise HTTPException(404, "run not found")
    _runner._start_runner(run_id)
    _runner._set_desired(run_id, "running")
    return {"run_id": run_id, "status": "scheduled"}


@router.post("/api/tasks/{run_id}/retry")
async def retry_run(run_id: str, body: RetryIn):
    """把失败/阻塞的任务拉回待执行队列。

    2026-11-28（用户令）：`reassign=true` 时**换 agent / 换模型**再入队 ——
    「之前失败了，肯定是 agent 或者模型有问题」。换了谁、为什么换，逐条写进
    `tier_reason` 与 `escalated_from_*`，页面上看得见；无路可换时如实写原因，
    绝不假装换过（`no_reassign_path`）。
    """
    sql_where = ("run_id=? AND task_id=?" if body.task_id
                 else "run_id=? AND status IN ('failed','blocked')")
    args = (run_id, body.task_id) if body.task_id else (run_id,)
    # 存量 run 可能还没补 `dispatch_seq` 列（它在新版本首次派发时才 ALTER）——
    # 不在这里补，人工重跑会在 UPDATE 上直接炸 no such column。幂等且内存缓存。
    try:
        _runner.ensure_task_columns()
    except Exception:  # noqa: BLE001 — 补列失败交给后续 UPDATE 报错，不静默改行为
        pass
    rows = db.query("SELECT * FROM tasks WHERE " + sql_where, args)
    reassigned = []
    for row in rows:
        now = _tiers._now()
        if not body.reassign:
            _runner.recover_task_status(
                run_id, row["task_id"], "pending", why="retry_run",
                kind="manual_retry",
                sets=[("error=NULL", ()),
                      ("dispatch_seq=COALESCE(dispatch_seq,0)+1", ()),
                      ("updated_at=?", (now,))])
            continue
        nxt = _tiers.reassign_for_retry(row)
        # 执行者读的是 model_planned（tasks_runner:360 `exec_model = row.get("model_planned")
        # or row.get("model_choice")`），不是 model —— model 是**回包观测值**。
        # 写错列的话「换了模型」只写在展示列上、派发仍用旧模型（第一版就这么错过）。
        _runner.recover_task_status(
            run_id, row["task_id"], "pending", why="retry_run:reassign",
            kind="manual_retry",
            sets=[("error=NULL", ()), ("updated_at=?", (now,)),
                  ("agent_id=?", (nxt["agent_id"],)),
                  ("model_planned=?", ((nxt["model"] or None),)),
                  ("model=NULL", ()), ("model_sent=NULL", ()),
                  ("tier=?", (nxt.get("tier"),)),
                  ("tier_reason=?", (("retry_reassign:%s" % (nxt.get("reason") or ""))[:120],)),
                  ("attempts=?", (nxt["attempts"],)),
                  ("models_tried=?", (json.dumps(nxt["models_tried"], ensure_ascii=False),)),
                  ("dispatch_seq=COALESCE(dispatch_seq,0)+1", ()),
                  ("escalated_from_agent=?", ((row.get("escalated_from_agent") or row.get("agent_id") or "")[:64],)),
                  ("escalated_from_model=?", ((row.get("escalated_from_model") or row.get("model") or "")[:120],))])
        reassigned.append({"task_id": row["task_id"],
                           "from_agent": nxt["from_agent"], "to_agent": nxt["agent_id"],
                           "from_model": nxt["from_model"], "to_model": nxt["model"],
                           "changed": nxt["changed"], "reason": nxt["reason"]})
    _runner._start_runner(run_id)
    _runner._set_desired(run_id, "running")
    return {"run_id": run_id, "status": "retry-scheduled",
            "reassign": bool(body.reassign), "tasks": reassigned}


@router.post("/api/tasks/{run_id}/accept")
async def accept_run(run_id: str, body: AcceptIn = AcceptIn()):
    """P1-4：接受已提交的产物（`submitted` → `success`）。

    **只有 `submitted` 接受**：重复接受是 no-op（不篡改已 success 的行，
    也不把 failed/running 洗成成功）。接受后重启 runner，让下游就绪。

    P0（2026-11-28）：人工接受必须带 `proof`（产物指针）。缺证据 ⇒ 400，不落库。
    理由：11-28 实测 9 条「成功」是绕系统直接写库的 `manual: 主会话完成`，
    产物无指针却计入 success ⇒ 成功率假绿。举证是结项的前置，不是可选注解。
    """
    now = _tiers._now()
    who = (body.by or "user")[:64]
    proof = (body.proof or "").strip()
    # 2026-12-17（协同 A4）：`by` 是**请求体**字段 ⇒ 调用方可以自报 "auto" 绕过举证。
    # auto 是系统自动验收的保留词（只由 runner 写），不得从 API 入口注入；
    # 人工接受一律举证。这是 11-28 「9 条无指针 success」的直接入口。
    if who.strip().lower() == "auto":
        raise HTTPException(400, "by=auto 仅限系统内部自动验收；人工接受请提供 by 与 proof")
    if not proof:
        raise HTTPException(400, "人工接受必须提供 proof（产物指针：文件路径 / URL / 台账条目）；"
                                 "没有产物指针的结项不计入 success")
    sql = "SELECT task_id FROM tasks WHERE run_id=? AND status='submitted'"
    args = [run_id]
    if body.task_id:
        sql += " AND task_id=?"
        args.append(body.task_id)
    rows = db.query(sql, tuple(args))
    n = 0
    for r in rows:
        n += _runner.set_task_status(
            run_id, r["task_id"], "success", why="accept_run",
            sets=[("accepted_at=?", (now,)), ("accepted_by=?", (who,)),
                  ("accept_proof=?", (proof or None,)),
                  ("finished_at=?", (now,)), ("updated_at=?", (now,))],
            where_extra=("status='submitted'", ()))
    if not n:
        raise HTTPException(404, "no submitted task to accept")
    _runner._start_runner(run_id)
    _runner._set_desired(run_id, "running")
    return {"run_id": run_id, "accepted": n, "by": who}


@router.post("/api/tasks/{run_id}/reject")
async def reject_run(run_id: str, body: RejectIn = RejectIn()):
    """P1-4：驳回已提交的产物（`submitted` → `failed`）。

    驳回后下游按「上游失败」阻塞（`_execute_run` 的既有判据），而不是默默带着
    不合格产物继续跑。"""
    now = _tiers._now()
    why = ("驳回: " + (body.reason or "未说明"))[:500]
    sql = "SELECT task_id FROM tasks WHERE run_id=? AND status='submitted'"
    args = [run_id]
    if body.task_id:
        sql += " AND task_id=?"
        args.append(body.task_id)
    rows = db.query(sql, tuple(args))
    n = 0
    for r in rows:
        n += _runner.set_task_status(
            run_id, r["task_id"], "failed", why="reject_run",
            sets=[("error=?", (why,)), ("finished_at=?", (now,)),
                  ("updated_at=?", (now,))],
            where_extra=("status='submitted'", ()))
    if not n:
        raise HTTPException(404, "no submitted task to reject")
    _runner._start_runner(run_id)
    _runner._set_desired(run_id, "running")
    return {"run_id": run_id, "rejected": n}


def requeue_waiting(run_id: str) -> int:
    """等待态（waiting_*/paused）→ pending，返回改动行数（P0-3）。

    等待态让出了执行资源，run 已挂起；恢复必须**显式**把任务重新排队，
    再重启 runner（由调用方 `_start_runner`）。
    §7-②：人工唤醒**也计数**（`wake_count+1`）并清掉旧期限 —— 否则可被无限人工续命，
    「有界」就名存实亡。
    """
    now = _tiers._now()
    try:
        _runner.ensure_task_columns()
    except Exception:  # noqa: BLE001 — 同上：补列失败不静默改行为
        pass
    ph = ",".join("?" * len(_tiers.PARKED_STATUSES))
    rows = db.query(
        "SELECT task_id,status FROM tasks WHERE run_id=? AND status IN (%s)" % ph,
        (run_id, *_tiers.PARKED_STATUSES))
    n = 0
    for r in rows:
        n += _runner.set_task_status(
            run_id, r["task_id"], "pending", why="requeue_waiting",
            sets=[("error=NULL", ()), ("wait_until=NULL", ()),
                  ("wake_count=COALESCE(wake_count,0)+1", ()),
                  ("dispatch_seq=COALESCE(dispatch_seq,0)+1", ()),
                  ("updated_at=?", (now,))],
            where_extra=("status=?", (r["status"],)))
    return n


@router.post("/api/tasks/{run_id}/resume")
async def resume_run(run_id: str):
    """等待态 → pending 并重启 runner（人在外部输入/批准后调）。"""
    n = requeue_waiting(run_id)
    if not n:
        raise HTTPException(404, "no waiting task for run")
    _runner._start_runner(run_id)
    _runner._set_desired(run_id, "running")
    return {"run_id": run_id, "status": "resumed", "requeued": n}


@router.post("/api/tasks/{run_id}/pause")
async def pause_run(run_id: str):
    """把可停的任务（pending / 等待态）置 paused。**不动正在执行的任务**。"""
    now = _tiers._now()
    rows = db.query(
        "SELECT task_id,status FROM tasks WHERE run_id=? "
        "AND status IN ('pending','waiting_input','waiting_approval')", (run_id,))
    n = 0
    for r in rows:
        n += _runner.set_task_status(
            run_id, r["task_id"], "paused", why="pause_run",
            sets=[("updated_at=?", (now,))],
            where_extra=("status=?", (r["status"],)))
    if not n:
        raise HTTPException(404, "no pausable task for run")
    _runner._set_desired(run_id, "paused")
    return {"run_id": run_id, "status": "paused", "paused": n}


@router.post("/api/tasks/{run_id}/cancel")
async def cancel_run(run_id: str, body: ControlIn = ControlIn()):
    """取消整条 run：停 runner + 精确清理进程组 + 非终态任务→cancelled（终态）。

    T2-06：先异步取消并 await runner 收尾（超时兜底），再按 `task-<run_id>-` 前缀
    精确清掉遗留子进程（SIGTERM→SIGKILL，绝不按命令行名称杀）；`cancel_reason`
    落库、`task_exec/cancelled` 事件留证。
    """
    reason = (body.reason or "").strip() or "user_cancel"
    t = _runner._runners.get(run_id)
    if t is not None:
        t.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(t, return_exceptions=True), timeout=15)
        except Exception:  # noqa: BLE001 — 收尾超时也必须继续清进程与落状态
            pass
        _runner._runners.pop(run_id, None)
    try:
        await _runner._cli_agent.terminate_tag(prefix="task-%s-" % run_id, grace_s=1.0)
    except Exception:  # noqa: BLE001 — 进程清理失败不阻断状态落盘
        pass
    try:
        _runner.ensure_task_columns()
    except Exception:  # noqa: BLE001
        pass
    now = _tiers._now()
    rows = db.query(
        "SELECT task_id FROM tasks WHERE run_id=? "
        "AND status NOT IN ('success','failed','blocked','cancelled')", (run_id,))
    n = 0
    for r in rows:
        n += _runner.set_task_status(
            run_id, r["task_id"], "cancelled", why="cancel_run",
            sets=[("cancel_reason=?", (reason,)),
                  ("finished_at=?", (now,)), ("updated_at=?", (now,))],
            where_extra=("status NOT IN ('success','failed','blocked','cancelled')", ()))
    if not n:
        raise HTTPException(404, "no cancellable task for run")
    _runner._set_desired(run_id, "cancelled")
    try:
        db.log_profile_event("task_exec", "cancel_run", "cancelled", 0,
                             trace_id=run_id,
                             detail={"reason": reason, "scope": "run",
                                     "cancelled": n})
    except Exception:  # noqa: BLE001 — 留证失败不影响取消结果
        pass
    return {"run_id": run_id, "status": "cancelled", "cancelled": n,
            "reason": reason}


@router.post("/api/tasks/{run_id}/tasks/{task_id}/cancel")
async def cancel_task(run_id: str, task_id: str, body: ControlIn = ControlIn()):
    """T2-06：取消单个任务（非终态→cancelled），只清该任务的精确进程组。"""
    reason = (body.reason or "").strip() or "user_cancel"
    rows = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                    (run_id, task_id))
    if not rows:
        raise HTTPException(404, "task not found")
    cur = rows[0]["status"]
    if cur in _tiers.TERMINAL_STATUSES:
        raise HTTPException(409, "task already terminal: %s" % cur)
    try:
        await _runner.cancel_active_task(run_id, task_id, reason=reason)
    except Exception:  # noqa: BLE001
        pass
    try:
        await _runner._cli_agent.terminate_tag(
            tag="task-%s-%s" % (run_id, task_id), grace_s=1.0)
    except Exception:  # noqa: BLE001 — 进程清理失败不阻断状态落盘
        pass
    try:
        _runner.ensure_task_columns()
    except Exception:  # noqa: BLE001
        pass
    now = _tiers._now()
    try:
        n = _runner.set_task_status(
            run_id, task_id, "cancelled", why="cancel_task",
            sets=[("cancel_reason=?", (reason,)),
                  ("finished_at=?", (now,)), ("updated_at=?", (now,))],
            where_extra=("status=?", (cur,)))
    except ValueError as e:
        raise HTTPException(409, str(e))
    if not n:
        raise HTTPException(409, "task status changed: %s" % cur)
    try:
        db.log_profile_event("task_exec", "cancel_task", "cancelled", 0,
                             trace_id=run_id,
                             detail={"task": task_id, "reason": reason,
                                     "scope": "task"})
    except Exception:  # noqa: BLE001
        pass
    return {"run_id": run_id, "task_id": task_id, "status": "cancelled",
            "reason": reason}


_PAUSABLE_STATUSES = ("running", "pending", "waiting_input", "waiting_approval")


@router.post("/api/tasks/{run_id}/tasks/{task_id}/pause")
async def pause_task(run_id: str, task_id: str, body: ControlIn = ControlIn()):
    """T2-06：暂停单个任务（running/pending/等待态→paused），运行中先清其进程组。"""
    reason = (body.reason or "").strip() or "user_pause"
    rows = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                    (run_id, task_id))
    if not rows:
        raise HTTPException(404, "task not found")
    cur = rows[0]["status"]
    if cur not in _PAUSABLE_STATUSES:
        raise HTTPException(409, "task not pausable: %s" % cur)
    if cur == "running":
        try:
            await _runner.cancel_active_task(run_id, task_id, reason=reason)
        except Exception:  # noqa: BLE001
            pass
        try:
            await _runner._cli_agent.terminate_tag(
                tag="task-%s-%s" % (run_id, task_id), grace_s=1.0)
        except Exception:  # noqa: BLE001
            pass
    try:
        _runner.ensure_task_columns()
    except Exception:  # noqa: BLE001
        pass
    now = _tiers._now()
    try:
        n = _runner.set_task_status(
            run_id, task_id, "paused", why="pause_task",
            sets=[("pause_reason=?", (reason,)), ("updated_at=?", (now,))],
            where_extra=("status=?", (cur,)))
    except ValueError as e:
        raise HTTPException(409, str(e))
    if not n:
        raise HTTPException(409, "task status changed: %s" % cur)
    try:
        db.log_profile_event("task_exec", "pause_task", "paused", 0,
                             trace_id=run_id,
                             detail={"task": task_id, "reason": reason,
                                     "scope": "task"})
    except Exception:  # noqa: BLE001
        pass
    return {"run_id": run_id, "task_id": task_id, "status": "paused",
            "reason": reason}


@router.post("/api/tasks/{run_id}/tasks/{task_id}/resume")
async def resume_task(run_id: str, task_id: str):
    """T2-06：恢复单个已暂停任务（paused→pending），清原因并入队重新调度。"""
    rows = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                    (run_id, task_id))
    if not rows:
        raise HTTPException(404, "task not found")
    if rows[0]["status"] != "paused":
        raise HTTPException(409, "task not paused: %s" % rows[0]["status"])
    try:
        _runner.ensure_task_columns()
    except Exception:  # noqa: BLE001
        pass
    now = _tiers._now()
    try:
        n = _runner.set_task_status(
            run_id, task_id, "pending", why="resume_task",
            sets=[("error=NULL", ()), ("wait_until=NULL", ()),
                  ("cancel_reason=NULL", ()), ("pause_reason=NULL", ()),
                  ("wake_count=COALESCE(wake_count,0)+1", ()),
                  ("dispatch_seq=COALESCE(dispatch_seq,0)+1", ()),
                  ("updated_at=?", (now,))],
            where_extra=("status='paused'", ()))
    except ValueError as e:
        raise HTTPException(409, str(e))
    if not n:
        raise HTTPException(409, "task status changed: paused")
    _runner._start_runner(run_id)
    _runner._set_desired(run_id, "running")
    try:
        db.log_profile_event("task_exec", "resume_task", "resumed", 0,
                             trace_id=run_id,
                             detail={"task": task_id, "scope": "task"})
    except Exception:  # noqa: BLE001
        pass
    return {"run_id": run_id, "task_id": task_id, "status": "resumed"}


@router.get("/api/tasks/{run_id}/receipts")
async def list_run_receipts(run_id: str, state: Optional[str] = None,
                            limit: int = Query(default=200, ge=1, le=1000)):
    """T2-04：本 run 的命令幂等回执列表（可按 state 过滤），附重复命中计数。"""
    if state and state not in _runner.RECEIPT_STATES:
        raise HTTPException(400, "unknown receipt state: %s" % state)
    sql = "SELECT * FROM command_receipts WHERE run_id=?"
    params = [run_id]
    if state:
        sql += " AND COALESCE(state,'dispatched')=?"
        params.append(state)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    rows = db.query(sql, tuple(params))
    dups = db.query(
        "SELECT command_id, COUNT(*) AS n FROM command_receipt_duplicates"
        " WHERE run_id=? GROUP BY command_id", (run_id,))
    dup_map = {r["command_id"]: int(r.get("n") or 0) for r in dups}
    for r in rows:
        r["duplicates"] = dup_map.get(r.get("command_id"), 0)
    return {"run_id": run_id, "receipts": rows}


@router.post("/api/tasks/{run_id}/receipts/manual-check")
async def manual_check_run_receipt(run_id: str, body: ReceiptCheckIn):
    """T2-04：人工核对 unknown 回执（必须给核对人与证据 note）。"""
    row = _runner.receipt_get(body.command_id)
    if not row or str(row.get("run_id") or "") != run_id:
        raise HTTPException(404, "receipt not found for run")
    by = body.by.strip()
    note = body.note.strip()
    if body.decision not in _runner.RECEIPT_TERMINAL_STATES:
        raise HTTPException(400, "decision must be completed or failed")
    if not by or not note:
        raise HTTPException(400, "人工核对必须同时给 by 与 note")
    try:
        updated = _runner.manual_check_receipt(body.command_id, body.decision, by, note)
    except KeyError:
        raise HTTPException(404, "receipt not found for run")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"status": "checked", "command_id": body.command_id,
            "receipt": updated, "succeeded": _runner.receipt_succeeded(body.command_id)}


@router.delete("/api/tasks/{run_id}")
async def delete_run(run_id: str):
    if run_id in _runner._runners:
        _runner._runners[run_id].cancel()
        _runner._runners.pop(run_id)
    n = db.execute("DELETE FROM tasks WHERE run_id=?", (run_id,))
    if not n:
        raise HTTPException(404, "run not found")
    return {"status": "deleted", "run_id": run_id}


