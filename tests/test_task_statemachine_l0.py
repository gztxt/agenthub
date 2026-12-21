#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-07/T2-01 任务状态机中心化（转移表 + 统一写入口 + 恢复命令）。

钉五件事：
1. 现网主干转移（grep 全部 `SET status=` 写点反推的清单）逐条在 TRANSITIONS 内；
2. 终态无出边；两条运维复活（failed→pending、blocked→pending）
   **故意不在表内**（声明在 tasks_tiers.REVIVE_RULES），负向钉死防后人误加；
3. transition_ok/explain/revive_ok 纯函数正反例（含未知态）；
4. set_task_status 严格契约：未知目标态拒绝、why 必填、非法迁移抛 ValueError
   且不落库（留 warning + status_mismatch 事件）、合法转移逐字等价执行；
5. recover_task_status：区分 manual_retry / system_recovery / auto_retry，
   终态不可变；11×11 状态矩阵每对合法/非法迁移全覆盖。

分层口径（同 tests/test_task_statemachine.py）：临时 db，不起服务、不连网、零 SKIP。
"""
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

#: 运维复活例外：不在 TRANSITIONS 内，只能经 recover_task_status 按 kind 走。
REVIVE_EXCEPTIONS = [("failed", "pending"), ("blocked", "pending")]

#: 每个终态的允许复活来源（其余 kind 必拒）。
REVIVE_KIND_MATRIX = {
    ("failed", "pending"): {"manual_retry", "auto_retry"},
    ("blocked", "pending"): {"manual_retry", "system_recovery"},
}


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

    def test_revive_ok_matrix(self):
        for (frm, to), kinds in REVIVE_KIND_MATRIX.items():
            for kind in tiers.RETRY_KINDS:
                expected = kind in kinds
                self.assertEqual(expected, tiers.revive_ok(frm, to, kind),
                                 "%s→%s kind=%s" % (frm, to, kind))
        # 非终态不走复活规则（由主转移表判定）
        self.assertFalse(tiers.revive_ok("pending", "pending", "manual_retry"))
        # 未知 kind 一律拒绝
        self.assertFalse(tiers.revive_ok("failed", "pending", "nope"))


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
    def test_illegal_raises_no_write_with_trace(self):
        self._insert(status="pending")
        with self.assertLogs("tasks_runner", level="WARNING") as logs:
            with self.assertRaises(ValueError):
                runner.set_task_status("run1", "t1", "success", why="test-illegal",
                                       sets=[("error=?", ("boom",))])
        row = self._row()
        self.assertEqual("pending", row["status"])   # 非法不落库
        self.assertIsNone(row["error"])
        self.assertTrue(any("[task_sm]" in m for m in logs.output))
        ev = db.query("SELECT source,status FROM profile_events"
                      " WHERE source='task_exec' AND status='status_mismatch'")
        self.assertEqual(1, len(ev))
        # execsem 已登记 ⇒ 归类 degraded 且 mapped
        self.assertEqual(("degraded", True),
                         execsem.canonical_outcome("task_exec", "status_mismatch"))

    def test_missing_why_raises_and_no_write(self):
        self._insert(status="pending")
        for why in ("", "   ", None):
            with self.assertRaises(ValueError):
                runner.set_task_status("run1", "t1", "running", why=why)
        self.assertEqual("pending", self._row()["status"])

    def test_unknown_target_raises_and_no_write(self):
        self._insert(status="pending")
        with self.assertRaises(ValueError):
            runner.set_task_status("run1", "t1", "nope", why="test-unknown")
        self.assertEqual("pending", self._row()["status"])

    def test_legal_transition_executes_sets_verbatim(self):
        self._insert(status="pending")
        db.execute("UPDATE tasks SET error='keep' WHERE task_id='t1'")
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
        """recover 路径守卫：status='running' 不满足 ⇒ 0 行。"""
        self._insert(status="pending")
        n = runner.set_task_status("run1", "t1", "running", why="test-guard",
                                   sets=[("error=NULL", ())],
                                   where_extra=("status='running'", ()))
        self.assertEqual(0, n)
        self.assertEqual("pending", self._row()["status"])

    def test_missing_row_no_raise(self):
        n = runner.set_task_status("nope", "nope", "failed", why="test-missing")
        self.assertEqual(0, n)


class TestTransitionMatrix(_Base):
    """11×11 全矩阵：每对 (frm, to) 合法成功 / 非法 ValueError 且不落库。"""

    def test_full_matrix(self):
        legal_n = illegal_n = 0
        for frm in tiers.TASK_STATUSES:
            for to in tiers.TASK_STATUSES:
                with self.subTest(frm=frm, to=to):
                    db.execute("DELETE FROM tasks")
                    self._insert(status=frm)
                    if tiers.transition_ok(frm, to):
                        n = runner.set_task_status("run1", "t1", to,
                                                   why="matrix:%s->%s" % (frm, to))
                        self.assertEqual(1, n)
                        self.assertEqual(to, self._row()["status"])
                        legal_n += 1
                    else:
                        with self.assertRaises(ValueError):
                            runner.set_task_status("run1", "t1", to,
                                                   why="matrix:%s->%s" % (frm, to))
                        self.assertEqual(frm, self._row()["status"])
                        illegal_n += 1
        self.assertEqual(len(MAIN_TRUNK), legal_n)
        self.assertEqual(len(tiers.TASK_STATUSES) ** 2 - legal_n, illegal_n)


class TestRecoverTaskStatus(_Base):
    def test_terminal_revive_by_kind(self):
        for (frm, to), kinds in REVIVE_KIND_MATRIX.items():
            for kind in tiers.RETRY_KINDS:
                with self.subTest(frm=frm, kind=kind):
                    db.execute("DELETE FROM tasks")
                    self._insert(status=frm)
                    if kind in kinds:
                        n = runner.recover_task_status("run1", "t1", to,
                                                       why="revive:%s" % kind, kind=kind)
                        self.assertEqual(1, n)
                        self.assertEqual(to, self._row()["status"])
                    else:
                        with self.assertRaises(ValueError):
                            runner.recover_task_status("run1", "t1", to,
                                                       why="revive:%s" % kind, kind=kind)
                        self.assertEqual(frm, self._row()["status"])

    def test_non_revivable_terminal_never_revives(self):
        for frm in ("success", "cancelled"):
            for kind in tiers.RETRY_KINDS:
                with self.subTest(frm=frm, kind=kind):
                    db.execute("DELETE FROM tasks")
                    self._insert(status=frm)
                    with self.assertRaises(ValueError):
                        runner.recover_task_status("run1", "t1", "pending",
                                                   why="revive", kind=kind)
                    self.assertEqual(frm, self._row()["status"])

    def test_unknown_kind_and_missing_why_rejected(self):
        self._insert(status="failed")
        with self.assertRaises(ValueError):
            runner.recover_task_status("run1", "t1", "pending", why="x", kind="nope")
        for why in ("", "  ", None):
            with self.assertRaises(ValueError):
                runner.recover_task_status("run1", "t1", "pending", why=why,
                                           kind="manual_retry")
        self.assertEqual("failed", self._row()["status"])

    def test_terminal_states_immutable_via_plain_writer(self):
        for term in tiers.TERMINAL_STATUSES:
            for to in tiers.TASK_STATUSES:
                with self.subTest(frm=term, to=to):
                    db.execute("DELETE FROM tasks")
                    self._insert(status=term)
                    with self.assertRaises(ValueError):
                        runner.set_task_status("run1", "t1", to, why="immutable")
                    self.assertEqual(term, self._row()["status"])


class TestVersionOptimisticLock(_Base):
    def test_default_version_and_trigger_increment(self):
        self._insert(status="pending")
        self.assertEqual(1, self._row()["version"])
        db.execute("UPDATE tasks SET error='x' WHERE task_id='t1'")
        self.assertEqual(2, self._row()["version"])

    def test_expected_version_match_and_stale_conflict(self):
        self._insert(status="pending")
        n = runner.set_task_status("run1", "t1", "running", why="t502",
                                   expected_version=1)
        self.assertEqual(1, n)
        row = self._row()
        self.assertEqual("running", row["status"])
        self.assertEqual(2, row["version"])
        n = runner.set_task_status("run1", "t1", "verifying", why="t502",
                                   expected_version=1)
        self.assertEqual(0, n, "过期版本必须冲突返回 0")
        row = self._row()
        self.assertEqual("running", row["status"])
        self.assertEqual(2, row["version"])

    def test_explicit_version_update_not_double_incremented(self):
        self._insert(status="pending")
        db.execute("UPDATE tasks SET version=version+1 WHERE task_id='t1'")
        self.assertEqual(2, self._row()["version"])

    def test_trigger_exists_and_migration_idempotent(self):
        tasks.ensure_schema()
        tasks.ensure_schema()
        trig = db.query("SELECT name FROM sqlite_master WHERE type='trigger'"
                        " AND name='trg_tasks_version'")
        self.assertEqual(1, len(trig))
        cols = {r["name"] for r in db.query("PRAGMA table_info(tasks)")}
        self.assertIn("version", cols)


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
