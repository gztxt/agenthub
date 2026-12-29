#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T2-02 Task Attempt 明细（task_attempts 表 + 派发接线）。

【这条判据治什么】
`tasks.attempts` 只是聚合计数列，答不出「第几次派发、用了谁/哪个模型、
prompt 指纹、验收结论、失败原因」。本文件钉四件事：

1. DB 迁移幂等：`tasks.ensure_schema()` 重复执行不报错；旧表缺列能补齐且
   保留既有行；表不存在时 `_attempt_start` 返回 None 不把派发带崩；
2. 查询语义：一次派发插一行、结算只 UPDATE 不删；attempt_id 按
   `run:task:seq` 递增、历史保留；超长文本截断、`cost` 保持 NULL；
3. 派发接线：真实 `_run_task` 走成功/重试/自述失败/等待态各写对应行；
   回执命中（不派发）不写 attempt；
4. 旧数据兼容：`tasks.attempts` 列在 `task_stats` 的聚合口径不回归。

分层口径：临时 db + 假 chat_fn + 打桩 chain_judge / verifier（零网络）。
"""
import asyncio
import hashlib
import json
import pathlib
import re
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import chain_judge             # noqa: E402
import db                      # noqa: E402
import tasks                   # noqa: E402
import tasks_tiers as tiers    # noqa: E402
import tasks_dispatch as dispatch_mod  # noqa: E402  拆分阶段5 patch 点
import tasks_runner as runner  # noqa: E402
import verifier                # noqa: E402

_COMPLETED = {"ok": True, "label": "completed", "evidence": "real answer",
              "ms": 5, "model": "stub", "why": "", "skipped": False}
_FAIL_VERDICT = {"status": "fail", "kind": "nonempty",
                 "gaps": [{"id": "empty_output", "detail": "stub empty"}],
                 "repairable": True, "detail": "stub fail",
                 "reviewer_same_model": False}

_EXPECTED_COLUMNS = {
    "attempt_id", "run_id", "task_id", "agent_id", "model", "prompt_hash",
    "started_at", "finished_at", "status", "execution_result",
    "verification_result", "tokens", "cost", "artifact_refs", "error",
    "retry_reason", "external_run_id",
}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0att-"))
        self._saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        self._saved = {
            "max_conc": tiers.MAX_CONCURRENCY,
            "loop_sleep": tiers.LOOP_SLEEP_S,
            "max_retry": tiers.MAX_AUTO_RETRY,
            "retrieval": tiers.TASK_RETRIEVAL,
            "skill_inject": tiers.TASK_SKILL_INJECT,
            "start_runner": runner._start_runner,
            "resolve": dispatch_mod._resolve_exec_target,
            "schedule": tiers._schedule_exec_retry,
            "cls": chain_judge.classify_output,
            "shadow": chain_judge.SHADOW,
            "verify": verifier.verify,
        }
        tiers.MAX_CONCURRENCY = 1
        tiers.LOOP_SLEEP_S = 0.01
        tiers.MAX_AUTO_RETRY = 1
        tiers.TASK_RETRIEVAL = False
        tiers.TASK_SKILL_INJECT = False
        runner._start_runner = lambda rid: None
        dispatch_mod._resolve_exec_target = (
            lambda run_id, row, attempts_done: (row.get("agent_id") or "claude",
                                                "stub-model"))
        chain_judge.classify_output = lambda task, out, **kw: dict(_COMPLETED)
        chain_judge.SHADOW = False
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved_conn
        tiers.MAX_CONCURRENCY = self._saved["max_conc"]
        tiers.LOOP_SLEEP_S = self._saved["loop_sleep"]
        tiers.MAX_AUTO_RETRY = self._saved["max_retry"]
        tiers.TASK_RETRIEVAL = self._saved["retrieval"]
        tiers.TASK_SKILL_INJECT = self._saved["skill_inject"]
        runner._start_runner = self._saved["start_runner"]
        dispatch_mod._resolve_exec_target = self._saved["resolve"]
        tiers._schedule_exec_retry = self._saved["schedule"]
        chain_judge.classify_output = self._saved["cls"]
        chain_judge.SHADOW = self._saved["shadow"]
        verifier.verify = self._saved["verify"]
        tiers._ctx.pop("chat_fn", None)  # set_context(None) 是 no-op，直接清 ctx

    def _insert(self, run_id, tid, status="pending", attempts=0):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "attempts,verify_kind,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,'nonempty',?,?)",
            (run_id, tid, run_id, "g", "do " + tid, "claude",
             tasks.json.dumps([]), status, attempts, now, now))

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def _attempts(self, run_id, tid):
        return db.query(
            "SELECT * FROM task_attempts WHERE run_id=? AND task_id=?"
            " ORDER BY attempt_id", (run_id, tid))

    def _set_chat(self, result):
        async def chat(agent_id, message, trace_id=None):
            return dict(result)
        tasks.set_context(chat_fn=chat)

    def _run_once(self, tid):
        row = self._row(tid)
        asyncio.run(tasks._run_task(row["run_id"], row))


class TestSchemaMigration(_Base):
    def test_ensure_schema_idempotent_and_columns_complete(self):
        tasks.ensure_schema()
        tasks.ensure_schema()  # 重复执行不报错
        cols = {r["name"] for r in db.query("PRAGMA table_info(task_attempts)")}
        self.assertTrue(_EXPECTED_COLUMNS.issubset(cols),
                        "缺列: %s" % sorted(_EXPECTED_COLUMNS - cols))
        idx = db.query("SELECT name FROM sqlite_master WHERE type='index'"
                       " AND name='idx_task_attempts_task'")
        self.assertEqual(1, len(idx), "索引必须存在")
        # 已有数据不被重复 ensure_schema 清掉
        aid = runner._attempt_start("r1", {"task_id": "t1"}, "claude", "m1", "p")
        self.assertEqual("r1:t1:1", aid)
        tasks.ensure_schema()
        rows = self._attempts("r1", "t1")
        self.assertEqual(1, len(rows))
        self.assertEqual(aid, rows[0]["attempt_id"])

    def test_add_missing_columns_on_legacy_table_keeps_rows(self):
        db.execute("DROP TABLE task_attempts")
        db.execute("CREATE TABLE task_attempts (attempt_id TEXT PRIMARY KEY,"
                   " run_id TEXT, task_id TEXT)")
        db.execute("INSERT INTO task_attempts(attempt_id,run_id,task_id)"
                   " VALUES('legacy:1','r0','t0')")
        tasks.ensure_schema()
        cols = {r["name"] for r in db.query("PRAGMA table_info(task_attempts)")}
        self.assertTrue(_EXPECTED_COLUMNS.issubset(cols),
                        "旧表补列不全: %s" % sorted(_EXPECTED_COLUMNS - cols))
        rows = self._attempts("r0", "t0")
        self.assertEqual(1, len(rows), "旧行必须保留")
        self.assertEqual("legacy:1", rows[0]["attempt_id"])
        self.assertIsNone(rows[0]["status"])
        tasks.ensure_schema()  # 补列后再执行一次不报错

    def test_missing_table_does_not_break_dispatch(self):
        db.execute("DROP TABLE task_attempts")
        row = {"task_id": "t1"}
        self.assertIsNone(runner._attempt_start("r1", row, "claude", "m1", "p"))
        runner._attempt_finish(None, "success", tokens=1)  # no-op，不抛
        runner._attempt_finish("not-exist", "success")      # 不抛


class TestAttemptHelpers(_Base):
    def test_start_then_finish_roundtrip(self):
        aid = runner._attempt_start("r1", {"task_id": "t1"}, "claude", "m1", "prompt-1")
        self.assertEqual("r1:t1:1", aid)
        r = self._attempts("r1", "t1")[0]
        self.assertEqual("running", r["status"])
        self.assertEqual("claude", r["agent_id"])
        self.assertEqual("m1", r["model"])
        self.assertEqual(hashlib.sha256(b"prompt-1").hexdigest(), r["prompt_hash"])
        self.assertEqual(64, len(r["prompt_hash"]))
        self.assertTrue(r["started_at"])
        self.assertIsNone(r["finished_at"])
        self.assertIsNone(r["cost"])
        runner._attempt_finish(aid, "success", execution_result="{}",
                               verification_result="pass", tokens=42,
                               artifact_refs='["/x"]')
        r = self._attempts("r1", "t1")[0]
        self.assertEqual("success", r["status"])
        self.assertEqual("pass", r["verification_result"])
        self.assertEqual(42, r["tokens"])
        self.assertEqual('["/x"]', r["artifact_refs"])
        self.assertTrue(r["finished_at"])
        self.assertIsNone(r["cost"], "cost 留 NULL 由成本回填侧补")

    def test_seq_increments_and_history_preserved(self):
        aid1 = runner._attempt_start("r2", {"task_id": "t1"}, "claude", "m1", "p")
        aid2 = runner._attempt_start("r2", {"task_id": "t1"}, "claude", "m1", "p")
        self.assertEqual(["r2:t1:1", "r2:t1:2"], [aid1, aid2])
        self.assertEqual(2, len(self._attempts("r2", "t1")))
        runner._attempt_finish(aid1, "retry", retry_reason="verify_and_settle:auto_retry",
                               error="e", verification_result="g", tokens=7)
        rows = self._attempts("r2", "t1")
        self.assertEqual(2, len(rows), "结算只 UPDATE 不删历史")
        self.assertEqual("retry", rows[0]["status"])
        self.assertEqual("verify_and_settle:auto_retry", rows[0]["retry_reason"])
        self.assertEqual("running", rows[1]["status"], "第二条不受影响")

    def test_finish_clips_long_fields(self):
        aid = runner._attempt_start("r3", {"task_id": "t1"}, "claude", "m1", "p")
        runner._attempt_finish(aid, "failed", execution_result="x" * 25000,
                               verification_result="y" * 3000,
                               error="z" * 800, retry_reason="w" * 300,
                               artifact_refs="a" * 3000, tokens=3)
        r = self._attempts("r3", "t1")[0]
        self.assertEqual(20000, len(r["execution_result"]))
        self.assertEqual(2000, len(r["verification_result"]))
        self.assertEqual(500, len(r["error"]))
        self.assertEqual(200, len(r["retry_reason"]))
        self.assertEqual(2000, len(r["artifact_refs"]))
        self.assertEqual(3, r["tokens"])

    def test_exec_summary_and_refs(self):
        summary = json.loads(runner._attempt_exec_summary(
            {"success": True, "response": "r" * 3000, "model": "m",
             "usage": {"total_tokens": 5}}))
        self.assertTrue(summary["success"])
        self.assertEqual(2000, len(summary["response"]))
        self.assertEqual("m", summary["model"])
        self.assertEqual({"total_tokens": 5}, summary["usage"])
        empty = json.loads(runner._attempt_exec_summary(
            {"success": False, "error": "e" * 900, "response": None}))
        self.assertEqual(500, len(empty["error"]))
        self.assertEqual("", empty["response"])
        self.assertEqual('["/x"]', runner._attempt_refs({"ok": True, "target": "/x"}))
        self.assertIsNone(runner._attempt_refs({"ok": False, "target": "/x"}))
        self.assertIsNone(runner._attempt_refs(None))

    def test_external_run_id_written_and_clipped(self):
        aid = runner._attempt_start("r8", {"task_id": "t1"}, "claude", "m1", "p")
        runner._attempt_finish(aid, "success", external_run_id="resp-123")
        self.assertEqual("resp-123", self._attempts("r8", "t1")[0]["external_run_id"])
        # 再次结算不带 external_run_id 时不覆盖已写值
        runner._attempt_finish(aid, "success", external_run_id=None)
        self.assertEqual("resp-123", self._attempts("r8", "t1")[0]["external_run_id"])
        aid2 = runner._attempt_start("r8", {"task_id": "t2"}, "claude", "m1", "p")
        runner._attempt_finish(aid2, "success", external_run_id="x" * 300)
        self.assertEqual(200, len(self._attempts("r8", "t2")[0]["external_run_id"]))

    def test_external_run_id_helper(self):
        self.assertEqual("ext", runner._external_run_id({"external_run_id": "ext"}))
        self.assertEqual("run", runner._external_run_id({"run_id": "run"}))
        self.assertEqual("resp", runner._external_run_id(
            {"external_run_id": "resp", "run_id": "run"}))
        self.assertIsNone(runner._external_run_id({}))
        self.assertIsNone(runner._external_run_id(None))
        self.assertEqual(200, len(runner._external_run_id({"run_id": "r" * 300})))


class TestRunTaskWritesAttempt(_Base):
    def test_success_writes_single_attempt(self):
        self._insert("r1", "t1")
        self._set_chat({"success": True, "response": "real answer " * 10,
                        "model": "stub-model", "external_run_id": "chatcmpl-abc"})
        self._run_once("t1")
        row = self._row("t1")
        self.assertEqual("success", row["status"])
        rows = self._attempts("r1", "t1")
        self.assertEqual(1, len(rows))
        a = rows[0]
        self.assertEqual("r1:t1:1", a["attempt_id"])
        self.assertEqual("success", a["status"])
        self.assertEqual("claude", a["agent_id"])
        self.assertEqual("stub-model", a["model"])
        self.assertEqual("chatcmpl-abc", a["external_run_id"])
        self.assertEqual("pass", a["verification_result"])
        self.assertIsNotNone(a["finished_at"])
        self.assertGreater(a["tokens"], 0)
        self.assertIsNone(a["cost"])
        self.assertIsNone(a["retry_reason"])
        self.assertRegex(a["prompt_hash"] or "", re.compile(r"^[0-9a-f]{64}$"))
        ex = json.loads(a["execution_result"])
        self.assertTrue(ex["success"])
        self.assertIn("real answer", ex["response"])
        self.assertEqual("stub-model", ex["model"])
        self.assertEqual("chatcmpl-abc", ex["external_run_id"])

    def test_auto_retry_then_fail_keeps_two_attempt_rows(self):
        verifier.verify = lambda kind, **kw: dict(_FAIL_VERDICT)
        self._insert("r2", "t1")
        self._set_chat({"success": True, "response": "some output"})
        self._run_once("t1")
        row = self._row("t1")
        self.assertEqual("pending", row["status"], "可修复失败应排自动重试")
        self.assertEqual(1, row["attempts"], "tasks.attempts 聚合列照旧递增")
        rows = self._attempts("r2", "t1")
        self.assertEqual(1, len(rows))
        self.assertEqual("retry", rows[0]["status"])
        self.assertEqual("verify_and_settle:auto_retry", rows[0]["retry_reason"])
        self.assertIn("empty_output", rows[0]["verification_result"])
        self.assertIn("empty_output", rows[0]["error"])

        # 第二次派发：attempts_done=1 ⇒ 不再自动重试，终态 failed；历史行保留
        self._run_once("t1")
        row = self._row("t1")
        self.assertEqual("failed", row["status"])
        self.assertEqual(1, row["attempts"])
        rows = self._attempts("r2", "t1")
        self.assertEqual(2, len(rows))
        self.assertEqual(["r2:t1:1", "r2:t1:2"], [r["attempt_id"] for r in rows])
        self.assertEqual("retry", rows[0]["status"], "第一次的记录不得被覆盖")
        self.assertEqual("failed", rows[1]["status"])
        self.assertIsNone(rows[1]["retry_reason"])

    def test_self_reported_failure_writes_failed_attempt(self):
        tiers._schedule_exec_retry = lambda *a, **k: False
        self._insert("r3", "t1")
        self._set_chat({"success": False, "response": "", "error": "boom"})
        self._run_once("t1")
        self.assertEqual("failed", self._row("t1")["status"])
        rows = self._attempts("r3", "t1")
        self.assertEqual(1, len(rows))
        a = rows[0]
        self.assertEqual("failed", a["status"])
        self.assertEqual("boom", a["error"])
        self.assertIn("executor_claimed_failure", a["verification_result"])
        self.assertIsNone(a["retry_reason"])

    def test_self_reported_failure_retry_marks_retry_reason(self):
        tiers._schedule_exec_retry = lambda *a, **k: True
        self._insert("r4", "t1")
        self._set_chat({"success": False, "response": "", "error": "429"})
        self._run_once("t1")
        rows = self._attempts("r4", "t1")
        self.assertEqual(1, len(rows))
        self.assertEqual("retry", rows[0]["status"])
        self.assertEqual("settle_self_failure", rows[0]["retry_reason"])
        self.assertEqual("429", rows[0]["error"])

    def test_parked_writes_waiting_status(self):
        self._insert("r5", "t1")
        self._set_chat({"success": True, "response": "need input",
                        "waiting": "waiting_input"})
        self._run_once("t1")
        self.assertEqual("waiting_input", self._row("t1")["status"])
        rows = self._attempts("r5", "t1")
        self.assertEqual(1, len(rows))
        self.assertEqual("waiting_input", rows[0]["status"])

    def test_receipt_hit_creates_no_attempt(self):
        self._insert("r6", "t1")
        calls = []

        async def chat(agent_id, message, trace_id=None):
            calls.append(agent_id)
            return {"success": True, "response": "real answer " * 10}
        tasks.set_context(chat_fn=chat)
        self._run_once("t1")
        self.assertEqual(1, len(self._attempts("r6", "t1")))
        self.assertEqual(1, len(calls))
        # 模拟重启恢复：任务被置回 running、attempts 仍 0 ⇒ 同 command 回执命中
        db.execute("UPDATE tasks SET status='running',attempts=0 WHERE run_id='r6'"
                   " AND task_id='t1'")
        self._run_once("t1")
        self.assertEqual(1, len(calls), "回执命中不得再次派发")
        self.assertEqual("failed", self._row("t1")["status"])
        rows = self._attempts("r6", "t1")
        self.assertEqual(1, len(rows), "不派发就不写 attempt")

    def test_no_chat_fn_creates_no_attempt(self):
        self._insert("r7", "t1")
        tiers._ctx.pop("chat_fn", None)
        self._run_once("t1")
        self.assertEqual("failed", self._row("t1")["status"])
        self.assertEqual(0, len(self._attempts("r7", "t1")))


class TestLegacyAttemptsColumnCompat(_Base):
    def test_task_stats_attempts_aggregate_unchanged(self):
        self._insert("r1", "t1", status="success", attempts=0)
        self._insert("r1", "t2", status="success", attempts=0)
        self._insert("r1", "t3", status="failed", attempts=1)
        self._insert("r1", "t4", status="success", attempts=2)
        # 写明细行不得影响 attempts 列聚合
        runner._attempt_start("r1", {"task_id": "t3"}, "claude", "m1", "p")
        runner._attempt_start("r1", {"task_id": "t4"}, "claude", "m1", "p")
        out = asyncio.run(tasks.task_stats(days=0, top=5))
        s = out["summary"]
        self.assertEqual(4, s["tasks"])
        self.assertEqual(3, s["success"])
        self.assertEqual(1, s["failed"])
        self.assertEqual(2, s["retried"], "attempts>0 的任务数按聚合列算")
        combos = {c["agent_id"]: c for c in out["combos"]}
        self.assertEqual(2, combos["claude"]["retried"])
        # 旧数据无明细行也不报错：按 (run_id, task_id) 查为空
        self.assertEqual(0, len(self._attempts("r1", "t1")))


if __name__ == "__main__":
    unittest.main()
