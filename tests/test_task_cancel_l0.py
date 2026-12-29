#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T2-06 取消与资源释放（终止/暂停/恢复）。

守的判据：

1. 进程组清理按精确 pgid/tag：SIGTERM → 宽限 → SIGKILL；只杀目标，不碰旁支。
2. 单任务取消落 `cancelled` + `cancel_reason` + `finished_at`，写 `task_exec` 事件。
3. 单 run 取消：停 runner、按 `task-<run>-` 前缀清进程组、非终态任务全落
   `cancelled`（终态保持不动）、`desired_state='cancelled'`、写事件。
4. 暂停/恢复：running 暂停先终止活跃任务与进程组，再落 `paused` + `pause_reason`；
   恢复回 `pending`、清 reason、计数 +1、重启 runner。
5. `_run_task` 被取消时留证据：`task_attempts.status='cancelled'`、
   `command_receipts.state='unknown'`、`tokens_source='unknown'`。
6. 边界：不存在 404、终态/非暂停 409。

清理只用自建临时进程的精确 pid/pgid（本机禁 `pkill -f`/`killall`）。
"""
import asyncio
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db          # noqa: E402
import tasks       # noqa: E402
import tasks_tiers as tiers    # noqa: E402
import tasks_gate as gate  # noqa: E402
import tasks_runner as runner  # noqa: E402
import tasks_lease as lease  # noqa: E402
import adapters.cli_agent as cli  # noqa: E402
from fastapi import HTTPException  # noqa: E402


def _spawn(ignore_term=False, marker=None):
    """起临时子进程（独立会话 ⇒ pgid==pid）；可选忽略 SIGTERM 并写就绪标记。"""
    if ignore_term:
        code = ("import signal,sys,time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "open(sys.argv[1],'w').write('r')\n"
                "time.sleep(60)\n")
        argv = [sys.executable, "-c", code, str(marker)]
    else:
        argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    p = subprocess.Popen(argv, start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if marker is not None:
        deadline = time.time() + 5
        while time.time() < deadline and not marker.exists():
            time.sleep(0.02)
        if not marker.exists():
            raise RuntimeError("child did not become ready")
    return p


def _reap(p):
    """精确清理自建临时进程：只按该进程组 pgid 发 SIGKILL，再 wait 回收。"""
    if p.poll() is None:
        try:
            cli._signal_pgid(p.pid, signal.SIGKILL)
        except Exception:  # noqa: BLE001
            pass
    try:
        p.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0cancel-"))
        self._saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_run_columns()
        runner.ensure_task_columns()
        self._saved = {
            "conc": tiers.MAX_CONCURRENCY,
            "sleep": tiers.LOOP_SLEEP_S,
            "lease": getattr(lease, "TASK_LEASE_TTL_S", None),
            "start": runner._start_runner,
            "runners": dict(runner._runners),
            "active": dict(runner._ACTIVE_TASKS),
            "live": dict(cli._LIVE),
            "chat_fn": tiers._ctx.get("chat_fn"),
        }
        tiers.MAX_CONCURRENCY = 1
        tiers.LOOP_SLEEP_S = 0.01
        self.started = []
        runner._start_runner = lambda rid: self.started.append(rid)
        runner._runners.clear()
        runner._ACTIVE_TASKS.clear()
        gate._agent_gates.clear()
        cli._LIVE.clear()
        tasks.set_context(chat_fn=None)
        self._procs = []
        self.addCleanup(self._restore)

    def _restore(self):
        for p in self._procs:
            _reap(p)
        for key in ("live",):
            cli._LIVE.clear()
            cli._LIVE.update(self._saved[key])
        runner._runners.clear()
        runner._runners.update(self._saved["runners"])
        runner._ACTIVE_TASKS.clear()
        runner._ACTIVE_TASKS.update(self._saved["active"])
        runner._start_runner = self._saved["start"]
        gate._agent_gates.clear()
        tiers.MAX_CONCURRENCY = self._saved["conc"]
        tiers.LOOP_SLEEP_S = self._saved["sleep"]
        if self._saved["lease"] is not None:
            lease.TASK_LEASE_TTL_S = self._saved["lease"]
        db._conn = self._saved_conn
        tasks.set_context(chat_fn=self._saved["chat_fn"])

    def _proc(self, tag=None, ignore_term=False):
        marker = self.tmp / ("ready-%s-%d" % (tag or "p", len(self._procs))) if ignore_term else None
        p = _spawn(ignore_term=ignore_term, marker=marker)
        self._procs.append(p)
        if tag is not None:
            cli.register_process(p, tag=tag)
        return p

    def _insert_run(self, run_id, desired="running"):
        now = tasks._now()
        db.execute(
            "INSERT INTO task_runs(run_id,goal,origin,created_at,desired_state)"
            " VALUES(?,?,?,?,?)",
            (run_id, "g", "test", now, desired))

    def _insert(self, run_id, tid, status="pending", deps=()):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,'nonempty',?,?)",
            (run_id, tid, run_id, "g", "do " + tid, "claude",
             json.dumps(list(deps)), status, now, now))

    def _row(self, run_id, tid):
        return db.query(
            "SELECT * FROM tasks WHERE run_id=? AND task_id=?",
            (run_id, tid))[0]

    def _events(self, subject, trace_id):
        return db.query(
            "SELECT * FROM profile_events WHERE source='task_exec' AND subject=?"
            " AND trace_id=? ORDER BY id DESC", (subject, trace_id))


class TestPgidCleanup(_Base):
    async def test_terminate_pgid_escalates_to_sigkill(self):
        p = self._proc(ignore_term=True)
        res = await cli.terminate_pgid(p.pid, grace_s=0.25)
        self.assertTrue(res["term"], "必须先发 SIGTERM")
        self.assertTrue(res["kill"], "忽略 SIGTERM 必须升级 SIGKILL")
        self.assertFalse(res["alive"])
        rc = p.wait(timeout=5)
        self.assertEqual(rc, -signal.SIGKILL)
        self.assertFalse(cli._pgid_alive(p.pid))
        self.assertFalse(_alive(p.pid))

    async def test_terminate_pgid_cooperative_term_no_kill(self):
        p = self._proc()
        res = await cli.terminate_pgid(p.pid, grace_s=1.0)
        self.assertTrue(res["term"])
        self.assertFalse(res["kill"], "正常响应 SIGTERM 不该被 SIGKILL")
        self.assertFalse(res["alive"])
        p.wait(timeout=5)
        self.assertFalse(cli._pgid_alive(p.pid))

    async def test_zombie_not_counted_alive(self):
        p = self._proc()
        os.killpg(p.pid, signal.SIGKILL)
        deadline = time.time() + 3
        state = ""
        while time.time() < deadline:
            try:
                st = pathlib.Path("/proc/%d/stat" % p.pid).read_text()
                state = st.rsplit(")", 1)[1].split()[0]
            except OSError:
                break
            if state == "Z":
                break
            time.sleep(0.02)
        self.assertEqual(state, "Z", "子进程应停留在僵尸态等待回收")
        self.assertFalse(cli._pgid_alive(p.pid), "仅剩僵尸的进程组不算存活")
        p.wait(timeout=5)

    async def test_signal_pgid_refuses_self_and_init(self):
        self.assertFalse(cli._signal_pgid(1, signal.SIGTERM))
        self.assertFalse(cli._signal_pgid(os.getpgrp(), signal.SIGTERM))
        self.assertFalse(cli._pgid_alive(0))

    async def test_terminate_tag_only_kills_exact_tag(self):
        p1 = self._proc(tag="task-runX-t1")
        p2 = self._proc(tag="task-runX-t2")
        killed = await cli.terminate_tag(tag="task-runX-t1", grace_s=0.5)
        self.assertEqual([r["pgid"] for r in killed], [p1.pid])
        p1.wait(timeout=5)
        self.assertFalse(cli._pgid_alive(p1.pid))
        self.assertTrue(cli._pgid_alive(p2.pid), "同前缀的其它任务进程不得被误杀")
        self.assertNotIn(p1.pid, cli._LIVE)
        self.assertIn(p2.pid, cli._LIVE)

    async def test_terminate_tag_prefix_does_not_match_sibling_run(self):
        p1 = self._proc(tag="task-r4-t1")
        p2 = self._proc(tag="task-r40-t1")
        killed = await cli.terminate_tag(prefix="task-r4-", grace_s=0.5)
        self.assertEqual([r["pgid"] for r in killed], [p1.pid])
        p1.wait(timeout=5)
        self.assertTrue(cli._pgid_alive(p2.pid), "前缀必须带结尾分隔符，不能命中 r40")


class TestTaskControl(_Base):
    async def test_cancel_task_kills_exact_pgid_and_persists_reason(self):
        self._insert_run("r1")
        self._insert("r1", "t1", status="running")
        self._insert("r1", "t2", status="running")
        p1 = self._proc(tag="task-r1-t1")
        p2 = self._proc(tag="task-r1-t2")
        at = asyncio.create_task(asyncio.sleep(60))
        runner._register_active("r1", "t1", at)

        res = await tasks.cancel_task("r1", "t1", tasks.ControlIn(reason="stop-me"))
        self.assertEqual(res["status"], "cancelled")
        self.assertEqual(res["reason"], "stop-me")
        self.assertEqual(res["task_id"], "t1")
        self.assertTrue(at.cancelled(), "活跃 asyncio 任务必须被取消并 await")

        row = self._row("r1", "t1")
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["cancel_reason"], "stop-me")
        self.assertIsNotNone(row["finished_at"])
        self.assertEqual(self._row("r1", "t2")["status"], "running")

        p1.wait(timeout=5)
        self.assertFalse(cli._pgid_alive(p1.pid))
        self.assertFalse(_alive(p1.pid))
        self.assertTrue(cli._pgid_alive(p2.pid), "同 run 其它任务的进程不得被误杀")
        self.assertNotIn(p1.pid, cli._LIVE)
        self.assertIn(p2.pid, cli._LIVE)

        ev = self._events("cancel_task", "r1")
        self.assertTrue(ev, "必须写 task_exec/cancel_task 事件")
        detail = json.loads(ev[0]["detail"])
        self.assertEqual(detail, {"task": "t1", "reason": "stop-me", "scope": "task"})

    async def test_cancel_task_default_reason_and_sigkill_escalation(self):
        self._insert_run("r2")
        self._insert("r2", "t1", status="running")
        p = self._proc(tag="task-r2-t1", ignore_term=True)
        res = await tasks.cancel_task("r2", "t1", tasks.ControlIn())
        self.assertEqual(res["reason"], "user_cancel")
        self.assertEqual(self._row("r2", "t1")["cancel_reason"], "user_cancel")
        self.assertEqual(p.wait(timeout=5), -signal.SIGKILL)
        self.assertFalse(cli._pgid_alive(p.pid))

    async def test_pause_running_then_resume_requeues(self):
        self._insert_run("r3")
        self._insert("r3", "t1", status="running")
        self._insert("r3", "t2", status="pending")
        p = self._proc(tag="task-r3-t1")
        at = asyncio.create_task(asyncio.sleep(60))
        runner._register_active("r3", "t1", at)

        res = await tasks.pause_task("r3", "t1", tasks.ControlIn(reason="hold"))
        self.assertEqual(res["status"], "paused")
        self.assertEqual(res["reason"], "hold")
        self.assertTrue(at.cancelled())
        row = self._row("r3", "t1")
        self.assertEqual(row["status"], "paused")
        self.assertEqual(row["pause_reason"], "hold")
        self.assertEqual(self._row("r3", "t2")["status"], "pending")
        p.wait(timeout=5)
        self.assertFalse(cli._pgid_alive(p.pid))
        self.assertEqual(self.started, [])
        self.assertEqual(json.loads(self._events("pause_task", "r3")[0]["detail"]),
                         {"task": "t1", "reason": "hold", "scope": "task"})

        res = await tasks.resume_task("r3", "t1")
        self.assertEqual(res["status"], "resumed")
        row = self._row("r3", "t1")
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["pause_reason"])
        self.assertIsNone(row["cancel_reason"])
        self.assertEqual(row["wake_count"], 1)
        self.assertEqual(row["dispatch_seq"], 1)
        self.assertEqual(self.started, ["r3"])
        ds = db.query("SELECT desired_state FROM task_runs WHERE run_id=?", ("r3",))[0]
        self.assertEqual(ds["desired_state"], "running")
        self.assertEqual(self._events("resume_task", "r3")[0]["status"], "resumed")

    async def test_pause_pending_does_not_touch_procs(self):
        self._insert_run("r3b")
        self._insert("r3b", "t1", status="pending")
        p = self._proc(tag="task-r3b-other")
        res = await tasks.pause_task("r3b", "t1", tasks.ControlIn())
        self.assertEqual(res["reason"], "user_pause")
        self.assertEqual(self._row("r3b", "t1")["status"], "paused")
        self.assertTrue(cli._pgid_alive(p.pid), "非 running 暂停不应杀进程")

    async def test_cancel_run_cancels_runner_tasks_kills_prefix_and_persists(self):
        self._insert_run("r4")
        self._insert("r4", "t1", status="running")
        self._insert("r4", "t2", status="pending")
        self._insert("r4", "t3", status="success")
        p1 = self._proc(tag="task-r4-t1")
        p2 = self._proc(tag="task-r4-t2")
        p3 = self._proc(tag="task-r40-t1")
        at = asyncio.create_task(asyncio.sleep(60))
        runner._register_active("r4", "t1", at)

        async def fake_runner():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await runner.cancel_active_task("r4", "t1", reason="abort")
                raise

        rt = asyncio.create_task(fake_runner())
        runner._runners["r4"] = rt
        await asyncio.sleep(0)  # 让 fake_runner 真正进入 await，才能触发取消处理

        res = await tasks.cancel_run("r4", tasks.ControlIn(reason="abort"))
        self.assertEqual(res, {"run_id": "r4", "status": "cancelled",
                               "cancelled": 2, "reason": "abort"})
        self.assertTrue(rt.cancelled())
        self.assertNotIn("r4", runner._runners)
        self.assertTrue(at.cancelled())

        for tid in ("t1", "t2"):
            row = self._row("r4", tid)
            self.assertEqual(row["status"], "cancelled")
            self.assertEqual(row["cancel_reason"], "abort")
            self.assertIsNotNone(row["finished_at"])
        t3 = self._row("r4", "t3")
        self.assertEqual(t3["status"], "success")
        self.assertIsNone(t3["cancel_reason"])

        p1.wait(timeout=5)
        p2.wait(timeout=5)
        self.assertFalse(cli._pgid_alive(p1.pid))
        self.assertFalse(cli._pgid_alive(p2.pid))
        self.assertTrue(cli._pgid_alive(p3.pid), "旁支 run 进程不得被前缀误杀")

        ds = db.query("SELECT desired_state FROM task_runs WHERE run_id=?", ("r4",))[0]
        self.assertEqual(ds["desired_state"], "cancelled")
        detail = json.loads(self._events("cancel_run", "r4")[0]["detail"])
        self.assertEqual(detail, {"reason": "abort", "scope": "run", "cancelled": 2})

        with self.assertRaises(HTTPException) as cm:
            await tasks.cancel_run("r4", tasks.ControlIn())
        self.assertEqual(cm.exception.status_code, 404)

    async def test_control_boundaries_404_and_409(self):
        self._insert_run("r5")
        self._insert("r5", "ok", status="success")
        self._insert("r5", "run", status="running")
        self._insert("r5", "paused", status="paused")

        for coro in (
            tasks.cancel_task("r5", "missing"),
            tasks.pause_task("r5", "missing"),
            tasks.resume_task("r5", "missing"),
            tasks.cancel_run("no-such-run"),
        ):
            with self.assertRaises(HTTPException) as cm:
                await coro
            self.assertEqual(cm.exception.status_code, 404)

        for coro in (
            tasks.cancel_task("r5", "ok"),
            tasks.pause_task("r5", "ok"),
            tasks.pause_task("r5", "paused"),
            tasks.resume_task("r5", "run"),
        ):
            with self.assertRaises(HTTPException) as cm:
                await coro
            self.assertEqual(cm.exception.status_code, 409)

        # paused → cancelled 是允许的迁移
        res = await tasks.cancel_task("r5", "paused", tasks.ControlIn(reason="drop"))
        self.assertEqual(res["status"], "cancelled")
        self.assertEqual(self._row("r5", "paused")["status"], "cancelled")

    async def test_run_task_cancel_writes_evidence(self):
        self._insert_run("r6")
        self._insert("r6", "t1", status="pending")

        async def chat(agent_id, message, trace_id=None):
            await asyncio.sleep(60)
            return {"success": True, "response": "never"}

        tasks.set_context(chat_fn=chat)
        row = self._row("r6", "t1")
        t = asyncio.create_task(runner._run_task("r6", row))
        deadline = time.time() + 5
        attempts = []
        while time.time() < deadline:
            attempts = db.query(
                "SELECT * FROM task_attempts WHERE run_id=? AND task_id=?",
                ("r6", "t1"))
            if attempts and attempts[0]["status"] == "running":
                break
            await asyncio.sleep(0.02)
        self.assertTrue(attempts and attempts[0]["status"] == "running",
                        "task_attempts 应已进入 running")

        runner._register_active("r6", "t1", t)
        found = await runner.cancel_active_task("r6", "t1", reason="manual_cancel")
        self.assertTrue(found)
        with self.assertRaises(asyncio.CancelledError):
            await t

        att = db.query("SELECT * FROM task_attempts WHERE run_id=? AND task_id=?",
                       ("r6", "t1"))[0]
        self.assertEqual(att["status"], "cancelled")
        self.assertEqual(att["error"], "cancelled: manual_cancel")
        self.assertIsNotNone(att["finished_at"])

        recs = db.query(
            "SELECT * FROM command_receipts WHERE task_id=? AND run_id=?",
            ("t1", "r6"))
        self.assertTrue(recs and recs[0]["state"] == "unknown",
                        "取消后 command_receipts 必须落 unknown")

        task = self._row("r6", "t1")
        self.assertEqual(task["tokens_source"], "unknown")
        self.assertIsNotNone(task["spent_ms"])
        self.assertGreaterEqual(task["spent_ms"], 0)

        # 路由层取消把状态与原因收口
        res = await tasks.cancel_task("r6", "t1", tasks.ControlIn(reason="manual_cancel"))
        self.assertEqual(res["status"], "cancelled")
        task = self._row("r6", "t1")
        self.assertEqual(task["status"], "cancelled")
        self.assertEqual(task["cancel_reason"], "manual_cancel")


class TestAuthzRoutes(unittest.TestCase):
    def test_task_control_routes_are_wired(self):
        import authz
        routes = (
            ("POST", "/api/tasks/{run_id}/tasks/{task_id}/cancel"),
            ("POST", "/api/tasks/{run_id}/tasks/{task_id}/pause"),
            ("POST", "/api/tasks/{run_id}/tasks/{task_id}/resume"),
        )
        for method, path in routes:
            self.assertEqual(authz.WRITE_ROUTE_SCOPES.get(("tasks", method, path)),
                             "hub.task.write", path)
            self.assertEqual(authz.WRITE_ROUTE_FINE_SCOPES.get(("tasks", method, path)),
                             "task.execute", path)
            self.assertIn(("tasks", method, path), authz.SIDE_EFFECT_ROUTES, path)


if __name__ == "__main__":
    unittest.main()
