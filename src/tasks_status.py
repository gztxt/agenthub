"""任务状态词表与转移判定地基（断环阶段B）。

自 tasks_tiers.py 逐字搬运（只搬运不改行为）：状态枚举、转移表、复活规则
与 transition_ok/revive_ok/explain 纯判定。零内部依赖，tasks_state 与
tasks_tiers 都只依赖本模块，消除 state→tiers 顶层边。tasks_tiers re-export
全部符号（同一对象）；赋值 patch 须打本模块，门面赋值不传导。
"""

# ── 状态枚举（P0-3）─────────────────────────────────────────────────
#: 全量状态。`verifying` 是执行者交产物后、验证器判定前的**短暂态**；
#: `waiting_*` / `paused` 是**等待态**（parked）：既不占执行资源，也不算终态。
TASK_STATUSES = ("pending", "running", "verifying", "submitted", "success", "failed", "blocked",
                 "cancelled", "waiting_input", "waiting_approval", "paused")
#: 终态：run 的收敛条件。
TERMINAL_STATUSES = ("success", "failed", "blocked", "cancelled")
#: 等待态：让出执行资源，等外部输入/批准/恢复；run 在此**挂起**而非空转。
PARKED_STATUSES = ("waiting_input", "waiting_approval", "paused")
#: **待接受态（P1-4）**：执行者已交产物**且过了 verifier**，但**尚未被接受**。
#: 手册 B12：把「执行者提交成功」与「审核方接受」分开——提交只是**候选成果**。
#: 资源语义与等待态同类（都已让出执行槽），但**刻意不进 `PARKED_STATUSES`**：
#: 等待态的出口是 `/resume`（→pending 重跑），而 submitted 的出口是 `/accept`→success
#: 或 `/reject`→failed。混进 PARKED_STATUSES 会被 `requeue_waiting` 误置回 pending。
SUBMITTED_STATUSES = ("submitted",)

#: 下游依赖「已交付」的状态集合（2026-11-30）。`submitted` = 产物已过 verifier 但待人工
#: 复核 —— 它**有产物**，不该把整条 run 卡死在等人。旧实现只认 success ⇒ 一次主链判定
#: 误判（acfcc06995 的 t7/t8 被判 off_topic）就让 12 个任务线全线 blocked/pending 永久停摆。
#: 与 PARKED_STATUSES 区分：parked 是「没有产物、等外部输入」，那种才真该挂起。
DEP_OK_STATUSES = ("success", "submitted")

# ── 转移表（T-07）────────────────────────────────────────────────────
# 反推依据：全仓 `UPDATE tasks SET status=` 写点逐一登记（2026-12-11 grep 全量）。
# 规范转移（主干）在此；两条运维复活**故意不在表内**，统一走恢复入口
# `tasks_state.recover_task_status(kind=...)`，按来源区分：
#   · failed→pending   （manual_retry=tasks.retry_run 人工重跑；auto_retry=执行期自动重试）
#   · blocked→pending  （manual_retry=tasks.retry_run 人工重跑；system_recovery=runner 自愈）
# 理由：任务书硬要求「终态无出边」；把复活写进表会让终态有出边、状态机失去收敛语义。
# 非法转移由 tasks_state.set_task_status 一律拒绝并抛 ValueError，不再有 shadow 放行。
RETRY_KINDS = ("manual_retry", "system_recovery", "auto_retry")
REVIVE_RULES = {
    ("failed", "pending"): frozenset(("manual_retry", "auto_retry")),
    ("blocked", "pending"): frozenset(("manual_retry", "system_recovery")),
}
#: from → 合法 to 集。终态四项无出边（空 frozenset）。
TRANSITIONS: dict = {
    "pending": frozenset({"running", "blocked", "failed", "paused", "cancelled"}),
    "running": frozenset({"verifying", "pending", "failed",
                          "waiting_input", "waiting_approval", "paused", "cancelled"}),
    "verifying": frozenset({"success", "submitted", "failed", "pending", "cancelled"}),
    "submitted": frozenset({"success", "failed", "cancelled"}),
    # PARKED 出口以 requeue_waiting 为准（→pending）；另有两条现网事实：
    # →failed（resume_expired_waits 等待超时收尸）、waiting_*→paused（pause_run 暂停整 run）。
    # paused 本身即 parked，故 waiting→paused 不违反「parked 只回 pending 或进终态」精神，单列声明。
    "waiting_input": frozenset({"pending", "failed", "cancelled", "paused"}),
    "waiting_approval": frozenset({"pending", "failed", "cancelled", "paused"}),
    "paused": frozenset({"pending", "failed", "cancelled"}),
    "success": frozenset(),
    "failed": frozenset(),
    "blocked": frozenset(),
    "cancelled": frozenset(),
}


def transition_ok(frm, to) -> bool:
    """(frm→to) 是否在 TRANSITIONS 内。纯函数，不连库；未知 frm/to 一律 False。"""
    return to in TRANSITIONS.get(frm, frozenset())


def revive_ok(frm, to, kind) -> bool:
    """终态复活是否被允许：仅声明过的 (frm,to) 且 kind 匹配对应来源。"""
    if kind not in RETRY_KINDS:
        return False
    return kind in REVIVE_RULES.get((frm, to), frozenset())


def explain(frm, to) -> str:
    """人话原因。合法时说明合法；非法时给出合法去向（终态/未知态给出对应提示）。"""
    legal = TRANSITIONS.get(frm)
    if legal is None:
        return ("未知状态 %r（不在 TASK_STATUSES）；合法状态：%s"
                % (frm, ", ".join(TASK_STATUSES)))
    if to in legal:
        return "%s → %s 合法" % (frm, to)
    if not legal:
        return ("%s → %s 非法：%s 是终态（TERMINAL_STATUSES）无出边；"
                "合法去向：无（复活须走 recover_task_status 恢复命令）" % (frm, to, frm))
    if to not in TASK_STATUSES:
        return ("%s → %r 非法：目标不是合法状态；%s 的合法去向：%s"
                % (frm, to, frm, ", ".join(sorted(legal))))
    return ("%s → %s 非法：不在转移表内；合法去向：%s"
            % (frm, to, ", ".join(sorted(legal))))
