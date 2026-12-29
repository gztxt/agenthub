"""单文件写类任务快照/恢复（T-09A 窄版）。

自 tasks_runner.py 搬运（拆分阶段1，只搬运不改行为）。门面 tasks_runner
re-export 全部符号；核心调用走模块属性 `_snap.X`，patch 点唯一在本模块。
logger 名暂保 "tasks_runner"（assertLogs/日志检索口径，改名另行批准）。
"""
import logging
import os

import db
import dispatch_artifacts as _dart

log = logging.getLogger("tasks_runner")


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
