"""成本回填与 Task Attempt 明细：一次派发一行，结算时回填。

拆分阶段4 自 tasks_runner.py 逐字搬运（只搬运不改行为）。
_cost_scheduled 为进程内去重 set，门面 re-export 同一对象，禁止 rebinding
（原地 add/clear 才互通）。
logger 暂保 "tasks_runner"（日志检索口径，改名另行批准）。
patch 点：_attempt_* 等须 patch 本模块，门面赋值不传导。
"""
import hashlib
import json
import logging
import os
import threading
import time
from typing import Optional

import db

import tasks_tiers as _tiers

log = logging.getLogger("tasks_runner")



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

