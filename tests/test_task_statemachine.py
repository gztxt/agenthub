#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：任务状态机（src/tasks.py）P0-3 —— 等待态 / 预算 / 执行者不得自证 success。

【本文件守五条】
1. **执行者不得自证 success**：回包 `success=True` 但产物过不了 `verifier` ⇒ **不得**置 success
   （负向 RED→GREEN；这是 P0-3 的主判据）。
2. **等待态是一等状态**：执行者回「等人/等批」⇒ 任务进 waiting_*，**不是** running；
   同一 run 里其它任务照常推进（不占死并发槽、不把整条 run 卡死）。
3. **等待态不触发「疑似悬挂」**：下游 pending 只是**被上游等待**，不得被误判为调度死锁。
4. **预算**：`budget_ms` 只在超限时把任务置 failed，不静默放过（纯函数单测 + 集成各一）。
5. 状态枚举是契约：terminal / parked / active 三组互不重叠。

分层口径（tests/tiers.py）：临时 db + 假 chat_fn，不起服务、不连网、零 SKIP。
"""
import asyncio
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db      # noqa: E402
import tasks   # noqa: E402
import tasks_tiers as tiers    # noqa: E402 —— 常量定义处（打桩必须打在原件）
import tasks_runner as runner  # noqa: E402 —— _start_runner 定义处
import tasks_recovery as recovery_mod  # noqa: E402  拆分阶段6 patch 点（resume 路径）


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0tasks-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        self._saved_conc = tiers.MAX_CONCURRENCY
        self._saved_sleep = tiers.LOOP_SLEEP_S
        tiers.MAX_CONCURRENCY = 1
        tiers.LOOP_SLEEP_S = 0.01
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved
        tiers.MAX_CONCURRENCY = self._saved_conc
        tiers.LOOP_SLEEP_S = self._saved_sleep
        tasks.set_context(chat_fn=None)

    def _insert(self, run_id, tid, deps=(), *, verify_kind="nonempty",
                budget_ms=None, budget_tokens=None, prompt=None,
                attempts=None):
        """`attempts` 默认 = `MAX_AUTO_RETRY`（重试额度已用完）。

        2026-10-22 批 B3 起，「可修复的验证失败」会先自动重试一次（`status` 停在
        `pending` + `attempts=1`），再失败才落 `failed`。本文件的既有用例断言的是
        **最终态**（failed / insufficient 不放行），不是「第一次尝试的中间态」，
        所以默认把额度设成已用完，保持它们原意不变；
        「第一次失败应当先重试」由 `test_repairable_failure_schedules_one_retry` 单独钉。
        """
        now = tasks._now()
        att = tasks.MAX_AUTO_RETRY if attempts is None else int(attempts)
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,budget_ms,budget_tokens,attempts,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?,?,?)",
            (run_id, tid, run_id, "g", prompt or ("do " + tid), "claude",
             tasks.json.dumps(list(deps)), verify_kind, budget_ms, budget_tokens,
             att, now, now))

    def _status(self, tid):
        return db.query("SELECT status,error,output FROM tasks WHERE task_id=?", (tid,))[0]

    def _set_chat(self, mapping, default=None):
        """mapping: {子串: 回包}；按 message 里是否含子串选回包。"""
        default = default if default is not None else {"success": True, "response": "default-ok"}

        async def chat(agent_id, message, trace_id=None):
            for key, val in mapping.items():
                if key in message:
                    return val
            return default
        tasks.set_context(chat_fn=chat)

    def _run_once(self, run_id):
        asyncio.run(tasks._execute_run(run_id))

    def _run_task_once(self, tid):
        row = db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]
        asyncio.run(tasks._run_task(row["run_id"], row))


class TestStatusEnum(unittest.TestCase):
    def test_terminal_parked_active_partition(self):
        t = set(tasks.TERMINAL_STATUSES)
        p = set(tasks.PARKED_STATUSES)
        s = set(tasks.SUBMITTED_STATUSES)          # P1-4 待接受态：第四组
        self.assertEqual(set(), t & p, "终态与等待态不得重叠")
        self.assertEqual(set(), t & s, "终态与待接受态不得重叠")
        self.assertEqual(set(), p & s, "等待态与待接受态不得重叠（出口不同：/resume vs /accept）")
        for x in ("success", "failed", "blocked", "cancelled"):
            self.assertIn(x, t)
        for x in ("waiting_input", "waiting_approval", "paused"):
            self.assertIn(x, p)
        for x in ("submitted",):
            self.assertIn(x, s)
        self.assertEqual(set(tasks.TASK_STATUSES),
                         t | p | s | {"pending", "running", "verifying"})


#: P0-3 之前的 tasks 表形态（无 verify_kind/budget 列）—— 用来验幂等 ALTER 迁移。
_OLD_TASKS_SCHEMA = """
CREATE TABLE tasks (
    run_id TEXT NOT NULL, task_id TEXT NOT NULL, trace_id TEXT, goal TEXT,
    prompt TEXT NOT NULL, agent_id TEXT, deps TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending', output TEXT, error TEXT,
    started_at TEXT, finished_at TEXT, duration_ms INTEGER,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, task_id)
);
"""

_NEW_TASK_COLUMNS = ("verify_kind", "verify_expect", "budget_ms", "budget_tokens",
                     "spent_ms", "spent_tokens")


class TestMigration(_Base):
    """存量库迁移：新增列靠幂等 ALTER，**不动既有行**（旧行 budget=NULL=不限）。"""

    def test_existing_tasks_table_gets_new_columns_without_touching_rows(self):
        db.execute_script("DROP TABLE IF EXISTS tasks")
        db.execute_script(_OLD_TASKS_SCHEMA)
        db.execute("INSERT INTO tasks(run_id,task_id,prompt,status,created_at,updated_at)"
                   " VALUES('r','t','p','success','a','a')")
        tasks.ensure_schema()
        cols = {r["name"] for r in db.query("PRAGMA table_info(tasks)")}
        for c in _NEW_TASK_COLUMNS:
            self.assertIn(c, cols, "存量库缺列 %s" % c)
        row = db.query("SELECT * FROM tasks WHERE task_id='t'")[0]
        self.assertEqual(row["status"], "success", "迁移不得改动既有行")
        self.assertEqual(row["verify_kind"], "nonempty", "新增列应取 DEFAULT")
        self.assertIsNone(row["budget_ms"], "旧行预算为 NULL＝不设限")

    def test_ensure_schema_is_idempotent(self):
        tasks.ensure_schema()
        tasks.ensure_schema()
        cols = {r["name"] for r in db.query("PRAGMA table_info(tasks)")}
        self.assertIn("verify_kind", cols)


class TestVerifierGate(_Base):
    """验收① ：未过 Verifier 不得置 success。"""

    def test_runner_success_with_empty_output_is_not_success(self):
        self._insert("r1", "t1")
        self._set_chat({"do t1": {"success": True, "response": "   "}})
        self._run_task_once("t1")
        row = self._status("t1")
        self.assertEqual(row["status"], "failed",
                         "执行者自称 success 但产物为空 ⇒ 不得置 success")
        self.assertIn("empty_output", row["error"])

    def test_repairable_failure_schedules_one_retry(self):
        """B3：可修复的验证失败**先重试一次**，而不是直接判死。

        反例边界同样在这里钉住：重试后 `status` 是 `pending`（会被 runner 重新派发），
        **绝不是 `success`** —— 「自动重试」不许被读成「自动放行」。
        """
        self._insert("r6", "t1", attempts=0)
        self._set_chat({"do t1": {"success": True, "response": "   "}})
        self._run_task_once("t1")
        row = db.query("SELECT status,attempts,error FROM tasks WHERE task_id='t1'")[0]
        self.assertEqual(row["status"], "pending", "可修复失败应先排队重试")
        self.assertEqual(row["attempts"], 1)
        self.assertIn("自动重试 1/%d" % tasks.MAX_AUTO_RETRY, row["error"])

    def test_runner_success_with_valid_output_is_success(self):
        self._insert("r2", "t1")
        self._set_chat({"do t1": {"success": True, "response": "real answer"}})
        self._run_task_once("t1")
        self.assertEqual(self._status("t1")["status"], "success")

    def test_kind_json_array_rejects_non_json_output(self):
        self._insert("r3", "t1", verify_kind="json_array")
        self._set_chat({"do t1": {"success": True, "response": "plain text"}})
        self._run_task_once("t1")
        row = self._status("t1")
        self.assertEqual(row["status"], "failed")
        self.assertIn("json", row["error"].lower())

    def test_missing_output_is_insufficient_and_not_success(self):
        self._insert("r4", "t1")
        self._set_chat({"do t1": {"success": True, "response": None}})
        self._run_task_once("t1")
        row = self._status("t1")
        self.assertEqual(row["status"], "failed")
        self.assertIn("insufficient", row["error"])

    def test_unknown_verify_kind_is_not_success(self):
        self._insert("r5", "t1", verify_kind="no_such_kind")
        self._set_chat({"do t1": {"success": True, "response": "anything"}})
        self._run_task_once("t1")
        row = self._status("t1")
        self.assertEqual(row["status"], "failed")
        self.assertIn("insufficient", row["error"])


class TestWaitingState(_Base):
    """验收② ：等待态释放执行资源。"""

    def test_waiting_input_parks_without_blocking_sibling(self):
        self._insert("rw", "t1")
        self._insert("rw", "t2")
        self._set_chat({"do t1": {"waiting": "waiting_input"},
                        "do t2": {"success": True, "response": "sibling-ok"}})
        self._run_once("rw")            # 并发=1：等待态不释放则 t2 永远跑不完
        self.assertEqual(self._status("t1")["status"], "waiting_input")
        self.assertEqual(self._status("t2")["status"], "success",
                         "等待态必须让出执行资源，兄弟任务应照常完成")

    def test_waiting_task_is_not_running(self):
        self._insert("rw2", "t1")
        self._set_chat({"do t1": {"waiting": "waiting_approval"}})
        self._run_task_once("t1")
        self.assertEqual(self._status("t1")["status"], "waiting_approval")

    def test_downstream_of_waiting_is_not_declared_deadlocked(self):
        """下游 pending 只是被上游等待，不得被误判成「疑似悬挂」。"""
        self._insert("rw3", "t1")
        self._insert("rw3", "t2", deps=("t1",))
        self._set_chat({"do t1": {"waiting": "waiting_input"}})
        self._run_once("rw3")
        self.assertEqual(self._status("t1")["status"], "waiting_input")
        self.assertEqual(self._status("t2")["status"], "pending",
                         "上游在等待时下游应保持 pending，而不是 failed")

    def test_resume_requeues_waiting_tasks(self):
        self._insert("rw4", "t1")
        db.execute("UPDATE tasks SET status='waiting_input' WHERE task_id='t1'")
        calls = []
        self._saved_start = runner._start_runner
        runner._start_runner = lambda rid: calls.append(rid)
        try:
            n = tasks.requeue_waiting("rw4")
        finally:
            runner._start_runner = self._saved_start
        self.assertEqual(n, 1)
        self.assertEqual(self._status("t1")["status"], "pending")


class TestExecutorCannotSelfDeny(_Base):
    """§7-④：「执行者不得自证」是**双向**的 —— 自称失败也要被独立复核并留痕。

    旧行为：`success=False` ⇒ 直接 failed，**不看产物、不留复核结论** ⇒ 「其实产物合格」
    这种情形被静默掩盖（不可复核）。现：仍保守判 failed（不因产物非空就升级），
    但**必须**写下 `verdict`/`verify_reason`，裸的不一致另发 `mismatch` 事件。
    """

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def test_claimed_failure_with_good_output_records_mismatch(self):
        self._insert("rsd", "t1")
        self._set_chat({"do t1": {"success": False, "error": "boom",
                                   "response": "real answer"}})
        self._run_task_once("t1")
        r = self._row("t1")
        self.assertEqual("failed", r["status"], "失败方向仍保守：不因产物非空就升级")
        self.assertIsNone(r["verdict"], "P0-b 契约：没过 verifier 的路径 verdict 必须 NULL")
        self.assertIn("executor_claimed_failure", r["verify_reason"] or "")

    def test_claimed_failure_with_empty_output_records_insufficient(self):
        self._insert("rsd2", "t1")
        self._set_chat({"do t1": {"success": False, "error": "boom", "response": ""}})
        self._run_task_once("t1")
        r = self._row("t1")
        self.assertEqual("failed", r["status"])
        self.assertIsNone(r["verdict"])
        self.assertTrue(r["verify_reason"], "判不了也要写清原因")

    def test_mismatch_emits_profile_event(self):
        self._insert("rsd3", "t1")
        self._set_chat({"do t1": {"success": False, "error": "boom",
                                   "response": "real answer"}})
        self._run_task_once("t1")
        rows = db.query("SELECT status FROM profile_events WHERE source='task_exec'")
        self.assertIn("mismatch", [r["status"] for r in rows],
                      "自述与复核不一致必须发一条可查的事件")

    def test_no_mismatch_when_both_say_fail(self):
        self._insert("rsd4", "t1")
        self._set_chat({"do t1": {"success": False, "error": "boom", "response": ""}})
        self._run_task_once("t1")
        rows = db.query("SELECT status FROM profile_events WHERE source='task_exec'")
        self.assertNotIn("mismatch", [r["status"] for r in rows])

    def test_success_path_unaffected(self):
        self._insert("rsd5", "t1")
        self._set_chat({"do t1": {"success": True, "response": "ok"}})
        self._run_task_once("t1")
        r = self._row("t1")
        self.assertEqual("success", r["status"])
        self.assertEqual("pass", r["verdict"])


class TestWaitingSelfHeal(_Base):
    """§7-②：等待态不能**永久悬空** —— 有界等待 + 过期自动唤醒（或到上限就失败）。"""

    PAST = "2000-01-01T00:00:00+00:00"
    FUTURE = "2999-01-01T00:00:00+00:00"

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def test_waiting_result_records_deadline(self):
        self._insert("rw1", "t1")
        self._set_chat({"do t1": {"waiting": "waiting_input"}})
        self._run_task_once("t1")
        r = self._row("t1")
        self.assertEqual("waiting_input", r["status"])
        self.assertIsNotNone(r["wait_until"], "等待必须有期限，否则永久悬空")

    def test_expired_wait_is_requeued(self):
        self._insert("rw2", "t1")
        db.execute("UPDATE tasks SET status='waiting_input',wait_until=?,wake_count=0"
                   " WHERE task_id='t1'", (self.PAST,))
        started = []
        saved = recovery_mod._start_runner
        recovery_mod._start_runner = lambda rid: started.append(rid)
        self.addCleanup(lambda: setattr(recovery_mod, "_start_runner", saved))
        n = tasks.resume_expired_waits(now="2026-01-01T00:00:00+00:00")
        self.assertEqual(1, n)
        r = self._row("t1")
        self.assertEqual("pending", r["status"])
        self.assertEqual(1, r["wake_count"])
        self.assertIn("rw2", started, "唤醒后必须把 runner 重新拉起")

    def test_unexpired_wait_is_untouched(self):
        self._insert("rw3", "t1")
        db.execute("UPDATE tasks SET status='waiting_input',wait_until=?,wake_count=0"
                   " WHERE task_id='t1'", (self.FUTURE,))
        self.assertEqual(0, tasks.resume_expired_waits(now="2026-01-01T00:00:00+00:00"))
        self.assertEqual("waiting_input", self._row("t1")["status"])

    def test_exhausted_wakes_become_failed(self):
        self._insert("rw4", "t1")
        db.execute("UPDATE tasks SET status='waiting_input',wait_until=?,wake_count=?"
                   " WHERE task_id='t1'", (self.PAST, tasks.MAX_WAKES))
        tasks.resume_expired_waits(now="2026-01-01T00:00:00+00:00")
        r = self._row("t1")
        self.assertEqual("failed", r["status"], "唤醒次数到顶仍无输入 ⇒ 不再悬空")
        self.assertIn("等待超时", r["error"])

    def test_manual_resume_also_counts_a_wake(self):
        self._insert("rw5", "t1")
        db.execute("UPDATE tasks SET status='waiting_input',wait_until=?,wake_count=0"
                   " WHERE task_id='t1'", (self.FUTURE,))
        saved = runner._start_runner
        runner._start_runner = lambda rid: None
        self.addCleanup(lambda: setattr(tasks, "_start_runner", saved))
        tasks.requeue_waiting("rw5")
        r = self._row("t1")
        self.assertEqual(1, r["wake_count"], "人工唤醒也要计数（否则可无限悬空）")
        self.assertIsNone(r["wait_until"], "重新排队后旧期限必须清掉")


class TestVerifyingIsObservable(_Base):
    """§7-①：`verifying` 不能是「同一协程内的瞬时态」——外部必须**能读到**它。

    旧实现：置 `verifying` 后**同步**调 verifier 写回 ⇒ 协程从不 yield，DB 上那一瞬
    没人看得到 ⇒ 前端/监控永远只能看到 running→success/failed，无法区分
    「还没验」与「正在验」。
    """

    def test_external_reader_sees_verifying(self):
        import asyncio
        import threading
        import time
        self._insert("rv", "t1")
        self._set_chat({"do t1": {"success": True, "response": "ok"}})
        row = db.query("SELECT * FROM tasks WHERE task_id='t1'")[0]

        started, release = threading.Event(), threading.Event()
        orig = tasks.verifier.verify

        def slow_verify(kind, *, output=None, expect=None, **kw):
            started.set()
            release.wait(5)
            return orig(kind, output=output, expect=expect, **kw)
        tasks.verifier.verify = slow_verify
        self.addCleanup(lambda: setattr(tasks.verifier, "verify", orig))

        async def scenario():
            t = asyncio.create_task(tasks._run_task(row["run_id"], row))
            seen = None
            for _ in range(300):
                await asyncio.sleep(0.01)
                if db.query("SELECT status FROM tasks WHERE task_id='t1'")[0]["status"] == "verifying":
                    seen = "verifying"
                    break
                if t.done():
                    break
            release.set()
            await t
            return seen

        self.assertEqual("verifying", asyncio.run(scenario()),
                         "外部读不到 verifying ⇒ 这个态等于不存在")

    def test_verifying_is_timed(self):
        """验证耗时必须落库（否则「验证阶段有多慢」也无法度量）。"""
        self._insert("rv2", "t1")
        self._set_chat({"do t1": {"success": True, "response": "ok"}})
        self._run_task_once("t1")
        r = db.query("SELECT * FROM tasks WHERE task_id='t1'")[0]
        self.assertIsNotNone(r["verify_started_at"])
        self.assertIsNotNone(r["verify_ms"])


class TestRunBudget(_Base):
    """§7-③：预算不能只有任务粒度 —— run 级累计超限必须在**派发前**止损。"""

    def test_absent_budget_never_exceeds(self):
        self.assertIsNone(tasks.run_budget_exceeded("none"))

    def test_exceeded_by_ms(self):
        self._insert("rb1", "t1")
        db.execute("UPDATE tasks SET spent_ms=500 WHERE task_id='t1'")
        tasks.set_run_budget("rb1", budget_ms=100)
        self.assertIn("耗时", tasks.run_budget_exceeded("rb1") or "")

    def test_exceeded_by_tokens(self):
        self._insert("rb2", "t1")
        db.execute("UPDATE tasks SET spent_tokens=999 WHERE task_id='t1'")
        tasks.set_run_budget("rb2", budget_tokens=10)
        self.assertIn("token", tasks.run_budget_exceeded("rb2") or "")

    def test_set_run_budget_is_upsert(self):
        tasks.set_run_budget("rb3", budget_ms=100)
        tasks.set_run_budget("rb3", budget_ms=200)
        rows = db.query("SELECT budget_ms FROM task_run_budgets WHERE run_id='rb3'")
        self.assertEqual(1, len(rows), "同一 run 只许一行")
        self.assertEqual(200, rows[0]["budget_ms"])

    def test_run_budget_stops_downstream_pending(self):
        """t1 无依赖先跑；t2 依赖 t1。run 预算 0 ⇒ t1 跑完后 t2 **不得**再派发。"""
        self._insert("rb4", "t1")
        self._insert("rb4", "t2", deps=("t1",))
        tasks.set_run_budget("rb4", budget_ms=0)
        # 必须让 t1 **确实花掉时间**：假 chat 瞬间返回时 dur 可能是 0ms，`0 > 0` 不成立
        # ⇒ 用例会时红时绿（第一版就踩了）。sleep 20ms 把「已花超 0」变成确定性事实。
        import asyncio as _aio

        async def chat(agent_id, message, trace_id=None):
            await _aio.sleep(0.02)
            return {"success": True, "response": "ok"}
        tasks.set_context(chat_fn=chat)
        self._run_once("rb4")
        self.assertEqual("success", self._status("t1")["status"])
        r2 = self._status("t2")
        self.assertEqual("failed", r2["status"], "预算耗尽后下游不得再跑")
        self.assertIn("run 预算耗尽", r2["error"])


class TestBudget(_Base):
    def test_budget_exceeded_is_pure_and_typed(self):
        self.assertIsNone(tasks.budget_exceeded({"budget_ms": 1000, "budget_tokens": 100}, 10, 5))
        self.assertIn("耗时", tasks.budget_exceeded({"budget_ms": 100}, 101, 0) or "")
        self.assertIn("token", tasks.budget_exceeded({"budget_tokens": 10}, 1, 11) or "")
        self.assertIsNone(tasks.budget_exceeded({"budget_ms": None, "budget_tokens": None}, 9e9, 9e9))

    def test_over_budget_task_is_failed_not_success(self):
        self._insert("rb", "t1", budget_ms=0)

        async def slow_chat(agent_id, message, trace_id=None):
            await asyncio.sleep(0.02)
            return {"success": True, "response": "ok"}
        tasks.set_context(chat_fn=slow_chat)
        self._run_task_once("t1")
        row = self._status("t1")
        self.assertEqual(row["status"], "failed")
        self.assertIn("预算", row["error"])


if __name__ == "__main__":
    unittest.main()