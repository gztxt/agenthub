#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T2-03 持久化调度（SQLite 任务租约 claim / renew / reclaim）。

验收对照（docs/AGENTHUB-NEXT-ITERATION-TASKS-20261220.md T2-03）：

1. 模拟进程崩溃（claim 后不释放、进程消失）⇒ 租约过期后任务可被重新 claim；
2. lease 过期回收：`reclaim_expired_leases` 把过期 running 拉回 pending（带恢复注记）；
3. 无重复 claim：并发 claim 只有一个成功；未到期租约不能被别人抢；
4. 调度循环接线：`_execute_run` 派发时写租约、运行中续租、结束/取消释放；
5. 启动恢复 `recover_interrupted_tasks` 清租约列并重新入队。

分层口径：临时 db + 桩 `_start_runner` / `_run_task`，零网络。
"""
import asyncio
import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db                      # noqa: E402
import tasks                   # noqa: E402
import tasks_tiers as tiers    # noqa: E402
import tasks_gate as gate  # noqa: E402
import tasks_runner as runner  # noqa: E402
import tasks_lease as lease  # noqa: E402
import tasks_recovery as recovery_mod  # noqa: E402  拆分阶段6 patch 点


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0lease-"))
        self._saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_run_columns()
        runner.ensure_task_columns()
        self._saved = {
            "start": runner._start_runner,
            "run_task": runner._run_task,
            "loop_sleep": tiers.LOOP_SLEEP_S,
            "max_conc": tiers.MAX_CONCURRENCY,
            "ttl": lease.TASK_LEASE_TTL_S,
        }
        runner._start_runner = lambda rid: None
        tiers.LOOP_SLEEP_S = 0.01
        tiers.MAX_CONCURRENCY = 1
        gate._agent_gates.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved_conn
        runner._start_runner = self._saved["start"]
        runner._run_task = self._saved["run_task"]
        tiers.LOOP_SLEEP_S = self._saved["loop_sleep"]
        tiers.MAX_CONCURRENCY = self._saved["max_conc"]
        lease.TASK_LEASE_TTL_S = self._saved["ttl"]
        gate._agent_gates.clear()
        tiers._ctx.pop("chat_fn", None)

    def _insert_run(self, run_id):
        now = tasks._now()
        db.execute("INSERT INTO task_runs(run_id,goal,origin,created_at,desired_state)"
                   " VALUES(?,?,?,?,?)", (run_id, "g", "test", now, "running"))

    def _insert(self, run_id, tid, status="pending", deps=()):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,error,output,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,'nonempty',?,?,?,?)",
            (run_id, tid, run_id, "g", "do " + tid, "claude",
             json.dumps(list(deps)), status, None, None, now, now))

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]


class TestLeaseSchema(_Base):
    def test_lease_columns_exist_and_ensure_is_idempotent(self):
        cols = {r["name"] for r in db.query("PRAGMA table_info(tasks)")}
        self.assertTrue({"lease_owner", "lease_until", "heartbeat_at"}.issubset(cols),
                        "缺租约列: %s" % sorted(cols))
        runner.ensure_task_columns()
        runner.ensure_task_columns()  # 重复执行不报错


class TestClaim(_Base):
    def test_claim_pending_sets_owner_lease_and_timestamps(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=60, now=1000.0))
        r = self._row("t1")
        self.assertEqual("running", r["status"])
        self.assertEqual("ownerA", r["lease_owner"])
        self.assertAlmostEqual(1060.0, r["lease_until"], places=3)
        self.assertTrue(r["heartbeat_at"])
        self.assertTrue(r["started_at"])
        self.assertTrue(r["last_progress_at"])

    def test_second_claim_fails_while_lease_valid(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=60, now=1000.0))
        self.assertFalse(runner.claim_task("r1", "t1", "ownerA", ttl_s=60, now=1001.0))
        self.assertFalse(runner.claim_task("r1", "t1", "ownerB", ttl_s=60, now=1001.0))
        self.assertEqual("ownerA", self._row("t1")["lease_owner"])

    def test_claim_requires_owner(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        with self.assertRaises(ValueError):
            runner.claim_task("r1", "t1", "", ttl_s=60, now=1000.0)

    def test_claim_skips_non_pending(self):
        self._insert_run("r1")
        self._insert("r1", "t1", status="failed")
        self._insert("r1", "t2", status="blocked")
        self.assertFalse(runner.claim_task("r1", "t1", "ownerA", ttl_s=60, now=1000.0))
        self.assertFalse(runner.claim_task("r1", "t2", "ownerA", ttl_s=60, now=1000.0))
        self.assertEqual("failed", self._row("t1")["status"])
        self.assertEqual("blocked", self._row("t2")["status"])

    def test_pending_with_unexpired_lease_not_claimable(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        db.execute("UPDATE tasks SET lease_owner='dead',lease_until=1500.0"
                   " WHERE task_id='t1'")
        self.assertFalse(runner.claim_task("r1", "t1", "ownerB", ttl_s=60, now=1000.0))
        self.assertEqual("pending", self._row("t1")["status"])

    def test_pending_with_expired_lease_can_be_stolen(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        db.execute("UPDATE tasks SET lease_owner='dead',lease_until=500.0"
                   " WHERE task_id='t1'")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerB", ttl_s=60, now=1000.0))
        r = self._row("t1")
        self.assertEqual("running", r["status"])
        self.assertEqual("ownerB", r["lease_owner"])
        self.assertAlmostEqual(1060.0, r["lease_until"], places=3)

    def test_concurrent_claim_only_one_wins(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        n = 8
        barrier = threading.Barrier(n)
        results = [None] * n

        def worker(i):
            barrier.wait()
            try:
                results[i] = runner.claim_task(
                    "r1", "t1", "owner-%d" % i, ttl_s=60, now=1000.0)
            except Exception as e:  # noqa: BLE001
                results[i] = e

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(1, sum(1 for x in results if x is True),
                         "并发 claim 必须恰好一个成功: %r" % (results,))
        self.assertTrue(all(x in (True, False) for x in results),
                        "claim 不应抛异常: %r" % (results,))
        r = self._row("t1")
        self.assertEqual("running", r["status"])
        self.assertTrue(str(r["lease_owner"] or "").startswith("owner-"))
        self.assertAlmostEqual(1060.0, r["lease_until"], places=3)


class TestRenewRelease(_Base):
    def test_renew_extends_only_matching_owner(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=60, now=1000.0))
        self.assertEqual(1, runner.renew_lease("r1", "t1", "ownerA",
                                              ttl_s=60, now=1050.0))
        r = self._row("t1")
        self.assertAlmostEqual(1110.0, r["lease_until"], places=3)
        self.assertTrue(r["heartbeat_at"])
        # 别人续不了
        self.assertEqual(0, runner.renew_lease("r1", "t1", "ownerB",
                                              ttl_s=60, now=1051.0))
        self.assertAlmostEqual(1110.0, self._row("t1")["lease_until"], places=3)
        # 空 owner / 非 running 不续
        self.assertEqual(0, runner.renew_lease("r1", "t1", "", ttl_s=60, now=1052.0))
        db.execute("UPDATE tasks SET status='success' WHERE task_id='t1'")
        self.assertEqual(0, runner.renew_lease("r1", "t1", "ownerA",
                                              ttl_s=60, now=1053.0))

    def test_release_only_matching_owner(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=60, now=1000.0))
        self.assertEqual(0, runner.release_lease("r1", "t1", "ownerB"))
        self.assertEqual(0, runner.release_lease("r1", "t1", ""))
        self.assertEqual("ownerA", self._row("t1")["lease_owner"])
        self.assertEqual(1, runner.release_lease("r1", "t1", "ownerA"))
        r = self._row("t1")
        self.assertIsNone(r["lease_owner"])
        self.assertIsNone(r["lease_until"])


class TestReclaim(_Base):
    def test_reclaim_expired_lease_resets_pending_with_note(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=10, now=1000.0))
        db.execute("UPDATE tasks SET error='old' WHERE task_id='t1'")
        self.assertEqual([("r1", "t1")],
                         runner.reclaim_expired_leases(now=1011.0))
        r = self._row("t1")
        self.assertEqual("pending", r["status"])
        self.assertEqual(runner.RECOVERY_NOTE, r["recovery_note"])
        self.assertIsNone(r["error"])
        self.assertIsNone(r["lease_owner"])
        self.assertIsNone(r["lease_until"])
        self.assertIsNone(r["heartbeat_at"])
        # 回收后可被任何 owner 重新 claim
        self.assertTrue(runner.claim_task("r1", "t1", "ownerB", ttl_s=30, now=1011.0))

    def test_reclaim_ignores_unexpired_and_non_running(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        self._insert("r1", "t2", status="failed")
        self._insert("r1", "t3", status="pending")
        self._insert("r1", "t4")
        # t1: running，租约未到期
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=1000, now=1000.0))
        # t2: failed 即使租约过期也不回收
        db.execute("UPDATE tasks SET lease_owner='x',lease_until=1.0 WHERE task_id='t2'")
        # t3: pending 过期租约不归 reclaim（claim 路径会偷）
        db.execute("UPDATE tasks SET lease_owner='x',lease_until=1.0 WHERE task_id='t3'")
        # t4: running 且租约过期
        self.assertTrue(runner.claim_task("r1", "t4", "ownerA", ttl_s=1, now=1000.0))
        got = runner.reclaim_expired_leases(now=1002.0)
        self.assertEqual([("r1", "t4")], got)
        self.assertEqual("running", self._row("t1")["status"])
        self.assertEqual("failed", self._row("t2")["status"])
        self.assertEqual("pending", self._row("t3")["status"])
        self.assertEqual("pending", self._row("t4")["status"])

    def test_crash_simulation_reclaim_then_reclaimable(self):
        # 模拟进程崩溃：ownerA claim 后没有 release，进程直接消失
        self._insert_run("r1")
        self._insert("r1", "t1")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=5, now=1000.0))
        # 租约未到期：另一个 runner 抢不到
        self.assertFalse(runner.claim_task("r1", "t1", "ownerB", ttl_s=5, now=1004.0))
        # 租约到期：回收 → 重新 claim 成功
        self.assertEqual([("r1", "t1")],
                         runner.reclaim_expired_leases(now=1006.0))
        self.assertEqual("pending", self._row("t1")["status"])
        self.assertTrue(runner.claim_task("r1", "t1", "ownerB", ttl_s=5, now=1006.0))
        r = self._row("t1")
        self.assertEqual("running", r["status"])
        self.assertEqual("ownerB", r["lease_owner"])

    def test_reclaim_respects_limit(self):
        self._insert_run("r1")
        for tid in ("t1", "t2", "t3"):
            self._insert("r1", tid)
            self.assertTrue(runner.claim_task("r1", tid, "ownerA",
                                             ttl_s=1, now=1000.0))
        got = runner.reclaim_expired_leases(now=1002.0, limit=2)
        self.assertEqual(2, len(got))
        self.assertEqual(1, len(runner.reclaim_expired_leases(now=1002.0, limit=2)))

    def test_reclaim_filters_by_run(self):
        self._insert_run("r1")
        self._insert_run("r2")
        self._insert("r1", "t1")
        self._insert("r2", "t2")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=1, now=1000.0))
        self.assertTrue(runner.claim_task("r2", "t2", "ownerA", ttl_s=1, now=1000.0))
        got = runner.reclaim_expired_leases(run_id="r1", now=1002.0)
        self.assertEqual([("r1", "t1")], got)
        self.assertEqual("running", self._row("t2")["status"])


class TestStartupRecovery(_Base):
    def test_recover_interrupted_clears_lease_and_requeues(self):
        started = []
        runner._start_runner = started.append
        _saved_rec_start = recovery_mod._start_runner
        recovery_mod._start_runner = started.append
        self.addCleanup(setattr, recovery_mod, "_start_runner", _saved_rec_start)
        self._insert_run("r1")
        self._insert("r1", "t1")
        self.assertTrue(runner.claim_task("r1", "t1", "ownerA", ttl_s=600, now=1000.0))
        self.assertEqual(1, runner.recover_interrupted_tasks())
        r = self._row("t1")
        self.assertEqual("pending", r["status"])
        self.assertEqual(runner.RECOVERY_NOTE, r["recovery_note"])
        self.assertIsNone(r["lease_owner"])
        self.assertIsNone(r["lease_until"])
        self.assertIsNone(r["heartbeat_at"])
        self.assertIn("r1", started)
        self.assertTrue(runner.claim_task("r1", "t1", "ownerB", ttl_s=60, now=1001.0))


class TestLoopIntegration(_Base):
    def _run_execute(self, run_id):
        return asyncio.run(tasks._execute_run(run_id))

    def test_execute_run_claims_renews_and_releases(self):
        lease.TASK_LEASE_TTL_S = 0.05
        self._insert_run("r1")
        self._insert("r1", "t1")
        seen = {}

        async def fake_run_task(run_id, row):
            r0 = self._row("t1")
            seen["status0"] = r0["status"]
            seen["owner0"] = r0["lease_owner"]
            seen["until0"] = r0["lease_until"]
            seen["hb0"] = r0["heartbeat_at"]
            # 等 3 个循环周期：TTL 只有 0.05s，不续租必然过期
            await asyncio.sleep(0.18)
            r1 = self._row("t1")
            seen["until1"] = r1["lease_until"]
            seen["reclaim_now"] = runner.reclaim_expired_leases(now=time.time())
            now_iso = tasks._now()
            self.assertEqual(1, runner.set_task_status(
                run_id, row["task_id"], "verifying", why="test:verify",
                sets=[("updated_at=?", (now_iso,))]))
            self.assertEqual(1, runner.set_task_status(
                run_id, row["task_id"], "success", why="test:done",
                sets=[("finished_at=?", (now_iso,)),
                      ("updated_at=?", (now_iso,))]))

        runner._run_task = fake_run_task
        self._run_execute("r1")
        self.assertEqual("running", seen["status0"])
        self.assertTrue(str(seen["owner0"] or "").startswith("pid:"))
        self.assertTrue(seen["hb0"])
        self.assertGreater(seen["until1"], seen["until0"], "运行中必须续租")
        self.assertEqual([], seen["reclaim_now"], "续租后不应被当成过期回收")
        r = self._row("t1")
        self.assertEqual("success", r["status"])
        self.assertIsNone(r["lease_owner"], "结束必须释放租约")
        self.assertIsNone(r["lease_until"])

    def test_execute_run_cancel_releases_lease(self):
        self._insert_run("r1")
        self._insert("r1", "t1")
        started = []

        async def fake_run_task(run_id, row):
            r0 = self._row("t1")
            started.append((r0["lease_owner"], r0["lease_until"]))
            await asyncio.Event().wait()  # 永久挂住，等取消

        runner._run_task = fake_run_task

        async def scenario():
            task = asyncio.create_task(tasks._execute_run("r1"))
            for _ in range(200):
                if started:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(started, "任务应被派发并写入租约")
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(scenario())
        r = self._row("t1")
        self.assertIsNone(r["lease_owner"], "取消后必须释放租约")
        self.assertIsNone(r["lease_until"])


if __name__ == "__main__":
    unittest.main()
