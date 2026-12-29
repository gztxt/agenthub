#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：幂等回执状态机（T2-04）。

覆盖：
- command_created/claimed/dispatched/acknowledged/completed/unknown/failed 状态迁移与终态不可改判
- 重复派发写入 command_receipt_duplicates 且不重复副作用
- 崩溃 unknown 不被当成功；人工核对入口必须带 by+note
- 重试/恢复路径生成新 command_id（attempts 递增或 dispatch_seq 递增）
- HTTP 路由：列表/筛选/人工核对校验

分层口径：临时 db + 假 chat_fn，不起服务、不 import src.main、不打网络。
"""
import asyncio
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db                       # noqa: E402
import tasks                    # noqa: E402
import tasks_gate as gate  # noqa: E402
import tasks_runner as runner   # noqa: E402
import tasks_settle as settle_mod  # noqa: E402  拆分阶段4 patch 点
import tasks_tiers as tiers     # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0rstate-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_task_columns()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved
        tiers._ctx.pop("chat_fn", None)

    def _insert(self, run_id, tid, status, *, agent="claude", model_planned=None):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,model_planned,"
            "deps,status,recovery_note,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,'[]',?,?,?,?)",
            (run_id, tid, run_id, "g", "do " + tid, agent, model_planned, status, None, now, now))

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def _claim(self, cmd="cmd-1", run="r1", action="dispatch_chat"):
        return runner.claim_command(cmd, run, action)

    async def _pass_verify(self, run_id, row, *a, **k):
        runner.set_task_status(run_id, row["task_id"], "verifying", why="test")
        runner.set_task_status(run_id, row["task_id"], "success", why="test")


class TestReceiptStateMachine(_Base):
    def test_claim_starts_in_claimed_state(self):
        is_new, receipt = self._claim()
        self.assertTrue(is_new)
        self.assertEqual("claimed", receipt["state"])
        self.assertTrue(receipt.get("updated_at"))
        self.assertEqual("claimed", runner.receipt_state("cmd-1"))

    def test_legal_path_reaches_completed(self):
        self._claim()
        self.assertTrue(runner.set_receipt_state("cmd-1", "dispatched", why="d"))
        self.assertTrue(runner.set_receipt_state("cmd-1", "acknowledged", why="a"))
        self.assertTrue(runner.set_receipt_state("cmd-1", "completed", why="ok"))
        self.assertEqual("completed", runner.receipt_state("cmd-1"))
        self.assertTrue(runner.receipt_succeeded("cmd-1"))
        row = runner.receipt_get("cmd-1")
        self.assertEqual("ok", row["state_reason"])

    def test_same_state_is_idempotent(self):
        self._claim()
        self.assertTrue(runner.set_receipt_state("cmd-1", "claimed"))
        self.assertTrue(runner.set_receipt_state("cmd-1", "dispatched"))
        self.assertTrue(runner.set_receipt_state("cmd-1", "dispatched"))
        self.assertEqual("dispatched", runner.receipt_state("cmd-1"))

    def test_illegal_transitions_rejected_and_state_unchanged(self):
        self._claim()
        with self.assertRaises(ValueError):
            runner.set_receipt_state("cmd-1", "completed")  # claimed -> completed illegal
        self.assertEqual("claimed", runner.receipt_state("cmd-1"))

        runner.set_receipt_state("cmd-1", "dispatched")
        runner.set_receipt_state("cmd-1", "acknowledged")
        runner.set_receipt_state("cmd-1", "completed")
        with self.assertRaises(ValueError):
            runner.set_receipt_state("cmd-1", "failed")
        self.assertEqual("completed", runner.receipt_state("cmd-1"))

        self._claim("cmd-2")
        runner.set_receipt_state("cmd-2", "failed")
        with self.assertRaises(ValueError):
            runner.set_receipt_state("cmd-2", "completed")
        self.assertEqual("failed", runner.receipt_state("cmd-2"))

        self._claim("cmd-3")
        runner.set_receipt_state("cmd-3", "unknown")
        with self.assertRaises(ValueError):
            runner.set_receipt_state("cmd-3", "dispatched")
        self.assertEqual("unknown", runner.receipt_state("cmd-3"))

        self._claim("cmd-4")
        runner.set_receipt_state("cmd-4", "dispatched")
        runner.set_receipt_state("cmd-4", "acknowledged")
        with self.assertRaises(ValueError):
            runner.set_receipt_state("cmd-4", "claimed")
        self.assertEqual("acknowledged", runner.receipt_state("cmd-4"))

    def test_unknown_state_name_rejected(self):
        self._claim()
        with self.assertRaises(ValueError):
            runner.set_receipt_state("cmd-1", "bogus")
        self.assertEqual("claimed", runner.receipt_state("cmd-1"))

    def test_missing_row_helpers(self):
        self.assertIsNone(runner.receipt_get("nope"))
        self.assertIsNone(runner.receipt_state("nope"))
        self.assertFalse(runner.receipt_succeeded("nope"))
        self.assertFalse(runner.set_receipt_state("nope", "dispatched"))

    def test_success_only_for_completed(self):
        for i, st in enumerate(("command_created", "claimed", "dispatched", "acknowledged",
                                "unknown", "failed")):
            self._claim("cmd-%d" % i)
            if st != "claimed":
                if st == "command_created":
                    # simulate legacy/pre-claim row via direct update
                    db.execute("UPDATE command_receipts SET state=? WHERE command_id=?",
                               ("command_created", "cmd-%d" % i))
                elif st in ("dispatched", "acknowledged"):
                    runner.set_receipt_state("cmd-%d" % i, "dispatched")
                    if st == "acknowledged":
                        runner.set_receipt_state("cmd-%d" % i, "acknowledged")
                elif st in ("unknown", "failed"):
                    runner.set_receipt_state("cmd-%d" % i, st)
            self.assertFalse(runner.receipt_succeeded("cmd-%d" % i),
                             "%s 不得被当成功" % st)

    def test_legacy_five_col_insert_defaults_to_dispatched(self):
        db.execute("INSERT INTO command_receipts(command_id,run_id,action,result_json,created_at)"
                   " VALUES('legacy','r1','a','{}','ts')")
        self.assertEqual("dispatched", runner.receipt_state("legacy"))
        self.assertTrue(runner.set_receipt_state("legacy", "acknowledged"))
        self.assertEqual("acknowledged", runner.receipt_state("legacy"))

    def test_schema_new_columns_and_duplicates_table(self):
        cols = {r["name"] for r in db.query("PRAGMA table_info(command_receipts)")}
        self.assertTrue({"state", "state_reason", "updated_at", "task_id", "attempt",
                         "attempt_id", "agent_id", "model", "external_op", "detail_json",
                         "checked_by", "checked_note", "checked_at"} <= cols)
        tabs = {r["name"] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("command_receipt_duplicates", tabs)
        db.init_db(self.tmp / "t.db")
        self.assertEqual(1, len(db.query(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='command_receipt_duplicates'")))


class TestDuplicateDetection(_Base):
    def test_repeated_claim_records_duplicates_without_changing_receipt(self):
        is_new1, r1 = self._claim("dup-1", "r1", "dispatch_chat")
        self.assertTrue(is_new1)
        self.assertEqual([], runner.receipt_duplicates("dup-1"))
        is_new2, r2 = self._claim("dup-1", "r1", "dispatch_chat")
        self.assertFalse(is_new2)
        self.assertEqual(r1, r2, "重复 claim 仍返回首次回执")
        dups = runner.receipt_duplicates("dup-1")
        self.assertEqual(1, len(dups))
        self.assertEqual("dup-1", dups[0]["command_id"])
        self.assertEqual("r1", dups[0]["run_id"])
        self.assertEqual("dispatch_chat", dups[0]["action"])
        self.assertTrue(dups[0]["detected_at"])
        self._claim("dup-1", "r1", "dispatch_chat")
        self.assertEqual(2, len(runner.receipt_duplicates("dup-1")))
        self.assertEqual([], runner.receipt_duplicates("other"))
        row = runner.receipt_get("dup-1")
        self.assertEqual(r1, row, "重复检测不得改写首次回执")
        self.assertEqual(1, len(db.query("SELECT * FROM command_receipts")))

    def test_replay_run_task_no_duplicate_side_effect(self):
        self._insert("r1", "t1", "running")
        calls = []

        async def chat(agent_id, message, tag):
            calls.append(agent_id)
            return {"success": True, "response": "answer"}

        tiers.set_context(chat_fn=chat)
        with mock.patch.object(settle_mod, "_verify_and_settle", new=self._pass_verify):
            asyncio.run(runner._run_task("r1", self._row("t1")))
            # simulate crash restart: status running attempts unchanged, same command_id
            row = self._row("t1")
            cmd = runner._command_id_for("r1", row)
            self.assertEqual("completed", runner.receipt_state(cmd))
            db.execute("UPDATE tasks SET status='running' WHERE task_id='t1'")
            asyncio.run(runner._run_task("r1", self._row("t1")))
        self.assertEqual(1, len(calls), "重复派发不得再次调用外部 chat")
        self.assertEqual(1, len(db.query("SELECT * FROM command_receipts")))
        self.assertEqual(1, len(runner.receipt_duplicates(cmd)))
        row = self._row("t1")
        self.assertEqual("failed", row["status"])
        self.assertIn("state=completed", row["error"])
        self.assertNotIn("needs_manual_check", row["error"])
        self.assertTrue(runner.receipt_succeeded(cmd))


class TestCrashUnknownReplay(_Base):
    def _run_with_chat(self, responses):
        self._insert("r1", "t1", "running")
        calls = []

        async def chat(agent_id, message, tag):
            calls.append(agent_id)
            r = responses[len(calls) - 1]
            if isinstance(r, BaseException):
                raise r
            return r

        tiers.set_context(chat_fn=chat)
        return calls

    def _replay_after_crash(self, prev_state):
        calls = self._run_with_chat([{"success": True, "response": "answer"}])
        with mock.patch.object(settle_mod, "_verify_and_settle", new=self._pass_verify):
            asyncio.run(runner._run_task("r1", self._row("t1")))
            row = self._row("t1")
            cmd = runner._command_id_for("r1", row)
            db.execute("UPDATE command_receipts SET state=? WHERE command_id=?", (prev_state, cmd))
            db.execute("UPDATE tasks SET status='running', error=NULL WHERE task_id='t1'")
            asyncio.run(runner._run_task("r1", self._row("t1")))
        return cmd, calls

    def test_replay_from_nonterminal_marks_unknown_not_success(self):
        for prev in ("command_created", "claimed", "dispatched", "acknowledged"):
            with self.subTest(prev=prev):
                self.setUp()
                cmd, calls = self._replay_after_crash(prev)
                self.assertEqual(1, len(calls), "重放不得再调外部 chat")
                self.assertEqual("unknown", runner.receipt_state(cmd))
                self.assertFalse(runner.receipt_succeeded(cmd))
                row = self._row("t1")
                self.assertEqual("failed", row["status"])
                self.assertTrue((row["error"] or "").startswith("needs_manual_check"))

    def test_replay_of_unknown_twice_stays_unknown(self):
        calls = self._run_with_chat([{"success": True, "response": "answer"}])
        with mock.patch.object(settle_mod, "_verify_and_settle", new=self._pass_verify):
            asyncio.run(runner._run_task("r1", self._row("t1")))
            row = self._row("t1")
            cmd = runner._command_id_for("r1", row)
            db.execute("UPDATE command_receipts SET state='unknown' WHERE command_id=?", (cmd,))
            for _ in range(2):
                db.execute("UPDATE tasks SET status='running' WHERE task_id='t1'")
                asyncio.run(runner._run_task("r1", self._row("t1")))
        self.assertEqual(1, len(calls))
        self.assertEqual("unknown", runner.receipt_state(cmd))
        self.assertFalse(runner.receipt_succeeded(cmd))
        self.assertEqual(2, len(runner.receipt_duplicates(cmd)))

    def test_replay_of_terminal_completed_not_promoted(self):
        calls = self._run_with_chat([{"success": True, "response": "answer"}])
        with mock.patch.object(settle_mod, "_verify_and_settle", new=self._pass_verify):
            asyncio.run(runner._run_task("r1", self._row("t1")))
            row = self._row("t1")
            cmd = runner._command_id_for("r1", row)
            self.assertEqual("completed", runner.receipt_state(cmd))
            db.execute("UPDATE tasks SET status='running' WHERE task_id='t1'")
            asyncio.run(runner._run_task("r1", self._row("t1")))
        self.assertEqual(1, len(calls))
        self.assertEqual("completed", runner.receipt_state(cmd))
        row = self._row("t1")
        self.assertIn("state=completed", row["error"])
        self.assertNotIn("needs_manual_check", row["error"])

    def test_replay_of_failed_keeps_failed(self):
        calls = self._run_with_chat([{"success": True, "response": "answer"}])
        with mock.patch.object(settle_mod, "_verify_and_settle", new=self._pass_verify):
            asyncio.run(runner._run_task("r1", self._row("t1")))
            row = self._row("t1")
            cmd = runner._command_id_for("r1", row)
            db.execute("UPDATE command_receipts SET state='failed' WHERE command_id=?", (cmd,))
            db.execute("UPDATE tasks SET status='running' WHERE task_id='t1'")
            asyncio.run(runner._run_task("r1", self._row("t1")))
        self.assertEqual(1, len(calls))
        self.assertEqual("failed", runner.receipt_state(cmd))
        self.assertIn("state=failed", self._row("t1")["error"])

    def test_exception_marks_receipt_unknown(self):
        self._insert("r1", "t1", "running")
        async def chat(agent_id, message, tag):
            raise RuntimeError("boom")
        tiers.set_context(chat_fn=chat)
        with mock.patch.object(tiers, "_schedule_exec_retry", return_value=False):
            asyncio.run(runner._run_task("r1", self._row("t1")))
        row = self._row("t1")
        cmd = runner._command_id_for("r1", row)
        self.assertEqual("unknown", runner.receipt_state(cmd))
        self.assertFalse(runner.receipt_succeeded(cmd))
        self.assertIn("boom", row["error"])

    def test_timeout_marks_receipt_unknown(self):
        self._insert("r1", "t1", "running")
        async def chat(agent_id, message, tag):
            raise asyncio.TimeoutError()
        tiers.set_context(chat_fn=chat)
        with mock.patch.object(tiers, "_schedule_exec_retry", return_value=False), \
             mock.patch.object(gate, "_exec_timeout_s", return_value=7):
            asyncio.run(runner._run_task("r1", self._row("t1")))
        row = self._row("t1")
        cmd = runner._command_id_for("r1", row)
        self.assertEqual("unknown", runner.receipt_state(cmd))
        self.assertFalse(runner.receipt_succeeded(cmd))
        self.assertIn("超时熔断", row["error"])


class TestManualCheck(_Base):
    def test_requires_by_and_note(self):
        self._claim()
        runner.set_receipt_state("cmd-1", "unknown")
        for by, note in (("", "n"), ("u", ""), ("   ", "n"), ("u", "   ")):
            with self.assertRaises(ValueError):
                runner.manual_check_receipt("cmd-1", "completed", by, note)
        self.assertEqual("unknown", runner.receipt_state("cmd-1"))

    def test_decision_validation_and_missing_row(self):
        self._claim()
        runner.set_receipt_state("cmd-1", "unknown")
        with self.assertRaises(ValueError):
            runner.manual_check_receipt("cmd-1", "dispatched", "u", "n")
        with self.assertRaises(KeyError):
            runner.manual_check_receipt("missing", "completed", "u", "n")

    def test_unknown_to_completed_with_evidence(self):
        self._claim()
        runner.set_receipt_state("cmd-1", "unknown")
        row = runner.manual_check_receipt("cmd-1", "completed", "alice", "checked log")
        self.assertEqual("completed", row["state"])
        self.assertEqual("alice", row["checked_by"])
        self.assertEqual("checked log", row["checked_note"])
        self.assertTrue(row["checked_at"])
        self.assertIn("manual_check", row["state_reason"])
        self.assertTrue(runner.receipt_succeeded("cmd-1"))

    def test_unknown_to_failed_not_success(self):
        self._claim()
        runner.set_receipt_state("cmd-1", "unknown")
        row = runner.manual_check_receipt("cmd-1", "failed", "bob", "not applied")
        self.assertEqual("failed", row["state"])
        self.assertFalse(runner.receipt_succeeded("cmd-1"))

    def test_terminal_immutable(self):
        self._claim()
        runner.set_receipt_state("cmd-1", "unknown")
        runner.manual_check_receipt("cmd-1", "completed", "a", "ok")
        with self.assertRaises(ValueError):
            runner.manual_check_receipt("cmd-1", "failed", "b", "no")
        self.assertEqual("completed", runner.receipt_state("cmd-1"))
        # same decision on terminal is idempotent (returns row)
        row = runner.manual_check_receipt("cmd-1", "completed", "a", "ok")
        self.assertEqual("completed", row["state"])

    def test_check_allowed_from_nonterminal(self):
        for st in ("dispatched", "acknowledged"):
            with self.subTest(st=st):
                self.setUp()
                cmd = "cmd-" + st
                self._claim(cmd)
                if st == "acknowledged":
                    runner.set_receipt_state(cmd, "dispatched")
                    runner.set_receipt_state(cmd, "acknowledged")
                row = runner.manual_check_receipt(cmd, "failed", "u", "n")
                self.assertEqual("failed", row["state"])


class TestRetryFreshCommandId(_Base):
    def test_selfheal_bumps_dispatch_seq_not_attempts(self):
        self._insert("r1", "t1", "running", agent="gone-agent", model_planned="m/one")
        row = self._row("t1")
        cmd0 = runner._command_id_for("r1", row)
        tiers._ctx["agent_ids_fn"] = lambda: {"codex", "pi"}
        self.addCleanup(tiers._ctx.pop, "agent_ids_fn", None)
        with mock.patch.object(tiers, "_agent_scores", return_value={"codex": {"score": 0.8}}), \
             mock.patch.object(tiers.db, "log_profile_event"):
            ok = tiers._schedule_exec_retry("r1", dict(row), "CLI 不存在", "agent gone",
                                            int(row["attempts"] or 0), "gone-agent", "m/one")
        self.assertTrue(ok)
        row2 = self._row("t1")
        self.assertEqual("pending", row2["status"])
        self.assertEqual("codex", row2["agent_id"])
        self.assertEqual(0, row2["attempts"] or 0)
        self.assertEqual(1, row2["dispatch_seq"])
        self.assertNotEqual(cmd0, runner._command_id_for("r1", row2))

    def test_model_fallback_bumps_dispatch_seq(self):
        self._insert("r1", "t1", "running", agent="pi", model_planned="bad/model")
        row = self._row("t1")
        cmd0 = runner._command_id_for("r1", row)
        with mock.patch.object(tiers, "_unhealthy_providers", return_value=set()), \
             mock.patch.object(tiers, "_catalog_snapshot", return_value=({"bad/model", "good/model"}, True)), \
             mock.patch("tiercfg.parse_tiers", return_value={"t1": ["good/model"], "t2": ["bad/model", "good/model"]}), \
             mock.patch.object(tiers.db, "log_profile_event"):
            ok = tiers._schedule_exec_retry("r1", dict(row), "unknown model: bad/model",
                                            "executor_claimed_failure", tiers.MAX_AUTO_RETRY,
                                            "pi", "bad/model", kind="nonempty")
        self.assertTrue(ok)
        row2 = self._row("t1")
        self.assertEqual("pending", row2["status"])
        self.assertEqual("good/model", row2["model_planned"])
        self.assertEqual(1, row2["dispatch_seq"])
        self.assertNotEqual(cmd0, runner._command_id_for("r1", row2))

    def test_escalate_increments_attempts_and_fresh_command_id(self):
        self._insert("r1", "t1", "running")
        calls = []

        async def chat(agent_id, message, tag):
            calls.append(agent_id)
            if len(calls) == 1:
                return {"success": True, "response": "   "}
            return {"success": True, "response": "real answer"}

        tiers.set_context(chat_fn=chat)
        tiers._ctx["agent_ids_fn"] = lambda: {"claude-code", "codex"}
        self.addCleanup(tiers._ctx.pop, "agent_ids_fn", None)
        with mock.patch.object(tiers, "_agent_scores", return_value={}), \
             mock.patch.object(tiers.db, "log_profile_event"):
            row0 = self._row("t1")
            cmd0 = runner._command_id_for("r1", row0)
            asyncio.run(runner._run_task("r1", row0))
            row1 = self._row("t1")
            self.assertEqual("pending", row1["status"])
            self.assertEqual(1, row1["attempts"])
            cmd1 = runner._command_id_for("r1", row1)
            self.assertNotEqual(cmd0, cmd1)
            asyncio.run(runner._run_task("r1", row1))
        row2 = self._row("t1")
        self.assertEqual("success", row2["status"])
        self.assertEqual(2, len(calls))
        self.assertEqual("failed", runner.receipt_state(cmd0))
        self.assertEqual("completed", runner.receipt_state(cmd1))
        self.assertTrue(runner.receipt_succeeded(cmd1))


class TestReceiptRoutes(_Base):
    def _client(self):
        app = FastAPI()
        app.include_router(tasks.router)
        return TestClient(app)

    def test_list_and_filter(self):
        runner.claim_command("task-dispatch:r1:t1:0:-:0", "r1", "dispatch_chat")
        runner.claim_command("task-dispatch:r1:t1:0:-:0", "r1", "dispatch_chat")
        runner.claim_command("task-dispatch:r1:t2:0:-:0", "r2", "dispatch_chat")
        runner.set_receipt_state("task-dispatch:r1:t1:0:-:0", "dispatched")
        runner.set_receipt_state("task-dispatch:r1:t1:0:-:0", "acknowledged")
        runner.set_receipt_state("task-dispatch:r1:t1:0:-:0", "unknown")
        c = self._client()
        r = c.get("/api/tasks/r1/receipts")
        self.assertEqual(200, r.status_code)
        data = r.json()
        self.assertEqual("r1", data["run_id"])
        self.assertEqual(1, len(data["receipts"]))
        rc = data["receipts"][0]
        self.assertEqual("unknown", rc["state"])
        self.assertEqual(1, rc["duplicates"])
        r = c.get("/api/tasks/r1/receipts?state=unknown")
        self.assertEqual(1, len(r.json()["receipts"]))
        r = c.get("/api/tasks/r1/receipts?state=completed")
        self.assertEqual(0, len(r.json()["receipts"]))
        r = c.get("/api/tasks/r1/receipts?state=bogus")
        self.assertEqual(400, r.status_code)

    def test_manual_check_route(self):
        cmd = "task-dispatch:r1:t1:0:-:0"
        runner.claim_command(cmd, "r1", "dispatch_chat")
        runner.set_receipt_state(cmd, "unknown")
        c = self._client()
        # missing command
        r = c.post("/api/tasks/r1/receipts/manual-check",
                   json={"command_id": "nope", "decision": "completed", "by": "u", "note": "n"})
        self.assertEqual(404, r.status_code)
        # wrong run_id
        r = c.post("/api/tasks/r2/receipts/manual-check",
                   json={"command_id": cmd, "decision": "completed", "by": "u", "note": "n"})
        self.assertEqual(404, r.status_code)
        # bad decision
        r = c.post("/api/tasks/r1/receipts/manual-check",
                   json={"command_id": cmd, "decision": "dispatched", "by": "u", "note": "n"})
        self.assertEqual(400, r.status_code)
        # empty by / note
        for by, note in ((" ", "n"), ("u", "  ")):
            r = c.post("/api/tasks/r1/receipts/manual-check",
                       json={"command_id": cmd, "decision": "completed", "by": by, "note": note})
            self.assertEqual(400, r.status_code)
        # success
        r = c.post("/api/tasks/r1/receipts/manual-check",
                   json={"command_id": cmd, "decision": "completed", "by": "alice", "note": "checked"})
        self.assertEqual(200, r.status_code)
        body = r.json()
        self.assertEqual("checked", body["status"])
        self.assertTrue(body["succeeded"])
        self.assertEqual("completed", body["receipt"]["state"])
        # terminal change -> 409
        r = c.post("/api/tasks/r1/receipts/manual-check",
                   json={"command_id": cmd, "decision": "failed", "by": "bob", "note": "no"})
        self.assertEqual(409, r.status_code)


if __name__ == "__main__":
    unittest.main()
