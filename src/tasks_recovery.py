"""恢复/自愈：等待唤醒、runner 续跑判定、run 截止、启动恢复、周期收尸。

拆分阶段6 自 tasks_runner.py 逐字搬运（只搬运不改行为）。
`_runners` 注册表随本簇迁入：门面 tasks_runner 与 tasks_orphan 均
re-export/import 同一 dict 对象，禁止 rebinding（原地 mutate 才互通；
tasks.py from-import 的 _runners 身份不变）。
`_start_runner` 本体留门面（编排入口），由门面在定义后注入本模块
同名变量；恢复路径的赋值 patch 须改指本模块（门面赋值不传导）。
logger 暂保 "tasks_runner"（日志检索口径，改名另行批准）。
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

import db

import tasks_state as _state
import tasks_tiers as _tiers

log = logging.getLogger("tasks_runner")

_runners: Dict[str, asyncio.Task] = {}

#: 门面注入的 runner 拉起入口（tasks_runner._start_runner 本体留门面）。
_start_runner = None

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
        _state.ensure_task_columns()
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
            _state.set_task_status(r["run_id"], r["task_id"], "failed", why="resume_expired_waits:max_wakes",
                            sets=[("error=?", ("等待超时（已唤醒 %d 次仍无输入）" % _tiers.MAX_WAKES,)),
                                  ("finished_at=?", (now,)), ("updated_at=?", (now,))])
        else:
            _state.set_task_status(r["run_id"], r["task_id"], "pending", why="resume_expired_waits:wake",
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
        _state.ensure_run_columns()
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
            n += _state.set_task_status(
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
    _state.ensure_run_columns()
    _state.ensure_task_columns()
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
        _state.set_task_status(r["run_id"], r["task_id"], "pending", why="recover_interrupted",
                        sets=[("recovery_note=?", (_state.RECOVERY_NOTE,)), ("error=NULL", ()),
                              ("lease_owner=NULL", ()), ("lease_until=NULL", ()),
                              ("heartbeat_at=NULL", ()),
                              ("updated_at=?", (now,))],
                        where_extra=("status='running'", ()))
        runs.add(r["run_id"])
    for rid in runs:
        _start_runner(rid)
    return len(rows)


def _enforce_run_deadlines() -> int:
    """周期执行 run 级截止 / 等待超时收尸。返回处理的 run 数。

    2026-12-17（协同 A5）。两个入口共用 `_fail_open_run`：
      · `desired_state='running'` 且 `deadline_at` 已过 ⇒ stop_reason=deadline；
      · `desired_state='waiting'` 且 `parked_at` 超过 RUN_PARKED_MAX_S ⇒ parked_timeout。
    两个阈值都可置 0 关闭（保持旧行为：不杀）。
    """
    try:
        _state.ensure_run_columns()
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
