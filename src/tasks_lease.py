"""任务租约（T2-03）：claim / renew / release / 过期回收。

自 tasks_runner.py 搬运（拆分阶段2，只搬运不改行为）。依赖 tasks_state
的状态机入口（模块属性 `_state.X` 调用，patch 点唯一在 tasks_state）；
门面 tasks_runner re-export 全部符号，核心调用走 `_lease.X`。值常量
TASK_LEASE_TTL_S/TASK_LEASE_RECLAIM_LIMIT 在本模块 import 期读 env，
赋值 patch 须指本模块（门面 re-export 赋值不传导）。
"""
import hashlib
import os
import time
from typing import List, Optional, Tuple

import db
import tasks_state as _state
import tasks_tiers as _tiers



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
        n = _state.set_task_status(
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
            n = _state.recover_task_status(
                r["run_id"], r["task_id"], "pending", why="lease_expired",
                kind="system_recovery",
                sets=[("recovery_note=?", (_state.RECOVERY_NOTE,)), ("error=NULL", ()),
                      ("lease_owner=NULL", ()), ("lease_until=NULL", ()),
                      ("heartbeat_at=NULL", ()), ("updated_at=?", (iso,))],
                where_extra=("status='running' AND lease_until IS NOT NULL"
                             " AND lease_until<=?", (ts,)))
        except ValueError:
            continue
        if n == 1:
            out.append((r["run_id"], r["task_id"]))
    return out
