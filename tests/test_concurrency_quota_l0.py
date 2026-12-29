#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-13 全局并发配额（src/tasks_runner.py + src/tiercfg.py）。

守的判据：

1. **进程级 per-agent 帽**：`tasks_tiers.MAX_CONCURRENCY` 是**每条 run** 各一份，
   两条 run 同时扇出到同一 agent 会叠加成 N×MAX_CONCURRENCY。帽存在时两条 run
   共用后，单 agent 同时在跑的任务数不得超过帽值。
2. **可经 env 调**：`TASK_AGENT_CONCURRENCY` 改 1 ⇒ 实际并发降到 1；`0/off` ⇒ 关闭。
3. **读不到/非法 ⇒ 不挡但记错**：`TASK_AGENT_CONCURRENCY=abc` 时任务照常跑完，
   `tiercfg.agent_concurrency_cap()` 回 `(0, "invalid:abc")`，runner 记 WARNING。
4. **排队必须可见**：等 agent 帽的任务落 `task_exec/parked`，`detail.reason` 为
   `agent_quota_wait`；等 provider 窗口落 `provider_blocked_wait` /
   `provider_blocked_timeout`（复用 execsem 已登记的事件面，不新增词）。
5. **既有路径不变**：单 run + `MAX_CONCURRENCY=1` 仍然串行，且不会出现帽排队事件。

分层口径（tests/tiers.py）：临时 db + 假 chat_fn + `_start_runner` 置桩，
不起服务、不连网、零 SKIP。
"""
import asyncio
import json
import os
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
import tasks_gate as gate
import tasks_runner as runner  # noqa: E402
import tiercfg     # noqa: E402

_ENV_KEYS = ("TASK_AGENT_CONCURRENCY", "TASK_PROVIDER_WAIT_S", "TASK_QUOTA_GATE")


class _Tracker:
    """假 chat_fn：记录同时在跑的调用数（同一事件循环内，读写之间无 await ⇒ 无需锁）。"""

    def __init__(self, delay=0.1):
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self.calls = 0

    async def chat(self, agent_id, message, trace_id=None):
        self.active += 1
        self.calls += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        return {"success": True, "response": "real answer"}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0quota-"))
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
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        gate._agent_gates.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved
        tiers.MAX_CONCURRENCY = self._saved_conc
        tiers.LOOP_SLEEP_S = self._saved_sleep
        tiers.AUTO_ACCEPT = self._saved_auto
        runner._start_runner = self._saved_start
        gate._agent_gates.clear()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        tasks.set_context(chat_fn=None)

    # ── 夹具 ──────────────────────────────────────────────────────────
    def _insert_run(self, run_id):
        now = tasks._now()
        db.execute("INSERT INTO task_runs(run_id,goal,origin,created_at,desired_state)"
                   " VALUES(?,?,?,?,?)", (run_id, "g", "test", now, "running"))

    def _insert(self, run_id, tid, deps=(), status="pending", agent="claude",
                model_planned=None):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,error,output,created_at,updated_at,model_planned)"
            " VALUES(?,?,?,?,?,?,?,?,'nonempty',?,?,?,?,?)",
            (run_id, tid, run_id, "g", "do " + tid, agent, json.dumps(list(deps)),
             status, None, None, now, now, model_planned))

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def _parked_reasons(self):
        out = []
        for r in db.query("SELECT detail FROM profile_events"
                          " WHERE source='task_exec' AND status='parked'"):
            try:
                out.append(json.loads(r["detail"] or "{}").get("reason"))
            except Exception:
                out.append(None)
        return out

    def _run_all(self, *run_ids):
        async def go():
            await asyncio.gather(*(tasks._execute_run(rid) for rid in run_ids))
        asyncio.run(go())


class TestAgentCapTiercfg(unittest.TestCase):
    """帽值解析本身（纯函数，不需 db）。"""

    def tearDown(self):
        for k in _ENV_KEYS:
            os.environ.pop(k, None)

    def test_default_is_two(self):
        os.environ.pop("TASK_AGENT_CONCURRENCY", None)
        self.assertEqual(tiercfg.agent_concurrency_cap(), (2, ""))

    def test_env_overrides(self):
        os.environ["TASK_AGENT_CONCURRENCY"] = "3"
        self.assertEqual(tiercfg.agent_concurrency_cap(), (3, ""))

    def test_explicit_off(self):
        os.environ["TASK_AGENT_CONCURRENCY"] = "off"
        self.assertEqual(tiercfg.agent_concurrency_cap(), (0, ""))

    def test_invalid_records_error_but_does_not_raise(self):
        os.environ["TASK_AGENT_CONCURRENCY"] = "abc"
        self.assertEqual(tiercfg.agent_concurrency_cap(), (0, "invalid:abc"))
        os.environ["TASK_AGENT_CONCURRENCY"] = "-1"
        self.assertEqual(tiercfg.agent_concurrency_cap(),
                         (0, "invalid:negative:-1"))

    def test_tiers_source_exposes_cap(self):
        os.environ["TASK_AGENT_CONCURRENCY"] = "2"
        src = tiercfg.tiers_source()
        self.assertEqual(src["agent_concurrency"], 2)
        self.assertEqual(src["agent_concurrency_error"], "")


class TestAgentCapAcrossRuns(_Base):
    def test_two_runs_share_one_agent_cap(self):
        """双 run 同 agent 扇出：帽 2 不许被击穿，且至少一轮真的并行到 2。

        为什么允许重试（2026-12-13 补）：「并行到 2」依赖两条 run 的扇出在**时间上真重叠**。
        带载机器上两条 run 的启动偶尔错开一个 `LOOP_SLEEP_S`，这一轮就只能观测到 1 ——
        全量闸门实测偶发 `1 != 2` 拦提交，而单跑本文件稳定通过（属观测抖动，非并发缺陷）。
        因此拆成两条判据：

        · **硬约束**：任何一轮 `max_active` 都不得 > 2 —— 击穿就是真缺陷，立即判红；
        · **软观测**：三轮之内至少一轮触及 2 —— 真被串行化时三轮都是 1，照样判红。

        这样既不放过「帽失效」，也不把「这一轮没重叠上」当成 bug 拦提交。
        """
        os.environ["TASK_AGENT_CONCURRENCY"] = "2"
        peaks = []
        for attempt in range(3):
            tr = _Tracker(delay=0.1)
            tasks.set_context(chat_fn=tr.chat)
            rids = ("a%d-r1" % attempt, "a%d-r2" % attempt)
            for rid in rids:
                self._insert_run(rid)
                for i in range(3):
                    self._insert(rid, "%s-t%d" % (rid, i))
            self._run_all(*rids)

            # 硬约束：先判帽是否被击穿（这条任何一轮都不许过）
            self.assertLessEqual(
                tr.max_active, 2,
                "第 %d 轮：per-agent 帽 2 被击穿（两条 run 叠加成 N×MAX_CONCURRENCY" 
                " ⇒ max_active=%d）" % (attempt + 1, tr.max_active))
            self.assertEqual(tr.calls, 6, "第 %d 轮：每个任务都必须跑到一次" % (attempt + 1))
            for rid in rids:
                for i in range(3):
                    self.assertEqual(self._row("%s-t%d" % (rid, i))["status"], "success")
            peaks.append(tr.max_active)
            if tr.max_active >= 2:
                break

        self.assertGreaterEqual(max(peaks), 2,
                                "3 轮都没并行到帽上限（峰值 %s）⇒ 扇出疑似被串行化" % peaks)
        self.assertIn("agent_quota_wait", self._parked_reasons(),
                      "排队必须落事件（task_exec/parked + reason=agent_quota_wait）")

    def test_cap_is_adjustable_via_env(self):
        os.environ["TASK_AGENT_CONCURRENCY"] = "1"
        tr = _Tracker(delay=0.05)
        tasks.set_context(chat_fn=tr.chat)
        for rid in ("r1", "r2"):
            self._insert_run(rid)
            for i in range(2):
                self._insert(rid, "%s-t%d" % (rid, i))
        self._run_all("r1", "r2")
        self.assertEqual(tr.calls, 4)
        self.assertEqual(tr.max_active, 1, "TASK_AGENT_CONCURRENCY=1 未被遵守")

    def test_invalid_cap_does_not_block_but_logs(self):
        """帽值非法 ⇒ 不挡（任务照跑），但必须记错（返回 error + runner WARNING）。"""
        os.environ["TASK_AGENT_CONCURRENCY"] = "abc"
        tr = _Tracker(delay=0.02)
        tasks.set_context(chat_fn=tr.chat)
        self._insert_run("r1")
        self._insert("r1", "t1")
        with self.assertLogs("tasks_runner", level="WARNING") as cm:
            self._run_all("r1")
        self.assertEqual(self._row("t1")["status"], "success", "读不到帽值不许挡任务")
        self.assertTrue(any("task_quota" in line for line in cm.output),
                        "不挡但记错：必须留下 task_quota WARNING")

    def test_single_run_one_concurrency_unchanged(self):
        """兼容铁律：单 run + MAX_CONCURRENCY=1 的既有串行行为不变。"""
        tiers.MAX_CONCURRENCY = 1
        tr = _Tracker(delay=0.02)
        tasks.set_context(chat_fn=tr.chat)
        self._insert_run("r1")
        for i in range(3):
            self._insert("r1", "t%d" % i)
        self._run_all("r1")
        self.assertEqual(tr.calls, 3)
        self.assertEqual(tr.max_active, 1, "MAX_CONCURRENCY=1 的串行语义被改变")
        self.assertNotIn("agent_quota_wait", self._parked_reasons(),
                         "单 run 串行路径不该冒出帽排队事件")


class TestProviderWindow(_Base):
    """已知 429 窗口内先排队；预算耗尽照常派发但落 timeout 事件。"""

    def _patch_blocked(self, side_effect):
        from unittest import mock
        patcher = mock.patch("magpie_client.blocked_providers", side_effect=side_effect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_waits_for_provider_window_then_runs(self):
        os.environ["TASK_QUOTA_GATE"] = "1"
        os.environ["TASK_PROVIDER_WAIT_S"] = "1"
        calls = {"n": 0}

        def fake():
            calls["n"] += 1
            return ({"provA": "429"}, "") if calls["n"] == 1 else ({}, "")

        self._patch_blocked(fake)
        tr = _Tracker(delay=0.01)
        tasks.set_context(chat_fn=tr.chat)
        self._insert_run("r1")
        self._insert("r1", "t1", model_planned="provA/m1")
        self._run_all("r1")

        self.assertEqual(self._row("t1")["status"], "success")
        self.assertGreaterEqual(calls["n"], 2, "被挡窗口内必须轮询等待，而非直接派发")
        self.assertIn("provider_blocked_wait", self._parked_reasons())

    def test_budget_exhaustion_dispatches_and_records_timeout(self):
        os.environ["TASK_QUOTA_GATE"] = "1"
        os.environ["TASK_PROVIDER_WAIT_S"] = "0.15"
        self._patch_blocked(lambda: ({"provA": "429"}, ""))
        tr = _Tracker(delay=0.01)
        tasks.set_context(chat_fn=tr.chat)
        self._insert_run("r1")
        self._insert("r1", "t1", model_planned="provA/m1")
        self._run_all("r1")

        self.assertEqual(self._row("t1")["status"], "success",
                         "排队是优化，预算耗尽不许把 run 卡死")
        self.assertIn("provider_blocked_timeout", self._parked_reasons())

    def test_gate_off_never_imports_or_waits(self):
        """闸门关（默认）⇒ 不查 provider、不排队，既有行为不变。"""
        os.environ["TASK_AGENT_CONCURRENCY"] = "0"
        tr = _Tracker(delay=0.01)
        tasks.set_context(chat_fn=tr.chat)
        self._insert_run("r1")
        self._insert("r1", "t1", model_planned="provA/m1")
        self._run_all("r1")
        self.assertEqual(self._row("t1")["status"], "success")
        self.assertNotIn("provider_blocked_wait", self._parked_reasons())


if __name__ == "__main__":
    unittest.main()
