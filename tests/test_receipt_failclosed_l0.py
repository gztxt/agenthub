#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：幂等回执 fail-closed（T-11A）。

守四条：
1. busy/locked 注水失败：短重试（50/100/200ms）内恢复 ⇒ 仍 True 派发；
2. busy 持续：重试耗尽 ⇒ (False, degraded=True + 原因)，不派发；
3. 非 busy 故障（表不存在等）：不重试、不 fail-open ⇒ (False, degraded)；
4. 调用方 `_run_task` 据 degraded 跳过 chat_fn、任务 failed+needs_manual_check；
   已存在回执语义不变（重放 False + 首次回执、无 degraded）。
不真起进程/不联网：临时 db + 假 chat_fn + 假 sleep 记录间隔。
"""
import asyncio
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db               # noqa: E402
import tasks            # noqa: E402
import tasks_dispatch as dispatch_mod  # noqa: E402  拆分阶段5 patch 点
import tasks_runner as runner  # noqa: E402
import tasks_tiers as tiers    # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0receiptfc-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved
        tiers._ctx.pop("chat_fn", None)

    def _insert(self, run_id, tid, status="pending"):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,'[]',?,?,?)",
            (run_id, tid, run_id, "g", "do " + tid, "claude", status, now, now))

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]


class TestBusyRetry(_Base):
    def test_busy_twice_then_success_dispatches_with_delays(self):
        real_execute = runner.db.execute
        calls = {"n": 0}
        sleeps = []

        def flaky(sql, params=()):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise sqlite3.OperationalError("database is locked")
            return real_execute(sql, params)

        with mock.patch.object(runner.db, "execute", new=flaky), \
             mock.patch.object(runner.time, "sleep", new=lambda s: sleeps.append(s)):
            is_new, receipt = runner.claim_command("cmd-busy", "r1", "dispatch_chat")
        self.assertTrue(is_new, "busy 短重试内恢复 ⇒ 仍应首次派发")
        self.assertEqual([0.05, 0.10], sleeps)
        self.assertEqual(3, calls["n"])
        self.assertFalse(receipt.get("degraded"), "成功回执不得带 degraded")
        self.assertEqual(1, len(db.query("SELECT * FROM command_receipts")))

    def test_busy_exhausted_fail_closed(self):
        self.assertEqual((0.05, 0.10, 0.20),
                         tuple(runner.RECEIPT_BUSY_RETRY_DELAYS_S))
        calls = {"n": 0}
        sleeps = []

        def always_busy(sql, params=()):
            calls["n"] += 1
            raise sqlite3.OperationalError("database table is locked")

        with mock.patch.object(runner.db, "execute", new=always_busy), \
             mock.patch.object(runner.time, "sleep", new=lambda s: sleeps.append(s)):
            is_new, receipt = runner.claim_command("cmd-busy2", "r1", "dispatch_chat")
        self.assertFalse(is_new, "busy 重试耗尽必须 fail-closed，不许派发")
        self.assertTrue(receipt.get("degraded"))
        self.assertIn("locked", receipt.get("error") or "")
        self.assertIn("locked", receipt.get("reason") or "")
        self.assertEqual([0.05, 0.10, 0.20], sleeps, "重试间隔须 50/100/200ms")
        self.assertEqual(4, calls["n"], "初次 + 3 次重试共 4 次写库尝试")

    def test_non_busy_fault_no_retry_fail_closed(self):
        calls = {"n": 0}

        def no_table(sql, params=()):
            calls["n"] += 1
            raise sqlite3.OperationalError("no such table: command_receipts")

        with mock.patch.object(runner.db, "execute", new=no_table), \
             mock.patch.object(runner.time, "sleep",
                               new=lambda s: self.fail("非 busy 不得重试 sleep")):
            is_new, receipt = runner.claim_command("cmd-fault", "r1", "dispatch_chat")
        self.assertFalse(is_new, "回执面故障不得 fail-open 照旧派发")
        self.assertTrue(receipt.get("degraded"))
        self.assertIn("no such table", receipt.get("error") or "")
        self.assertEqual(1, calls["n"], "非 busy 故障只试一次")

    def test_generic_fault_fail_closed(self):
        def disk_full(sql, params=()):
            raise RuntimeError("disk full")

        with mock.patch.object(runner.db, "execute", new=disk_full):
            is_new, receipt = runner.claim_command("cmd-full", "r1", "dispatch_chat")
        self.assertFalse(is_new)
        self.assertTrue(receipt.get("degraded"))
        self.assertIn("disk full", receipt.get("error") or "")


class TestReplayUnchanged(_Base):
    def test_existing_receipt_still_replay_without_degraded(self):
        ok1, r1 = runner.claim_command("cmd-A", "r1", "dispatch_chat")
        ok2, r2 = runner.claim_command("cmd-A", "r1", "dispatch_chat")
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertEqual(r1, r2, "重放仍返回首次回执（逐字一致）")
        self.assertFalse(r2.get("degraded"), "正常重放不是 degraded")


class TestCallerSkipsDispatch(_Base):
    def test_degraded_receipt_never_calls_chat_and_fails_manual_check(self):
        self._insert("r1", "t1")
        counter = {"n": 0}

        async def chat(agent_id, message, tag):
            counter["n"] += 1
            return {"success": True, "response": "done"}

        tiers.set_context(chat_fn=chat)

        def resolve(run_id, row, attempts_done):
            return (row["agent_id"], None)

        # 注水故障面：删回执表 ⇒ claim 走非 busy OperationalError fail-closed
        db.execute("DROP TABLE command_receipts")
        with mock.patch.object(tiers, "TASK_RETRIEVAL", False), \
             mock.patch.object(tiers, "TASK_SKILL_INJECT", False), \
             mock.patch.object(dispatch_mod, "_resolve_exec_target", new=resolve):
            asyncio.run(runner._run_task("r1", self._row("t1")))
        self.assertEqual(0, counter["n"], "degraded 时绝不派发外部动作")
        row = self._row("t1")
        self.assertEqual("failed", row["status"],
                         "调用方按既有语义置 failed，不发明新状态")
        self.assertTrue((row["error"] or "").startswith("needs_manual_check"),
                        "error 须带 needs_manual_check 标记: %r" % row["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
