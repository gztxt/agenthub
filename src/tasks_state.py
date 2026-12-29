"""任务状态机与 schema 地基：统一状态写入、恢复入口、run/task 列补齐。

自 tasks_runner.py 搬运（拆分阶段2，只搬运不改行为）。门面 tasks_runner
re-export 全部符号；核心/租约/tiers 调用走模块属性 `_state.X`，patch 点
唯一在本模块。`_columns_ready`/`_RUN_COLS_READY` 为进程级缓存 set，门面
re-export 同一对象，禁止 rebinding。logger 名暂保 "tasks_runner"
（assertLogs/日志检索口径，改名另行批准）。
"""
import logging

import db
import tasks_status as _status  # 断环阶段B：状态地基，零依赖

log = logging.getLogger("tasks_runner")



def set_task_status(run_id, task_id, to, *, why="", sets=None, where_extra=None,
                    expected_version=None, _recovery_kind=None):
    """统一状态写入入口（T2-01 严格态）。

    先读当前状态校验（`tasks_status` 是唯一真源）：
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
    if to not in _status.TASK_STATUSES:
        raise ValueError("未知目标状态 run=%s task=%s to=%r" % (run_id, task_id, to))
    why = str(why or "").strip()
    if not why:
        raise ValueError("状态迁移必须带 reason（why）run=%s task=%s to=%s"
                         % (run_id, task_id, to))
    rows = db.query("SELECT status FROM tasks WHERE run_id=? AND task_id=?",
                    (run_id, task_id))
    frm = rows[0]["status"] if rows else None
    if frm is not None:
        legal = _status.transition_ok(frm, to)
        if not legal and _recovery_kind is not None:
            legal = _status.revive_ok(frm, to, _recovery_kind)
        if not legal:
            msg = _status.explain(frm, to)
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

    `kind` 必须是 `tasks_status.RETRY_KINDS` 之一；终态复活还须命中 `REVIVE_RULES`，
    否则由 `set_task_status` 拒绝并抛 ValueError。普通合法迁移亦可经由本入口执行。
    """
    why = str(why or "").strip()
    if not why:
        raise ValueError("恢复命令必须带 reason（why）run=%s task=%s to=%s"
                         % (run_id, task_id, to))
    if kind not in _status.RETRY_KINDS:
        raise ValueError("未知恢复来源 kind=%r（允许：%s）" % (kind, ", ".join(_status.RETRY_KINDS)))
    return set_task_status(run_id, task_id, to, why=why, sets=sets,
                           where_extra=where_extra, _recovery_kind=kind)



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
