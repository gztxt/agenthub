#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：故障恢复测试矩阵缺口补齐（T2-05）。

【这条判据治什么】
T2-05 要求 8 个故障场景各有一条可复现用例，结果按 pass / insufficient / fail
三态记录在 docs/quality/FAULT-MATRIX.md。既有用例覆盖了大部分场景；本文件补的是实施前没有专门用例的三条分支：

1. 超时重试分支：`_run_task` 捕获 TimeoutError 后 `_schedule_exec_retry` 返回
   True ⇒ 任务应回到 pending（而非 failed），attempt 行记 retry/timeout，
   被打断那次派发的回执保持 unknown 且绝不判成功；重试后的新 attempt 必须
   生成新的 command_id，不被旧 unknown 误判为重放跳过；
2. verifier 不可用：`verifier.verify` 抛异常时，回执必须落 unknown（不判成功），
   任务走 failed 或 pending 重试，attempt 行如实记录异常，不允许静默 success；
3. 文件已写但未记录（崩溃重放）：快照已落盘、文件已被写坏、回执停在
   dispatched 而任务行未落结果，重启重放必须命中回执不重复派发，
   标记 unknown + needs_manual_check，并按快照恢复原件。

分层口径：临时 db + 假 chat_fn + 打桩 verifier / _schedule_exec_retry（零网络）。
"""
import asyncio
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db                       # noqa: E402
import dispatch_artifacts as dart  # noqa: E402
import tasks                    # noqa: E402
import tasks_gate as gate
import tasks_runner as runner   # noqa: E402
import tasks_settle as settle_mod  # noqa: E402  拆分阶段4 patch 点
import tasks_tiers as tiers     # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0fault-"))
        self._saved = db._conn
        self._saved_verify = runner.verifier.verify
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_task_columns()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved
        runner.verifier.verify = self._saved_verify
        tiers._ctx.pop("chat_fn", None)

    def _insert(self, run_id, tid, status="running"):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,"
            "deps,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,'[]',?,?,?)",
            (run_id, tid, run_id, "g", "do " + tid, "claude", status, now, now))

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def _attempts(self, run_id, tid):
        return db.query(
            "SELECT * FROM task_attempts WHERE run_id=? AND task_id=?"
            " ORDER BY attempt_id", (run_id, tid))

    def _retry_pending(self, run_id, row, err, reason, attempts_done, exec_agent,
                       exec_model, **kw):
        """模拟真实 `_schedule_exec_retry` 排重试的效果：attempts+1 并回 pending。"""
        runner.recover_task_status(
            run_id, row["task_id"], "pending", why="auto_retry", kind="auto_retry",
            sets=[("attempts=COALESCE(attempts,0)+1", ()),
                  ("error=?", (str(err)[:500],)),
                  ("updated_at=?", (tasks._now(),))])
        return True

    async def _pass_verify(self, run_id, row, *a, **k):
        runner.set_task_status(run_id, row["task_id"], "verifying", why="test")
        runner.set_task_status(run_id, row["task_id"], "success", why="test")


class TestTimeoutRetryBranch(_Base):
    def _run_timeout_retry(self):
        self._insert("r1", "t1", "running")
        row0 = self._row("t1")
        cmd0 = runner._command_id_for("r1", row0)

        async def chat(agent_id, message, tag):
            raise asyncio.TimeoutError()
        tiers.set_context(chat_fn=chat)
        with mock.patch.object(tiers, "_schedule_exec_retry",
                               side_effect=self._retry_pending), \
             mock.patch.object(gate, "_exec_timeout_s", return_value=7):
            asyncio.run(runner._run_task("r1", row0))
        return cmd0

    def test_timeout_retry_goes_pending_and_keeps_receipt_unknown(self):
        cmd0 = self._run_timeout_retry()
        row = self._row("t1")
        self.assertEqual("pending", row["status"], "可重试的超时应回 pending")
        self.assertEqual(1, row["attempts"])
        self.assertEqual("timeout", row["last_fail_kind"])
        self.assertEqual("unknown", row["tokens_source"])
        self.assertEqual("unknown", runner.receipt_state(cmd0))
        self.assertFalse(runner.receipt_succeeded(cmd0))
        rows = self._attempts("r1", "t1")
        self.assertEqual(1, len(rows))
        self.assertEqual("retry", rows[0]["status"])
        self.assertEqual("run_task:timeout", rows[0]["retry_reason"])
        self.assertIn("超时熔断 7s", rows[0]["error"] or "")
        # 重试后的新 attempt 必须拿到新 command_id，不与超时那条 unknown 混淆
        new_cmd = runner._command_id_for("r1", row)
        self.assertNotEqual(cmd0, new_cmd)
        self.assertIsNone(runner.receipt_state(new_cmd))

    def test_after_timeout_retry_next_attempt_gets_new_command_and_succeeds(self):
        cmd0 = self._run_timeout_retry()

        async def chat(agent_id, message, tag):
            return {"success": True, "response": "recovered answer", "model": "stub-model"}
        tiers.set_context(chat_fn=chat)
        with mock.patch.object(settle_mod, "_verify_and_settle", new=self._pass_verify):
            asyncio.run(runner._run_task("r1", self._row("t1")))
        row = self._row("t1")
        self.assertEqual("success", row["status"])
        new_cmd = runner._command_id_for("r1", row)
        self.assertNotEqual(cmd0, new_cmd)
        self.assertEqual("completed", runner.receipt_state(new_cmd))
        self.assertTrue(runner.receipt_succeeded(new_cmd))
        self.assertEqual("unknown", runner.receipt_state(cmd0),
                         "超时那次的回执不得被后续成功改写")
        self.assertEqual(2, len(self._attempts("r1", "t1")))


class TestVerifierUnavailable(_Base):
    def _run_verifier_boom(self, schedule):
        self._insert("r1", "t1", "running")
        row0 = self._row("t1")
        cmd0 = runner._command_id_for("r1", row0)

        async def chat(agent_id, message, tag):
            return {"success": True, "response": "done answer", "model": "stub-model"}
        tiers.set_context(chat_fn=chat)
        with mock.patch.object(runner.verifier, "verify",
                               side_effect=RuntimeError("verifier down")), \
             mock.patch.object(tiers, "_schedule_exec_retry", side_effect=schedule):
            asyncio.run(runner._run_task("r1", row0))
        return cmd0

    def test_verifier_exception_fails_task_and_marks_receipt_unknown(self):
        cmd0 = self._run_verifier_boom(lambda *a, **k: False)
        row = self._row("t1")
        self.assertEqual("failed", row["status"])
        self.assertIn("verifier down", row["error"] or "")
        self.assertIn("RuntimeError", row["error"] or "")
        self.assertEqual("unknown", row["tokens_source"])
        self.assertIsNotNone(row["finished_at"])
        self.assertEqual("unknown", runner.receipt_state(cmd0))
        self.assertFalse(runner.receipt_succeeded(cmd0))
        rows = self._attempts("r1", "t1")
        self.assertEqual(1, len(rows))
        self.assertEqual("failed", rows[0]["status"])
        self.assertIsNone(rows[0]["retry_reason"])
        self.assertIn("verifier down", rows[0]["error"] or "")

    def test_verifier_exception_with_retry_goes_pending_and_keeps_unknown(self):
        cmd0 = self._run_verifier_boom(self._retry_pending)
        row = self._row("t1")
        self.assertEqual("pending", row["status"])
        self.assertEqual(1, row["attempts"])
        self.assertEqual("unknown", runner.receipt_state(cmd0))
        self.assertFalse(runner.receipt_succeeded(cmd0))
        rows = self._attempts("r1", "t1")
        self.assertEqual(1, len(rows))
        self.assertEqual("retry", rows[0]["status"])
        self.assertEqual("run_task:exception", rows[0]["retry_reason"])
        self.assertIn("verifier down", rows[0]["error"] or "")
        self.assertNotEqual(cmd0, runner._command_id_for("r1", row))


class TestCrashAfterFileWrite(unittest.TestCase):
    """文件已写但未记录（进程崩溃后重放）：不得重复派发，且原件必须恢复。"""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0faultsnap-"))
        self.repo = self.tmp / "repo"
        (self.repo / "work" / "tmpdemo").mkdir(parents=True)
        self.target = self.repo / "work" / "tmpdemo" / "target.txt"
        self.target.write_text("before-task\n", encoding="utf-8")
        self._saved_conn = db._conn
        self._saved = (dart.ROOT, dart.WORK, settle_mod._artifact_cwd)
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_task_columns()
        dart.ROOT = str(self.repo)
        dart.WORK = str(self.repo / "work")
        settle_mod._artifact_cwd = lambda: str(self.repo)
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved_conn
        dart.ROOT, dart.WORK, settle_mod._artifact_cwd = self._saved
        tiers._ctx.pop("chat_fn", None)

    def test_crash_after_file_write_replay_marks_unknown_and_restores_bytes(self):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,"
            "status,verify_kind,deliverable,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,'[]','running','nonempty',?,?,?)",
            ("r1", "t1", "r1", "g", "write t1", "claude",
             str(self.target), now, now))
        row = db.query(
            "SELECT * FROM tasks WHERE run_id=? AND task_id=?", ("r1", "t1"))[0]
        # 崩溃前已发生：快照落盘 → chat 已写文件 → 回执停在 dispatched，任务行未落结果。
        ctx = runner._begin_file_snapshot("r1", row)
        self.assertTrue(ctx.get("ok"), ctx)
        self.target.write_text("evil-after-crash\n", encoding="utf-8")
        cmd = runner._command_id_for("r1", row)
        is_new, _ = runner.claim_command(cmd, "r1", "dispatch_chat")
        self.assertTrue(is_new)
        runner.set_receipt_state(cmd, "dispatched", why="test:crash_sim")

        calls = []

        async def chat(agent_id, message, trace_id=None):
            calls.append(agent_id)
            return {"success": True, "response": "SHOULD NOT DISPATCH"}
        tiers.set_context(chat_fn=chat)
        asyncio.run(runner._run_task("r1", row))

        self.assertEqual([], calls, "重放命中回执不得再次派发外部动作")
        row2 = db.query(
            "SELECT * FROM tasks WHERE run_id=? AND task_id=?", ("r1", "t1"))[0]
        self.assertEqual("failed", row2["status"])
        self.assertIn("needs_manual_check", row2["error"] or "")
        self.assertIn("unknown", row2["error"] or "")
        self.assertEqual("unknown", runner.receipt_state(cmd))
        self.assertFalse(runner.receipt_succeeded(cmd))
        self.assertEqual("before-task\n", self.target.read_text(encoding="utf-8"),
                         "崩溃前写坏的文件必须按快照恢复")
        ev = db.query("SELECT * FROM profile_events WHERE source='task_exec'"
                      " AND status='restore_ok'")
        self.assertEqual(1, len(ev), ev)


if __name__ == "__main__":
    unittest.main()
