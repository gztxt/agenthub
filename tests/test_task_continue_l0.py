#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：协同 run 的**自动续跑**（src/tasks_runner.py / tasks_tiers.py）。

守的判据（2026-11-30 实测 run `acfcc06995` 的复盘）：

1. **`submitted` 有产物 ⇒ 下游继续**：上游过 verifier 但待人工复核时，依赖它的下游
   必须照常派发；旧实现只认 `success`，于是整条 run 停摆（该 run 的 t9/t11 从未开跑）。
2. **`submitted` 不挂起整条 run**：`desired_state` 不得被置成 `waiting`（重启恢复只续
   `running`，置 waiting 等于永久停摆）；没有待跑的活时收敛为 `done`。
3. **`blocked` 自动复活**：上游恢复（人工 accept / retry / 上一轮重试成功）后，依赖已
   满足的 blocked 行回到 pending 继续跑 —— 旧实现只有 `POST /retry` 能解。
4. **无显式预算的长任务不被档位墙砍断**：`max_minutes=0` 时墙钟兜底 = max(档位, 1800s)，
   显式预算仍收紧；心跳判据（CPU ticks 不增长）才是主止损。

分层口径（tests/tiers.py）：临时 db + 假 chat_fn + `_start_runner` 置桩，不起服务、不连网、零 SKIP。
"""
import asyncio
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db          # noqa: E402
import tasks       # noqa: E402
import tasks_tiers as tiers    # noqa: E402
import tasks_runner as runner  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0continue-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_run_columns()
        self._saved_conc = tiers.MAX_CONCURRENCY
        self._saved_sleep = tiers.LOOP_SLEEP_S
        self._saved_auto = tiers.AUTO_ACCEPT
        tiers.MAX_CONCURRENCY = 2
        tiers.LOOP_SLEEP_S = 0.01
        tiers.AUTO_ACCEPT = True
        self._saved_start = runner._start_runner
        runner._start_runner = lambda rid: None
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved
        tiers.MAX_CONCURRENCY = self._saved_conc
        tiers.LOOP_SLEEP_S = self._saved_sleep
        tiers.AUTO_ACCEPT = self._saved_auto
        runner._start_runner = self._saved_start
        tasks.set_context(chat_fn=None)

    # ── 夹具 ──────────────────────────────────────────────────────────
    def _insert_run(self, run_id):
        now = tasks._now()
        db.execute("INSERT INTO task_runs(run_id,goal,origin,created_at,desired_state)"
                   " VALUES(?,?,?,?,?)", (run_id, "g", "test", now, "running"))

    def _insert(self, run_id, tid, deps=(), status="pending", error=None, output=None):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,error,output,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,'nonempty',?,?,?,?)",
            (run_id, tid, run_id, "g", "do " + tid, "claude", tasks.json.dumps(list(deps)),
             status, error, output, now, now))

    def _set_chat(self, response="real answer"):
        async def chat(agent_id, message, trace_id=None):
            return {"success": True, "response": response}
        tasks.set_context(chat_fn=chat)

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def _desired(self, run_id):
        rows = db.query("SELECT desired_state FROM task_runs WHERE run_id=?", (run_id,))
        return rows[0]["desired_state"] if rows else None

    def _run_once(self, run_id):
        asyncio.run(tasks._execute_run(run_id))


class TestSubmittedDoesNotStall(_Base):
    def test_submitted_dep_lets_downstream_run(self):
        """submitted（有产物、待复核）必须满足下游依赖，不得整条 run 停摆。"""
        self._insert_run("r1")
        self._insert("r1", "t1", status="submitted", output="candidate artifact")
        self._insert("r1", "t2", deps=["t1"])
        self._set_chat()
        self._run_once("r1")
        self.assertEqual(self._row("t2")["status"], "success",
                         "依赖 submitted 任务的下游必须照常派发")
        self.assertNotEqual(self._desired("r1"), "waiting",
                            "submitted 不得把整条 run 挂起（重启恢复只续 running）")

    def test_all_submitted_converges_done(self):
        """只剩待复核产物、没有待跑的活 ⇒ 收敛 done，而不是 waiting 挂死。"""
        self._insert_run("r2")
        self._insert("r2", "t1", status="submitted", output="candidate artifact")
        self._set_chat()
        self._run_once("r2")
        self.assertEqual(self._row("t1")["status"], "submitted", "收敛不得篡改待复核态")
        self.assertEqual(self._desired("r2"), "done")


class TestBlockedRevives(_Base):
    def test_blocked_downstream_resumes_when_upstream_recovers(self):
        """上游恢复后，blocked 下游必须自动回到 pending 并继续跑。"""
        self._insert_run("r3")
        self._insert("r3", "t0", status="success", output="ok")   # 人工 accept / 重试已成功
        self._insert("r3", "t1", deps=["t0"], status="blocked", error="上游失败")
        self._insert("r3", "t2", deps=["t1"])
        self._set_chat()
        self._run_once("r3")
        self.assertEqual(self._row("t1")["status"], "success", "blocked 下游应被复活执行")
        self.assertEqual(self._row("t2")["status"], "success", "复活后下游继续调度")
        self.assertIsNone(self._row("t1")["error"])

    def test_revives_even_when_upstream_recovers_last(self):
        """上游恢复恰好是本轮最后一个动作时也必须复活（实测 run f5ab16d2f5 的 t6/t7）。

        旧实现把复活循环放在「全终态 ⇒ return」之后 ⇒ 所有行都是终态的瞬间直接收敛，
        复活永远不执行（t2 已 success，t6/t7 仍 blocked 不动）。
        """
        self._insert_run("r5")
        self._insert("r5", "t0", status="failed", error="boom")
        self._insert("r5", "t1", deps=["t0"], status="blocked", error="上游失败")
        db.execute("UPDATE tasks SET status='success' WHERE run_id='r5' AND task_id='t0'")
        self._set_chat()
        self._run_once("r5")
        self.assertEqual(self._row("t1")["status"], "success")

    def test_failed_upstream_still_blocks(self):
        """负向对照：上游真失败时下游仍要 blocked，不得拿「复活」绕过失败判据。"""
        self._insert_run("r4")
        self._insert("r4", "t0", status="failed", error="boom")
        self._insert("r4", "t1", deps=["t0"])
        self._set_chat()
        self._run_once("r4")
        self.assertEqual(self._row("t1")["status"], "blocked")


class TestExecTimeout(_Base):
    def test_no_budget_uses_hard_floor(self):
        """没有 max_minutes ⇒ 档位超时只当下限，兜底 TASK_HARD_TIMEOUT_S。"""
        self.assertGreaterEqual(runner._exec_timeout_s("t2", 0),
                                tiers.TASK_HARD_TIMEOUT_S)
        self.assertGreaterEqual(runner._exec_timeout_s(None, None),
                                tiers.TASK_HARD_TIMEOUT_S)

    def test_explicit_budget_still_tightens(self):
        """显式预算仍然收紧（计划写 5 分钟就只给 300s）。"""
        self.assertEqual(runner._exec_timeout_s("t2", 5), 300)

    def test_submitted_is_a_delivery_not_a_park(self):
        self.assertIn("submitted", tiers.DEP_OK_STATUSES)
        self.assertNotIn("submitted", tiers.PARKED_STATUSES)


class TestRunnerWatchdog(_Base):
    """runner 协程静默死掉 ⇒ 心跳自动拉回（用户侧：任务不继续跑）。"""

    def test_running_run_without_runner_is_revived(self):
        self._insert_run("r9")
        self._insert("r9", "t1", status="pending")
        self.assertEqual(runner.runs_needing_runner(), ["r9"])

    def test_run_with_live_runner_is_not_duplicated(self):
        self._insert_run("r9")
        self._insert("r9", "t1", status="pending")
        fake = type("T", (), {"done": lambda self: False})()
        runner._runners["r9"] = fake
        self.addCleanup(runner._runners.pop, "r9", None)
        self.assertEqual(runner.runs_needing_runner(), [])

    def test_done_or_paused_runs_are_out_of_scope(self):
        self._insert_run("r9")
        self._insert("r9", "t1", status="pending")
        db.execute("UPDATE task_runs SET desired_state='done' WHERE run_id='r9'")
        self.assertEqual(runner.runs_needing_runner(), [])

    def test_converged_run_with_satisfied_blocked_is_revived(self):
        """run 已收敛（done）但 blocked 的依赖已经交付 ⇒ 仍需重拉（实测 t6/t7 永停）。"""
        self._insert_run("r9")
        db.execute("UPDATE task_runs SET desired_state='done' WHERE run_id='r9'")
        self._insert("r9", "t0", status="success", output="ok")
        self._insert("r9", "t1", deps=["t0"], status="blocked", error="上游失败")
        self.assertEqual(runner.runs_needing_runner(), ["r9"])

    def test_paused_run_is_not_revived(self):
        self._insert_run("r9")
        db.execute("UPDATE task_runs SET desired_state='paused' WHERE run_id='r9'")
        self._insert("r9", "t0", status="success", output="ok")
        self._insert("r9", "t1", deps=["t0"], status="blocked", error="上游失败")
        self.assertEqual(runner.runs_needing_runner(), [])


class TestManualRetryNotSwallowed(_Base):
    """人工点「继续执行」不能被派发回执吞掉（实测 t2 点完 0 秒变 failed）。"""

    def test_retry_gets_a_fresh_command_id(self):
        self._insert_run("rr")
        self._insert("rr", "t1", status="failed")
        old = runner._command_id_for("rr", self._row("t1"))
        self.assertTrue(runner.claim_command(old, "rr", "dispatch_chat")[0])
        asyncio.run(tasks.retry_run("rr", tasks.RetryIn(task_id="t1")))
        row = self._row("t1")
        self.assertEqual(row["status"], "pending")
        new = runner._command_id_for("rr", row)
        self.assertNotEqual(old, new)
        self.assertTrue(runner.claim_command(new, "rr", "dispatch_chat")[0])

    def test_restart_replay_still_dedups(self):
        """不碰 dispatch_seq 的重启恢复路径必须仍命中回执（否则会重复对外动作）。"""
        self._insert_run("rr")
        self._insert("rr", "t1", status="running")
        cid = runner._command_id_for("rr", self._row("t1"))
        self.assertTrue(runner.claim_command(cid, "rr", "dispatch_chat")[0])
        db.execute("UPDATE tasks SET status='pending' WHERE run_id='rr' AND task_id='t1'")
        self.assertFalse(runner.claim_command(
            runner._command_id_for("rr", self._row("t1")), "rr", "dispatch_chat")[0])


class TestAdapterTimeoutInheritsWallClock(unittest.TestCase):
    """adapter 侧超时必须晚于外层墙钟，否则外层 1800s 永远不会触发（v0.13.226 的死代码）。"""

    def test_exec_timeout_beats_outer_wall(self):
        seen = {}

        async def fn(agent, prompt, tag, model=None, timeout_s=None):
            seen["t"] = timeout_s
            return {"success": True, "response": "ok"}

        asyncio.run(runner._call_chat(fn, "claude", "p", "tag", None,
                                      tier="t2", exec_timeout_s=1800))
        self.assertGreater(seen["t"], 1800)

    def test_main_wiring_declares_timeout_s(self):
        """main.py 的 chat_fn lambda 必须显式收 timeout_s —— 否则 _accepts_kwarg 判 False。

        2026-11-30 实测：现网适配器收到 600 而不是 1800，根因就是这条 lambda 少一个键。
        """
        src = (_REPO / "src" / "main.py").read_text(encoding="utf-8")
        self.assertIn("timeout_s=None:", src)
        self.assertIn("timeout_s=timeout_s", src)


class TestRunSummaryArchivedOnConverge(_Base):
    """run 收敛即归档总结（用户令：全部完成后存档到历史）。"""

    def test_converged_run_writes_summary(self):
        import run_summary as rs
        self._insert_run("r6")
        self._insert("r6", "t1", status="success", output="结论A")
        self._set_chat()
        self._run_once("r6")
        got = rs.stored("r6")
        self.assertIsNotNone(got, "收敛时必须落库，而不是等前端来读")
        self.assertEqual(got["summary_text"], "结论A")


if __name__ == "__main__":
    unittest.main()