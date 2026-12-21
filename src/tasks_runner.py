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


def _artifact_cwd() -> str:
    """产物校验的解析基准：与派发 cwd 同源（执行者在哪写，就在哪判）。

    用 `adapters.cli_agent.DEFAULT_CWD` 而不是 `os.getcwd()`：hub 服务的 cwd 取决于
    systemd 的 WorkingDirectory，换一处启动就会变；派发默认目录是同一份常量。
    """
    return _cli_agent.DEFAULT_CWD
import chain_judge
import db
import verifier

import tasks_tiers as _tiers
import dispatch_artifacts as _dart
import task_scheduler
import resilience

log = logging.getLogger(__name__)


def set_task_status(run_id, task_id, to, *, why="", sets=None, where_extra=None,
                    expected_version=None, _recovery_kind=None):
    """统一状态写入入口（T2-01 严格态）。

    先读当前状态校验（`tasks_tiers` 是唯一真源）：
    · `to` 必须在 `TASK_STATUSES` 白名单内，`why`（reason）必须非空；
    · 普通迁移只认 `transition_ok(frm, to)`；
    · 终态复活只认 `revive_ok(frm, to, kind)`，由 `recover_task_status` 显式传
      `_recovery_kind`（人工重试 / 系统恢复 / 自动重试）；
    · 非法迁移 ⇒ 记 `[task_sm]` warning 与 `task_exec/status_mismatch` 事件后
      **抛 ValueError 且不写库**（不再有 shadow 放行分支）。

    `sets=[(片段, 参数元组), ...]`：承载原 UPDATE 中 status 以外的列赋值（逐字等价搬运）。
    `where_extra=(片段, 参数元组)`：追加的 AND 条件（如恢复路径的 `status='running'` 守卫）。
    行不存在（SELECT 无结果）⇒ frm=None，不校验来源状态，UPDATE 影响 0 行并返回 0。
    `expected_version`：T5-02 乐观锁条件（追加 `AND version=?`）；版本过期或行不存在
    均返回 0，由调用方判定冲突，不在此抛错。
    返回 `db.execute` 的影响行数。
    """
    if to not in _tiers.TASK_STATUSES:
        raise ValueError("未知目标状态 run=%s task=%s to=%r" % (run_id, task_id, to))
    why = str(why or "").strip()
    if not why:
        raise ValueError("状态迁移必须带 reason（why）run=%s task=%s to=%s"
                         % (run_id, task_id, to))
    rows = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                    (run_id, task_id))
    frm = rows[0]["status"] if rows else None
    if frm is not None:
        legal = _tiers.transition_ok(frm, to)
        if not legal and _recovery_kind is not None:
            legal = _tiers.revive_ok(frm, to, _recovery_kind)
        if not legal:
            msg = _tiers.explain(frm, to)
            if _recovery_kind is not None:
                msg += "；恢复来源 kind=%r 不允许该复活" % (_recovery_kind,)
            log.warning("[task_sm] 非法状态迁移 run=%s task=%s from=%s to=%s why=%s：%s",
                        run_id, task_id, frm, to, why, msg)
            try:
                db.log_profile_event("task_exec", "runner", "status_mismatch", 0,
                                     trace_id=run_id,
                                     detail={"task": task_id, "from": frm, "to": to,
                                             "why": why, "explain": msg,
                                             "kind": _recovery_kind})
            except Exception:  # noqa: BLE001 —— 留痕失败不得覆盖拒绝原因
                pass
            raise ValueError("非法状态转移 run=%s task=%s why=%s：%s"
                             % (run_id, task_id, why, msg))
    # `to` 已过 TASK_STATUSES 白名单，字面量拼接让 params 保持只含 sets 参数。
    sql = "UPDATE tasks SET status='%s'" % to
    params = []
    for frag, fparams in (sets or []):
        sql += "," + frag
        params.extend(fparams)
    sql += " WHERE run_id=? AND task_id=?"
    params.extend([run_id, task_id])
    if where_extra:
        frag, fparams = where_extra
        sql += " AND " + frag
        params.extend(fparams)
    if expected_version is not None:
        sql += " AND version=?"
        params.append(int(expected_version))
    return db.execute(sql, tuple(params))


def recover_task_status(run_id, task_id, to="pending", *, why, kind, sets=None,
                        where_extra=None):
    """恢复命令入口（T2-01）：人工重试 / 系统恢复 / 自动重试统一从这里走。

    `kind` 必须是 `tasks_tiers.RETRY_KINDS` 之一；终态复活还须命中 `REVIVE_RULES`，
    否则由 `set_task_status` 拒绝并抛 ValueError。普通合法迁移亦可经由本入口执行。
    """
    why = str(why or "").strip()
    if not why:
        raise ValueError("恢复命令必须带 reason（why）run=%s task=%s to=%s"
                         % (run_id, task_id, to))
    if kind not in _tiers.RETRY_KINDS:
        raise ValueError("未知恢复来源 kind=%r（允许：%s）" % (kind, ", ".join(_tiers.RETRY_KINDS)))
    return set_task_status(run_id, task_id, to, why=why, sets=sets,
                           where_extra=where_extra, _recovery_kind=kind)

# ── T2-03 持久化调度（SQLite only）：任务租约 claim / renew / reclaim ─────
# 调度权从进程内 `live` 字典下沉到 `tasks` 表：
#   lease_owner  持有者令牌（每次 claim 一个，pid+run+随机后缀；同进程并发 runner
#                或同一 runner 对同一 task 的先后两次 claim 都能区分，不能只用 pid）
#   lease_until  租约到期 epoch 秒（REAL）；到期即视为持有者已死，可被回收/重抢
#   heartbeat_at 最近一次续租时间（ISO，排障用）
# 抢任务 = 一条带条件的 UPDATE：`status='pending'` 且（无租约 或 租约已过期）。
# SQLite 串行化写事务 ⇒ 并发 claim 只有一个 rowcount=1；崩溃进程的租约到期后由
# `reclaim_expired_leases`（sweep 心跳）拉回 pending 并重拉 runner。
TASK_LEASE_TTL_S = float(os.getenv("TASK_LEASE_TTL_S", "120"))
TASK_LEASE_RECLAIM_LIMIT = int(os.getenv("TASK_LEASE_RECLAIM_LIMIT", "20"))


def _lease_now(now: Optional[float] = None) -> float:
    return float(time.time() if now is None else now)


def _new_lease_owner(run_id: str = "") -> str:
    seed = "%s:%d:%s" % (run_id, time.time_ns(), os.urandom(8).hex())
    return "pid:%d:%s" % (os.getpid(), hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12])


def claim_task(run_id, task_id, owner, *, ttl_s=None, now=None) -> bool:
    """原子抢任务（pending → running）并落租约。True=抢到，False=被别人抢走/状态已变。

    条件 UPDATE 同时校验 `status='pending'` 与 `lease_until IS NULL OR lease_until<=?`：
    并发两个 claim 只有一个 rowcount=1；抢输的一方不写库、不得派发。
    """
    if not owner:
        raise ValueError("claim_task 必须带 lease owner")
    ts = _lease_now(now)
    ttl = TASK_LEASE_TTL_S if ttl_s is None else float(ttl_s)
    iso = _tiers._now()
    try:
        n = set_task_status(
            run_id, task_id, "running", why="execute_run:dispatch",
            sets=[("started_at=?", (iso,)),
                  ("last_progress_at=?", (iso,)),
                  ("last_cpu_ticks=NULL", ()),
                  ("updated_at=?", (iso,)),
                  ("lease_owner=?", (owner,)),
                  ("lease_until=?", (ts + ttl,)),
                  ("heartbeat_at=?", (iso,))],
            where_extra=("status='pending' AND (lease_owner IS NULL"
                         " OR lease_until IS NULL OR lease_until<=?)", (ts,)))
    except ValueError:
        return False
    return n == 1


def renew_lease(run_id, task_id, owner, *, ttl_s=None, now=None) -> int:
    """续租：仅续仍归本 owner 且 status='running' 的行，返回影响行数。"""
    if not owner:
        return 0
    ts = _lease_now(now)
    ttl = TASK_LEASE_TTL_S if ttl_s is None else float(ttl_s)
    return db.execute(
        "UPDATE tasks SET lease_until=?,heartbeat_at=?"
        " WHERE run_id=? AND task_id=? AND lease_owner=? AND status='running'",
        (ts + ttl, _tiers._now(), run_id, task_id, owner))


def release_lease(run_id, task_id, owner) -> int:
    """任务结束（含取消/异常）释放租约；owner 不匹配时不误清别人/后一次 claim 的租约。"""
    if not owner:
        return 0
    return db.execute(
        "UPDATE tasks SET lease_owner=NULL,lease_until=NULL"
        " WHERE run_id=? AND task_id=? AND lease_owner=?",
        (run_id, task_id, owner))


def reclaim_expired_leases(run_id=None, *, now=None, limit=None) -> List[Tuple[str, str]]:
    """回收租约过期的 running 行：running → pending（system_recovery），返回被回收的行。

    只回收 lease_until 非空且 <= now 的 running 行：新库/旧库未落租约的 running 行
    不碰（由 `recover_interrupted_tasks` 的启动恢复与超时兜底负责）。
    """
    ts = _lease_now(now)
    iso = _tiers._now()
    lim = TASK_LEASE_RECLAIM_LIMIT if limit is None else int(limit)
    sql = ("SELECT run_id,task_id FROM tasks WHERE status='running'"
           " AND lease_until IS NOT NULL AND lease_until<=?")
    params: list = [ts]
    if run_id:
        sql += " AND run_id=?"
        params.append(run_id)
    sql += " ORDER BY created_at LIMIT ?"
    params.append(lim)
    out: List[Tuple[str, str]] = []
    for r in db.query(sql, tuple(params)):
        try:
            n = recover_task_status(
                r["run_id"], r["task_id"], "pending", why="lease_expired",
                kind="system_recovery",
                sets=[("recovery_note=?", (RECOVERY_NOTE,)), ("error=NULL", ()),
                      ("lease_owner=NULL", ()), ("lease_until=NULL", ()),
                      ("heartbeat_at=NULL", ()), ("updated_at=?", (iso,))],
                where_extra=("status='running' AND lease_until IS NOT NULL"
                             " AND lease_until<=?", (ts,)))
        except ValueError:
            continue
        if n == 1:
            out.append((r["run_id"], r["task_id"]))
    return out


# ── T-09A 单文件写类任务快照/恢复（窄版）─────────────────────────────
# 判据在 dispatch_artifacts.resolve_single_deliverable（deliverable 恰好一个
# 仓内普通文件）；判据外一律 snapshot_skipped 且不恢复。事件名全部登记在
# execsem.STATUS_MAP["task_exec"/"task_run"]，不许出现未映射词。
def _snapshot_log(row, run_id, status, detail, dur=0, source="task_exec"):
    try:
        db.log_profile_event(source, (row or {}).get("agent_id") or "runner",
                             status, dur,
                             trace_id=(row or {}).get("trace_id") or run_id,
                             detail=detail)
    except Exception as e:  # noqa: BLE001 —— 记账失败不得带倒任务/收尾
        log.warning("[snapshot] 事件记账失败：%s: %s", type(e).__name__, e)


def _begin_file_snapshot(run_id: str, row: dict) -> dict:
    """派发前快照（仅判据成立时）；任何失败只记事件、**不阻断派发**。

    与 T-11「回执失败不派发」是两码事：回执守对外动作不重复（准入闸），
    快照只是失败补偿（增强层）——增强层挂了不能连任务一起砍。
    """
    ctx = {"ok": False, "target": "", "snap_path": "", "sha256": "",
           "size": 0, "reason": ""}
    try:
        target, reason = _dart.resolve_single_deliverable(
            row.get("deliverable") or "")
    except Exception:  # noqa: BLE001 —— 解析层不抛错给派发
        target, reason = "", "unparseable"
    ctx["reason"] = reason
    ctx["target"] = target
    if reason != "ok":
        _snapshot_log(row, run_id, "snapshot_skipped",
                      {"task": row.get("task_id"),
                       "snapshot": "skipped_out_of_scope", "reason": reason,
                       "deliverable": str(row.get("deliverable") or "")[:300]})
        return ctx
    snap = _dart.snapshot_one_file(target, run_id, row.get("task_id"))
    ctx.update({k: snap.get(k, ctx.get(k)) for k in
                ("ok", "snap_path", "sha256", "size", "reason")})
    if snap.get("ok"):
        _snapshot_log(row, run_id, "snapshot_ok",
                      {"task": row.get("task_id"), "snapshot": "ok",
                       "path": target, "snap_path": snap.get("snap_path"),
                       "sha256": snap.get("sha256"), "size": snap.get("size")})
    else:
        _snapshot_log(row, run_id, "snapshot_failed",
                      {"task": row.get("task_id"), "snapshot": "failed",
                       "path": target, "reason": snap.get("reason")})
    return ctx


def _finish_file_snapshot(run_id: str, row: dict, ctx, force_status=None):
    """终态收尾：success/submitted 只记 kept（**绝不恢复**，防误回滚成功产物）；

    failed/blocked 恢复快照；pending 表示已排自动重试——先恢复再让下一轮
    重新快照，否则下一轮快照到的就是失败残留文件，原件永久丢失。
    """
    if not ctx or not ctx.get("ok"):
        return
    status = force_status
    if status is None:
        try:
            rows = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                            (run_id, row["task_id"]))
            status = rows[0]["status"] if rows else ""
        except Exception:  # noqa: BLE001
            return
    if status in ("success", "submitted"):
        _snapshot_log(row, run_id, "snapshot_kept",
                      {"task": row.get("task_id"), "snapshot": "kept",
                       "status": status, "path": ctx.get("target"),
                       "snap_path": ctx.get("snap_path"),
                       "sha256": ctx.get("sha256"), "size": ctx.get("size")})
        return
    if status not in ("failed", "blocked", "pending", "cancelled"):
        return
    res = _dart.restore_one_file(ctx.get("snap_path") or "", ctx.get("target") or "")
    if res.get("ok"):
        _snapshot_log(row, run_id, "restore_ok",
                      {"task": row.get("task_id"), "restore": "ok",
                       "status": status, "path": ctx.get("target"),
                       "snap_path": ctx.get("snap_path"),
                       "sha256_before": res.get("sha256_before"),
                       "sha256_after": res.get("sha256_after"),
                       "sha256_snapshot": ctx.get("sha256")})
    else:
        _snapshot_log(row, run_id, "restore_failed",
                      {"task": row.get("task_id"), "restore": "failed",
                       "status": status, "path": ctx.get("target"),
                       "snap_path": ctx.get("snap_path"),
                       "reason": res.get("reason"),
                       "sha256_before": res.get("sha256_before"),
                       "sha256_after": res.get("sha256_after")})


def _restore_existing_snapshot(run_id: str, row: dict, status: str):
    """无本轮 ctx 时按canonical 路径找快照并恢复（claim 命中回放、上游失败转 blocked）。

    判据同 _begin：deliverable 须恰好一个仓内路径（文件缺失也认，恢复可重建）；
    快照文件不在盘上 ⇒ 什么也不做（没有成功快照就没有可恢复的原件）。
    """
    try:
        target, reason = _dart.resolve_single_deliverable(
            row.get("deliverable") or "")
    except Exception:  # noqa: BLE001
        return
    if reason not in ("ok", "missing") or not target:
        return
    snap_path = _dart.snapshot_path_for(target, run_id, row.get("task_id"))
    if os.path.islink(snap_path) or not os.path.isfile(snap_path):
        return
    res = _dart.restore_one_file(snap_path, target)
    if res.get("ok"):
        _snapshot_log(row, run_id, "restore_ok",
                      {"task": row.get("task_id"), "restore": "ok",
                       "status": status, "path": target,
                       "snap_path": snap_path,
                       "sha256_before": res.get("sha256_before"),
                       "sha256_after": res.get("sha256_after"),
                       "sha256_snapshot": res.get("sha256")})
    else:
        _snapshot_log(row, run_id, "restore_failed",
                      {"task": row.get("task_id"), "restore": "failed",
                       "status": status, "path": target,
                       "snap_path": snap_path, "reason": res.get("reason"),
                       "sha256_before": res.get("sha256_before"),
                       "sha256_after": res.get("sha256_after")})


def _prune_file_snapshots(run_id: str):
    """run 收尾时按 mtime 保留最近 20 个快照 run 目录，清理记事件。"""
    try:
        removed = _dart.prune_snapshot_runs(keep=20)
    except Exception as e:  # noqa: BLE001 —— 清理失败不得带倒收尾
        log.warning("[snapshot] 清理失败：%s: %s", type(e).__name__, e)
        return
    if removed:
        _snapshot_log({"agent_id": "runner"}, run_id, "snapshot_pruned",
                      {"run": run_id, "count": len(removed), "keep": 20,
                       "removed": removed[:20]},
                      source="task_run")

_runners: Dict[str, asyncio.Task] = {}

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

#: run 级「期望状态」：重启恢复只续 desired_state=running 的 run。
#: 没有它，暂停/提交等待的 run 会在下次启动被误续跑（旧恢复只看 status='running'）。
_RUN_COLS_READY: set = set()


def ensure_run_columns() -> list:
    """幂等补 `task_runs.desired_state`（存量库逐列 ALTER）。"""
    try:
        path = db.current_path()
    except Exception:  # noqa: BLE001
        path = None
    if path in _RUN_COLS_READY and path is not None:
        return []
    try:
        have = {r["name"] for r in db.query("PRAGMA table_info(task_runs)")}
    except Exception:  # noqa: BLE001
        return []
    added = []
    if "desired_state" not in have:
        try:
            db.execute("ALTER TABLE task_runs ADD COLUMN desired_state TEXT")
            added.append("desired_state")
        except Exception:  # noqa: BLE001 — 并发重复列
            pass
    # 2026-11-30（用户令「存档到历史任务的总结」）：run 收敛时把**结论正文**写进
    # task_runs，不再只靠现算。三列 1:1 落在 task_runs 上，不另建表。
    for col in ("summary_text", "summary_task_id", "summary_at"):
        if col in have:
            continue
        try:
            db.execute("ALTER TABLE task_runs ADD COLUMN %s TEXT" % col)
            added.append(col)
        except Exception:  # noqa: BLE001 — 并发重复列
            pass
    # 2026-12-17（协同 A5）：run 级截止与等待计时。
    #   deadline_at = 本轮「允许执行」的墙钟截止（挂起时清空，恢复时重新给额）；
    #   parked_at   = 进入等待态的时刻（超时收尸用，避免无限期挂着等人）。
    for col in ("deadline_at", "parked_at", "summary_kind"):
        if col in have:
            continue
        try:
            db.execute("ALTER TABLE task_runs ADD COLUMN %s TEXT" % col)
            added.append(col)
        except Exception:  # noqa: BLE001 — 并发重复列
            pass
    if path is not None:
        _RUN_COLS_READY.add(path)
    return added


def _set_desired(run_id: str, state: str) -> None:
    ensure_run_columns()
    try:
        db.execute("UPDATE task_runs SET desired_state=? WHERE run_id=?", (state, run_id))
    except Exception:  # noqa: BLE001 — 状态列是增强，不许带倒调度
        pass

#: 无 `usage` 时的 token 估算粒度（字符/token）。见 `_estimate_tokens`。
TOKENS_PER_CHAR = 4

#: 本文件自建的三列。`tasks.py` 的 `_TASK_COLUMNS` 不属于本任务归属范围（并行改动会打架），
#: 所以 ALTER 放在这里，由 `ensure_task_columns()` 幂等执行。
#:   model_sent        —— 我们**实际下发**的 model（决议面）；`model` 保持既有契约=回包观测值
#:   tokens_estimated  —— 1 = spent_tokens 是估算值；0 = 真值（保留旧契约）
#:   tokens_source     —— 三态：exact / estimated / unknown（超时·异常无回包=unknown）
#:   last_fail_kind    —— 'timeout' 等失败种类；供降档决议读
_TASK_COLUMNS_EXTRA = (
    ("model_sent", "TEXT"),
    ("tokens_estimated", "INTEGER DEFAULT 0"),
    ("tokens_source", "TEXT"),
    ("last_fail_kind", "TEXT"),
    # 2026-11-21：模型不可用 → 自动换模型的记账面。
    #   models_tried   = 已试过的模型（JSON 数组），防止换到重复的坏模型；
    #   model_fallbacks= 已换模型次数，独立于 attempts（换模型不吃验证重试额度）。
    ("models_tried", "TEXT"),
    ("model_fallbacks", "INTEGER DEFAULT 0"),
    # —— 心跳判据（2026-11-03 混排取证后新增）——
    # 病根：claude-code 挂住不返回时，旧逻辑要等满 TASK_TIMEOUT_S(600s) 才升级，
    # 且这次隐藏重试既不进 attempts 也不进 duration_ms ⇒ 统计口径系统性低估
    # （实测 e91b24b879 的 t3 表面 35.5s，实际先吃满 600s 才升级 codex）。
    # 心跳信号源＝子进程 CPU ticks（utime+stime，/proc/<pid>/stat 字段 11-12）。
    # ticks 增长 ⇒ 真在干活；N 秒无增长 ⇒ 挂住，提前升级，不必等满总时长。
    # 这避免误杀 120-590s 的合法长任务（本轮实测有 15 个成功任务跑在这个区间）。
    ("last_progress_at", "TEXT"),
    ("last_cpu_ticks", "INTEGER"),
    # 2026-11-30：人工重跑 / 等待态唤醒的**派发序号**。
    #   病根：`_command_id_for` 只带 (run,task,attempt,model)，而 `/retry`、`/resume`、
    #   等待态唤醒都只是把 status 改回 pending，attempts 不动 ⇒ 重跑命中上一次的派发
    #   回执 ⇒ 任务当场被写成 failed（实测 t2 点「继续执行」后 0 秒变 failed）。
    #   这个序列只在**人工/唤醒路径** +1；重启恢复刻意不动它，以保证「重启只派一次」。
    ("dispatch_seq", "INTEGER DEFAULT 0"),
    # —— 2026-11-29 第三轮协同：计划契约 ——
    # 不是「多存几个字段」，而是把《任务拆解与执行》里的五要素落到可判定的列：
    # 产物路径、验收条件、回退、checkpoint。没有它们，success 只能靠 nonempty 文本。
    ("title", "TEXT"),
    ("action", "TEXT"),
    ("role", "TEXT"),
    ("deliverable", "TEXT"),
    ("accept_json", "TEXT"),
    ("rollback", "TEXT"),
    ("checkpoint", "TEXT"),
    ("model_class", "TEXT"),
    ("max_minutes", "INTEGER"),
    # 2026-12-17（协同 B2）：输入/产物分开。`files` 仍保留（兼容与文件重叠闸门），
    # 但严格验收只看 writes/deliverable；reads 缺失不再把写类任务判死。
    ("reads", "TEXT"),
    ("writes", "TEXT"),
    # T2-03 持久化调度：任务租约三列（见 claim_task / renew_lease / reclaim_expired_leases）。
    ("lease_owner", "TEXT"),
    ("lease_until", "REAL"),
    ("heartbeat_at", "TEXT"),
    # T2-06 取消/暂停原因：接口传入的 reason 持久化到任务行（终态/暂停后仍可查）。
    ("cancel_reason", "TEXT"),
    ("pause_reason", "TEXT"),
    # T3-04 智能调度：任务类型 + 调度元数据 + 决策留痕（空 = 既有行为不变）。
    ("task_type", "TEXT"),
    ("schedule_mode", "TEXT"),
    ("allowed_agents", "TEXT"),
    ("required_caps", "TEXT"),
    ("verifier_agent", "TEXT"),
    ("schedule_reason", "TEXT"),
)


# 心跳判据：连续这么多秒 CPU ticks 无增长即判挂住（区别于总时长 TASK_TIMEOUT_S）。
HEARTBEAT_STALL_S = int(os.getenv("TASK_HEARTBEAT_STALL_S", "120"))


def _proc_cpu_ticks(pid: int):
    """读子进程累计 CPU ticks（utime+stime）。进程已消失/字段异常 ⇒ None。

    判据是**增量**不是绝对值：本轮 ticks − 上轮 ticks > 0 才算有心跳。这把
    「CPU 低但真在跑」（等网络 I/O）与「CPU 零增长且已停」（挂住）区分开。
    """
    try:
        with open("/proc/%d/stat" % int(pid), "r") as fh:
            # comm 字段可能含空格/括号 ⇒ 从最后一个 ')' 后切，后面依次是
            # state(0) ppid(1) pgrp(2) … utime(11) stime(12)。
            fields = fh.read().rsplit(")", 1)[1].split()
        return int(fields[11]) + int(fields[12])
    except Exception:  # noqa: BLE001 — 进程消失是常态，不是错误
        return None


def _proc_io_bytes(pid: int):
    """读子进程累计 IO 字节（read_bytes+write_bytes）。读不到 ⇒ None。

    T-10 第二信号：长 IO 任务（写大文件 / 大量网络/磁盘交互）CPU ticks 可能
    长时间不动，但字节数在涨——只看 ticks 就会误杀。判据同样是**增量**。

    为什么用 `read_bytes+write_bytes` 而不是 `rchar/wchar`：后者含 page cache
    命中与管道，几乎总是增长，会变成「永不判死」的假信号；前者只算真正落到
    块层的 IO，与「在干活」相关度高得多。
    """
    try:
        out = {}
        with open("/proc/%d/io" % int(pid), "r") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                if k in ("read_bytes", "write_bytes"):
                    out[k] = int(v.strip())
        if not out:
            return None
        return int(out.get("read_bytes", 0)) + int(out.get("write_bytes", 0))
    except Exception:  # noqa: BLE001 — 内核未开 taskstats/进程消失都算「读不到」
        return None


#: 心跳双信号判定（纯函数，便于 L0 用假时钟钉方向）。
#:
#: 返回 True 表示「判定挂住」。两个条件必须**同时**成立：
#:   ① 距 last_progress_at 已超 stall_s（时间维度）；
#:   ② 本轮 ticks 与 IO 字节都没增长（信号维度，任一增长就算有动静）。
#: 单调条件 ⇒ 长 IO（ticks 静默但 IO 涨）不误杀；忙循环（ticks 涨）不误杀；
#: 真挂住（两者都静默）才杀。
#: 信号为 None（采不到）时**不据此判死** —— 不知道不等于有问题。
def heartbeat_is_stalled(silent_s: float, stall_s: float,
                         ticks_grew, io_grew) -> bool:
    if silent_s < stall_s:
        return False
    if ticks_grew is True or io_grew is True:
        return False
    if ticks_grew is None or io_grew is None:
        # 任一信号采不到 ⇒ 不据此判死。与旧实现同口径（旧代码 `ticks is None: continue`）：
        # 「不知道」不等于「有问题」，宁可漏杀不可误杀（误杀会打断还在干活的长任务）。
        return False
    return True

#: 已确认补过列的目标库（`db.current_path()`），避免每个任务都跑一遍 PRAGMA。
_columns_ready = set()


def ensure_task_columns() -> list:
    """幂等补三列：先查 `PRAGMA table_info(tasks)`，缺哪列补哪列。

    返回本次**实际新增**的列名。已存在 ⇒ 不重复 ALTER、不报错；并发下另一进程刚加完
    （SQLite 的 duplicate column name）也一律吞掉 —— 判据是「跑两遍不炸」，不是「跑一遍成功」。
    """
    try:
        path = db.current_path()
    except Exception:  # noqa: BLE001 — 旧版 db 无 current_path
        path = None
    if path in _columns_ready and path is not None:
        return []
    try:
        have = {r["name"] for r in db.query("PRAGMA table_info(tasks)")}
    except Exception:  # noqa: BLE001 — 库未就绪 / 无 tasks 表：交给 ensure_schema
        return []
    added = []
    for col, decl in _TASK_COLUMNS_EXTRA:
        if col in have:
            continue
        try:
            db.execute("ALTER TABLE tasks ADD COLUMN %s %s" % (col, decl))
            added.append(col)
        except Exception:  # noqa: BLE001 — 并发重复列：视为已完成
            pass
    if path is not None:
        _columns_ready.add(path)
    return added


def _tiercfg_mod():
    """取 `tiercfg` 模块；取不到（并行开发未落地 / import 失败）⇒ None，调用方回落老行为。"""
    try:
        import tiercfg
    except Exception:  # noqa: BLE001
        return None
    return tiercfg


# ── T-13 进程级并发配额（per-agent + provider 联动）────────────────────────
#: agent_id -> (事件循环, Semaphore, cap)。`asyncio.Semaphore` 绑定创建它的事件循环，
#: 跨 loop 复用会抛 "bound to a different event loop"，所以换 loop / 换帽值都重建。
_agent_gates: Dict[str, tuple] = {}


def _agent_gate(agent_id: str):
    """取该 agent 的进程级信号量：返回 `(gate|None, cap, err)`。

    进程级 = 跨 run 共享，补 `MAX_CONCURRENCY` 只管单条 run 的缺口（N 条 run 同扇出
    到同一 agent 会叠加成 N×MAX_CONCURRENCY）。cap<=0（显式关闭 / 帽值非法读不到）
    ⇒ `(None, cap, err)`，调用方照旧直跑 —— 「不挡但记错」与 `blocked_providers()`
    的「读不到额度不挡」同口径。
    """
    iso_cap = 0
    try:
        iso = getattr(resilience, "isolation", None) if resilience.isolation_enabled() else None
        if iso is not None:
            iso_cap = int(iso.agent_cap(agent_id) or 0)
    except Exception:  # noqa: BLE001 —— 覆盖帽值读失败按未配置处理
        iso_cap = 0
    mod = _tiercfg_mod()
    fn = getattr(mod, "agent_concurrency_cap", None) if mod is not None else None
    if callable(fn):
        try:
            cap, err = fn()
        except Exception as e:  # noqa: BLE001 —— 帽值是增强，读失败不挡
            if iso_cap <= 0:
                return None, 0, "cap:%s" % type(e).__name__
            cap, err = iso_cap, ""
        try:
            cap = int(cap)
        except (TypeError, ValueError):
            if iso_cap <= 0:
                return None, 0, "cap:%r" % (cap,)
            cap, err = iso_cap, ""
    elif iso_cap > 0:
        cap, err = iso_cap, ""
    else:
        return None, 0, ""          # 旧版 tiercfg（并行开发未落地）⇒ 行为不变
    if iso_cap > 0:
        cap, err = iso_cap, ""
    if cap <= 0:
        return None, cap, err
    loop = asyncio.get_running_loop()
    got = _agent_gates.get(agent_id)
    if got is not None and got[0] is loop and got[2] == cap:
        return got[1], cap, ""
    gate = asyncio.Semaphore(cap)
    _agent_gates[agent_id] = (loop, gate, cap)
    return gate, cap, ""


def _model_provider(row) -> str:
    """任务实际模型的 provider（`vendor/model` 的前缀）；无模型 ⇒ 空串。

    与 `tasks_tiers._provider_ok()` 同一口径（`split("/", 1)[0]`），不另造 provider 表。
    """
    mid = str(row.get("model_planned") or row.get("model_choice") or "")
    return mid.split("/", 1)[0].strip() if "/" in mid else ""


def _provider_wait_budget_s() -> float:
    """blocked provider 的排队预算（秒）；每次派发现读，便于运维/测试调。"""
    try:
        return max(0.0, float(os.getenv("TASK_PROVIDER_WAIT_S") or 60.0))
    except (TypeError, ValueError):
        return 60.0


def _iso_record(agent_id: str, ok: bool, exc=None, *, rate_limited: bool = False) -> None:
    """T3-05：把单次派发结果记进 per-agent 隔离层；记账失败不得带倒任务。"""
    try:
        if not resilience.isolation_enabled():
            return
        iso = getattr(resilience, "isolation", None)
        if iso is None:
            return
        if ok:
            iso.record_success(agent_id)
            return
        limited = bool(rate_limited or
                       (exc is not None and resilience.is_rate_limited(exc)))
        iso.record_failure(agent_id, exc, rate_limited=limited)
    except Exception as e:  # noqa: BLE001 —— 记账是增强，失败只告警
        log.warning("[isolation] record failed: %s: %s", type(e).__name__, e)


def _iso_provider_remaining(provider: str) -> float:
    """T3-05：provider 限流窗剩余秒；未启用/读失败按 0（不挡）。"""
    try:
        if not resilience.isolation_enabled():
            return 0.0
        iso = getattr(resilience, "isolation", None)
        if iso is None:
            return 0.0
        return max(0.0, float(iso.provider_remaining_s(provider)))
    except Exception:  # noqa: BLE001
        return 0.0


async def _wait_provider_clear(run_id: str, row, agent_id: str) -> None:
    """已知 429/额度挡住的 provider 窗口内，先排队等它解除再派发。

    来源是 `tiercfg.blocked_providers()` 的现口径（闸门关 / 读不到 ⇒ `{}` ⇒ 直接过）。
    预算（`TASK_PROVIDER_WAIT_S`，默认 60s）耗尽 ⇒ 落 `provider_blocked_timeout` 事件后
    **照常派发**：排队是优化，不允许把 run 永久卡死（真正的止损在额度侧）。预算 <=0
    ⇒ 不等待、直接过。事件复用 `task_exec/parked`（execsem 已登记），靠 `detail.reason`
    区分 `provider_blocked_wait` / `provider_blocked_timeout`。
    """
    provider = _model_provider(row)
    if not provider:
        return
    mod = _tiercfg_mod()
    fn = getattr(mod, "blocked_providers", None) if mod is not None else None
    fn = fn if callable(fn) else None
    # T3-05：resilience.isolation 的 provider 限流窗与 tiercfg 闸门同口径排队；
    # 两者都不可用（旧版 tiercfg 且未启用隔离）⇒ 直接过，行为与改动前一致。
    if fn is None and _iso_provider_remaining(provider) <= 0:
        return
    budget = _provider_wait_budget_s()
    if budget <= 0:
        return
    deadline = time.monotonic() + budget
    poll = min(5.0, budget)
    waited = False
    while True:
        blocked = {}
        if fn is not None:
            try:
                blocked = fn() or {}
            except Exception:  # noqa: BLE001 —— 闸门故障不挡
                if _iso_provider_remaining(provider) <= 0:
                    return
        iso_rem = _iso_provider_remaining(provider)
        if provider not in blocked and iso_rem <= 0:
            return
        if time.monotonic() >= deadline:
            db.log_profile_event("task_exec", agent_id or "-", "parked", 0,
                                 trace_id=row.get("trace_id"),
                                 detail={"task": row["task_id"],
                                         "reason": "provider_blocked_timeout",
                                         "provider": provider})
            return
        if not waited:
            waited = True
            db.log_profile_event("task_exec", agent_id or "-", "parked", 0,
                                 trace_id=row.get("trace_id"),
                                 detail={"task": row["task_id"],
                                         "reason": "provider_blocked_wait",
                                         "provider": provider})
        wait_s = min(poll, max(0.0, deadline - time.monotonic()))
        if iso_rem > 0:
            wait_s = min(wait_s, iso_rem)
        await asyncio.sleep(max(0.001, wait_s))


def _timeout_s_for(tier) -> int:
    """该档位的超时秒数。优先 `tiercfg.timeout_for_tier`，取不到 ⇒ 全局 `TASK_TIMEOUT_S`。

    **绝不因函数缺失/抛异常而阻塞**：A 的改动没落地时，行为与改动前完全一致。
    """
    mod = _tiercfg_mod()
    fn = getattr(mod, "timeout_for_tier", None) if mod is not None else None
    if callable(fn):
        try:
            val = int(fn(tier))
        except Exception:  # noqa: BLE001
            return _tiers.TASK_TIMEOUT_S
        if val > 0:
            return val
    return _tiers.TASK_TIMEOUT_S


def _exec_timeout_s(tier, max_minutes) -> int:
    """派发墙钟超时（纯函数，便于 L0 钉死方向）。

    · 显式 `max_minutes` ⇒ **收紧**到它（尊重计划里的预算）；
    · 无预算（0/None）⇒ 档位超时只当下限，兜底到 `TASK_HARD_TIMEOUT_S`。
      旧实现把档位超时当硬墙（t2=600s）⇒ 还在干活的长任务被拦腰砍断：
      2026-11-30 实测 run acfcc06995 的 t1 在 kill 前 4s 心跳 ticks 仍在增长。
      真正的止损仍是心跳判据（CPU ticks 不增长才杀），墙钟只是防野跑的兜底。
    """
    t = _timeout_s_for(tier)
    try:
        mm = int(max_minutes or 0)
    except (TypeError, ValueError):
        mm = 0
    if mm > 0:
        return min(t, mm * 60)
    return max(t, _tiers.TASK_HARD_TIMEOUT_S)


def _prev_tier_of(tier) -> Optional[str]:
    """降一档。`tiercfg.prev_tier` 缺失/抛异常/已触底 ⇒ None（调用方保持原档）。"""
    mod = _tiercfg_mod()
    fn = getattr(mod, "prev_tier", None) if mod is not None else None
    if not callable(fn):
        return None
    try:
        return fn(tier) or None
    except Exception:  # noqa: BLE001
        return None


def _first_usable_of(tier, catalog, checked) -> Optional[str]:
    """该档位下第一个在清单里的模型；清单取不到 ⇒ None（调用方保留原模型，只降档号）。"""
    mod = _tiercfg_mod()
    fn = getattr(mod, "first_usable", None) if mod is not None else None
    if not callable(fn):
        return None
    try:
        tiers_cfg = mod.parse_tiers()
        model, _why = fn(tier, tiers_cfg, catalog, checked)
    except Exception:  # noqa: BLE001
        return None
    return model or None


def _estimate_tokens(prompt, response) -> int:
    """无 `usage` 时的 token 估算（可解释规则，不调用分词器）。

    规则：CJK 字符按 1 字符 = 1 token（保守下界），非 CJK 字符按
    `TOKENS_PER_CHAR`（4 字符/token）；两者相加，最小 1。
    旧版把中文也按 4 字符/token ⇒ 中文任务低估约 4 倍（实测 36 任务里 14 个数
    由估算而来，成本统计因此严重偏小）。仍是**下界**（不含工具调用/系统提示）。
    """
    text = "%s%s" % (prompt or "", response or "")
    cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff")
    return max(1, cjk + (len(text) - cjk) // TOKENS_PER_CHAR)


def _fix_retry_columns(run_id: str, task_id: str, exec_model, used_model,
                       tokens_estimated: int = 0, last_fail_kind=None,
                       tokens_source: Optional[str] = None) -> None:
    """补两条**新增**观测列：`model_sent`=本次实际下发值、`tokens_estimated`（+可选 `last_fail_kind`）。

    ⚠ **不写 `model` 列**：那是既有契约（adapter 回包观测值）。2026-11-03 集成裁决：
    「实发值」与「回包值」分成两列，才能同时答出「我们让谁跑」与「实际谁跑了」；
    把 `model` 改成实发值会吃掉 P0-a 的观测面（`test_task_attribution` 会红）。

    保留 `used_model` 形参只为调用点兼容（回包值仍由既有的 `model=?` UPDATE 写入）。
    """
    sets = ["model_sent=?", "tokens_estimated=?"]
    params: list = [exec_model, int(tokens_estimated)]
    if last_fail_kind is not None:
        sets.append("last_fail_kind=?")
        params.append(last_fail_kind)
    src = tokens_source or ("estimated" if tokens_estimated else "exact")
    sets.append("tokens_source=?")
    params.append(src)
    params += [run_id, task_id]
    try:
        db.execute("UPDATE tasks SET " + ",".join(sets) + " WHERE run_id=? AND task_id=?",
                   tuple(params))
    except Exception:  # noqa: BLE001 — 观测列写不进去不影响任务本身
        pass


def resume_expired_waits(now: Optional[str] = None) -> int:
    """§7-② **自愈**：把过期的等待态推到下一步。返回被处理的行数。

    · 未到唤醒上限 ⇒ 重新排队（pending）+ 拉起 runner（自愈，不靠人记得调 `/resume`）；
    · 到上限 ⇒ `failed`（`等待超时（已唤醒 N 次仍无输入）`）—— 「等不来」如实失败，
      而不是无限期地当一个看似正常的中间态。
    """
    now = now or _tiers._now()
    # 存量库可能还没补 `dispatch_seq`（新版本首次派发才 ALTER）⇒ 先幂等补齐，
    # 否则这里是**静默失败**：异常被 sweep 的 try/except 吞掉，等待态永远不会自愈。
    try:
        ensure_task_columns()
    except Exception:  # noqa: BLE001 — 补列失败走旧行为（不静默改结论）
        pass
    ph = ",".join("?" * len(_tiers.PARKED_STATUSES))
    rows = db.query("SELECT run_id, task_id, wake_count FROM tasks"
                    " WHERE status IN (%s) AND wait_until IS NOT NULL AND wait_until <= ?" % ph,
                    (*_tiers.PARKED_STATUSES, now))
    if not rows:
        return 0
    resumed_runs = set()
    for r in rows:
        if int(r["wake_count"] or 0) >= _tiers.MAX_WAKES:
            set_task_status(r["run_id"], r["task_id"], "failed", why="resume_expired_waits:max_wakes",
                            sets=[("error=?", ("等待超时（已唤醒 %d 次仍无输入）" % _tiers.MAX_WAKES,)),
                                  ("finished_at=?", (now,)), ("updated_at=?", (now,))])
        else:
            set_task_status(r["run_id"], r["task_id"], "pending", why="resume_expired_waits:wake",
                            sets=[("error=NULL", ()), ("wait_until=NULL", ()),
                                  ("wake_count=COALESCE(wake_count,0)+1", ()),
                                  ("dispatch_seq=COALESCE(dispatch_seq,0)+1", ()),
                                  ("updated_at=?", (now,))])
            resumed_runs.add(r["run_id"])
    for rid in resumed_runs:
        _start_runner(rid)
    return len(rows)


def runs_needing_runner() -> list:
    """有活干、期望在跑、但**没有活着的 runner 协程**的 run（自愈候选）。

    为什么需要（2026-11-30）：`_execute_run` 是 fire-and-forget 协程，一次未捕获
    异常（DB 忙 / 适配器意外）就让它静默死掉，而 run 行的 `desired_state` 仍是
    `running`、任务仍是 pending/running ⇒ 没有任何路径会重新拉起它。用户侧看到的
    就是「协同任务中途不跑了，也不自己继续」，只能重启 hub 或手点重试。

    只认 `desired_state='running'`：正常收敛的 run 在 return 前被置 `done`；暂停/取消、
    等待态分别是 `paused`/`cancelled`/`waiting`，都不在自愈面内（重启也不续）。
    """
    try:
        rows = db.query(
            "SELECT DISTINCT t.run_id FROM tasks t JOIN task_runs r ON r.run_id=t.run_id"
            " WHERE t.status IN ('pending','running')"
            " AND COALESCE(r.desired_state,'')='running'")
    except Exception:  # noqa: BLE001 — 旧库/列缺失：不自愈也不报错
        return []
    out = {r["run_id"] for r in rows}
    # 另一种停摆：run 已收敛（desired_state=done）但仍有 `上游失败` 的 blocked 行，
    # 而它们的依赖现在全部交付（人工 accept / 修复重跑之后）。只靠循环内复活救不了 ——
    # 收尾后那个循环已经不在了。这里按**数据现状**找出它们并重拉一次：
    # 真的还有上游失败 ⇒ 重拉的循环会立即重新置 blocked，不会假绿。
    try:
        blocked = db.query("SELECT t.run_id,t.task_id,t.deps,COALESCE(r.desired_state,'') ds"
                           " FROM tasks t LEFT JOIN task_runs r ON r.run_id=t.run_id"
                           " WHERE t.status='blocked' AND t.error='上游失败'")
        if blocked:
            st = {(r["run_id"], r["task_id"]): r["status"]
                  for r in db.query("SELECT run_id,task_id,status FROM tasks")}
            for r in blocked:
                if r.get("ds") in ("paused", "cancelled"):
                    continue   # 人主动停的 run 不擅自拉起
                deps = json.loads(r["deps"] or "[]")
                if deps and all(st.get((r["run_id"], d)) in _tiers.DEP_OK_STATUSES
                                for d in deps):
                    out.add(r["run_id"])
    except Exception:  # noqa: BLE001 — 增强路径：解析/查询失败就当没发现
        pass
    live_out = []
    for rid in out:
        t = _runners.get(rid)
        if t is not None and not t.done():
            continue
        live_out.append(rid)
    return live_out


def _arm_deadline(run_id: str) -> None:
    """给 run 装一个墙钟截止（已装则不重装）。

    2026-12-17（协同 A5）：只在「开始/恢复执行」时装。挂起时清空、恢复时重给，
    这样等人/等审批的时间不计入执行预算（否则 2 小时一到就把合法等待杀了）。
    """
    if _tiers.RUN_DEADLINE_S <= 0:
        return
    try:
        ensure_run_columns()
        rows = db.query("SELECT deadline_at FROM task_runs WHERE run_id=?", (run_id,))
        if not rows or str(rows[0].get("deadline_at") or "").strip():
            return
        db.execute("UPDATE task_runs SET deadline_at=?,parked_at=NULL WHERE run_id=?",
                   (_tiers.deadline_from(_tiers._now()), run_id))
    except Exception as e:  # noqa: BLE001 — 截止是护栏，写不进去不得带倒拉起
        log.warning("[deadline] run=%s 装截止失败：%s: %s", run_id, type(e).__name__, e)


def _run_deadline_passed(run_id: str) -> bool:
    """当前 run 是否已过执行截止。读不到 ⇒ False（判不了不杀）。"""
    try:
        rows = db.query("SELECT deadline_at FROM task_runs WHERE run_id=?", (run_id,))
    except Exception:  # noqa: BLE001
        return False
    if not rows:
        return False
    return _tiers.deadline_passed(rows[0].get("deadline_at"))


def _fail_open_run(run_id: str, reason: str, stop_reason: str) -> int:
    """把一条 run 的未终态任务收尸为 failed，并落显式 stop_reason。返回改动行数。

    只用于「run 级不可继续」的两种情况：执行截止、等待超时。任务级失败仍走
    `set_task_status`；这里逐行经统一入口收尸（T2-01），保留逐任务状态守卫。
    """
    now = _tiers._now()
    # 已全终态的 run **不动**：它可能只是 runner 死在收尾前（任务都成功），
    # 这种情况下写 stop_reason=deadline 会把「成功」误标成超时。
    try:
        open_n = int(db.query(
            "SELECT COUNT(*) c FROM tasks WHERE run_id=?"
            " AND status NOT IN ('success','failed','blocked','cancelled')",
            (run_id,))[0]["c"] or 0)
    except Exception:  # noqa: BLE001
        open_n = 1
    if not open_n:
        try:
            db.execute("UPDATE task_runs SET desired_state='done',deadline_at=NULL,"
                       "parked_at=NULL WHERE run_id=?", (run_id,))
        except Exception:  # noqa: BLE001
            pass
        return 0
    n = 0
    try:
        rows = db.query(
            "SELECT task_id FROM tasks WHERE run_id=?"
            " AND status NOT IN ('success','failed','blocked','cancelled')",
            (run_id,))
        for r in rows:
            n += set_task_status(
                run_id, r["task_id"], "failed", why="fail_open_run:%s" % stop_reason,
                sets=[("error=?", (reason[:500],)), ("finished_at=?", (now,)),
                      ("updated_at=?", (now,))],
                where_extra=("status NOT IN ('success','failed','blocked','cancelled')", ()))
    except Exception as e:  # noqa: BLE001
        log.warning("[deadline] run=%s 收尸失败：%s: %s", run_id, type(e).__name__, e)
        return 0
    try:
        db.execute("UPDATE task_runs SET desired_state='done',stop_reason=?,"
                   "deadline_at=NULL,parked_at=NULL WHERE run_id=?", (stop_reason, run_id))
        db.log_profile_event("task_run", "runner", stop_reason, 0, trace_id=run_id,
                             detail={"run": run_id, "reason": reason[:200], "failed": n})
    except Exception:  # noqa: BLE001 — 留痕失败不得带倒收尸
        pass
    try:
        import run_summary as _rs
        _rs.persist(run_id)
    except Exception:  # noqa: BLE001
        pass
    return n


def _start_runner(run_id: str):
    _set_desired(run_id, "running")
    _arm_deadline(run_id)
    old = _runners.get(run_id)
    if old and not old.done():
        return  # 已在跑
    t = asyncio.create_task(_execute_run(run_id))
    _runners[run_id] = t
    t.add_done_callback(lambda _f: _runners.pop(run_id, None))


def _chat_arity(fn) -> int:
    """chat_fn 能接几个**位置参数**（≥4 才能收 model）。取不到签名就当 3（保守）。

    为什么要探测而不是直接传：`set_context` 的接线方不止一处（main.py 的对话通道、
    cron、L0 用例），有的只写 3 参 lambda。直接多传一个参数会 TypeError，
    而「重试一次」的写法会在已花钱之后才炸 ⇒ 只能事前问签名。
    """
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return 3
    n = 0
    for p in params:
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            n += 1
        elif p.kind == p.VAR_POSITIONAL:
            return 99
    return n


def _accepts_kwarg(fn, name: str) -> bool:
    """callable 收不收这个关键字参数（显式声明或 `**kwargs` 都算）。

    与 `_chat_arity` 同一套理由：`set_context` 的接线方不止一处，有的只写
    3 参 lambda。多传一个它不认识的 kwarg 会 TypeError，而那时钱已经花掉了。
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == p.VAR_KEYWORD for p in params.values())


def _third_param_name(fn) -> str:
    """第 3 个位置参数名（chat_fn 的第三位在历史上被当作 session/trace 混用）。"""
    try:
        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return ""
    return params[2].name if len(params) >= 3 else ""


async def _call_chat(chat_fn, agent_id: str, prompt: str, tag: str,
                     model: Optional[str], tier=None, trace_id: Optional[str] = None,
                     exec_timeout_s: Optional[float] = None):
    """按 chat_fn 的实际签名决定要不要把选型模型/派发标签传下去。

    传不下去时**不报错**（拆解意图不等于执行契约），但这条事实是可查的：
    `model_choice` 有值而 `model`（实发回包）是另一个值，就是「选了没生效」的证据。

    超时（2026-10-29）：adapter 一侧必须**晚于**外层 `asyncio.wait_for` 超时，
    否则 TASK_TIMEOUT_S 这道闸永不触发 —— 症状是所有长任务都被记成「执行者失败」，
    归因错一层（真实原因是客户端 120s 先断）。

    `tag`（2026-11-21）：CLI 适配器把子进程登记到 `live_processes()` 时用它做键，
    心跳判死（CPU ticks 无增长）靠 `"task-<run>-<task>"` 找回 pid。不传 ⇒ 登记表里
    tag 恒空 ⇒ 心跳永远采不到 pid，600s 满超时升级形同虚设（实测 11-03 仍复现）。
    """
    kw: Dict[str, Any] = {}
    if _accepts_kwarg(chat_fn, "timeout_s"):
        # 2026-11-03 缺陷1：adapter 侧超时按档位走（tier 未知 ⇒ 回落 TASK_TIMEOUT_S）。
        # 2026-11-30 缺陷5（本轮）：**必须用本次派发的真实墙钟** `_tout`（无预算时
        # = TASK_HARD_TIMEOUT_S=1800），而不是档位超时（t3=900）。旧写法让 adapter
        # 的 900+30 先杀，外层 1800 永远不触发 ⇒ v0.13.226 的「墙钟兜底」是死代码。
        # 余量 60s：adapter 必须晚于外层 `wait_for`，这样归因落在「超时熔断 Ns」而不是
        # 「adapter 超时」——后者会被误读成执行者的错。
        base = exec_timeout_s if (exec_timeout_s or 0) > 0 else _timeout_s_for(tier)
        margin = 60 if exec_timeout_s else 30
        kw["timeout_s"] = base + margin
    third = _third_param_name(chat_fn)
    # 第三方 chat_fn 的第三位有的叫 session_id、有的叫 trace_id：按名字给值，
    # 否则「tag 占位 + trace_id 关键字」会在 `trace_id` 形参上撞成 TypeError。
    third_val = trace_id if (third == "trace_id" and trace_id is not None) else tag
    if _accepts_kwarg(chat_fn, "tag") and third != "tag":
        kw["tag"] = tag
    if trace_id is not None and third != "trace_id" and _accepts_kwarg(chat_fn, "trace_id"):
        kw["trace_id"] = trace_id
    if model and _chat_arity(chat_fn) >= 4:
        return await chat_fn(agent_id, prompt, third_val, model, **kw)
    return await chat_fn(agent_id, prompt, third_val, **kw)


async def _prepare_prompt(run_id: str, row: dict) -> str:
    """拼装执行 prompt：上游产物注入 + 上一次验证失败的提示。

    2026-10-31 从 `_run_task`（277 行）拆出，纯拼装、不写库，便于单测。
    """
    # 2026-12-17（协同 A3）：调度把 `submitted` 当已交付（DEP_OK_STATUSES），但这里
    # 只取 `success` ⇒ 判官拦成待复核的上游会被下游**空手**消费（实测 t7/t8 产物 23KB，
    # 下游却拿不到）。两端口径必须一致；待复核的内容必须带显式标记，不能让下游
    # 误以为是已被接受的结论。
    # `SELECT *` 而不是点名列：L0 夹具/老库不一定有 deliverable 等扩展列，
    # 点名会在缺列时直接抛（实测 test_task_restart_recovery 两条用例）。
    ups = db.query("SELECT * FROM tasks WHERE run_id=?"
                   " AND status IN ('success','submitted')", (run_id,))
    # 2026-12-17（协同 A3）：调度把 `submitted` 当已交付（DEP_OK_STATUSES），但这里
    # 只取 `success` ⇒ 判官拦成待复核的上游会被下游**空手**消费（实测 t7/t8 产物 23KB，
    # 下游却拿不到）。两端口径必须一致；待复核的内容必须带显式标记，不能让下游
    # 误以为是已被接受的结论。
    upstream = {u["task_id"]: u for u in ups}
    prompt = row.get("action") or row["prompt"]
    dep_outputs = []
    for d in json.loads(row["deps"] or "[]"):
        u = upstream.get(d)
        if not u:
            continue
        block = _tiers.format_upstream(d, u.get("output") or "")
        if str(u.get("status") or "") == "submitted":
            why = str(u.get("verify_reason") or "待复核").strip()[:160]
            block = ("⚠ 上游 %s 尚未被接受（%s），以下内容仅供参考、不得当作已验收结论：\n"
                     % (d, why)) + block
        # 文件式交接（Anthropic 实践）：文本会被 6000 字总预算截断，完整产物路径
        # 必须单独给出，下游才能回去读原文。
        if str(u.get("deliverable") or "").strip():
            block += "\n（上游产物文件：%s）" % u["deliverable"]
        dep_outputs.append(block)
    if dep_outputs:
        # 2026-12-16（协同 v3）：多个上游按**总预算**压缩（默认 6000 字符），
        # 超预算保留头尾并带显式省略标记，避免汇总/下游重复吞下全部上游全文。
        prompt = (f"总目标：{row['goal']}\n\n你的子任务：{prompt}\n\n"
                  + _tiers.compact_handoff_blocks(dep_outputs))
    elif row.get("goal"):
        prompt = f"总目标：{row['goal']}\n\n你的子任务：{prompt}"

    # ── 2026-11-29：计划契约 + 共享 brief ──────────────────────────────
    # 12 个子任务各自带 4000 字上游产物 = 同一段上下文重复计费十几次。
    # 改成：落一份 run brief，任务只带路径 + 自己那一段。
    try:
        from adapters.cli_agent import DEFAULT_CWD
        root = DEFAULT_CWD
    except Exception:  # noqa: BLE001
        root = ""
    if root:
        brief_path = os.path.join(root, "work", "collab", str(row.get("run_id") or ""),
                                  "brief.md")
        if os.path.isfile(brief_path):
            prompt = ("共享 run brief：%s（开工前先读；它含目标、任务表与纪律）\n\n"
                      % brief_path) + prompt
    accept = row.get("accept_json") or ""
    if accept:
        try:
            accept = json.loads(accept)
        except (TypeError, ValueError):
            pass
    if accept:
        prompt += "\n\n验收条件（必须给出可核证据）：%s" % (
            json.dumps(accept, ensure_ascii=False) if not isinstance(accept, str) else accept)
    if row.get("deliverable"):
        prompt += "\n\n产物路径：%s" % row["deliverable"]
    # 2026-12-17（B2）：输入/产物分开告知，避免执行者把只读输入当产物去“修改”。
    try:
        _reads = json.loads(row.get("reads") or "[]")
    except (TypeError, ValueError):
        _reads = []
    try:
        _writes = json.loads(row.get("writes") or "[]")
    except (TypeError, ValueError):
        _writes = []
    if _reads:
        prompt += "\n\n必须先读（输入，不要修改）：%s" % ", ".join(str(x) for x in _reads)
    if _writes:
        prompt += "\n\n本任务产物（需创建/修改）：%s" % ", ".join(str(x) for x in _writes)
    if row.get("rollback"):
        prompt += "\n失败回退：%s" % row["rollback"]
    if row.get("checkpoint"):
        prompt += "\n进度检查点：%s" % row["checkpoint"]
    prompt += ("\n\n完成时回报：产物路径 + 验收证据（命令输出/引用来源/文件清单）；"
               "只回“完成”或“已处理”不算完成。")

    # ── B3：上一次验证失败的提示（自动重试时带上，否则重跑就是原样再赌一次）──
    attempts_done = int(row.get("attempts") or 0)
    if attempts_done:
        prompt = ("—— 上一次验证未通过（自动重试 %d/%d）：%s ——\n\n"
                  % (attempts_done, _tiers.MAX_AUTO_RETRY,
                     str(row.get("verify_reason") or "")[:300])) + prompt

    # ── 重启恢复注记：放最前（它定的是「先核对现场再动手」的总纪律，优先于其余上下文）──
    note = str(row.get("recovery_note") or "").strip()
    if note:
        prompt = "—— 上一次执行被服务重启中断 ——\n%s\n\n" % note + prompt
    return prompt


def _resolve_exec_target(run_id: str, row: dict, attempts_done: int) -> Tuple[str, Optional[str]]:
    """升档决议：第 N 次重试换一档（模型优先、其次 agent），换不动就写明原因。

    返回 `(agent_id, model)`。副作用：升档成功时改写 tasks.agent_id 并记 escalate 事件
    （`agent_id` 必须同步改写，否则展示面与实际执行者不一致 —— v0.13.177 实弹）。
    """
    exec_agent = row["agent_id"]
    # 三列三口径：model_planned（按档位决议）> model_choice（Leader 显式）>
    # None（用该 agent 自己的默认）。执行前一律以"决议值"为准。
    exec_model = row.get("model_planned") or row.get("model_choice")
    # 模型回退是**已裁决的显式选择**：本次不再让「按 attempts 升档」把它覆盖掉，
    # 否则自动换模型的结论会被下一档降级/升档改写（同一任务来回换）。
    forced_fallback = str(row.get("tier_reason") or "").startswith("model_fallback")
    if exec_model == _tiers.AGENT_DEFAULT_MODEL:
        exec_model = None          # 哨兵：不传 --model，用 agent 自己的默认模型
    cat, cat_ok = _tiers._catalog_snapshot()
    # ── 2026-11-21：派发前先验「选型还活着」──────────────────────────────
    # 拆解→执行之间网关清单会变（实测 agnes 48h 内被摘牌）。不当场换，执行就以
    # unknown model / 空输出收场，再靠失败路径换模型多烧一轮。这里提前一步；
    # 换不动（清单不可用/非 CCR 域/候选已试尽）⇒ 不动，保持旧行为。
    if exec_model and not forced_fallback and exec_agent in _tiers._ccr_model_agents():
        if cat_ok and cat and exec_model not in cat:
            tried = _tiers.parse_models_tried(row.get("models_tried"))
            if exec_model not in tried:
                tried.append(exec_model)
            repl = _tiers.model_fallback_target(exec_agent, row.get("tier"), tried,
                                                catalog=cat, catalog_checked=True)
            if repl:
                db.execute("UPDATE tasks SET model_planned=?,tier_reason=?,models_tried=?,"
                           "updated_at=? WHERE run_id=? AND task_id=?",
                           (repl, "model_unavailable:dispatch",
                            json.dumps(tried, ensure_ascii=False), _tiers._now(),
                            run_id, row["task_id"]))
                db.log_profile_event("task_exec", exec_agent, "model_switch", 0,
                                     trace_id=row["trace_id"],
                                     detail={"task": row["task_id"],
                                             "stage": "dispatch",
                                             "from_model": exec_model, "to_model": repl,
                                             "tried": tried})
                row["model_planned"] = repl
                exec_model = repl
    # ── 2026-11-03 缺陷2：超时后**降一档**（不是升档）──────────────────
    # 超时的语义是「任务太重 / 预算不够」，升档只会更慢更难在预算内跑完
    # （实测 run 159ae98077 t2：codex+t3 超时 600s → 升档 claude-code + t3 再超 600s，
    #  两轮共 20 分钟零产出）。此处只对 `last_fail_kind='timeout'` 生效；其它失败仍走
    # `escalate_target` 的升档逻辑，逐字不变。
    if str(row.get("last_fail_kind") or "") == "timeout":
        nxt = _prev_tier_of(row.get("tier"))
        if nxt:
            new_model = _first_usable_of(nxt, cat, cat_ok) or exec_model
            db.execute("UPDATE tasks SET tier=?,tier_reason=?,model_planned=?,"
                       "escalated_from_model=?,updated_at=? WHERE run_id=? AND task_id=?",
                       (nxt, "downgrade:timeout", new_model, exec_model, _tiers._now(),
                        run_id, row["task_id"]))
            db.log_profile_event("task_exec", exec_agent, "downgrade", 0,
                                 trace_id=row["trace_id"],
                                 detail={"task": row["task_id"], "reason": "timeout",
                                         "from_tier": row.get("tier"), "to_tier": nxt,
                                         "from_model": exec_model, "to_model": new_model,
                                         "attempt": attempts_done})
            return exec_agent, new_model
    if not forced_fallback:
        esc = _tiers.escalate_target(exec_agent, exec_model, attempts_done,
                              _tiers._known_agent_ids(),
                              tier=row.get("tier"), catalog=cat, catalog_checked=cat_ok)
    else:
        esc = {"changed": False}
    if esc["changed"]:
        exec_agent, exec_model = esc["agent_id"], esc["model"]
        db.execute("UPDATE tasks SET agent_id=?,escalated_from_agent=?,escalated_from_model=?,"
                   "updated_at=? WHERE run_id=? AND task_id=?",
                   (exec_agent, esc["from_agent"], esc["from_model"], _tiers._now(),
                    run_id, row["task_id"]))
        db.log_profile_event("task_exec", exec_agent, "escalate", 0,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "reason": esc["reason"],
                                     "from_agent": esc["from_agent"],
                                     "from_model": esc["from_model"],
                                     "tier": row.get("tier"),
                                     "attempt": attempts_done})
    return exec_agent, exec_model


async def _attach_retrieval(run_id: str, row: dict, prompt: str, exec_agent: str) -> str:
    """B1 接单前置检索 + 技能说明书注入，把线索拼进 prompt 并落 retrieval_json。

    失败/超时一律降级（不阻塞），但**必须留下痕迹**（retrieval_json 里的 error）。
    2026-10-31 从 `_run_task` 拆出：这段是「取增强」，与执行/结算无关。
    """
    rmeta: Dict[str, Any] = {}
    if _tiers.TASK_RETRIEVAL:
        block, rmeta = await _tiers._retrieval_for(row.get("goal") or "", prompt,
                                            row.get("agent_id") or "")
        if block:
            prompt = block + "\n\n" + prompt
    if _tiers.TASK_SKILL_INJECT:
        sblock, smeta = await _tiers._skill_inject_for(row.get("goal") or "", row["prompt"] or "",
                                                exec_agent)
        if sblock:
            prompt = sblock + "\n\n" + prompt
        rmeta = dict(rmeta or {})
        rmeta["skill_inject"] = smeta
    if rmeta:
        try:
            db.execute("UPDATE tasks SET retrieval_json=?,updated_at=? "
                       "WHERE run_id=? AND task_id=?",
                       (json.dumps(rmeta, ensure_ascii=False)[:6000], _tiers._now(),
                        run_id, row["task_id"]))
        except Exception:  # noqa: BLE001 — 落库失败不得带倒子任务（检索是增强）
            pass
    return prompt


#: 已调度过的 run（进程内去重：同一 run 可能被重试/重拆反复收敛）。
_cost_scheduled: set = set()

#: 回填开关（用户令 2026-11-27：「成本自动回填」）。off 时只保留手动端点。
_COST_AUTOFILL = ("1", "true", "yes", "on")


def _cost_autofill_enabled() -> bool:
    return (os.getenv("COST_AUTOFILL", "on") or "on").strip().lower() in _COST_AUTOFILL


def _schedule_cost_backfill(run_id: str) -> None:
    """run 收敛后在后台线程回填 magpie 账本成本（幂等，失败重试 1 次）。

    为什么后台线程而不是 await：
      ① 账本 `usage.jsonl` 落盘比 hub 记账晚 1~3 秒，立即读会得到「无候选」；
      ② 回填要读 4.6MB 账本，同步做会把 run 收尾拖慢；
      ③ `db` 是 `check_same_thread=False` + 全局锁（`src/db.py:288/385`），
         后台线程写库是既有支持的用法，不是新开一条通道。
    为什么去重：重拆/重试会让同一 run_id 多次收敛，重复调度只是白读账本。
    """
    if not _cost_autofill_enabled():
        return
    if run_id in _cost_scheduled:
        return
    _cost_scheduled.add(run_id)

    def _work() -> None:
        import time
        try:
            import cost_backfill
        except Exception as e:  # noqa: BLE001
            log.warning("[cost] 回填模块不可用：%s: %s", type(e).__name__, e)
            return
        for attempt, delay in ((1, 3.0), (2, 8.0)):
            time.sleep(delay)
            try:
                out = cost_backfill.backfill_run(db, run_id)
            except Exception as e:  # noqa: BLE001
                log.warning("[cost] run=%s 第 %d 次回填异常：%s: %s",
                            run_id, attempt, type(e).__name__, e)
                continue
            if out.get("updated"):
                log.info("[cost] run=%s 回填 %d/%d（read_error=%s）",
                         run_id, out["updated"], out.get("total"), out.get("read_error") or "-")
                return
            if attempt == 2:
                log.info("[cost] run=%s 无可回填候选（%s）", run_id,
                         (out.get("tasks") or [{}])[0].get("reason") or "-")

    threading.Thread(target=_work, name="cost-backfill-%s" % run_id[:8],
                     daemon=True).start()


# ── T2-02：Task Attempt 明细 ─────────────────────────────────────────────
# 一次派发 = 一行，保留历史（只 INSERT 一次 + 结算时 UPDATE 一次）。
# `tasks.attempts` 聚合列语义不变（只在 verifier 失败自动重试 / 升档重试时 +1），
# 这里只管「谁、在什么时候、拿什么模型、带什么 prompt、判了什么结论」。
def _sync_attempt_event(attempt_id) -> None:
    """T6-01：attempt 状态同步进统一事件表（best-effort，绝不影响派发/结算）。"""
    if not attempt_id:
        return
    try:
        import event_model
        event_model.sync_attempt(attempt_id)
    except Exception as e:  # noqa: BLE001
        log.debug("[unified_events] attempt sync failed id=%s: %s: %s",
                  attempt_id, type(e).__name__, e)


def _attempt_start(run_id: str, row: dict, exec_agent, exec_model,
                   prompt: str) -> Optional[str]:
    """派发前写一行 attempt（status='running'）。失败只记日志，不带倒派发。"""
    try:
        task_id = row["task_id"]
        got = db.query("SELECT COUNT(*) AS n FROM task_attempts WHERE run_id=? AND task_id=?",
                       (run_id, task_id))
        seq = int(((got[0].get("n") if got else 0) or 0)) + 1
        attempt_id = "%s:%s:%d" % (run_id, task_id, seq)
        db.execute(
            "INSERT INTO task_attempts (attempt_id, run_id, task_id, agent_id, model,"
            " prompt_hash, started_at, status) VALUES (?,?,?,?,?,?,?,?)",
            (attempt_id, run_id, task_id, exec_agent, exec_model,
             hashlib.sha256(str(prompt or "").encode("utf-8")).hexdigest(),
             _tiers._now(), "running"))
        _sync_attempt_event(attempt_id)
        return attempt_id
    except Exception as e:  # noqa: BLE001 — 观测面不许影响任务本身
        log.warning("[attempt] 写入失败 run=%s task=%s：%s: %s",
                    run_id, row.get("task_id"), type(e).__name__, e)
        return None


def _external_run_id(result) -> Optional[str]:
    """T5-02：取外部执行侧 run id（上游 response id 等），供 attempt 关联对账。"""
    if not isinstance(result, dict):
        return None
    val = result.get("external_run_id") or result.get("run_id")
    if not val:
        return None
    return str(val)[:200]


def _attempt_finish(attempt_id, status, *, execution_result=None, verification_result=None,
                    tokens=None, error=None, retry_reason=None, artifact_refs=None,
                    external_run_id=None) -> None:
    """结算一次 attempt（只 UPDATE 一次；`cost` 暂不写，由成本回填侧补）。"""
    if not attempt_id:
        return
    try:
        def _clip(v, n):
            return None if v is None else str(v)[:n]
        db.execute(
            "UPDATE task_attempts SET finished_at=?, status=?, execution_result=?,"
            " verification_result=?, tokens=?, error=?, retry_reason=?, artifact_refs=?,"
            " external_run_id=COALESCE(?, external_run_id)"
            " WHERE attempt_id=?",
            (_tiers._now(), status,
             _clip(execution_result, 20000), _clip(verification_result, 2000),
             (int(tokens) if tokens is not None else None),
             _clip(error, 500), _clip(retry_reason, 200), _clip(artifact_refs, 2000),
             _clip(external_run_id, 200), attempt_id))
        _sync_attempt_event(attempt_id)
    except Exception as e:  # noqa: BLE001
        log.warning("[attempt] 结算失败 id=%s：%s: %s", attempt_id, type(e).__name__, e)


def _attempt_exec_summary(result: dict) -> str:
    """执行结果摘要（JSON 文本）：只留复盘用得上的字段，不落全文。"""
    try:
        return json.dumps({
            "success": bool(result.get("success")),
            "waiting": result.get("waiting"),
            "error": (str(result.get("error") or "")[:500] or None),
            "response": str(result.get("response") or "")[:2000],
            "model": result.get("model"),
            "usage": result.get("usage") or None,
            "external_run_id": _external_run_id(result),
        }, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return ""


def _attempt_refs(snap_ctx) -> Optional[str]:
    """文件快照引用（JSON 数组文本）；没抓到快照 ⇒ None。"""
    if isinstance(snap_ctx, dict) and snap_ctx.get("ok") and snap_ctx.get("target"):
        try:
            return json.dumps([snap_ctx["target"]], ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return None
    return None


async def _settle_self_failure(run_id: str, row: dict, result: dict, attempts_done: int,
                             exec_agent: str, exec_model, dur: int, spent_tokens: int,
                             used_model, attempt_id=None, artifact_refs=None) -> bool:
    """执行者自称失败时的结算：过一遍独立复核并留痕；能升档就排重试。

    返回 True 表示已处理（调用方直接 return），False 表示执行者其实报了 success
    （调用方继续走④的验证分支）。2026-10-31 从 `_run_task` 拆出。
    """
    # ③ 自称失败：**失败方向仍保守**（不因产物非空就升级），但必须过一遍独立复核并留痕。
    #    §7-④：执行者不得自证 success（④），也**不得自证 fail**（本支）——旧实现直接 failed、
    #    不看产物、不留结论 ⇒「其实产物合格」被静默掩盖、事后不可复核。
    if not result.get("success"):
        err = (result.get("error") or "unknown")[:500]
        kind = row.get("verify_kind") or verifier.DEFAULT_KIND
        produced = str(result.get("response") or "")
        if not produced.strip():
            # 2026-11-27（协同失败复盘）：**没产物就没有可复核的东西**。
            # 旧实现仍跑一遍 verifier，得到 `insufficient(nonempty): no_output` 并写进
            # 同一行 ⇒ 读起来像「执行者失败 + verifier 也失败」两件事，实际只有一件：
            # 执行者根本没回产物（实测 4 条任务都是这样）。此处直接记单项原因，
            # 同时**不置 verifying**（避免界面上看一眼「复核中」又立刻变失败）。
            reason = ("executor_claimed_failure; no_output"
                      "（执行者自述失败且未回产物）: %s" % err)[:500]
            status_v, verify_ms, event = "skipped", 0, "fail"
        else:
            # §7-①：复核走**线程**（`to_thread`）而非就地同步调用 —— 否则协程从不 yield，
            # 置下的 `verifying` 在 DB 上没人读得到。
            set_task_status(run_id, row["task_id"], "verifying", why="settle_self_failure:verify",
                            sets=[("verify_started_at=?", (_tiers._now(),)),
                                  ("updated_at=?", (_tiers._now(),))])
            v0 = asyncio.get_event_loop().time()
            verdict = await asyncio.to_thread(verifier.verify, kind,
                                              output=produced,
                                              expect=row.get("verify_expect"))
            verify_ms = int((asyncio.get_event_loop().time() - v0) * 1000)
            status_v = verdict["status"]
            if status_v == verifier.STATUS_PASS:
                reason = ("executor_claimed_failure_but_output_verified: %s" % err)[:500]
                event = "mismatch"
            else:
                gaps = "; ".join("%s: %s" % (g["id"], g["detail"]) for g in verdict["gaps"])
                reason = ("executor_claimed_failure; verifier %s (%s): %s"
                          % (status_v, kind, gaps))[:500]
                event = "fail"
        # ── 执行者自身失败也走升档重试（v0.13.177）──
        # 2026-10-29 实弹：dsh 连吃两次 `RATE_LIMIT 429` → 这条分支**直接写 failed**，
        # 绕过了下面 verifier 失败分支的 `should_retry` ⇒ 整条 run 的 t2/t3 一次都不重试，
        # t4 因为上游 failed 变 blocked，汇总永远跑不到。而 429 恰恰是「换一家就活」
        # 的典型场景 —— 不重试等于把可恢复故障记成终态。
        # 判据用 `escalate_target` 的 `changed`：**没有升档路径就不重试**（同 agent 同模型
        # 原地再赌一次是纯浪费，那正是 v0.13.174 之前的错）。
        if _tiers._schedule_exec_retry(run_id, row, err, reason, attempts_done,
                                exec_agent, exec_model, dur=dur,
                                spent_tokens=spent_tokens, used_model=used_model,
                                kind=kind):
            _attempt_finish(attempt_id, "retry", retry_reason="settle_self_failure",
                            error=err, verification_result=reason,
                            tokens=spent_tokens, artifact_refs=artifact_refs,
                            external_run_id=_external_run_id(result))
            return True
        # ⚠ 口径冲突处理（2026-10-16）：P0-b 的契约是「**没过 verifier（含自述失败）的路径
        #   `verdict` 必须 NULL**」，而 P0-b 闸门 `test_verdict_null_on_self_reported_failure`
        #   钉着这一条。所以本条修复**不写 `verdict`**（保持 NULL），复核结论落 `verify_reason`
        #   + `mismatch` 事件 —— 目的（**不再静默**）达到了，且不破别人的契约。
        set_task_status(run_id, row["task_id"], "failed", why="settle_self_failure:fail",
                        sets=[("error=?", (err,)), ("verify_reason=?", (reason,)),
                              ("verify_ms=?", (verify_ms,)), ("duration_ms=?", (dur,)),
                              ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                              ("model=?", (used_model,)), ("finished_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
        db.log_profile_event("task_exec", row["agent_id"], event, dur,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "verify": kind,
                                     "verify_status": status_v, "claimed_failure": True})
        _attempt_finish(attempt_id, "failed", error=err, verification_result=reason,
                        tokens=spent_tokens, artifact_refs=artifact_refs,
                        external_run_id=_external_run_id(result))
        return True
    return False


def _check_accept(row: dict, output: str) -> Optional[dict]:
    """执行契约验收：artifact 存在/大小/子串、text 子串、json 键。返回 verifier 形状。

    与 `artifact_verify` 的分工：它检查 `files` 是否被真实改动（防“说做了没做”）；
    这里检查任务自己声明的 `deliverable/accept`（防“产物不是交付物”）。
    两者都只给**确定反证**才判 fail；判不了（无 accept）返回 None，交回原 verdict。
    """
    raw = row.get("accept_json") or ""
    try:
        accept = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or [])
    except (TypeError, ValueError):
        accept = []
    if not isinstance(accept, list):
        accept = []
    deliverable = str(row.get("deliverable") or "").strip()
    if deliverable and not accept:
        accept = [{"kind": "artifact", "path": deliverable}]
    if not accept:
        return None
    root = _artifact_cwd()
    gaps: List[dict] = []
    checked = 0
    text = str(output or "")
    for item in accept:
        if isinstance(item, str):
            item = {"kind": "text", "contains": item}
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "artifact").lower()
        if kind == "artifact":
            rel = str(item.get("path") or deliverable or "").strip()
            if not rel:
                continue
            checked += 1
            target = Path(rel)
            if not target.is_absolute():
                target = Path(root) / rel
            try:
                target.resolve().relative_to(Path(root).resolve())
            except (ValueError, OSError):
                gaps.append({"id": "accept_escape", "detail": "%s 不在工作区内" % rel})
                continue
            if not target.exists():
                gaps.append({"id": "accept_missing", "detail": "%s 不存在" % rel})
                continue
            try:
                size = target.stat().st_size
            except OSError:
                size = 0
            min_bytes = int(item.get("min_bytes") or 1)
            if size < min_bytes:
                gaps.append({"id": "accept_empty",
                             "detail": "%s 只有 %d 字节（要求 ≥%d）" % (rel, size, min_bytes)})
            needle = str(item.get("contains") or "")
            if needle:
                try:
                    body = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    body = ""
                if needle not in body:
                    gaps.append({"id": "accept_contains",
                                 "detail": "%s 不含 %r" % (rel, needle)})
        elif kind in ("text", "contains"):
            needle = str(item.get("contains") or item.get("path") or "").strip()
            if not needle:
                continue
            checked += 1
            if needle not in text:
                gaps.append({"id": "accept_text", "detail": "产物不含 %r" % needle})
        elif kind == "json":
            checked += 1
            try:
                body = json.loads(re.sub(r"```(?:json)?|```", "", text).strip())
            except ValueError:
                gaps.append({"id": "accept_json", "detail": "产物不是合法 JSON"})
                continue
            for key in (item.get("keys") or []):
                if isinstance(body, dict) and key not in body:
                    gaps.append({"id": "accept_json_key", "detail": "JSON 缺键 %s" % key})
    if not checked:
        return None
    if gaps:
        return {"status": verifier.STATUS_FAIL, "kind": "accept", "gaps": gaps,
                "repairable": True, "detail": "; ".join(g["detail"] for g in gaps)}
    return {"status": verifier.STATUS_PASS, "kind": "accept", "gaps": [],
            "repairable": False, "detail": "执行契约通过"}


async def _verify_and_settle(run_id: str, row: dict, result: dict, attempts_done: int,
                            exec_agent: str, exec_model, dur: int, spent_tokens: int,
                            used_model, attempt_id=None, artifact_refs=None) -> None:
    """④ 执行者不自证：置 verifying → verifier 独立判产物 → 按结论结算。

    三条出口：过 ⇒ 主链判定后 success/submitted；可修复 ⇒ 排自动重试（pending）；
    不可修复 ⇒ failed。2026-10-31 从 `_run_task` 拆出，仅搬代码不改判据。
    """
    # ④ **执行者不自证**：先 verifying，再由 verifier 独立判产物（P0-3 主判据）。
    kind = row.get("verify_kind") or verifier.DEFAULT_KIND
    set_task_status(run_id, row["task_id"], "verifying", why="verify_and_settle:verify",
                    sets=[("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                          ("updated_at=?", (_tiers._now(),)),
                          ("verify_started_at=?", (_tiers._now(),))])
    v0 = asyncio.get_event_loop().time()
    # T2-07：按任务类型（代码/文档/运维）分验收规则；无信号/歧义 ⇒ generic（旧判据）。
    task_type = verifier.infer_task_type(
        prompt=row.get("prompt") or row.get("goal") or "",
        files=(row.get("writes") if row.get("writes") is not None
               else row.get("files")),
        task_type=row.get("task_type"))
    # §7-①：走线程 ⇒ 协程在此 yield，外部读得到 `verifying`
    verdict = await asyncio.to_thread(verifier.verify, kind,
                                      output=result.get("response"),
                                      expect=row.get("verify_expect"),
                                      task_type=task_type)
    # ── 2026-11-28（用户令 A）：产物落地校验 ──────────────────────────────
    # verifier 只判回包文本 ⇒「回了一句"已写入"」也算 pass（假绿主源）。
    # 子任务的 `files` 声明了会读或写的文件，但此前后从没参与判定。这里只补
    # **确定的反证**：写类任务声明文件没改过 / 声明文件不存在或是空文件 ⇒ 覆盖成 fail，
    # 走统一的「可修复 ⇒ 自动重试 / 不可修复 ⇒ failed」出口。
    # 判不了（没声明 files、路径越界）**不覆盖**：不拿"没证据"当"失败"。
    if verdict["status"] == verifier.STATUS_PASS:
        try:
            import artifact_verify as _artv
            if _artv.enabled():
                since_ts = None
                if row.get("started_at"):
                    try:
                        since_ts = datetime.fromisoformat(str(row["started_at"])).timestamp()
                    except (ValueError, TypeError):
                        since_ts = None
                av = await asyncio.to_thread(
                    _artv.check, (row.get("writes") if row.get("writes") is not None
                                  else row.get("files")),
                    cwd=_artifact_cwd(), since=since_ts, prompt=row.get("prompt"))
                if av.get("status") == _artv.STATUS_FAIL:
                    verdict = av
        except Exception as e:  # noqa: BLE001 —— 校验是增强，异常不得带倒结算
            print("[artifacts] 落地校验失败（按原 verdict 结算）：%s: %s"
                  % (type(e).__name__, e))
    # ── 2026-11-29：执行契约（deliverable/accept）──────────────────────
    # 只有**确定反证**才覆盖：missing/empty/contains 失败 ⇒ fail；无 accept ⇒ 不动。
    if verdict["status"] == verifier.STATUS_PASS:
        try:
            cv = _check_accept(row, str(result.get("response") or ""))
            if cv and cv.get("status") == verifier.STATUS_FAIL:
                verdict = cv
        except Exception as e:  # noqa: BLE001 —— 契约检查是增强，异常不得带倒结算
            print("[accept] 契约校验失败（按原 verdict 结算）：%s: %s"
                  % (type(e).__name__, e))
    verify_ms = int((asyncio.get_event_loop().time() - v0) * 1000)
    if verdict["status"] == verifier.STATUS_PASS:
        # P1-4：**产物过 verifier ≠ 被接受**。AUTO_ACCEPT 开（默认）则立刻接受（＝旧行为），
        # 关则停在 `submitted` 等外部 `POST /accept`。两条路都写 submitted_at，
        # 于是「提交→接受」的时延在两种模式下都可度量。
        out = str(result.get("response") or "")[:20000]
        # ── 主链判定（2026-10-23）──
        # verifier 只判**结构**（非空 / 是 JSON 数组 / 含指定子串），不判「有没有答任务」。
        # 这里补一次三态分类（completed / partial / off_topic），处置方向刻意单向：
        #   判成 off_topic ⇒ 不自动接受，转 `submitted` 等人工复核；
        #   判成 partial/completed ⇒ 与接入前一致（partial 只记附注，不拦）；
        #   判定没跑成（脚本缺失/超时/标签不在枚举） ⇒ **完全旧行为**，不拦不降级。
        # 为什么不是「判成 completed 才接受」：1.5b 的置信度不可信（451 题以 0.95 选错），
        # 拿它当放行闸等于把「模型觉得像」当成事实；反过来只让它拦，错了最多多一次人看。
        jv = await asyncio.to_thread(
            chain_judge.classify_output,
            row.get("goal") or row.get("prompt") or "", out)
        judge_json = json.dumps(jv, ensure_ascii=False)[:2000]
        # 处置折成纯函数（`chain_judge.accept_decision`），L0 才能把「方向」钉死：
        # 判成 off_topic 只降级不丢弃；判定没跑成 = 旧行为。
        decision = chain_judge.accept_decision(_tiers.AUTO_ACCEPT, jv)
        if decision.get("shadow"):
            # 影子档留证（2026-11-12，source=chain_judge_shadow，与 mcp_acl_shadow 同款
            # 纪律）：would_block=若在 enforce 档本会拦下；处置本身零影响。
            try:
                db.log_profile_event("chain_judge_shadow", row["agent_id"],
                                      "would_block" if decision.get("would_block")
                                      else "no_block",
                                      int(jv.get("ms") or 0),
                                      trace_id=row["trace_id"],
                                      detail={"task": row["task_id"],
                                              "judge": (jv.get("label") if jv.get("ok")
                                                        else "unjudged"),
                                              "auto_accept": bool(_tiers.AUTO_ACCEPT)})
            except Exception:  # noqa: BLE001 — 留证失败不得带上处置
                pass
        need_review = decision["review"]
        if decision["accept"]:
            set_task_status(run_id, row["task_id"], "success", why="verify_and_settle:pass",
                            sets=[("output=?", (out,)), ("duration_ms=?", (dur,)),
                                  ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                                  ("model=?", (used_model,)), ("verdict=?", (verdict["status"],)),
                                  ("verify_reason=?", (None,)), ("verify_ms=?", (verify_ms,)),
                                  ("judge_json=?", (judge_json,)), ("submitted_at=?", (_tiers._now(),)),
                                  ("accepted_at=?", (_tiers._now(),)), ("accepted_by=?", ("auto",)),
                                  ("finished_at=?", (_tiers._now(),)), ("updated_at=?", (_tiers._now(),))])
        else:
            # need_review 时这里就是「verifier 过了但判定说答非所问」——原因写进
            # verify_reason（它此时必为 NULL），让复核的人知道**不是** verifier 失败。
            reason = decision["reason"]
            set_task_status(run_id, row["task_id"], "submitted", why="verify_and_settle:review",
                            sets=[("output=?", (out,)), ("duration_ms=?", (dur,)),
                                  ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                                  ("model=?", (used_model,)), ("verdict=?", (verdict["status"],)),
                                  ("verify_reason=?", (reason,)), ("verify_ms=?", (verify_ms,)),
                                  ("judge_json=?", (judge_json,)), ("submitted_at=?", (_tiers._now(),)),
                                  ("updated_at=?", (_tiers._now(),))])
        db.log_profile_event("task_exec", row["agent_id"],
                             "success" if (_tiers.AUTO_ACCEPT and not need_review) else "submitted",
                             dur,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "verify": kind,
                                     "task_type": task_type,
                                     "rule": verdict.get("rule"),
                                     "model": used_model,
                                     "auto_accept": _tiers.AUTO_ACCEPT and not need_review,
                                     "judge": jv.get("label") if jv.get("ok") else "unjudged",
                                     "judge_ok": bool(jv.get("ok")),
                                     "judge_shadow": bool(decision.get("shadow")),
                                     "judge_ms": jv.get("ms")})
        _attempt_finish(attempt_id,
                        "success" if decision["accept"] else "submitted",
                        execution_result=_attempt_exec_summary(result),
                        verification_result=("pass" if decision["accept"] else reason),
                        tokens=spent_tokens, artifact_refs=artifact_refs,
                        external_run_id=_external_run_id(result))
    else:
        gaps = "; ".join("%s: %s" % (g["id"], g["detail"]) for g in verdict["gaps"])
        err = ("verifier %s (%s): %s" % (verdict["status"], kind, gaps))[:500]
        # ── B3：可修复的验证失败，自动重试 MAX_AUTO_RETRY 次（默认 1）──
        # 只对 `repairable` 重试：`insufficient`（未知 kind / 无产物）重跑也不会变好。
        # 次数写进 `attempts` 列并在重跑时把上次的 verify_reason 接进 prompt（否则就是原样再赌）。
        _allow_retry, _budget_why = _tiers.run_budget_allows(
            run_id, next_tokens=spent_tokens)
        if not _allow_retry:
            err = (err + "；预算不足未自动重试：" + _budget_why)[:500]
        if _tiers.should_retry(verdict["status"], verdict.get("repairable"),
                               attempts_done) and _allow_retry:
            set_task_status(run_id, row["task_id"], "pending", why="verify_and_settle:auto_retry",
                            sets=[("attempts=?", (attempts_done + 1,)),
                                  ("error=?", (("%s（自动重试 %d/%d，升档 %s）"
                                                 % (err, attempts_done + 1, _tiers.MAX_AUTO_RETRY,
                                                    _tiers._next_escalation_note(exec_agent, exec_model,
                                                                          attempts_done + 1,
                                                                          row.get("tier"))))[:500],)),
                                  ("verify_reason=?", (gaps[:500],)),
                                  ("verdict=?", (verdict["status"],)),
                                  ("verify_ms=?", (verify_ms,)), ("spent_ms=?", (dur,)),
                                  ("spent_tokens=?", (spent_tokens,)), ("model=?", (used_model,)),
                                  ("finished_at=NULL", ()), ("updated_at=?", (_tiers._now(),))])
            db.log_profile_event("task_exec", row["agent_id"], "retry", dur,
                                 trace_id=row["trace_id"],
                                 detail={"task": row["task_id"], "verify": kind,
                                         "task_type": task_type,
                                         "rule": verdict.get("rule"),
                                         "verify_status": verdict["status"],
                                         "attempt": attempts_done + 1,
                                         "model": used_model})
            _attempt_finish(attempt_id, "retry", retry_reason="verify_and_settle:auto_retry",
                            error=err, verification_result=gaps,
                            tokens=spent_tokens, artifact_refs=artifact_refs,
                            external_run_id=_external_run_id(result))
            return
        set_task_status(run_id, row["task_id"], "failed", why="verify_and_settle:fail",
                        sets=[("error=?", (err,)), ("duration_ms=?", (dur,)),
                              ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                              ("model=?", (used_model,)), ("verdict=?", (verdict["status"],)),
                              ("verify_reason=?", (gaps[:500],)),
                              ("finished_at=?", (_tiers._now(),)), ("updated_at=?", (_tiers._now(),))])
        db.log_profile_event("task_exec", row["agent_id"], "fail", dur,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "verify": kind,
                                     "task_type": task_type,
                                     "rule": verdict.get("rule"),
                                     "verify_status": verdict["status"],
                                     "model": used_model})
        _attempt_finish(attempt_id, "failed", error=err, verification_result=gaps,
                        tokens=spent_tokens, artifact_refs=artifact_refs,
                        external_run_id=_external_run_id(result))


def _apply_schedule(run_id: str, row: dict) -> bool:
    """T3-04：派发前做一次调度决策并写回行。

    返回 True = 可以继续派发；False = 调度失败，任务已置 failed 且不得派发。
    没有调度元数据时 `resolve_schedule` 返回 None ⇒ 直接放行（既有行为零变化）。
    `row["_schedule_done"]` 防重入：guarded 调过一次后 `_run_task` 不再重复决策。
    """
    if row.get("_schedule_done"):
        return True
    row["_schedule_done"] = True
    if int(row.get("attempts") or 0) > 0:
        # 已有尝试（重试/升级/恢复）沿用当前执行者，不重新选人。
        return True
    try:
        dec = task_scheduler.resolve_schedule(row, run_id=run_id)
    except Exception as e:  # noqa: BLE001 — 调度器异常按拒派处理，不静默放行
        dec = {"ok": False, "error": "scheduler_error:%s" % str(e)[:200],
               "mode": row.get("schedule_mode") or "",
               "verifier_agent": None, "ranked": [], "skipped": {}}
    if dec is None:
        return True
    now = _tiers._now()
    if not dec.get("ok"):
        err = str(dec.get("error") or "schedule_failed")[:500]
        db.log_profile_event("task_exec", row.get("agent_id") or "-",
                             "schedule_failed", 0, trace_id=row.get("trace_id"),
                             detail={"task": row["task_id"], "error": err,
                                     "skipped": dec.get("skipped") or {}})
        try:
            set_task_status(run_id, row["task_id"], "failed", why="schedule_failed",
                            sets=[("error=?", ("schedule_failed: " + err,)),
                                  ("schedule_reason=?", (err,)),
                                  ("finished_at=?", (now,)),
                                  ("updated_at=?", (now,))])
        except Exception as e:  # noqa: BLE001 — 状态迁移失败仍必须阻止派发
            log.warning("[schedule] task=%s 置 failed 失败: %s", row["task_id"], e)
        try:
            _restore_existing_snapshot(run_id, row, "failed")
        except Exception:  # noqa: BLE001
            pass
        return False
    chosen = dec.get("agent_id") or row.get("agent_id") or ""
    verifier = dec.get("verifier_agent") or ""
    reason = str(dec.get("reason") or dec.get("mode") or "")[:500]
    try:
        db.execute("UPDATE tasks SET agent_id=?,verifier_agent=?,schedule_reason=?,"
                   "updated_at=? WHERE run_id=? AND task_id=?",
                   (chosen, verifier, reason, now, run_id, row["task_id"]))
    except Exception as e:  # noqa: BLE001 — 写库失败不阻断（行内已同步）
        log.warning("[schedule] task=%s 写回失败: %s", row["task_id"], e)
    row["agent_id"] = chosen
    if verifier:
        row["verifier_agent"] = verifier
    row["schedule_reason"] = reason
    db.log_profile_event("task_exec", chosen or "-", "schedule", 0,
                         trace_id=row.get("trace_id"),
                         detail={"task": row["task_id"], "mode": dec.get("mode"),
                                 "agent_id": chosen, "verifier": verifier or None,
                                 "reason": reason, "ranked": dec.get("ranked") or []})
    return True


async def _run_task(run_id: str, row: dict):
    # 观测三列在 `_execute_run` 入口补过一次；直调 `_run_task` 的路径（L0 用例、恢复）
    # 没有那一步，这里再幂等补一次（已补过 ⇒ 只读一次 PRAGMA，代价可忽略）。
    try:
        ensure_task_columns()
    except Exception:  # noqa: BLE001
        pass
    # 生产派发路径已由 `_execute_run` 置 running；直调 `_run_task`（恢复/L0 用例）
    # 若仍是 pending，先在统一入口补 pending→running，避免后续 verifying 成为非法迁移。
    _cur = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                    (run_id, row["task_id"]))
    if _cur and _cur[0].get("status") == "pending":
        set_task_status(run_id, row["task_id"], "running", why="run_task:direct_entry",
                        sets=[("started_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
    chat_fn = _tiers._ctx.get("chat_fn")
    if not chat_fn:
        set_task_status(run_id, row["task_id"], "failed", why="run_task:no_chat_fn",
                        sets=[("error=?", ("chat 引擎未就绪",)),
                              ("updated_at=?", (_tiers._now(),))])
        return
    # T3-04：直调入口（L0/恢复）也要做调度；已有 attempts 的重试沿用原执行者。
    if int(row.get("attempts") or 0) == 0 and not row.get("_schedule_done"):
        if not _apply_schedule(run_id, row):
            return
    prompt = await _prepare_prompt(run_id, row)
    if row.get("recovery_note"):
        # 单次使用：拼进 prompt 即失效，避免自动重试时重复同一段提示（会稀释成噪音）。
        # 再崩也不会丢：下一次启动按 status='running' 重新生成注记，不依赖这个旧值。
        db.execute("UPDATE tasks SET recovery_note=NULL,updated_at=?"
                   " WHERE run_id=? AND task_id=?",
                   (_tiers._now(), run_id, row["task_id"]))
        row["recovery_note"] = None
    attempts_done = int(row.get("attempts") or 0)
    exec_agent, exec_model = _resolve_exec_target(run_id, row, attempts_done)
    prompt = await _attach_retrieval(run_id, row, prompt, exec_agent)
    # 缺陷1：本任务的超时按**它自己的档位**取（A 未落地时回落 TASK_TIMEOUT_S）。
    _tout = _exec_timeout_s(row.get("tier"), row.get("max_minutes"))
    # ── P1 命令幂等闸（借鉴 t3code 重放回执，只借逻辑不抄代码；实现见文件末尾
    #    「命令幂等回执」段）──
    # 全链路唯一对外派发点是下面的 `_call_chat`：它调 chat_fn，而 chat_fn 才是
    # 起 agent 子进程 / 发 LLM 请求 / 触发 git push 等外部动作的源头。claim 放在
    # 紧邻它、且唯一的位置：同一 (run,task,attempt) 在「服务重启 → 恢复重放」时
    # 会命中首次回执 ⇒ 跳过，不再产生第二次外部动作。
    _cmd_id = _command_id_for(run_id, row)
    is_new, _receipt = claim_command(_cmd_id, run_id, "dispatch_chat")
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
                _receipt_best_effort(_cmd_id, "unknown", why="replay:crash_unknown",
                                     detail={"replay": True, "prev_state": _rstate})
                _rstate = "unknown"
            if _rstate == "unknown":
                _err = ("needs_manual_check: 重启恢复：外部动作已派发，回执状态 unknown"
                        "（上次派发结果未知），跳过以避免重复对外动作；"
                        "请人工核对现场并经人工核对入口定论后决定是否重跑")
            else:
                _err = ("重启恢复：外部动作已派发（command 回执命中，state=%s），"
                        "跳过以避免重复对外动作；请核对现场后决定是否重跑" % _rstate)
        set_task_status(run_id, row["task_id"], "failed", why="run_task:command_receipt",
                        sets=[("error=?", (_err,)),
                              ("finished_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
        _restore_existing_snapshot(run_id, row, "failed")
        return
    # T2-02：过了幂等闸（确实要派发）才写 attempt 行；回执命中/降级不派发 ⇒ 不写。
    attempt_id = _attempt_start(run_id, row, exec_agent, exec_model, prompt)
    # T2-04：回执推进到 dispatched 并关联本次 attempt / 执行者 / 外部操作名。
    _receipt_best_effort(_cmd_id, "dispatched", why="run_task:dispatch",
                         detail={"task_id": row["task_id"], "attempt": attempts_done,
                                 "model": exec_model or None},
                         sets=[("task_id=?", (row["task_id"],)),
                               ("attempt=?", (attempts_done,)),
                               ("attempt_id=?", (attempt_id,)),
                               ("agent_id=?", (exec_agent,)),
                               ("model=?", (exec_model,)),
                               ("external_op=?", ("dispatch_chat",))])
    snap_ctx = _begin_file_snapshot(run_id, row)
    t0 = asyncio.get_event_loop().time()
    try:
        result = await asyncio.wait_for(
            _call_chat(chat_fn, exec_agent, prompt,
                       f"task-{row['trace_id']}-{row['task_id']}",
                       exec_model, row.get("tier"), trace_id=row.get("trace_id"),
                       exec_timeout_s=_tout),
            timeout=_tout)
        dur = int((asyncio.get_event_loop().time() - t0) * 1000)
        _receipt_best_effort(_cmd_id, "acknowledged", why="run_task:chat_returned",
                             detail={"dur_ms": dur})
        # T3-05：回包即该 agent 的一次健康样本（parked 也是健康应答；自称失败记失败）。
        # 记账走总闸，默认关；异常已在 _iso_record 内吞掉，不影响任务结算。
        if bool(result.get("success")) or result.get("waiting") in _tiers.PARKED_STATUSES:
            _iso_record(exec_agent, True)
        else:
            _iso_err = str(result.get("error") or "")
            _iso_record(exec_agent, False,
                        RuntimeError(_iso_err) if _iso_err else None)
        spent_tokens = int(((result.get("usage") or {}).get("total_tokens")) or 0)
        # 缺陷3：回包不带 usage（claude-code 就是这样）⇒ 按字数估算，并与真值分开记账。
        # 记 0 会把「未知」与「真的没花」写成同一个值，成本统计单边失真（实测 570s 的任务记 0）。
        tokens_estimated = 0
        if spent_tokens <= 0:
            spent_tokens = _estimate_tokens(prompt, result.get("response") or "")
            tokens_estimated = 1
        # 缺陷4（集成裁决 2026-11-03）：`model` 保持**既有契约** = adapter 回包观测值
        # （P0-a 的理由：记请求值会把「我们以为用了谁」当成「实际用了谁」；
        #  tests/test_task_attribution.py 三个用例钉着它）。
        # 新增 `model_sent` 记**实际下发值**（决议面）—— 两列并存才答得出
        # 「哪个组合失败、失败时我们让谁跑」。实测 t3 钉 `alibaba/qwen3.8-max`、
        # 回包却是 `openrouter/nvidia/nemotron-3.5-super-vl:free`。
        used_model = result.get("model") or None
        _fix_retry_columns(run_id, row["task_id"], exec_model, used_model,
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
            set_task_status(run_id, row["task_id"], waiting, why="run_task:parked",
                            sets=[("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                                  ("model=?", (used_model,)), ("wait_until=?", (deadline,)),
                                  ("wake_count=COALESCE(wake_count,0)", ()),
                                  ("updated_at=?", (_tiers._now(),))])
            db.log_profile_event("task_exec", row["agent_id"], "parked", dur,
                                 trace_id=row["trace_id"],
                                 detail={"task": row["task_id"], "waiting": waiting})
            _attempt_finish(attempt_id, waiting,
                            execution_result=_attempt_exec_summary(result),
                            tokens=spent_tokens,
                            artifact_refs=_attempt_refs(snap_ctx),
                            external_run_id=_external_run_id(result))
            _receipt_finish_for_task(_cmd_id, run_id, row["task_id"])
            return
        # ② 预算：超限一律 failed（不静默放过）。
        over = _tiers.budget_exceeded(row, dur, spent_tokens)
        if over:
            set_task_status(run_id, row["task_id"], "failed", why="run_task:budget",
                            sets=[("error=?", ("预算耗尽: " + over,)),
                                  ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                                  ("model=?", (used_model,)), ("finished_at=?", (_tiers._now(),)),
                                  ("updated_at=?", (_tiers._now(),))])
            db.log_profile_event("task_exec", row["agent_id"], "fail", dur,
                                 trace_id=row["trace_id"],
                                 detail={"task": row["task_id"], "budget": over})
            _attempt_finish(attempt_id, "failed",
                            execution_result=_attempt_exec_summary(result),
                            error="预算耗尽: " + over, tokens=spent_tokens,
                            artifact_refs=_attempt_refs(snap_ctx),
                            external_run_id=_external_run_id(result))
            _receipt_finish_for_task(_cmd_id, run_id, row["task_id"])
            _finish_file_snapshot(run_id, row, snap_ctx, force_status="failed")
            return
        if await _settle_self_failure(run_id, row, result, attempts_done, exec_agent,
                                      exec_model, dur, spent_tokens, used_model,
                                      attempt_id=attempt_id,
                                      artifact_refs=_attempt_refs(snap_ctx)):
            _receipt_finish_for_task(_cmd_id, run_id, row["task_id"])
            _finish_file_snapshot(run_id, row, snap_ctx)
            return
        await _verify_and_settle(run_id, row, result, attempts_done, exec_agent,
                                 exec_model, dur, spent_tokens, used_model,
                                 attempt_id=attempt_id,
                                 artifact_refs=_attempt_refs(snap_ctx))
        _receipt_finish_for_task(_cmd_id, run_id, row["task_id"])
        _finish_file_snapshot(run_id, row, snap_ctx)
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
        _attempt_finish(attempt_id, "cancelled", error=_cerr,
                        artifact_refs=_attempt_refs(snap_ctx))
        _receipt_best_effort(_cmd_id, "unknown", why="run_task:cancelled",
                             detail=({"reason": _reason_c} if _reason_c else None))
        _finish_file_snapshot(run_id, row, snap_ctx, force_status="cancelled")
        raise
    except asyncio.TimeoutError:
        _iso_record(exec_agent, False)
        # 2026-10-15 P0-a 取证时发现既存缺陷（非本次引入）：原句把 `'超时熔断 %ds'`
        # 写成字面量却按 5 个参数传（SQL 只有 4 个占位符）⇒ sqlite3.ProgrammingError
        # 在**超时这个异常处理器内部**抛出，任务永远停在 running，且异常冒泡进
        # `_execute_run`。改成正常绑定，顺带把 model 一起记上。
        _err = "超时熔断 %ds" % _tout
        _receipt_best_effort(_cmd_id, "unknown", why="run_task:timeout",
                             detail={"timeout_s": _tout})
        # 缺陷2：标上失败种类，下一次 `_resolve_exec_target` 据此**降档**而非继续升档。
        # ⚠ 顺序：`_schedule_exec_retry` 自己会写 `model=?`（传的是它收到的 exec_model），
        # 所以口径纠正必须在它**之后**做，否则会被它覆盖回来。
        if _tiers._schedule_exec_retry(run_id, row, _err, _err, int(row.get("attempts") or 0),
                                row.get("agent_id") or "", exec_model,
                                dur=_tout * 1000, used_model=exec_model):
            _fix_retry_columns(run_id, row["task_id"], exec_model, None, 0, "timeout",
                               tokens_source="unknown")
            _attempt_finish(attempt_id, "retry", error=_err, retry_reason="run_task:timeout",
                            artifact_refs=_attempt_refs(snap_ctx))
            _finish_file_snapshot(run_id, row, snap_ctx, force_status="pending")
            return
        set_task_status(run_id, row["task_id"], "failed", why="run_task:timeout",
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
        _attempt_finish(attempt_id, "failed", error=_err,
                        artifact_refs=_attempt_refs(snap_ctx))
        _finish_file_snapshot(run_id, row, snap_ctx, force_status="failed")
    except Exception as e:  # noqa: BLE001
        _iso_record(exec_agent, False, e)
        _err = repr(e)[:500]
        _receipt_best_effort(_cmd_id, "unknown", why="run_task:exception",
                             detail={"error": _err})
        if _tiers._schedule_exec_retry(run_id, row, _err, _err, int(row.get("attempts") or 0),
                                row.get("agent_id") or "",
                                row.get("model_planned") or row.get("model_choice")):
            _attempt_finish(attempt_id, "retry", error=_err,
                            retry_reason="run_task:exception",
                            artifact_refs=_attempt_refs(snap_ctx))
            _finish_file_snapshot(run_id, row, snap_ctx, force_status="pending")
            return
        set_task_status(run_id, row["task_id"], "failed", why="run_task:exception",
                        sets=[("error=?", (_err,)), ("tokens_source='unknown'", ()),
                              ("finished_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
        _attempt_finish(attempt_id, "failed", error=_err,
                        artifact_refs=_attempt_refs(snap_ctx))
        _finish_file_snapshot(run_id, row, snap_ctx, force_status="failed")


async def _execute_run(run_id: str):
    # 缺陷3/4/2 的三个观测列由本模块自建（不动 tasks.py 的列清单，避免并行改动打架）。
    # 必须在本轮任何 UPDATE 之前补上，否则第一次 ``_fix_retry_columns`` 会静默失败。
    try:
        ensure_task_columns()
    except Exception:  # noqa: BLE001 — 补列失败不得让整条 run 起不来
        pass
    sem = asyncio.Semaphore(_tiers.MAX_CONCURRENCY)
    live: Dict[str, asyncio.Task] = {}
    # T2-03：本 runner 实例的租约令牌（task_id -> 每次 claim 的唯一 token）。
    # 必须每次 claim 唯一：旧协程被 cancel 后其 finally 才执行，若与新一轮 claim
    # 共用同一 owner，会把新租约误释放。
    lease_base = _new_lease_owner(run_id)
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
            if _run_deadline_passed(run_id):
                # 先取消在跑的协程：不取消的话，收尸后它们仍可能写 success，
                # 且子进程无人回收（与 `_enforce_run_deadlines` 的 runner.cancel 同效）。
                for _task in live.values():
                    _task.cancel()
                live.clear()
                lease_tokens.clear()
                _fail_open_run(run_id, "run 执行超时（TASK_RUN_DEADLINE_S=%ds），未终态任务中止"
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
                    recover_task_status(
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
                    _set_desired(run_id, "done")
                    # 2026-12-17（A5）：收敛即撤截止；已跑完的 run 不再被 sweep 二次收尸。
                    db.execute("UPDATE task_runs SET deadline_at=NULL,parked_at=NULL"
                               " WHERE run_id=?", (run_id,))
                    # 2026-11-30：结论正文随收敛一起归档（失败不阻收尾）。
                    import run_summary as _rs
                    _rs.persist(run_id, rows)
                    _schedule_cost_backfill(run_id)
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
                _prune_file_snapshots(run_id)
                return
            # ── 上游恢复的复活已在收敛判定之前完成（见循环顶部），这里不重复 ──
            for r in rows:
                if r["task_id"] in live or r["status"] != "pending":
                    continue
                deps = json.loads(r["deps"] or "[]")
                if any(status.get(d) in ("failed", "blocked", "cancelled") for d in deps):
                    set_task_status(run_id, r["task_id"], "blocked", why="execute_run:upstream_failed",
                                    sets=[("error=?", ("上游失败",)),
                                          ("finished_at=?", (_tiers._now(),)),
                                          ("updated_at=?", (_tiers._now(),))])
                    status[r["task_id"]] = "blocked"
                    _restore_existing_snapshot(run_id, r, "blocked")
                    continue
                if all(status.get(d) in _tiers.DEP_OK_STATUSES for d in deps):
                    # §7-③ run 级预算：在**派发前**查累计消耗（事后算 = 已经花完了）。
                    # 放内层（逐 pending）而非整轮 continue：不为预算引入新的循环出口，
                    # 避免与 parked/submitted 的挂起逻辑打架。
                    r_over = _tiers.run_budget_exceeded(run_id)
                    if r_over:
                        set_task_status(run_id, r["task_id"], "failed", why="execute_run:run_budget",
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
                    if not claim_task(run_id, r["task_id"], claim_token):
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
                            if not _apply_schedule(run_id, row):
                                return
                            # provider 窗口等待放在 run 级 sem **之外**：等的是外部额度，
                            # 不该占着本 run 的执行槽把其他任务堵在后面。
                            await _wait_provider_clear(run_id, row,
                                                       row.get("agent_id") or "")
                            async with sem:
                                # T-13：进程级 per-agent 帽在**派发前** acquire，`async with`
                                # 保证任务结束（含异常）即 release。
                                gate, cap, cap_err = _agent_gate(row.get("agent_id") or "")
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
                                release_lease(run_id, row["task_id"], tok)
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
                                renew_lease(run_id, tid, tok_rn)
                            except Exception:  # noqa: BLE001 — 续租失败不得带倒调度
                                pass
                        pid = pid_by_task.get("task-%s-%s" % (run_id, tid))
                        ticks = _proc_cpu_ticks(pid) if pid else None
                        io_bytes = _proc_io_bytes(pid) if pid else None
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
                        if not heartbeat_is_stalled(silent_s, HEARTBEAT_STALL_S,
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
                        set_task_status(
                            run_id, tid, "failed", why="execute_run:hanging_unschedulable",
                            sets=[("error=?", ("无法调度(疑似悬挂)",)),
                                  ("updated_at=?", (now_hang,))],
                            where_extra=("status='pending'", ()))
                    return
                if awaiting:
                    # 只剩待复核产物、没有待跑的活 ⇒ 收敛（保留 submitted 供人工 accept/reject）
                    try:
                        _set_desired(run_id, "done")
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


#: 重启恢复注记（2026-11-01，照 DeepSeek dsh-superagent `docs/003-execution.md:144-152`）。
#:
#: 为什么改：旧实现启动时无条件 `running → failed`（'服务重启恢复:标记中断'），把
#: **服务重启**与**任务失败**混成同一件事 —— 一次重启等于把当时所有在跑的活判死，
#: 且不留现场提示，重跑只能从零开始。dsh 的做法是：中断的 Assignment 以
#: "host restarted" 结束，新 Assignment **带一条 recovery note**，明确要求执行者
#: 先查自己的目录、git 历史与外部系统，再重复任何对外动作。
#:
#: 代价（dsh 原文同样承认）：重启那一刻可能已经产生了副作用，恢复重跑有**重复对外动作**
#: 的风险。用「注记 + 让执行者先核对现场」换「不静默丢活」，这是有意识的取舍，不是遗漏。
RECOVERY_NOTE = (
    "服务重启打断了上一次执行。先核对现场再继续：检查你的工作目录（未提交/未完成的改动）、"
    "git 历史与外部系统（GitHub / CI / 已经发出的消息）当前状态，判断上次实际做到哪一步。"
    "核对完成之前，不要重复任何对外动作（提交、推送、发消息、改线上配置）；"
    "已经做完的沿用结果，不要从头重做。"
)


# ─────────────────────────── 命令幂等回执（P1）───────────────────────────
# 借鉴 t3code `Orchestrator.ts:13992-14023` 的
# `INSERT … ON CONFLICT(command_id) DO NOTHING RETURNING` + 重放回执思路，
# **只借逻辑不抄代码**：一个稳定去重键 + 「首次落一行回执、重放返回首次回执」。
#
# 覆盖边界（如实口径，见交付说明）：
#   · 覆盖到「对外派发」这一层 —— `_run_task` 里调 chat_fn 的那一次派发。
#   · 不覆盖 agent 子进程**内部**发生的外部动作（它自己 git push / 发消息 / 改文件）：
#     那些动作在子进程里、chat_fn 返回之后才发生，回执无法回滚，也不在派发点之内。
#   · 回执写在派发**之前** ⇒ 语义是 at-most-once 派发。窄窗口（声明已落库、动作
#     还没真跑就重启）无法自证「动作到底跑没跑」，这是 at-most-once 的固有边界：
#     宁可漏一次（落 failed 待人核对），也不重复对外动作。
def _command_id_for(run_id: str, row: dict) -> str:
    """稳定 run 级去重键：同一 (run, task, attempt, model) 在重启前后逐字相同。

    为什么要带 `attempts`：合法的自动重试 / 升档会 attempts+1 后重新派发，那是
    **应当**再发一次外部动作的新尝试；带上次数才不会把重试误去重成「跳过」。
    而重启恢复（`recover_interrupted_tasks`）不改 attempts ⇒ 恢复重放与被打断的
    首次派发命中同一个 command_id，从而实现「同一 run 重启恢复只产生一次外部动作」。

    为什么还要带 `model`（2026-11-21）：模型不可用时的自动换模型**刻意不改
    attempts**（它不占验证重试额度）。只按 (run,task,attempt) 做键 ⇒ 换模型后的
    「新一次派发」命中上一模型的回执，被当成重启重放直接判 failed（实测新用例当场复现）。
    模型进键后：同模型重启恢复仍只派一次，换模型则是新动作、允许再派。
    """
    attempt = int(row.get("attempts") or 0)
    model = str(row.get("model_planned") or row.get("model_choice") or "-")
    seq = int(row.get("dispatch_seq") or 0)
    return "task-dispatch:%s:%s:%d:%s:%d" % (run_id, row["task_id"], attempt, model, seq)


#: 回执写库 busy/locked 短重试间隔（秒）：初次失败后最多再试 3 次。
RECEIPT_BUSY_RETRY_DELAYS_S = (0.05, 0.10, 0.20)


def _receipt_error_is_busy(e: Exception) -> bool:
    """写库失败是否属 busy/locked 类（只对这类短重试，其余直接 fail-closed）。"""
    if not isinstance(e, sqlite3.OperationalError):
        return False
    msg = str(e).lower()
    return "busy" in msg or "locked" in msg


def claim_command(command_id: str, run_id: str, action: str) -> Tuple[bool, dict]:
    """领一次「外部派发」的幂等回执，返回 `(is_new, receipt)`。

    · 首次（command_id 没出现过）：INSERT 一行「已派发」声明 ⇒ `is_new=True`，
      调用方据此**执行**外部动作。
    · 重放（同一 command_id 再来一次，典型是服务重启恢复）：`ON CONFLICT DO NOTHING`
      让 INSERT 静默不写（rowcount=0）⇒ `is_new=False`，并返回**首次那行回执**，
      调用方据此**跳过**外部动作，避免重复对外副作用。

    去重键只有 `command_id`（主键）；传入的 run_id/action 仅用于首次落库，重放一律
    以首次回执为准。回执行**写一次不再 UPDATE**，所以重放拿到的就是首次值。

    回执面不可用 ⇒ **fail-closed** 返回 `(False, receipt)`，receipt 带
    `degraded=True` 与 `error`/`reason`（异常类型+消息），调用方据此跳过派发并把
    任务置 `failed`（error 标记 `needs_manual_check`）。写库 busy/locked 类
    （`sqlite3.OperationalError` 含 busy/locked）先短重试 3 次（50/100/200ms），
    仍失败或其它异常（表不存在、磁盘满、权限等）不重试、直接 fail-closed。

    与本仓「增强失败不阻塞」纪律的区别：快照/记账是增强层，挂了放行任务；
    回执是防重复对外动作的**准入闸**，不是增强。闸坏了还放行，等于让「同一动作
    已派发过没有」不可证，重复派发风险无界——所以这里 fail-closed。
    """
    now = _tiers._now()
    receipt_decl = json.dumps({"dispatched": True}, ensure_ascii=False)
    delays = tuple(RECEIPT_BUSY_RETRY_DELAYS_S or ())
    n = 0
    rows = []
    for attempt in range(len(delays) + 1):
        try:
            n = db.execute(
                "INSERT INTO command_receipts(command_id,run_id,action,result_json,"
                "created_at,state,updated_at) VALUES(?,?,?,?,?,?,?)"
                " ON CONFLICT(command_id) DO NOTHING",
                (command_id, run_id, action, receipt_decl, now, "claimed", now))
            rows = db.query("SELECT * FROM command_receipts WHERE command_id=?", (command_id,))
            break
        except Exception as e:  # noqa: BLE001 — 回执面不可用 ⇒ fail-closed，不派发
            if _receipt_error_is_busy(e) and attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            reason = "%s: %s" % (type(e).__name__, e)
            log.warning("[receipt] claim 失败（%s），fail-closed 不派发（degraded）", reason)
            return False, {"command_id": command_id, "run_id": run_id, "action": action,
                           "result_json": receipt_decl, "created_at": now,
                           "degraded": True, "error": reason, "reason": reason,
                           "attempts": attempt + 1}
    receipt = rows[0] if rows else {"command_id": command_id, "run_id": run_id,
                                    "action": action, "result_json": receipt_decl,
                                    "created_at": now, "state": "claimed", "updated_at": now}
    if n != 1:
        # T2-04：重复派发命中（重放）——落一行 command_receipt_duplicates 留证；
        # 不改首行回执，保证「重放拿到与首次逐字相同的回执」契约不变。
        try:
            db.execute(
                "INSERT INTO command_receipt_duplicates(command_id,run_id,action,detected_at)"
                " VALUES(?,?,?,?)", (command_id, run_id, action, _tiers._now()))
        except Exception as e:  # noqa: BLE001 — 留证失败不得把重放打成异常
            log.warning("[receipt] 重复命中留证失败（%s: %s）", type(e).__name__, e)
    return (n == 1), receipt


# ── T2-04：回执状态机 ────────────────────────────────────────────────
#: 回执状态（ledger T2-04）：command_created → claimed → dispatched → acknowledged
#: 之后只能落到终态 completed / failed；结果不可证时落 unknown，永不自动当成功。
RECEIPT_STATES = (
    "command_created", "claimed", "dispatched", "acknowledged",
    "completed", "unknown", "failed",
)
RECEIPT_TERMINAL_STATES = ("completed", "failed")
#: 合法迁移表（终态无出边）。unknown 只能人工核对定论为 completed/failed。
RECEIPT_TRANSITIONS = {
    "command_created": frozenset(("claimed", "unknown", "failed")),
    "claimed": frozenset(("dispatched", "unknown", "failed")),
    "dispatched": frozenset(("acknowledged", "completed", "unknown", "failed")),
    "acknowledged": frozenset(("completed", "unknown", "failed")),
    "unknown": frozenset(("completed", "failed")),
    "completed": frozenset(),
    "failed": frozenset(),
}
#: 允许人工核对直接定论的当前态（终态只允许同态幂等）。
RECEIPT_MANUAL_CHECK_FROM = frozenset(
    ("command_created", "claimed", "dispatched", "acknowledged", "unknown"))


def receipt_get(command_id: str) -> Optional[dict]:
    """按 command_id 取一行回执；没有返回 None。"""
    rows = db.query("SELECT * FROM command_receipts WHERE command_id=?", (command_id,))
    return rows[0] if rows else None


def receipt_state(command_id: str) -> Optional[str]:
    """当前回执状态。缺行返回 None；存量旧行 state 为空按 'dispatched' 口径。"""
    row = receipt_get(command_id)
    if not row:
        return None
    return str(row.get("state") or "dispatched")


def receipt_succeeded(command_id: str) -> bool:
    """只有 state == 'completed' 才算成功；unknown 永远不算（success 与 unknown 分离）。"""
    return receipt_state(command_id) == "completed"


def set_receipt_state(command_id: str, to_state: str, *, why: str = "",
                      detail: Optional[dict] = None,
                      sets: Optional[list] = None) -> bool:
    """推进回执状态（白名单 + 迁移表；同态幂等；非法迁移抛 ValueError）。

    返回 True 表示状态/附加字段已推进（含同态幂等）；行不存在返回 False。
    `sets` 是额外 SET 子句列表 `[(sql, params_tuple), ...]`（如 task_id/attempt/...）。
    """
    if to_state not in RECEIPT_STATES:
        raise ValueError("未知回执状态: %s" % to_state)
    row = receipt_get(command_id)
    if not row:
        return False
    cur = str(row.get("state") or "dispatched")
    if cur != to_state and to_state not in RECEIPT_TRANSITIONS.get(cur, frozenset()):
        raise ValueError("非法回执迁移 %s → %s（%s）" % (cur, to_state, command_id))
    clauses = ["state=?", "updated_at=?"]
    params = [to_state, _tiers._now()]
    if cur != to_state or why:
        clauses.append("state_reason=?")
        params.append((why or "")[:500] or None)
    if detail is not None:
        clauses.append("detail_json=?")
        params.append(json.dumps(detail, ensure_ascii=False)[:4000])
    for clause, p in (sets or ()):
        clauses.append(clause)
        params.extend(p if isinstance(p, (tuple, list)) else (p,))
    params.append(command_id)
    db.execute("UPDATE command_receipts SET " + ", ".join(clauses)
               + " WHERE command_id=?", tuple(params))
    return True


def receipt_duplicates(command_id: Optional[str] = None, limit: int = 100) -> List[dict]:
    """重复派发命中记录（最新在前）；可按 command_id 过滤。"""
    limit = max(1, min(int(limit or 100), 1000))
    if command_id:
        return db.query("SELECT * FROM command_receipt_duplicates WHERE command_id=?"
                        " ORDER BY id DESC LIMIT ?", (command_id, limit))
    return db.query("SELECT * FROM command_receipt_duplicates ORDER BY id DESC LIMIT ?",
                    (limit,))


def manual_check_receipt(command_id: str, decision: str, by: str, note: str) -> dict:
    """非幂等外部操作的人工核对入口：把 unknown（或中途遗留态）定论为 completed/failed。

    必须同时给核对人 `by` 与非空证据 `note`。终态不可改判；unknown 不得停在猜测态。
    缺行抛 KeyError，参数非法/非法迁移抛 ValueError。
    """
    if decision not in RECEIPT_TERMINAL_STATES:
        raise ValueError("人工核对结论只能是 completed 或 failed: %s" % decision)
    by = str(by or "").strip()
    note = str(note or "").strip()
    if not by:
        raise ValueError("人工核对缺少核对人 by")
    if not note:
        raise ValueError("人工核对缺少证据 note")
    row = receipt_get(command_id)
    if not row:
        raise KeyError(command_id)
    cur = str(row.get("state") or "dispatched")
    if cur in RECEIPT_TERMINAL_STATES and cur != decision:
        raise ValueError("终态回执不可改判: %s → %s" % (cur, decision))
    if cur != decision and cur not in RECEIPT_MANUAL_CHECK_FROM:
        raise ValueError("当前回执态不可人工核对迁移: %s → %s" % (cur, decision))
    now = _tiers._now()
    db.execute(
        "UPDATE command_receipts SET state=?,state_reason=?,updated_at=?,"
        "checked_by=?,checked_note=?,checked_at=? WHERE command_id=?",
        (decision, ("manual_check: " + note)[:500], now, by[:64], note[:500], now,
         command_id))
    return receipt_get(command_id) or row


def _receipt_best_effort(command_id: str, to_state: str, *, why: str = "",
                         detail: Optional[dict] = None,
                         sets: Optional[list] = None) -> None:
    """_run_task 内的回执推进：观测性状态机，推进失败只告警不打断任务生命周期。"""
    try:
        set_receipt_state(command_id, to_state, why=why, detail=detail, sets=sets)
    except Exception as e:  # noqa: BLE001
        log.warning("[receipt] 状态推进失败 %s→%s（%s: %s）",
                    command_id, to_state, type(e).__name__, e)


def _receipt_finish_for_task(command_id: str, run_id: str, task_id: str) -> None:
    """chat 返回后按任务最终 status 把回执落到 completed/failed（无终态则留 acknowledged）。"""
    try:
        rows = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                        (run_id, task_id))
        st = (rows[0].get("status") if rows else None) or ""
        if st in ("success", "submitted"):
            _receipt_best_effort(command_id, "completed", why="task:%s" % st)
        elif st in ("running", "verifying", ""):
            # 结算没落终态（noop 结算 / 被上层打断）：保持 acknowledged，
            # 重放时会被提升为 unknown ⇒ 崩溃未知永不自动记成功。
            return
        elif st in _tiers.PARKED_STATUSES:
            _receipt_best_effort(command_id, "acknowledged", why="task:parked:%s" % st)
        else:
            _receipt_best_effort(command_id, "failed", why="task:%s" % st)
    except Exception as e:  # noqa: BLE001
        log.warning("[receipt] 结算回执状态失败（%s: %s）", type(e).__name__, e)


def recover_interrupted_tasks() -> int:
    """启动时把被重启打断的 `running` 拉回 `pending`，写恢复注记并重新拉起 runner。

    返回被恢复的 task 数。三条设计约束：

    ① **只动 `running`**：`pending` 本来就没派发、`waiting_*` 是主动让出槽位，都不需要
       恢复注记；`verifying`/`submitted` 已有产物，重跑会浪费钱。
    ② **必须重新拉起 runner**：旧实现把所有行推到终态，run 自然收敛；改成 pending 之后
       若不起 runner，run 就永远停在那儿 —— 从「静默判死」变成「静默挂死」，更糟。
    ③ **注记单次使用**（由 `_run_task` 拼完 prompt 后清空）：否则每次自动重试都会重复
       一遍「先核对现场」，把注记稀释成噪音。若这次又崩在中途，下一次启动会重新写入
       一条新注记 —— 因为恢复是按 `status='running'` 重新生成的，不依赖旧值。
    """
    ensure_run_columns()
    ensure_task_columns()
    rows = db.query("SELECT run_id, task_id FROM tasks WHERE status='running'")
    now = _tiers._now()
    runs = set()
    # 2026-11-29：只恢复 desired_state=running 的 run（旧实现只动 running 行，
    # 「拆完还没派发就重启」的 pending 任务永远没人拉）。暂停/提交等待不续。
    try:
        for r in db.query(
                "SELECT DISTINCT t.run_id FROM tasks t JOIN task_runs r ON r.run_id=t.run_id"
                " WHERE t.status IN ('pending','running','verifying')"
                " AND COALESCE(r.desired_state,'')='running'"):
            runs.add(r["run_id"])
    except Exception:  # noqa: BLE001 — 列不存在/旧库：保持旧行为
        pass
    if not rows and not runs:
        return 0
    for r in rows:
        set_task_status(r["run_id"], r["task_id"], "pending", why="recover_interrupted",
                        sets=[("recovery_note=?", (RECOVERY_NOTE,)), ("error=NULL", ()),
                              ("lease_owner=NULL", ()), ("lease_until=NULL", ()),
                              ("heartbeat_at=NULL", ()),
                              ("updated_at=?", (now,))],
                        where_extra=("status='running'", ()))
        runs.add(r["run_id"])
    for rid in runs:
        _start_runner(rid)
    return len(rows)


# ── 孤儿进程周期清扫（T-11B）─────────────────────────────────────────
#: 单轮最多处置的孤儿候选数：防一轮扫到长尾、把 sweep 心跳拖死。剩下的下轮继续。
ORPHAN_SWEEP_LIMIT = 20

_KILLABLE_PROFILE_KINDS = ("agent", "gateway", "service", "tool", "memory")
_PROFILE_MATCH_CACHE: Dict[str, Any] = {"ts": 0.0, "profiles": []}


def _tag_belongs_to_run(tag: str, run_id: str) -> bool:
    """进程登记 tag 是否属于 run：现行 `task-<run>-<task>`，兼容旧 `<run>/<task>`。"""
    if not tag or not run_id:
        return False
    return (tag == run_id or tag.startswith("task-%s-" % run_id)
            or tag.startswith("%s/" % run_id))


def _parse_tag_owner(tag: str) -> str:
    """从 tag 粗解属主 run（仅用于日志/trace；活跃判定用 `_tag_belongs_to_run`
    对活跃集逐个匹配，不靠这个粗解——run/task 名里带 `-` 时粗解会错位）。"""
    tag = str(tag or "")
    if tag.startswith("task-") and "-" in tag[5:]:
        return tag[5:].rsplit("-", 1)[0]
    if "/" in tag:
        return tag.split("/", 1)[0]
    return ""


def _read_proc_identity(pid: int, proc_root: str = "/proc") -> Optional[dict]:
    """读 `/proc/<pid>/{comm,cmdline}`；读不到（已退出/无权限）⇒ None。"""
    try:
        with open(os.path.join(proc_root, str(pid), "comm"), "r") as fh:
            comm = fh.read().strip()
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as fh:
            cmdline = fh.read().replace(b"\0", b" ").decode(errors="ignore")[:300]
    except OSError:
        return None
    return {"comm": comm, "cmdline": cmdline}


def _killable_profile_id(comm: str, cmdline: str) -> str:
    """按 resources kill 同口径做画像归类：进程 comm/cmdline 命中某个可杀画像
    （kind ∈ agent/gateway/service/tool/memory）的 /proc 模式才返回画像 id。
    MainThread 通用名必须有 cmdline 佐证（与 resources._collect/kill、profiles 同口径）。
    归类不出 ⇒ 空串（处置时跳过，不猜）。画像表 30s 缓存，避免逐候选重查。"""
    now_mono = time.monotonic()
    profs = _PROFILE_MATCH_CACHE.get("profiles") or []
    if now_mono - float(_PROFILE_MATCH_CACHE.get("ts") or 0) > 30 or not profs:
        try:
            import profiles as _profiles  # 延迟导入：runner 在依赖链底端
            profs = _profiles.all_profiles(include_blocked=True)
        except Exception:  # noqa: BLE001 — 归类面不可用 ⇒ 不处置（fail-closed 于杀戮）
            return ""
        _PROFILE_MATCH_CACHE.update({"ts": now_mono, "profiles": profs})
    for p in profs:
        if p.get("kind") not in _KILLABLE_PROFILE_KINDS:
            continue
        for rx in ((p.get("detect") or {}).get("proc") or []):
            pat = re.compile(rx)
            if not (pat.search(comm or "") or pat.search(cmdline or "")):
                continue
            if rx == "MainThread" and ".ccr" not in (cmdline or "") \
                    and "claude-code-router" not in (cmdline or ""):
                continue
            return str(p.get("id") or "")
    return ""


def _term_pid(pid: int) -> bool:
    """信号处置（先 TERM）：与 cli_agent.reap_orphans 同形——TERM 整个进程组，
    组拿不到就单杀 pid。进程已不存在 ⇒ False（reap 同口径不记 killed）。"""
    try:
        pgid = os.getpgid(pid)
    except Exception:  # noqa: BLE001
        pgid = pid
    try:
        os.killpg(pgid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    except Exception:  # noqa: BLE001
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except Exception:  # noqa: BLE001
            return False


def sweep_orphan_processes(*, live=None, active_runs=None, identity_of=None,
                           profile_of=None, term_of=None, now_mono=None,
                           limit: int = ORPHAN_SWEEP_LIMIT,
                           min_age_s: Optional[float] = None) -> dict:
    """周期清扫孤儿进程：属主 run 不在活跃集、且过 resources kill 同口径护栏的，
    才 TERM。任一护栏不过即跳过并记原因；本函数不抛错（调用方在 sweep 心跳里）。

    数据源：现行 live 登记 `_cli_agent.live_processes()`（pid/tag/t0）与活跃 run 集
    `_runners`（还有活协程的 run）。属主判定按 tag 对活跃集逐个匹配
    （`task-<run>-<task>`）。处置护栏（缺一不可，顺序即代码序）：
      ① pid ∈ 本轮采集集合（live 快照）且 pid 合法、非自身；
      ② 属主可解（tag 非空）且属主不在活跃集；
      ③ 年龄护栏：登记 t0 可得且年龄 ≤ min_age_s（默认 reap 同值 120s）⇒ 太年轻跳过
         （刚拉起、登记与活跃集有并发窗口时不误杀）；t0 不可得则不以此拦；
      ④ 现场校归属：重读 /proc comm/cmdline，读不到跳过；
      ⑤ 画像归类：comm/cmdline 命中可杀画像 /proc 模式（MainThread 佐证同 resources 口径）；
      ⑥ TERM（`_term_pid`，进程组 TERM，同 reap）。
    单轮最多处置 `limit` 个孤儿候选（活跃属主条目只是便宜跳过、不占额度），
    超出计 truncated、下轮再扫——防长尾拖死心跳。
    每轮有 killed/skipped 时落一条既有事件面 `task_run/reap_orphans`
    （execsem.STATUS_MAP 已登记，不新增事件名）；全空轮不落（同 reap_orphans 旧口径）。
    测试面：live/active_runs/identity_of/profile_of/term_of/now_mono 全可注入，
    测试用伪造登记 + 假 term_of，绝不 signal 真实 PID。
    """
    result: Dict[str, Any] = {"killed": [], "skipped": [], "scanned": 0,
                              "active_skipped": 0, "truncated": 0,
                              "limit": int(limit)}
    try:
        entries = list(live) if live is not None else _cli_agent.live_processes()
        if active_runs is None:
            active = {rid for rid, t in list(_runners.items())
                      if t is not None and not t.done()}
        else:
            active = set(active_runs)
        if identity_of is None:
            identity_of = _read_proc_identity
        if profile_of is None:
            profile_of = _killable_profile_id
        if term_of is None:
            term_of = _term_pid
        if min_age_s is None:
            min_age_s = float(getattr(_cli_agent, "REAP_MIN_AGE_S", 120.0))
        if now_mono is None:
            now_mono = time.monotonic()
        collected = {e.get("pid") for e in entries if isinstance(e, dict)}
        handled = 0
        for e in entries:
            if not isinstance(e, dict):
                continue
            result["scanned"] = int(result["scanned"]) + 1
            pid = e.get("pid")
            tag = str(e.get("tag") or "")
            owner_hit = next((r for r in active if _tag_belongs_to_run(tag, r)), "")
            if owner_hit:
                result["active_skipped"] = int(result["active_skipped"]) + 1
                continue
            if handled >= int(limit):
                result["truncated"] = int(result["truncated"]) + 1
                continue
            handled += 1
            owner = _parse_tag_owner(tag)

            def _skip(reason: str) -> None:
                result["skipped"].append({"pid": pid, "reason": reason, "owner": owner})

            if pid not in collected or not isinstance(pid, int) or pid <= 1 \
                    or pid == os.getpid():
                _skip("pid_not_collected")
                continue
            if not owner:
                _skip("no_owner_tag")
                continue
            t0 = e.get("t0")
            if isinstance(t0, (int, float)) and (now_mono - float(t0)) < min_age_s:
                _skip("too_young")
                continue
            try:
                ident = identity_of(pid)
            except Exception:  # noqa: BLE001
                ident = None
            if not ident:
                _skip("proc_unreadable")
                continue
            try:
                prof = profile_of(ident.get("comm", ""), ident.get("cmdline", ""))
            except Exception:  # noqa: BLE001
                prof = ""
            if not prof:
                _skip("no_killable_profile")
                continue
            try:
                ok = bool(term_of(pid))
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                _skip("term_failed")
                continue
            result["killed"].append(pid)
            try:
                _cli_agent._LIVE.pop(pid, None)
            except Exception:  # noqa: BLE001
                pass
        if result["killed"] or result["skipped"]:
            first_owner = (result["skipped"][0]["owner"] if result["skipped"]
                           else _parse_tag_owner(
                               next((str(x.get("tag") or "") for x in entries
                                     if x.get("pid") in result["killed"]), "")))
            db.log_profile_event(
                "task_run", "runner", "reap_orphans", 0,
                trace_id=first_owner or None,
                detail={"killed": result["killed"], "skipped": result["skipped"],
                        "scanned": result["scanned"],
                        "active_skipped": result["active_skipped"],
                        "truncated": result["truncated"],
                        "sweep": "orphan_cycle"})
    except Exception as e:  # noqa: BLE001 — 周期清扫不得带倒 sweep 心跳
        result["error"] = "%s: %s" % (type(e).__name__, e)
        log.warning("[orphan-sweep] 清扫失败：%s", result["error"])
    return result

def _enforce_run_deadlines() -> int:
    """周期执行 run 级截止 / 等待超时收尸。返回处理的 run 数。

    2026-12-17（协同 A5）。两个入口共用 `_fail_open_run`：
      · `desired_state='running'` 且 `deadline_at` 已过 ⇒ stop_reason=deadline；
      · `desired_state='waiting'` 且 `parked_at` 超过 RUN_PARKED_MAX_S ⇒ parked_timeout。
    两个阈值都可置 0 关闭（保持旧行为：不杀）。
    """
    try:
        ensure_run_columns()
    except Exception:  # noqa: BLE001
        return 0
    handled = 0
    now = _tiers._now()
    try:
        rows = db.query("SELECT run_id FROM task_runs WHERE desired_state='running'"
                        " AND deadline_at IS NOT NULL AND deadline_at<=?", (now,))
    except Exception:  # noqa: BLE001
        rows = []
    for r in rows:
        rid = r["run_id"]
        t = _runners.get(rid)
        if t is not None and not t.done():
            t.cancel()
            _runners.pop(rid, None)
        _fail_open_run(rid, "run 执行超时（TASK_RUN_DEADLINE_S=%ds），未终态任务中止"
                       % _tiers.RUN_DEADLINE_S, "deadline")
        handled += 1
    if _tiers.RUN_PARKED_MAX_S > 0:
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=_tiers.RUN_PARKED_MAX_S)).isoformat()
        try:
            wait = db.query("SELECT run_id FROM task_runs WHERE desired_state='waiting'"
                            " AND parked_at IS NOT NULL AND parked_at<=?", (cutoff,))
        except Exception:  # noqa: BLE001
            wait = []
        for r in wait:
            rid = r["run_id"]
            _fail_open_run(rid, "等待外部输入超时（TASK_RUN_PARKED_MAX_S=%ds），已收尸"
                           % _tiers.RUN_PARKED_MAX_S, "parked_timeout")
            handled += 1
    return handled


def backfill_token_sources(limit: int = 500) -> int:
    """把存量行的 `tokens_source` 按 `tokens_estimated` 回填（幂等，只补 NULL）。

    2026-12-17（B4）：实测 36 行全为 NULL，`/stats` 只能靠 tokens_estimated 组合回退；
    两套判据长期并存必漂移。这里只做一次机械回填（不改金额、不改状态）。
    """
    try:
        rows = db.query("SELECT run_id,task_id,COALESCE(tokens_estimated,0) est"
                        " FROM tasks WHERE tokens_source IS NULL LIMIT ?", (int(limit),))
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for r in rows:
        src = "estimated" if int(r.get("est") or 0) else "exact"
        try:
            n += db.execute("UPDATE tasks SET tokens_source=? WHERE run_id=? AND task_id=?"
                            " AND tokens_source IS NULL", (src, r["run_id"], r["task_id"]))
        except Exception:  # noqa: BLE001
            continue
    return n


async def sweep_stale_tasks():
    """服务启动恢复 + 周期兜底：打断的 running 拉回 pending，running 超时→failed。"""
    recover_interrupted_tasks()
    # 2026-12-17（B4）：存量行的 token 三态一次性回填（只补 NULL，幂等）。
    try:
        backfill_token_sources()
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
                    set_task_status(r["run_id"], r["task_id"], "failed", why="sweep_stale:timeout",
                                    sets=[("error=?", ("超时兜底",)),
                                          ("finished_at=?", (_tiers._now(),)),
                                          ("updated_at=?", (_tiers._now(),))])
            # §7-②：等待态自愈（过期唤醒 / 到顶失败）——挂在这里是为了共用这个已有的心跳，
            # 不为等待态另起一个 loop。
            resume_expired_waits()
            # T2-03：租约过期回收（持租 runner 崩溃/失联）⇒ running 拉回 pending 并续跑。
            # 放在「超时兜底」之后、「续跑」之前：先由上面按墙钟收尸，再回收失联租约。
            try:
                reclaimed = reclaim_expired_leases()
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
                _enforce_run_deadlines()
            except Exception:  # noqa: BLE001 — 护栏失败不得带倒心跳循环
                pass
            # T-11B：孤儿进程周期清扫挂在同一 30s 心跳（不另起 loop）；
            # 函数自带护栏/上限/不抛错，这里照旧 try 兜底。
            try:
                sweep_orphan_processes()
            except Exception:  # noqa: BLE001
                pass
            # 2026-11-30：runner 协程静默死掉 ⇒ 自动续跑。与上面「超时兜底」同一个心跳，
            # 不另起 loop；已有活着的 runner 的 run 不会被重复拉起（runs_needing_runner 过滤）。
            for rid in runs_needing_runner():
                _start_runner(rid)
                db.log_profile_event("task_run", "sweep", "runner_revive", None,
                                     trace_id=rid, detail={"run": rid})
        except Exception:  # noqa: BLE001
            pass
