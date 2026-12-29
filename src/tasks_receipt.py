"""命令幂等回执（P1）：稳定去重键 + 首次落回执、重放返回首次回执。

自 tasks_runner.py 搬运（拆分阶段1，只搬运不改行为）。RECOVERY_NOTE 与
recover_interrupted_tasks 留门面（阶段6）。门面 tasks_runner re-export
全部符号；核心调用走模块属性 `_rcpt.X`，patch 点唯一在本模块。
logger 名暂保 "tasks_runner"（assertLogs/日志检索口径，改名另行批准）。
"""
import json
import logging
import sqlite3
import time
from typing import List, Optional, Tuple

import db
import tasks_tiers as _tiers

log = logging.getLogger("tasks_runner")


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
