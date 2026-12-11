#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-07 任务状态机中心化（转移表 + 统一写入口，shadow 优先）。

钉四件事：
1. 现网主干转移（grep 全部 `SET status=` 写点反推的清单）逐条在 TRANSITIONS 内；
2. 终态无出边；两条运维复活（failed→pending=retry_run、blocked→pending=自愈）
   **故意不在表内**（声明在 tasks_tiers.TRANSITIONS 头注），负向钉死防后人误加；
3. transition_ok/explain 纯函数正反例（含未知态）；
4. set_task_status：shadow 非法不抛但留痕（warning + status_mismatch 事件）、
   enforce 非法抛 ValueError 且不落库、合法转移逐字等价执行。

分层口径（同 tests/test_task_statemachine.py）：临时 db，不起服务、不连网、零 SKIP。
"""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import cronjobs        # noqa: E402
import db              # noqa: E402
import execsem         # noqa: E402
import tasks           # noqa: E402
import tasks_tiers as tiers      # noqa: E402
import tasks_runner as runner    # noqa: E402

#: grep 全仓 status 写点反推的主干转移（2026-12-11 登记，见 tiers 头注）。
MAIN_TRUNK = [
    ("pending", "running"), ("pending", "blocked"), ("pending", "failed"),
    ("pending", "paused"), ("pending", "cancelled"),
    ("running", "verifying"), ("running", "pending"), ("running", "failed"),
    ("running", "waiting_input"), ("running", "waiting_approval"),
    ("running", "paused"), ("running", "cancelled"),
    ("verifying", "success"), ("verifying", "submitted"),
    ("verifying", "failed"), ("verifying", "pending"), ("verifying", "cancelled"),
    ("submitted", "success"), ("submitted", "failed"), ("submitted", "cancelled"),
    ("waiting_input", "pending"), ("waiting_input", "failed"),
    ("waiting_input", "cancelled"), ("waiting_input", "paused"),
    ("waiting_approval", "pending"), ("waiting_approval", "failed"),
    ("waiting_approval", "cancelled"), ("waiting_approval", "paused"),
    ("paused", "pending"), ("paused", "failed"), ("paused", "cancelled"),
]

#: 运维复活例外：不在 TRANSITIONS 内，走声明过的直写路径。
REVIVE_EXCEPTIONS = [("failed", "pending"), ("blocked", "pending")]


class TestTransitionTable(unittest.TestCase):
    def test_every_status_has_key(self):
        self.assertEqual(set(tiers.TASK_STATUSES), set(tiers.TRANSITIONS))

    def test_main_trunk_all_legal(self):
        for frm, to in MAIN_TRUNK:
            self.assertTrue(tiers.transition_ok(frm, to),
                            "%s→%s 应在转移表内" % (frm, to))
            self.assertIn("合法", tiers.explain(frm, to))

    def test_terminal_no_out_edges(self):
        for term in tiers.TERMINAL_STATUSES:
            self.assertEqual(frozenset(), tiers.TRANSITIONS[term], term)
            for to in tiers.TASK_STATUSES:
                self.assertFalse(tiers.transition_ok(term, to), "%s→%s" % (term, to))

    def test_revive_exceptions_not_in_table(self):
        for frm, to in REVIVE_EXCEPTIONS:
            self.assertFalse(tiers.transition_ok(frm, to),
                             "%s→%s 是声明的复活例外，不许进表" % (frm, to))
            self.assertIn("终态", tiers.explain(frm, to))

    def test_parked_only_pending_terminal_or_paused(self):
        for parked in tiers.PARKED_STATUSES:
            legal = tiers.TRANSITIONS[parked]
            self.assertLessEqual(legal, set(tiers.TERMINAL_STATUSES) | {"pending", "paused"})


class TestPureFunctions(unittest.TestCase):
    def test_positive_examples(self):
        self.assertTrue(tiers.transition_ok("pending", "running"))
        self.assertTrue(tiers.transition_ok("verifying", "submitted"))
        self.assertTrue(tiers.transition_ok("waiting_input", "pending"))

    def test_negative_examples(self):
        self.assertFalse(tiers.transition_ok("pending", "success"))
        self.assertFalse(tiers.transition_ok("running", "success"))
        self.assertFalse(tiers.transition_ok("pending", "pending"))  # 无自环

    def test_unknown_states(self):
        self.assertFalse(tiers.transition_ok("nope", "running"))
        self.assertFalse(tiers.transition_ok("pending", "nope"))
        self.assertFalse(tiers.transition_ok(None, "running"))
        self.assertIn("未知状态", tiers.explain("nope", "running"))
        self.assertIn("不是合法状态", tiers.explain("pending", "nope"))

    def test_explain_illegal_lists_legal_destinations(self):
        msg = tiers.explain("pending", "success")
        for legal in ("running", "blocked", "cancelled"):
            self.assertIn(legal, msg)


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0tasksm-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved

    def _insert(self, run_id="run1", tid="t1", status="pending"):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?, ?,?,?)",
            (run_id, tid, run_id, "g", "do it", "claude", "[]", status, now, now))

    def _row(self, tid="t1"):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]


class TestSetTaskStatus(_Base):
    def test_shadow_illegal_no_raise_but_trace(self):
        self._insert(status="pending")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TASK_SM_ENFORCE", None)
            with self.assertLogs("tasks_runner", level="WARNING") as logs:
                n = runner.set_task_status("run1", "t1", "success", why="test-shadow",
                                           sets=[("error=?", ("boom",))])
        self.assertEqual(1, n)
        row = self._row()
        self.assertEqual("success", row["status"])   # shadow 不拦截：照常落库
        self.assertEqual("boom", row["error"])
        self.assertTrue(any("[task_sm]" in m for m in logs.output))
        ev = db.query("SELECT source,status FROM profile_events"
                      " WHERE source='task_exec' AND status='status_mismatch'")
        self.assertEqual(1, len(ev))
        # execsem 已登记 ⇒ 归类 degraded 且 mapped
        self.assertEqual(("degraded", True),
                         execsem.canonical_outcome("task_exec", "status_mismatch"))

    def test_enforce_illegal_raises_and_no_write(self):
        self._insert(status="pending")
        with mock.patch.dict(os.environ, {"TASK_SM_ENFORCE": "1"}):
            with self.assertRaises(ValueError):
                runner.set_task_status("run1", "t1", "success", why="test-enforce")
        self.assertEqual("pending", self._row()["status"])  # 未落库

    def test_legal_transition_executes_sets_verbatim(self):
        self._insert(status="pending")
        db.execute("UPDATE tasks SET error='keep' WHERE task_id='t1'")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TASK_SM_ENFORCE", None)
            n = runner.set_task_status(
                "run1", "t1", "running", why="test-legal",
                sets=[("started_at=?", ("2026-01-01T00:00:00+00:00",)),
                      ("finished_at=NULL", ()), ("updated_at=?", ("2026-01-01T00:00:01+00:00",))])
        self.assertEqual(1, n)
        row = self._row()
        self.assertEqual("running", row["status"])
        self.assertEqual("2026-01-01T00:00:00+00:00", row["started_at"])
        self.assertIsNone(row["finished_at"])
        self.assertEqual("keep", row["error"])  # 未声明的列不被动

    def test_where_extra_guard(self):
        """recover 路径守卫：status='running' 不满足 ⇒ 0 行，与原直写等价。"""
        self._insert(status="pending")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TASK_SM_ENFORCE", None)
            n = runner.set_task_status("run1", "t1", "pending", why="test-guard",
                                       sets=[("error=NULL", ())],
                                       where_extra=("status='running'", ()))
        self.assertEqual(0, n)
        self.assertEqual("pending", self._row()["status"])

    def test_missing_row_no_raise(self):
        with mock.patch.dict(os.environ, {"TASK_SM_ENFORCE": "1"}):
            n = runner.set_task_status("nope", "nope", "failed", why="test-missing")
        self.assertEqual(0, n)


class TestVocabAlignment(unittest.TestCase):
    def test_cron_vocab_derived_from_execsem(self):
        inv = {v: k for k, v in execsem.STATUS_MAP["cron_run"].items()}
        self.assertEqual(inv["ok"], cronjobs._CRON_OK)
        self.assertEqual(inv["failed"], cronjobs._CRON_FAIL)
        self.assertEqual(("success", "fail"), (cronjobs._CRON_OK, cronjobs._CRON_FAIL))

    def test_run_agg_sql_waiting_bucket_uses_parked(self):
        for s in tiers.PARKED_STATUSES:
            self.assertIn("'%s'" % s, tasks._RUN_AGG_SQL)


if __name__ == "__main__":
    unittest.main()
