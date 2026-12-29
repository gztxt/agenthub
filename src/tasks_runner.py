"""任务执行器：调度循环、单任务执行、验证与结算、僵死兜底。

搬运自 `tasks.py`（PT-20261031-02 片3 文件级第二刀），**不改任何行为**。
本层是整个任务链的**最底层**（只依赖 `tasks_tiers`）：`_start_runner` 是所有
「拉起一条 run」的唯一入口，dag/replan/tasks 都指向这里，所以它不能反过来 import 它们。
唯一的例外是 `_execute_run` 收敛后要接下一轮（`_maybe_replan` 在 `tasks_replan`）——
那里用**函数内延迟导入**，否则 import 期就成环。
"""
import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import signal
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import adapters.cli_agent as _cli_agent


import db
import verifier

import tasks_tiers as _tiers
import dispatch_artifacts as _dart
import task_scheduler
import resilience

log = logging.getLogger(__name__)

# ── 拆分阶段1：叶子簇抽出（只搬运不改行为）──────────────────────────
# 快照→tasks_snapshot、回执→tasks_receipt；核心调用走模块属性
# （_snap.X / _rcpt.X）钉唯一 patch 点；下列 re-export 保外部/测试
# tasks_runner.X 兼容。值常量 RECEIPT_* 随迁，赋值 patch 须改指新模块。
import tasks_receipt as _rcpt
import tasks_snapshot as _snap
from tasks_receipt import (  # noqa: F401
    RECEIPT_BUSY_RETRY_DELAYS_S, RECEIPT_MANUAL_CHECK_FROM, RECEIPT_STATES,
    RECEIPT_TERMINAL_STATES, RECEIPT_TRANSITIONS, _command_id_for,
    _receipt_best_effort, _receipt_error_is_busy, _receipt_finish_for_task,
    claim_command, manual_check_receipt, receipt_duplicates, receipt_get,
    receipt_state, receipt_succeeded, set_receipt_state,
)
from tasks_snapshot import (  # noqa: F401
    _begin_file_snapshot, _finish_file_snapshot, _prune_file_snapshots,
    _restore_existing_snapshot, _snapshot_log,
)
# ── 拆分阶段2：地基抽出（只搬运不改行为）────────────────────────────
# 状态机/schema→tasks_state、租约→tasks_lease；核心调用走模块属性
# （_state.X / _lease.X）钉唯一 patch 点；下列 re-export 保外部/测试
# tasks_runner.X 兼容。值常量 TASK_LEASE_*/RECOVERY_NOTE 随迁，赋值
# patch 须改指新模块（门面赋值不传导）；_columns_ready/_RUN_COLS_READY
# 为同一 set 对象 re-export，禁止 rebinding（原地 clear/add 才互通）。
import tasks_lease as _lease
import tasks_state as _state
from tasks_lease import (  # noqa: F401
    TASK_LEASE_RECLAIM_LIMIT, TASK_LEASE_TTL_S, _lease_now,
    _new_lease_owner, claim_task, reclaim_expired_leases, release_lease,
    renew_lease,
)
from tasks_state import (  # noqa: F401
    RECOVERY_NOTE, _RUN_COLS_READY, _TASK_COLUMNS_EXTRA, _columns_ready,
    _set_desired, ensure_run_columns, ensure_task_columns,
    recover_task_status, set_task_status,
)
# ── 拆分阶段3：探针/配额抽出（只搬运不改行为）──────────────────────
# 心跳→tasks_heartbeat、配额/provider/档位超时→tasks_gate；核心调用走
# 模块属性（_hb.X / _gate.X）钉唯一 patch 点；下列 re-export 保外部/测试
# tasks_runner.X 兼容。值常量 HEARTBEAT_STALL_S/TOKENS_PER_CHAR 随迁，
# 赋值 patch 须改指新模块（门面赋值不传导）；_agent_gates 为同一 dict
# 对象 re-export，禁止 rebinding（原地 clear 才互通）。
import tasks_gate as _gate
import tasks_heartbeat as _hb
from tasks_gate import (  # noqa: F401
    TOKENS_PER_CHAR, _agent_gate, _agent_gates, _estimate_tokens,
    _exec_timeout_s, _first_usable_of, _fix_retry_columns, _iso_provider_remaining,
    _iso_record, _model_provider, _prev_tier_of, _provider_wait_budget_s,
    _tiercfg_mod, _timeout_s_for, _wait_provider_clear,
)
from tasks_heartbeat import (  # noqa: F401
    HEARTBEAT_STALL_S, _proc_cpu_ticks, _proc_io_bytes, heartbeat_is_stalled,
)
# ── 拆分阶段4：结算抽出（只搬运不改行为）──────────────────────────
# attempt/成本回填→tasks_attempt、结算/验收→tasks_settle（_artifact_cwd
# 唯一调用方在结算簇，随迁）；核心调用走模块属性（_att.X / _settle.X）
# 钉唯一 patch 点；下列 re-export 保外部/测试 tasks_runner.X 兼容
# （tasks.py from-import _settle_self_failure/_verify_and_settle 靠此）。
# _cost_scheduled 为同一 set 对象 re-export，禁止 rebinding；
# 赋值 patch 须改指新模块（门面赋值不传导）。
import tasks_attempt as _att
import tasks_settle as _settle
from tasks_attempt import (  # noqa: F401
    _COST_AUTOFILL, _attempt_exec_summary, _attempt_finish, _attempt_refs,
    _attempt_start, _cost_autofill_enabled, _cost_scheduled,
    _external_run_id, _schedule_cost_backfill, _sync_attempt_event,
)
from tasks_settle import (  # noqa: F401
    _artifact_cwd, _check_accept, _settle_self_failure, _verify_and_settle,
)
# ── 拆分阶段5：派发准备抽出（只搬运不改行为）────────────────────────
# chat 适配/prompt/执行目标/检索注入/调度决策→tasks_dispatch
# （_artifact_cwd 已于阶段4 随结算迁 tasks_settle）；核心调用走模块属性
# （_disp.X）钉唯一 patch 点；下列 re-export 保外部/测试 tasks_runner.X
# 兼容（tasks.py from-import 六符号靠此）。赋值 patch 须改指新模块
# （门面赋值不传导），db 绑定同理。
import tasks_dispatch as _disp
from tasks_dispatch import (  # noqa: F401
    _accepts_kwarg, _apply_schedule, _attach_retrieval, _call_chat,
    _chat_arity, _prepare_prompt, _resolve_exec_target, _third_param_name,
)
# ── 拆分阶段6：清扫/恢复抽出（只搬运不改行为）──────────────────────
# 等待唤醒/续跑判定/截止/启动恢复/周期收尸→tasks_recovery，孤儿进程
# 清扫→tasks_orphan；sweep_stale_tasks 为编排胶水留门面，核心调用走
# 模块属性（_rec.X / _orphan.X）钉唯一 patch 点；下列 re-export 保
# 外部/测试 tasks_runner.X 兼容（tasks.py from-import sweep_stale_tasks/
# resume_expired_waits/_runners 靠此）。_runners 为同一 dict 对象
# re-export，禁止 rebinding；_start_runner 本体留门面并注入
# tasks_recovery（恢复路径 patch 改指该模块，门面赋值不传导）；
# ORPHAN_SWEEP_LIMIT/_PROFILE_MATCH_CACHE 随孤儿簇迁，同理。
import tasks_orphan as _orphan
import tasks_recovery as _rec
from tasks_orphan import (  # noqa: F401
    ORPHAN_SWEEP_LIMIT, _KILLABLE_PROFILE_KINDS, _PROFILE_MATCH_CACHE,
    _killable_profile_id, _parse_tag_owner, _read_proc_identity,
    _tag_belongs_to_run, _term_pid, sweep_orphan_processes,
)
from tasks_recovery import (  # noqa: F401
    _arm_deadline, _enforce_run_deadlines, _fail_open_run,
    _run_deadline_passed, _runners, backfill_token_sources,
    recover_interrupted_tasks, resume_expired_waits, runs_needing_runner,
)

#: T2-06：在跑的单任务句柄 `(run_id, task_id) -> asyncio.Task`。
#: 供单任务取消/暂停精确定位（不取消整个 runner），由 _run_task 的 guarded 清理。
_ACTIVE_TASKS: Dict[Tuple[str, str], asyncio.Task] = {}


def active_task(run_id: str, task_id: str) -> Optional[asyncio.Task]:
    t = _ACTIVE_TASKS.get((run_id, task_id))
    if t is None or t.done():
        return None
    return t


def _register_active(run_id: str, task_id: str, task: asyncio.Task) -> None:
    _ACTIVE_TASKS[(run_id, task_id)] = task


def _unregister_active(run_id: str, task_id: str, task=None) -> None:
    cur = _ACTIVE_TASKS.get((run_id, task_id))
    if cur is not None and (task is None or cur is task):
        _ACTIVE_TASKS.pop((run_id, task_id), None)


async def cancel_active_task(run_id: str, task_id: str, reason: str = "",
                             wal: float = 5.0) -> bool:
    """取消单个在跑任务并等其收尾（含子进程组 SIGTERM→SIGKILL）。返回是否取消到。"""
    t = active_task(run_id, task_id)
    if t is None:
        return False
    try:
        setattr(t, "_cancel_reason", reason or "cancel_task")
    except Exception:  # noqa: BLE001
        pass
    t.cancel()
    try:
        await asyncio.wait_for(asyncio.gather(t, return_exceptions=True), timeout=wal)
    except Exception:  # noqa: BLE001 — 等待超时仍继续清进程组
        pass
    _unregister_active(run_id, task_id, t)
    return True


def _start_runner(run_id: str):
    _state._set_desired(run_id, "running")
    _rec._arm_deadline(run_id)
    old = _runners.get(run_id)
    if old and not old.done():
        return  # 已在跑
    t = asyncio.create_task(_execute_run(run_id))
    _runners[run_id] = t
    t.add_done_callback(lambda _f: _runners.pop(run_id, None))


# 阶段6：恢复簇（resume/recover）在 tasks_recovery 内按同名全局解析
# 拉起入口，门面在此注入本体；patch 该路径须改指 tasks_recovery。
_rec._start_runner = _start_runner


async def _run_task(run_id: str, row: dict):
    # 观测三列在 `_execute_run` 入口补过一次；直调 `_run_task` 的路径（L0 用例、恢复）
    # 没有那一步，这里再幂等补一次（已补过 ⇒ 只读一次 PRAGMA，代价可忽略）。
    try:
        _state.ensure_task_columns()
    except Exception:  # noqa: BLE001
        pass
    # 生产派发路径已由 `_execute_run` 置 running；直调 `_run_task`（恢复/L0 用例）
    # 若仍是 pending，先在统一入口补 pending→running，避免后续 verifying 成为非法迁移。
    _cur = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                    (run_id, row["task_id"]))
    if _cur and _cur[0].get("status") == "pending":
        _state.set_task_status(run_id, row["task_id"], "running", why="run_task:direct_entry",
                        sets=[("started_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
    chat_fn = _tiers._ctx.get("chat_fn")
    if not chat_fn:
        _state.set_task_status(run_id, row["task_id"], "failed", why="run_task:no_chat_fn",
                        sets=[("error=?", ("chat 引擎未就绪",)),
                              ("updated_at=?", (_tiers._now(),))])
        return
    # T3-04：直调入口（L0/恢复）也要做调度；已有 attempts 的重试沿用原执行者。
    if int(row.get("attempts") or 0) == 0 and not row.get("_schedule_done"):
        if not _disp._apply_schedule(run_id, row):
            return
    prompt = await _disp._prepare_prompt(run_id, row)
    if row.get("recovery_note"):
        # 单次使用：拼进 prompt 即失效，避免自动重试时重复同一段提示（会稀释成噪音）。
        # 再崩也不会丢：下一次启动按 status='running' 重新生成注记，不依赖这个旧值。
        db.execute("UPDATE tasks SET recovery_note=NULL,updated_at=?"
                   " WHERE run_id=? AND task_id=?",
                   (_tiers._now(), run_id, row["task_id"]))
        row["recovery_note"] = None
    attempts_done = int(row.get("attempts") or 0)
    exec_agent, exec_model = _disp._resolve_exec_target(run_id, row, attempts_done)
    prompt = await _disp._attach_retrieval(run_id, row, prompt, exec_agent)
    # 缺陷1：本任务的超时按**它自己的档位**取（A 未落地时回落 TASK_TIMEOUT_S）。
    _tout = _gate._exec_timeout_s(row.get("tier"), row.get("max_minutes"))
    # ── P1 命令幂等闸（借鉴 t3code 重放回执，只借逻辑不抄代码；实现见文件末尾
    #    「命令幂等回执」段）──
    # 全链路唯一对外派发点是下面的 `_call_chat`：它调 chat_fn，而 chat_fn 才是
    # 起 agent 子进程 / 发 LLM 请求 / 触发 git push 等外部动作的源头。claim 放在
    # 紧邻它、且唯一的位置：同一 (run,task,attempt) 在「服务重启 → 恢复重放」时
    # 会命中首次回执 ⇒ 跳过，不再产生第二次外部动作。
    _cmd_id = _rcpt._command_id_for(run_id, row)
    is_new, _receipt = _rcpt.claim_command(_cmd_id, run_id, "dispatch_chat")
    if not is_new:
        # 两种「不派发」共用既有终态语义（status='failed' + error，不发明新状态）：
        # ① 回执命中（重放）= 上一生命周期已派发过，不重发；
        # ② 回执面 degraded（不可用 fail-closed）= 无法证明没派发过，不派发，
        #    error 以 needs_manual_check 开头，人工核对回执面后决定是否重跑。
        # 两者都不静默假装成功、也不静默挂死。
        if (_receipt or {}).get("degraded"):
            _err = ("needs_manual_check: 幂等回执不可用（%s），已跳过本次派发以避免"
                    "重复对外动作，请人工核对回执面后决定是否重跑"
                    % str(_receipt.get("error") or _receipt.get("reason")
                          or "unknown")[:400])
        else:
            # T2-04：按回执状态区分重放。非终态（派发前/派发中/已回包未结算）
            # 说明上次生命周期没把结果落定 ⇒ 提升为 unknown（崩溃未知永不记成功）；
            # 其余终态原样报告并跳过。重复命中已在 claim_command 内留证。
            _rstate = str((_receipt or {}).get("state") or "dispatched")
            if _rstate in ("command_created", "claimed", "dispatched", "acknowledged"):
                _rcpt._receipt_best_effort(_cmd_id, "unknown", why="replay:crash_unknown",
                                     detail={"replay": True, "prev_state": _rstate})
                _rstate = "unknown"
            if _rstate == "unknown":
                _err = ("needs_manual_check: 重启恢复：外部动作已派发，回执状态 unknown"
                        "（上次派发结果未知），跳过以避免重复对外动作；"
                        "请人工核对现场并经人工核对入口定论后决定是否重跑")
            else:
                _err = ("重启恢复：外部动作已派发（command 回执命中，state=%s），"
                        "跳过以避免重复对外动作；请核对现场后决定是否重跑" % _rstate)
        _state.set_task_status(run_id, row["task_id"], "failed", why="run_task:command_receipt",
                        sets=[("error=?", (_err,)),
                              ("finished_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
        _snap._restore_existing_snapshot(run_id, row, "failed")
        return
    # T2-02：过了幂等闸（确实要派发）才写 attempt 行；回执命中/降级不派发 ⇒ 不写。
    attempt_id = _att._attempt_start(run_id, row, exec_agent, exec_model, prompt)
    # T2-04：回执推进到 dispatched 并关联本次 attempt / 执行者 / 外部操作名。
    _rcpt._receipt_best_effort(_cmd_id, "dispatched", why="run_task:dispatch",
                         detail={"task_id": row["task_id"], "attempt": attempts_done,
                                 "model": exec_model or None},
                         sets=[("task_id=?", (row["task_id"],)),
                               ("attempt=?", (attempts_done,)),
                               ("attempt_id=?", (attempt_id,)),
                               ("agent_id=?", (exec_agent,)),
                               ("model=?", (exec_model,)),
                               ("external_op=?", ("dispatch_chat",))])
    snap_ctx = _snap._begin_file_snapshot(run_id, row)
    t0 = asyncio.get_event_loop().time()
    try:
        result = await asyncio.wait_for(
            _disp._call_chat(chat_fn, exec_agent, prompt,
                       f"task-{row['trace_id']}-{row['task_id']}",
                       exec_model, row.get("tier"), trace_id=row.get("trace_id"),
                       exec_timeout_s=_tout),
            timeout=_tout)
        dur = int((asyncio.get_event_loop().time() - t0) * 1000)
        _rcpt._receipt_best_effort(_cmd_id, "acknowledged", why="run_task:chat_returned",
                             detail={"dur_ms": dur})
        # T3-05：回包即该 agent 的一次健康样本（parked 也是健康应答；自称失败记失败）。
        # 记账走总闸，默认关；异常已在 _iso_record 内吞掉，不影响任务结算。
        if bool(result.get("success")) or result.get("waiting") in _tiers.PARKED_STATUSES:
            _gate._iso_record(exec_agent, True)
        else:
            _iso_err = str(result.get("error") or "")
            _gate._iso_record(exec_agent, False,
                        RuntimeError(_iso_err) if _iso_err else None)
        spent_tokens = int(((result.get("usage") or {}).get("total_tokens")) or 0)
        # 缺陷3：回包不带 usage（claude-code 就是这样）⇒ 按字数估算，并与真值分开记账。
        # 记 0 会把「未知」与「真的没花」写成同一个值，成本统计单边失真（实测 570s 的任务记 0）。
        tokens_estimated = 0
        if spent_tokens <= 0:
            spent_tokens = _gate._estimate_tokens(prompt, result.get("response") or "")
            tokens_estimated = 1
        # 缺陷4（集成裁决 2026-11-03）：`model` 保持**既有契约** = adapter 回包观测值
        # （P0-a 的理由：记请求值会把「我们以为用了谁」当成「实际用了谁」；
        #  tests/test_task_attribution.py 三个用例钉着它）。
        # 新增 `model_sent` 记**实际下发值**（决议面）—— 两列并存才答得出
        # 「哪个组合失败、失败时我们让谁跑」。实测 t3 钉 `alibaba/qwen3.8-max`、
        # 回包却是 `openrouter/nvidia/nemotron-3.5-super-vl:free`。
        used_model = result.get("model") or None
        _gate._fix_retry_columns(run_id, row["task_id"], exec_model, used_model,
                           tokens_estimated, None)
        # 派发产物落点守卫（PT-20261127-02 / v0.13.223）：动作清单来自 adapter 的事后扫描。
        # `moved` = 已搬到 work/artifacts（**真删掉 /tmp 副本**）；`flagged` = 无法确认归属，
        # 只记账不搬（并发会话的文件不能动）。事件落在 `task_exec` 上，界面/巡检可查。
        _leaks = result.get("tmp_leaks") or []
        if _leaks:
            try:
                db.log_profile_event(
                    "task_exec", row["agent_id"],
                    "tmp_relocated" if any(x.get("action") == "moved" for x in _leaks)
                    else "tmp_leak", dur, trace_id=row["trace_id"],
                    detail={"task": row["task_id"], "items": _leaks[:20]})
            except Exception as e:  # noqa: BLE001 —— 记账失败不许带倒任务
                log.warning("[artifacts] tmp_leak 记账失败：%s: %s", type(e).__name__, e)
        # ① 等待态：执行者说「卡在等人/等批」⇒ 让出执行资源，不占槽、不算终态。
        waiting = result.get("waiting")
        if waiting in _tiers.PARKED_STATUSES:
            # §7-②：等待**必须有期限**（旧实现不写期限 ⇒ 无人叫醒就永久悬空）
            deadline = (datetime.now(timezone.utc)
                        + timedelta(seconds=_tiers.WAIT_RESUME_S)).isoformat()
            _state.set_task_status(run_id, row["task_id"], waiting, why="run_task:parked",
                            sets=[("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                                  ("model=?", (used_model,)), ("wait_until=?", (deadline,)),
                                  ("wake_count=COALESCE(wake_count,0)", ()),
                                  ("updated_at=?", (_tiers._now(),))])
            db.log_profile_event("task_exec", row["agent_id"], "parked", dur,
                                 trace_id=row["trace_id"],
                                 detail={"task": row["task_id"], "waiting": waiting})
            _att._attempt_finish(attempt_id, waiting,
                            execution_result=_att._attempt_exec_summary(result),
                            tokens=spent_tokens,
                            artifact_refs=_att._attempt_refs(snap_ctx),
                            external_run_id=_att._external_run_id(result))
            _rcpt._receipt_finish_for_task(_cmd_id, run_id, row["task_id"])
            return
        # ② 预算：超限一律 failed（不静默放过）。
        over = _tiers.budget_exceeded(row, dur, spent_tokens)
        if over:
            _state.set_task_status(run_id, row["task_id"], "failed", why="run_task:budget",
                            sets=[("error=?", ("预算耗尽: " + over,)),
                                  ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                                  ("model=?", (used_model,)), ("finished_at=?", (_tiers._now(),)),
                                  ("updated_at=?", (_tiers._now(),))])
            db.log_profile_event("task_exec", row["agent_id"], "fail", dur,
                                 trace_id=row["trace_id"],
                                 detail={"task": row["task_id"], "budget": over})
            _att._attempt_finish(attempt_id, "failed",
                            execution_result=_att._attempt_exec_summary(result),
                            error="预算耗尽: " + over, tokens=spent_tokens,
                            artifact_refs=_att._attempt_refs(snap_ctx),
                            external_run_id=_att._external_run_id(result))
            _rcpt._receipt_finish_for_task(_cmd_id, run_id, row["task_id"])
            _snap._finish_file_snapshot(run_id, row, snap_ctx, force_status="failed")
            return
        if await _settle._settle_self_failure(run_id, row, result, attempts_done, exec_agent,
                                      exec_model, dur, spent_tokens, used_model,
                                      attempt_id=attempt_id,
                                      artifact_refs=_att._attempt_refs(snap_ctx)):
            _rcpt._receipt_finish_for_task(_cmd_id, run_id, row["task_id"])
            _snap._finish_file_snapshot(run_id, row, snap_ctx)
            return
        await _settle._verify_and_settle(run_id, row, result, attempts_done, exec_agent,
                                 exec_model, dur, spent_tokens, used_model,
                                 attempt_id=attempt_id,
                                 artifact_refs=_att._attempt_refs(snap_ctx))
        _rcpt._receipt_finish_for_task(_cmd_id, run_id, row["task_id"])
        _snap._finish_file_snapshot(run_id, row, snap_ctx)
    except asyncio.CancelledError:
        # 心跳停滞路径：`_execute_run` 检测到 CPU ticks 无增长后 `atask.cancel()` 到这里。
        # 不再排重试（_execute_run 已调 _schedule_exec_retry 升级换人），但必须把
        # 本次耗时**累加**进 spent_ms（不是覆盖）——否则隐藏重试的耗时仍不进账，
        # 统计口径继续低估（本轮实测：表面 35.5s 的任务实际先吃满 600s）。
        dur_c = int((asyncio.get_event_loop().time() - t0) * 1000)
        _reason_c = str(getattr(asyncio.current_task(), "_cancel_reason", "") or "")
        _cerr = ("cancelled: %s" % _reason_c) if _reason_c else "cancelled"
        db.execute("UPDATE tasks SET spent_ms=COALESCE(spent_ms,0)+?,"
                   "tokens_source='unknown',updated_at=?"
                   " WHERE run_id=? AND task_id=?",
                   (dur_c, _tiers._now(), run_id, row["task_id"]))
        _att._attempt_finish(attempt_id, "cancelled", error=_cerr,
                        artifact_refs=_att._attempt_refs(snap_ctx))
        _rcpt._receipt_best_effort(_cmd_id, "unknown", why="run_task:cancelled",
                             detail=({"reason": _reason_c} if _reason_c else None))
        _snap._finish_file_snapshot(run_id, row, snap_ctx, force_status="cancelled")
        raise
    except asyncio.TimeoutError:
        _gate._iso_record(exec_agent, False)
        # 2026-10-15 P0-a 取证时发现既存缺陷（非本次引入）：原句把 `'超时熔断 %ds'`
        # 写成字面量却按 5 个参数传（SQL 只有 4 个占位符）⇒ sqlite3.ProgrammingError
        # 在**超时这个异常处理器内部**抛出，任务永远停在 running，且异常冒泡进
        # `_execute_run`。改成正常绑定，顺带把 model 一起记上。
        _err = "超时熔断 %ds" % _tout
        _rcpt._receipt_best_effort(_cmd_id, "unknown", why="run_task:timeout",
                             detail={"timeout_s": _tout})
        # 缺陷2：标上失败种类，下一次 `_resolve_exec_target` 据此**降档**而非继续升档。
        # ⚠ 顺序：`_schedule_exec_retry` 自己会写 `model=?`（传的是它收到的 exec_model），
        # 所以口径纠正必须在它**之后**做，否则会被它覆盖回来。
        if _tiers._schedule_exec_retry(run_id, row, _err, _err, int(row.get("attempts") or 0),
                                row.get("agent_id") or "", exec_model,
                                dur=_tout * 1000, used_model=exec_model):
            _gate._fix_retry_columns(run_id, row["task_id"], exec_model, None, 0, "timeout",
                               tokens_source="unknown")
            _att._attempt_finish(attempt_id, "retry", error=_err, retry_reason="run_task:timeout",
                            artifact_refs=_att._attempt_refs(snap_ctx))
            _snap._finish_file_snapshot(run_id, row, snap_ctx, force_status="pending")
            return
        _state.set_task_status(run_id, row["task_id"], "failed", why="run_task:timeout",
                        sets=[("error=?", (_err,)), ("spent_ms=?", (_tout * 1000,)),
                              ("model=NULL", ()), ("model_sent=?", (exec_model,)),
                              ("tokens_estimated=0", ()), ("tokens_source='unknown'", ()),
                              ("last_fail_kind='timeout'", ()),
                              ("finished_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
        db.log_profile_event("task_exec", row["agent_id"], "fail", _tout * 1000,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "timeout": True,
                                     "tier": row.get("tier"), "exec_model": exec_model})
        _att._attempt_finish(attempt_id, "failed", error=_err,
                        artifact_refs=_att._attempt_refs(snap_ctx))
        _snap._finish_file_snapshot(run_id, row, snap_ctx, force_status="failed")
    except Exception as e:  # noqa: BLE001
        _gate._iso_record(exec_agent, False, e)
        _err = repr(e)[:500]
        _rcpt._receipt_best_effort(_cmd_id, "unknown", why="run_task:exception",
                             detail={"error": _err})
        if _tiers._schedule_exec_retry(run_id, row, _err, _err, int(row.get("attempts") or 0),
                                row.get("agent_id") or "",
                                row.get("model_planned") or row.get("model_choice")):
            _att._attempt_finish(attempt_id, "retry", error=_err,
                            retry_reason="run_task:exception",
                            artifact_refs=_att._attempt_refs(snap_ctx))
            _snap._finish_file_snapshot(run_id, row, snap_ctx, force_status="pending")
            return
        _state.set_task_status(run_id, row["task_id"], "failed", why="run_task:exception",
                        sets=[("error=?", (_err,)), ("tokens_source='unknown'", ()),
                              ("finished_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
        _att._attempt_finish(attempt_id, "failed", error=_err,
                        artifact_refs=_att._attempt_refs(snap_ctx))
        _snap._finish_file_snapshot(run_id, row, snap_ctx, force_status="failed")


async def _execute_run(run_id: str):
    # 缺陷3/4/2 的三个观测列由本模块自建（不动 tasks.py 的列清单，避免并行改动打架）。
    # 必须在本轮任何 UPDATE 之前补上，否则第一次 ``_fix_retry_columns`` 会静默失败。
    try:
        _state.ensure_task_columns()
    except Exception:  # noqa: BLE001 — 补列失败不得让整条 run 起不来
        pass
    sem = asyncio.Semaphore(_tiers.MAX_CONCURRENCY)
    live: Dict[str, asyncio.Task] = {}
    # T2-03：本 runner 实例的租约令牌（task_id -> 每次 claim 的唯一 token）。
    # 必须每次 claim 唯一：旧协程被 cancel 后其 finally 才执行，若与新一轮 claim
    # 共用同一 owner，会把新租约误释放。
    lease_base = _lease._new_lease_owner(run_id)
    lease_seq = [0]
    lease_tokens: Dict[str, str] = {}
    # task_id -> (上轮 cpu_ticks, 采样时刻, 上轮 io_bytes)，心跳判据用（T-10 起三元组）。
    # 2026-12-17（协同 A1）：原先这里引用了一个**从未定义**的模块级心跳变量，
    # 整个 try 块被 `except Exception: pass` 吞掉 ⇒ 心跳检测自 T-10 起就是死代码，
    # `last_progress_at` 也永远停在派发时刻。改成 run 内局部状态，作用域与生命周期
    # 都跟 live 对齐；异常改为限流记日志，不再静默。
    hb_prev: Dict[str, tuple] = {}
    hb_err_logged = False
    try:
        while True:
            # 2026-12-17（协同 A5）：执行截止在**派发之前**判。放循环顶而不是只在
            # sweep 里判：sweep 是 30s 心跳，期间还能再派 1~2 个新任务出去。
            if _rec._run_deadline_passed(run_id):
                # 先取消在跑的协程：不取消的话，收尸后它们仍可能写 success，
                # 且子进程无人回收（与 `_enforce_run_deadlines` 的 runner.cancel 同效）。
                for _task in live.values():
                    _task.cancel()
                live.clear()
                lease_tokens.clear()
                _rec._fail_open_run(run_id, "run 执行超时（TASK_RUN_DEADLINE_S=%ds），未终态任务中止"
                               % _tiers.RUN_DEADLINE_S, "deadline")
                return
            rows = db.query("SELECT * FROM tasks WHERE run_id=? ORDER BY created_at", (run_id,))
            status = {r["task_id"]: r["status"] for r in rows}
            # ── 上游恢复 ⇒ 被阻塞的下游自动复活（2026-11-30）────────────────
            # `blocked` 属终态集合，此前只有 `POST /retry` 能解 ⇒ 上游一失败，整条 run
            # 永久停在 blocked/pending（实测 acfcc06995：t1 超时后 t2..t11 全死）。
            # 这里每轮重算：依赖已全部交付（success/submitted）的 blocked 行回 pending。
            # 只复活 error='上游失败' 的行 —— 其他 blocked（人工否决/契约不满足）保持原样。
            #
            # ⚠ 位置必须在「收敛判定」**之前**（2026-11-30 实测 run f5ab16d2f5）：放到后面时，
            # 上游恢复恰好是本轮最后一个动作 ⇒ `finished` 先为 True ⇒ 直接 return，
            # 复活循环永远不执行 ⇒ t6/t7 在 t2 成功后再也不动（用户侧：上游好了下游还不动）。
            self_healed = 0
            for r in rows:
                if r["status"] != "blocked":
                    continue
                if (r.get("error") or "") != "上游失败":
                    continue
                deps = json.loads(r["deps"] or "[]")
                if not deps:
                    continue
                if all(status.get(d) in _tiers.DEP_OK_STATUSES for d in deps):
                    # T2-01：blocked→pending 是终态复活，经恢复命令走 system_recovery。
                    _state.recover_task_status(
                        run_id, r["task_id"], "pending", why="blocked_revive",
                        kind="system_recovery",
                        sets=[("error=NULL", ()), ("finished_at=NULL", ()),
                              ("updated_at=?", (_tiers._now(),))],
                        where_extra=("status='blocked'", ()))
                    status[r["task_id"]] = "pending"
                    # 本轮 `rows` 是派发循环的唯一输入：不同步改它 ⇒ 下一段还会按旧
                    # status='blocked' 跳过，随后被「无法调度(疑似悬挂)」误杀。
                    r["status"] = "pending"
                    r["error"] = None
                    self_healed += 1
            if self_healed:
                db.log_profile_event("task_run", "runner", "blocked_revive", 0,
                                     trace_id=run_id,
                                     detail={"run": run_id, "revived": self_healed})
            finished = all(s in _tiers.TERMINAL_STATUSES for s in status.values())
            if finished:
                # 2026-10-27 全链路编排：收敛后若本轮声明了 `auto_rounds`，在这里接下一轮。
                # 放在 return 前而不是收尾处，是因为「收敛」只在这一处判定 —— 另起一个
                # 监听会变成第二份「什么叫跑完」的定义。
                import tasks_replan as _replan  # 延迟导入：runner 在依赖链底端，重拆层在它上面
                await _replan._maybe_replan(run_id)
                # run 收尾必扫孤儿：2026-11-03 实测一条 run 在 01:53 已闭合，它派出的
                # `claude -p`（PPID=hub）43 分钟后仍在跑并持续读写仓库 —— 产物无人收集，
                # token 照烧。`_kill_group` 只覆盖超时分支，run 整体收敛时没有任何一处收子进程。
                # 2026-11-27（T3）：run 收敛即回填真实成本。放 return 前最后一步 ——
                # 账本写入与 hub 记账有秒级错位，由后台线程等几秒再读，绝不阻塞收尾。
                try:
                    _state._set_desired(run_id, "done")
                    # 2026-12-17（A5）：收敛即撤截止；已跑完的 run 不再被 sweep 二次收尸。
                    db.execute("UPDATE task_runs SET deadline_at=NULL,parked_at=NULL"
                               " WHERE run_id=?", (run_id,))
                    # 2026-11-30：结论正文随收敛一起归档（失败不阻收尾）。
                    import run_summary as _rs
                    _rs.persist(run_id, rows)
                    _att._schedule_cost_backfill(run_id)
                except Exception:  # noqa: BLE001 —— 回填/归档是增强，不许带倒 run 收尾
                    pass
                try:
                    import adapters.cli_agent as _cli
                    killed = _cli.reap_orphans(os.getpid())
                    if killed:
                        db.log_profile_event("task_run", "runner", "reap_orphans", 0,
                                             trace_id=run_id,
                                             detail={"killed": killed, "run": run_id})
                except Exception:  # noqa: BLE001 — 回收失败不得带倒 run 收尾
                    pass
                _snap._prune_file_snapshots(run_id)
                return
            # ── 上游恢复的复活已在收敛判定之前完成（见循环顶部），这里不重复 ──
            for r in rows:
                if r["task_id"] in live or r["status"] != "pending":
                    continue
                deps = json.loads(r["deps"] or "[]")
                if any(status.get(d) in ("failed", "blocked", "cancelled") for d in deps):
                    _state.set_task_status(run_id, r["task_id"], "blocked", why="execute_run:upstream_failed",
                                    sets=[("error=?", ("上游失败",)),
                                          ("finished_at=?", (_tiers._now(),)),
                                          ("updated_at=?", (_tiers._now(),))])
                    status[r["task_id"]] = "blocked"
                    _snap._restore_existing_snapshot(run_id, r, "blocked")
                    continue
                if all(status.get(d) in _tiers.DEP_OK_STATUSES for d in deps):
                    # §7-③ run 级预算：在**派发前**查累计消耗（事后算 = 已经花完了）。
                    # 放内层（逐 pending）而非整轮 continue：不为预算引入新的循环出口，
                    # 避免与 parked/submitted 的挂起逻辑打架。
                    r_over = _tiers.run_budget_exceeded(run_id)
                    if r_over:
                        _state.set_task_status(run_id, r["task_id"], "failed", why="execute_run:run_budget",
                                        sets=[("error=?", ("run 预算耗尽: " + r_over,)),
                                              ("finished_at=?", (_tiers._now(),)),
                                              ("updated_at=?", (_tiers._now(),))])
                        db.log_profile_event("task_exec", r.get("agent_id") or "-", "fail", None,
                                             trace_id=r.get("trace_id"),
                                             detail={"task": r["task_id"],
                                                     "run_budget": r_over})
                        continue
                    # T2-03：抢占从「无条件 UPDATE」改为带租约的条件 claim。
                    # 抢输（并发 runner 已抢到/状态已变）⇒ 不派发；同步把本轮快照
                    # 标成 running，避免下面 `not live` 把它误判成 pending 悬挂。
                    lease_seq[0] += 1
                    claim_token = "%s#%d" % (lease_base, lease_seq[0])
                    if not _lease.claim_task(run_id, r["task_id"], claim_token):
                        status[r["task_id"]] = "running"
                        r["status"] = "running"
                        continue
                    lease_tokens[r["task_id"]] = claim_token

                    # 重新派发同一 task 时清掉旧采样（上一次进程的 ticks 与本轮无关，
                    # 留着会让「增长」判据拿两个不同进程的数比较）。
                    hb_prev.pop(r["task_id"], None)

                    async def guarded(row=r, tok=claim_token):
                        try:
                            # T3-04：先在 sync 段选执行者，再按新 agent 等 provider/帽子。
                            if not _disp._apply_schedule(run_id, row):
                                return
                            # provider 窗口等待放在 run 级 sem **之外**：等的是外部额度，
                            # 不该占着本 run 的执行槽把其他任务堵在后面。
                            await _gate._wait_provider_clear(run_id, row,
                                                       row.get("agent_id") or "")
                            async with sem:
                                # T-13：进程级 per-agent 帽在**派发前** acquire，`async with`
                                # 保证任务结束（含异常）即 release。
                                gate, cap, cap_err = _gate._agent_gate(row.get("agent_id") or "")
                                if gate is None:
                                    if cap_err:
                                        log.warning(
                                            "[task_quota] agent=%s 并发帽不可用(%s)"
                                            " ⇒ 不挡但记错",
                                            row.get("agent_id") or "-", cap_err)
                                    await _run_task(run_id, row)
                                    return
                                if gate.locked():
                                    # 排队必须可见：复用 task_exec/parked（execsem 已登记），
                                    # detail.reason 区分是 agent 帽排队而不是 provider 等待。
                                    db.log_profile_event(
                                        "task_exec", row.get("agent_id") or "-", "parked", 0,
                                        trace_id=row.get("trace_id"),
                                        detail={"task": row["task_id"],
                                                "reason": "agent_quota_wait",
                                                "cap": cap})
                                async with gate:
                                    await _run_task(run_id, row)
                        finally:
                            # T2-06：任务结束/被取消即从活跃表注销（单任务取消精确定位用）。
                            try:
                                _unregister_active(run_id, row["task_id"], asyncio.current_task())
                            except Exception:  # noqa: BLE001
                                pass
                            # T2-03：任务结束/被取消即释放本次 claim 的租约（按 token 守卫）。
                            try:
                                _lease.release_lease(run_id, row["task_id"], tok)
                            except Exception:  # noqa: BLE001 — 释放失败不得带倒调度循环
                                pass
                    _new_atask = asyncio.create_task(guarded())
                    live[r["task_id"]] = _new_atask
                    _register_active(run_id, r["task_id"], _new_atask)

            # —— 心跳判据（缺陷1：600s 满超时才升级，且这次隐藏重试不进统计）——
            # 每轮对在跑任务采一次子进程 CPU ticks：增长 ⇒ 把 last_progress_at 推到现在；
            # 距 last_progress_at 已超 HEARTBEAT_STALL_S 且 ticks 无增长 ⇒ 判挂住，
            # **不等满 TASK_TIMEOUT_S**，直接取消并走 _schedule_exec_retry 升级换人。
            # 误杀防护：ticks 增长就永不判死，所以 120-590s 的合法长任务（本轮实测 15 个）
            # 只要还在干活就不会被中断；只有真挂住（CLI 无输出且 CPU 不动）才提前止损。
            if live:
                try:
                    pid_by_task = {t.get("tag"): p for p, t in
                                   ((x["pid"], x) for x in _cli_agent.live_processes())
                                   if t.get("tag")}
                    now_ts = datetime.now(timezone.utc).timestamp()
                    for tid, atask in list(live.items()):
                        if atask.done():
                            continue
                        # T2-03：在跑任务每轮续租；即使还没 spawn 子进程（在 sem 排队）
                        # 也要续，租约只表示「这个 runner 还活着盯着它」。
                        tok_rn = lease_tokens.get(tid)
                        if tok_rn:
                            try:
                                _lease.renew_lease(run_id, tid, tok_rn)
                            except Exception:  # noqa: BLE001 — 续租失败不得带倒调度
                                pass
                        pid = pid_by_task.get("task-%s-%s" % (run_id, tid))
                        ticks = _hb._proc_cpu_ticks(pid) if pid else None
                        io_bytes = _hb._proc_io_bytes(pid) if pid else None
                        if ticks is None and io_bytes is None:
                            # 采不到子进程（未 spawn / 在等 sem / 已退出）⇒ 不判 stall。
                            # 要不然 semaphore 排队 >120s 的任务会被误杀（它根本没跑）。
                            continue
                        now_iso = _tiers._now()
                        prev = hb_prev.get(tid)
                        # T-10 双信号：CPU ticks **或** IO 字节任一增长都算有进度。
                        # 长 IO（写大文件/大量磁盘交互）CPU 可能长期不动，只看 ticks 会误杀。
                        ticks_grew = (prev is not None and prev[0] is not None
                                      and ticks is not None and ticks > prev[0])
                        io_grew = (prev is not None and prev[2] is not None
                                   and io_bytes is not None and io_bytes > prev[2])
                        hb_prev[tid] = (ticks, now_ts, io_bytes)
                        if prev is None:
                            # 首次采到子进程：把「进程出现」当作一次进度，重置计时。
                            # 不重置的话，在 sem 里排了 5 分钟才 spawn 的任务会在第二个
                            # 采样周期就被判 120s 停滞（silent_s 从派发时刻算）。
                            db.execute("UPDATE tasks SET last_progress_at=?,last_cpu_ticks=?,"
                                       "updated_at=? WHERE run_id=? AND task_id=?",
                                       (now_iso, ticks, now_iso, run_id, tid))
                            continue
                        if ticks_grew or io_grew:
                            db.execute("UPDATE tasks SET last_progress_at=?,last_cpu_ticks=?,"
                                       "updated_at=? WHERE run_id=? AND task_id=?",
                                       (now_iso, ticks, now_iso, run_id, tid))
                        row_hb = next((x for x in rows if x["task_id"] == tid), None)
                        if not row_hb:
                            continue
                        try:
                            lpa = datetime.fromisoformat(row_hb["last_progress_at"] or
                                                         row_hb["started_at"]).timestamp()
                        except (TypeError, ValueError):
                            continue
                        silent_s = now_ts - lpa
                        if not _hb.heartbeat_is_stalled(silent_s, _hb.HEARTBEAT_STALL_S,
                                                    ticks_grew, io_grew):
                            continue
                        # 挂住：取消并升级换人。_schedule_exec_retry 会 attempts+1、
                        # 记 retry 事件（attempt/escalate_to 入账），下轮重新派发。
                        atask.cancel()
                        live.pop(tid, None)
                        hb_prev.pop(tid, None)
                        lease_tokens.pop(tid, None)
                        row_hb = db.query("SELECT * FROM tasks WHERE run_id=? AND task_id=?",
                                          (run_id, tid))
                        row_hb = row_hb[0] if row_hb else None
                        if not row_hb:
                            continue
                        _tiers._schedule_exec_retry(
                            run_id, row_hb,
                            "心跳停滞 %.0fs（CPU ticks 与 IO 字节均无增长），提前升级" % silent_s,
                            "heartbeat_stall", int(row_hb.get("attempts") or 0),
                            row_hb.get("agent_id") or "", row_hb.get("model_sent"),
                            dur=int(silent_s * 1000), used_model=row_hb.get("model_sent"),
                            kind="heartbeat_stall",
                            detail={"silent_s": int(silent_s), "cpu_ticks": ticks,
                                    "io_bytes": io_bytes})
                except Exception as e:  # noqa: BLE001 — 心跳采样失败不得带倒调度主循环
                    # 2026-12-17：这里原先是 `pass`。A1 的根因（引用未定义变量）就是被它
                    # 藏了整整 5 天。改成每个 run 只记一次，既不带倒调度，也不再静默。
                    if not hb_err_logged:
                        hb_err_logged = True
                        log.warning("[heartbeat] run=%s 采样失败（本 run 只记一次）：%s: %s",
                                    run_id, type(e).__name__, e)
            if not live:
                parked = [t for t, s in status.items() if s in _tiers.PARKED_STATUSES]
                awaiting = [t for t, s in status.items() if s in _tiers.SUBMITTED_STATUSES]
                pend = [t for t, s in status.items() if s == "pending"]
                if parked:
                    # 整条 run 挂起：等外部输入/批准/恢复（parked）
                    # ⇒ 释放执行资源，不空转、也不算死锁。
                    # desired_state 只从 running 改为 waiting；paused/cancelled 不覆盖。
                    # ⚠️ `submitted` **不在此列**（2026-11-30）：它有产物、只等复核，
                    # 以前把它也算挂起 ⇒ 一次 off_topic 误判让整条 run 静默停摆，
                    # 重启也不续（desired_state=waiting 不在恢复面内）。
                    try:
                        # A5：挂起时撤执行截止、记 parked_at（等待超时收尸的起点）。
                        db.execute("UPDATE task_runs SET desired_state='waiting',"
                                   " parked_at=?,deadline_at=NULL"
                                   " WHERE run_id=? AND COALESCE(desired_state,'')"
                                   " NOT IN ('paused','cancelled','done')",
                                   (_tiers._now(), run_id))
                    except Exception:  # noqa: BLE001
                        pass
                    return
                if pend:
                    # 依赖既非交付也非失败 ⇒ 真悬挂（正常调度到不了这里）。
                    # T2-01：逐行经统一入口 pending→failed，保留 status='pending' 守卫。
                    now_hang = _tiers._now()
                    for tid in pend:
                        _state.set_task_status(
                            run_id, tid, "failed", why="execute_run:hanging_unschedulable",
                            sets=[("error=?", ("无法调度(疑似悬挂)",)),
                                  ("updated_at=?", (now_hang,))],
                            where_extra=("status='pending'", ()))
                    return
                if awaiting:
                    # 只剩待复核产物、没有待跑的活 ⇒ 收敛（保留 submitted 供人工 accept/reject）
                    try:
                        _state._set_desired(run_id, "done")
                    except Exception:  # noqa: BLE001
                        pass
                return
            done = [tid for tid, t in live.items() if t.done()]
            for tid in done:
                _unregister_active(run_id, tid, live.get(tid))
                live.pop(tid)
                hb_prev.pop(tid, None)
                lease_tokens.pop(tid, None)
            await asyncio.sleep(_tiers.LOOP_SLEEP_S)
    except asyncio.CancelledError:
        # T2-06：取消收尾 — 取消全部在跑任务 → 等它们退出（各自释放租约、结算
        # attempt/回执/快照并终止子进程组）→ 清注册表 → 再按精确 run 前缀收进程组。
        _tasks = list(live.values())
        for t in _tasks:
            t.cancel()
        if _tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*_tasks, return_exceptions=True), timeout=15)
            except Exception:  # noqa: BLE001 — 收尾超时仍继续清进程组
                pass
        live.clear()
        hb_prev.clear()
        lease_tokens.clear()
        for _k in [k for k in list(_ACTIVE_TASKS) if k[0] == run_id]:
            _ACTIVE_TASKS.pop(_k, None)
        try:
            await _cli_agent.terminate_tag(prefix="task-%s-" % run_id, grace_s=0.5)
        except Exception:  # noqa: BLE001 — 进程组清理失败不得带倒取消
            pass
        raise


async def sweep_stale_tasks():
    """服务启动恢复 + 周期兜底：打断的 running 拉回 pending，running 超时→failed。"""
    _rec.recover_interrupted_tasks()
    # 2026-12-17（B4）：存量行的 token 三态一次性回填（只补 NULL，幂等）。
    try:
        _rec.backfill_token_sources()
    except Exception:  # noqa: BLE001
        pass
    while True:
        await asyncio.sleep(30)
        try:
            # 兜底截止必须宽于真正的墙钟上限，否则会把**合法在跑**的任务判成超时：
            # 2026-11-30 起无显式预算的任务墙钟放宽到 TASK_HARD_TIMEOUT_S，这里同步取 max。
            stale = db.query("SELECT run_id,task_id,started_at,max_minutes FROM tasks"
                             " WHERE status='running'")
            for r in stale:
                try:
                    started = datetime.fromisoformat(r["started_at"]).timestamp()
                except (TypeError, ValueError):
                    continue
                try:
                    mm = int(r.get("max_minutes") or 0)
                except (TypeError, ValueError):
                    mm = 0
                budget_s = min(mm * 60, _tiers.TASK_HARD_TIMEOUT_S) if mm > 0 \
                    else _tiers.TASK_HARD_TIMEOUT_S
                cutoff = datetime.now(timezone.utc).timestamp() - (budget_s + 120)
                if started < cutoff:
                    _state.set_task_status(r["run_id"], r["task_id"], "failed", why="sweep_stale:timeout",
                                    sets=[("error=?", ("超时兜底",)),
                                          ("finished_at=?", (_tiers._now(),)),
                                          ("updated_at=?", (_tiers._now(),))])
            # §7-②：等待态自愈（过期唤醒 / 到顶失败）——挂在这里是为了共用这个已有的心跳，
            # 不为等待态另起一个 loop。
            _rec.resume_expired_waits()
            # T2-03：租约过期回收（持租 runner 崩溃/失联）⇒ running 拉回 pending 并续跑。
            # 放在「超时兜底」之后、「续跑」之前：先由上面按墙钟收尸，再回收失联租约。
            try:
                reclaimed = _lease.reclaim_expired_leases()
                if reclaimed:
                    rid_set = {rid for rid, _ in reclaimed}
                    for rid, tid in reclaimed:
                        db.log_profile_event("task_run", "sweep", "lease_reclaimed", None,
                                             trace_id=rid,
                                             detail={"run": rid, "task": tid})
                    for rid in rid_set:
                        _start_runner(rid)
            except Exception:  # noqa: BLE001 — 回收失败不得带倒心跳循环
                pass
            # 2026-12-17（A5）：run 级截止 / 等待超时。先自愈再收尸：刚好在边界上的
            # 等待态应该有机会被唤醒一次，而不是直接判死。
            try:
                _rec._enforce_run_deadlines()
            except Exception:  # noqa: BLE001 — 护栏失败不得带倒心跳循环
                pass
            # T-11B：孤儿进程周期清扫挂在同一 30s 心跳（不另起 loop）；
            # 函数自带护栏/上限/不抛错，这里照旧 try 兜底。
            try:
                _orphan.sweep_orphan_processes()
            except Exception:  # noqa: BLE001
                pass
            # 2026-11-30：runner 协程静默死掉 ⇒ 自动续跑。与上面「超时兜底」同一个心跳，
            # 不另起 loop；已有活着的 runner 的 run 不会被重复拉起（runs_needing_runner 过滤）。
            for rid in _rec.runs_needing_runner():
                _start_runner(rid)
                db.log_profile_event("task_run", "sweep", "runner_revive", None,
                                     trace_id=rid, detail={"run": rid})
        except Exception:  # noqa: BLE001
            pass
