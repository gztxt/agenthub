#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T3-04 智能调度（src/task_scheduler.py + runner/DAG 接线）。

守的判据：
1. **未指定调度元数据 ⇒ 既有行为零变化**：`decide` 返回 None，runner 不查库不换人。
2. **能力不匹配绝不派给该 agent**：auto/manual/agent_set 全都要过 `required_caps` 闸门；
   全不匹配时任务置 failed 且 chat_fn 一次都不调。
3. 模式：manual/auto/multi/agent_set；排序按成功率/负载/成本/任务类型命中可复现。
4. 截止时间、并发上限、不可派发、无 manifest 均正确跳过。
5. verifier：auto 选异于执行者的合格候选；显式指定需独立且可用。
6. DAG 校验：schedule_mode 非法 400；列表字段归一为列表。
"""
import asyncio
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import task_scheduler as sched   # noqa: E402
import tasks_dag                 # noqa: E402
from fastapi import HTTPException  # noqa: E402


def _mf(fs="read", shell=False, tools=None, timeout=60, limit=2, **kw):
    m = {"filesystem_access": fs, "shell_access": shell,
         "tools": tools if tools is not None else ["read"],
         "supported_modes": ["plan"], "supported_models": ["m1"],
         "permission_profile": "safe", "execution_timeout": timeout,
         "concurrency_limit": limit}
    m.update(kw)
    return m


class TestDecidePure(unittest.TestCase):
    def test_legacy_row_returns_none(self):
        row = {"agent_id": "claude", "task_type": ""}
        self.assertFalse(sched.scheduling_requested(row))
        self.assertIsNone(sched.decide(
            row, candidates=["claude"], manifests={"claude": _mf()}))

    def test_any_field_triggers_scheduling(self):
        base = {"agent_id": "a1"}
        for f, v in (("schedule_mode", "auto"), ("required_caps", ["fs:read"]),
                     ("allowed_agents", ["a1", "a2"]), ("verifier_agent", "a2")):
            row = dict(base, **{f: v})
            self.assertTrue(sched.scheduling_requested(row), f)

    def test_empty_json_text_is_not_scheduling(self):
        row = {"agent_id": "a1", "schedule_mode": "", "required_caps": "[]",
               "allowed_agents": "[]", "verifier_agent": ""}
        self.assertFalse(sched.scheduling_requested(row))
        row["required_caps"] = '["fs:read"]'
        self.assertTrue(sched.scheduling_requested(row))

    def test_auto_skips_capability_mismatch(self):
        row = {"agent_id": "a1", "required_caps": ["fs:write"]}
        dec = sched.decide(row, candidates=["a1", "a2"],
                           manifests={"a1": _mf("read"), "a2": _mf("read_write")})
        self.assertTrue(dec["ok"], dec)
        self.assertEqual(dec["agent_id"], "a2")
        self.assertIn("capability_mismatch:fs:write", dec["skipped"]["a1"])

    def test_all_mismatch_fails(self):
        row = {"agent_id": "a1", "required_caps": ["fs:write"]}
        dec = sched.decide(row, candidates=["a1"],
                           manifests={"a1": _mf("read")})
        self.assertFalse(dec["ok"])
        self.assertIn("capability_mismatch", dec["error"])
        self.assertIsNone(dec["agent_id"])

    def test_manual_also_enforces_caps(self):
        row = {"agent_id": "a1", "schedule_mode": "manual",
               "required_caps": ["fs:write"]}
        dec = sched.decide(row, candidates=["a1", "a2"],
                           manifests={"a1": _mf("read"), "a2": _mf("read_write")})
        self.assertFalse(dec["ok"])
        self.assertIsNone(dec["agent_id"])

    def test_unknown_capability_value_never_satisfies(self):
        row = {"agent_id": "a1", "required_caps": ["fs:read"]}
        dec = sched.decide(row, candidates=["a1"],
                           manifests={"a1": _mf(fs="unknown")})
        self.assertFalse(dec["ok"])

    def test_capability_tokens(self):
        m = _mf("read_write", shell=True, tools=["bash", "edit"],
                capabilities=["read_write"],
                supported_modes=["build"], supported_models=["m9"],
                permission_profile=["safe", "net"])
        self.assertEqual(sched.unmet_caps(m, ["fs:read", "fs:write", "shell:exec",
                                              "tool:bash", "mode:build",
                                              "model:m9", "permission:net",
                                              "tools:any", "read_write"]), [])
        self.assertEqual(sched.unmet_caps(m, ["tool:rm", "mode:plan", "perm:admin"]),
                         ["tool:rm", "mode:plan", "perm:admin"])
        self.assertTrue(sched.unmet_caps(None, ["fs:read"]))
        self.assertEqual(sched.unmet_caps(m, []), [])

    def test_manual_requires_agent(self):
        dec = sched.decide({"schedule_mode": "manual"},
                           candidates=["a1"], manifests={"a1": _mf()})
        self.assertFalse(dec["ok"])
        self.assertEqual(dec["error"], "missing_agent")

    def test_manual_uses_row_agent(self):
        dec = sched.decide({"agent_id": "a2", "schedule_mode": "manual"},
                           candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()})
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["agent_id"], "a2")
        self.assertTrue(dec["reason"].startswith("manual:"))

    def test_auto_prefers_success_rate(self):
        stats = {"a1": {"attempts": 3, "success": 0, "cost_total": 0},
                 "a2": {"attempts": 3, "success": 3, "cost_total": 0}}
        dec = sched.decide({"agent_id": "a1", "schedule_mode": "auto"},
                           candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()}, stats=stats)
        self.assertEqual(dec["agent_id"], "a2")

    def test_auto_penalizes_load(self):
        dec = sched.decide({"agent_id": "a1", "schedule_mode": "auto"},
                           candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()},
                           loads={"a1": 8, "a2": 0})
        self.assertEqual(dec["agent_id"], "a2")

    def test_auto_prefers_lower_cost(self):
        stats = {"a1": {"attempts": 2, "success": 2, "cost_total": 10.0},
                 "a2": {"attempts": 2, "success": 2, "cost_total": 0.0}}
        dec = sched.decide({"agent_id": "a1", "schedule_mode": "auto"},
                           candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()}, stats=stats)
        self.assertEqual(dec["agent_id"], "a2")

    def test_task_type_bucket_bonus(self):
        stats = {"a1": {"by_type": {}, "total": {"attempts": 4, "success": 4}},
                 "b1": {"by_type": {"code": {"attempts": 4, "success": 4}},
                        "total": {"attempts": 4, "success": 4}}}
        dec = sched.decide({"agent_id": "a1", "schedule_mode": "auto",
                            "task_type": "code"},
                           candidates=["a1", "b1"],
                           manifests={"a1": _mf(), "b1": _mf()}, stats=stats)
        self.assertEqual(dec["agent_id"], "b1")

    def test_multi_prefers_lowest_load(self):
        stats = {"a1": {"attempts": 9, "success": 9, "cost_total": 0},
                 "a2": {"attempts": 1, "success": 0, "cost_total": 0}}
        dec = sched.decide({"schedule_mode": "multi"},
                           candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()},
                           stats=stats, loads={"a1": 2, "a2": 0})
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["agent_id"], "a2")
        self.assertTrue(dec["reason"].startswith("multi:"))

    def test_agent_set_restricts_pool(self):
        stats = {"a1": {"attempts": 9, "success": 9, "cost_total": 0},
                 "a2": {"attempts": 1, "success": 0, "cost_total": 0}}
        dec = sched.decide({"schedule_mode": "agent_set",
                            "allowed_agents": ["a2"]},
                           candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()}, stats=stats)
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["agent_id"], "a2")

    def test_unknown_mode_and_empty_set(self):
        dec = sched.decide({"schedule_mode": "magic"},
                           candidates=["a1"], manifests={"a1": _mf()})
        self.assertFalse(dec["ok"])
        self.assertEqual(dec["error"], "unknown_mode:magic")
        dec2 = sched.decide({"schedule_mode": "agent_set"},
                            candidates=["a1"], manifests={"a1": _mf()})
        self.assertFalse(dec2["ok"])
        self.assertEqual(dec2["error"], "empty_agent_set")

    def test_not_dispatchable_and_no_manifest(self):
        dec = sched.decide({"schedule_mode": "agent_set",
                            "allowed_agents": ["a1", "a2"]},
                           candidates=["a2"],
                           manifests={"a1": _mf(), "a2": _mf()})
        self.assertEqual(dec["agent_id"], "a2")
        self.assertEqual(dec["skipped"]["a1"], "not_dispatchable")
        dec2 = sched.decide({"schedule_mode": "agent_set",
                             "allowed_agents": ["a1", "a2"]},
                            candidates=["a1", "a2"],
                            manifests={"a2": _mf()})
        self.assertEqual(dec2["agent_id"], "a2")
        self.assertEqual(dec2["skipped"]["a1"], "no_manifest")

    def test_deadline_skips(self):
        row = {"schedule_mode": "auto"}
        dec = sched.decide(row, candidates=["a1"], manifests={"a1": _mf()},
                           remaining_s=0)
        self.assertFalse(dec["ok"])
        self.assertEqual(dec["skipped"]["a1"], "deadline_passed")
        dec2 = sched.decide(row, candidates=["a1"], manifests={"a1": _mf(timeout=60)},
                            remaining_s=10)
        self.assertFalse(dec2["ok"])
        self.assertEqual(dec2["skipped"]["a1"], "deadline_insufficient")

    def test_concurrency_limit_skips(self):
        dec = sched.decide({"schedule_mode": "auto"},
                           candidates=["a1", "a2"],
                           manifests={"a1": _mf(limit=2), "a2": _mf(limit=2)},
                           loads={"a1": 2, "a2": 0})
        self.assertEqual(dec["agent_id"], "a2")
        self.assertEqual(dec["skipped"]["a1"], "concurrency_limit_reached")

    def test_verifier_auto_picks_other(self):
        row = {"schedule_mode": "auto", "verifier_agent": "auto"}
        dec = sched.decide(row, candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()})
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["agent_id"], "a1")
        self.assertEqual(dec["verifier_agent"], "a2")
        # 只有一个候选 ⇒ auto verifier 不可得
        dec2 = sched.decide(row, candidates=["a1"], manifests={"a1": _mf()})
        self.assertFalse(dec2["ok"])
        self.assertEqual(dec2["error"], "verifier_unavailable")

    def test_verifier_explicit_rules(self):
        base = {"schedule_mode": "auto"}
        dec = sched.decide(dict(base, verifier_agent="a2"),
                           candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()})
        self.assertEqual(dec["verifier_agent"], "a2")
        same = sched.decide(dict(base, verifier_agent="a1"),
                            candidates=["a1", "a2"],
                            manifests={"a1": _mf(), "a2": _mf()})
        self.assertFalse(same["ok"])
        self.assertEqual(same["error"], "verifier_not_independent")
        miss = sched.decide(dict(base, verifier_agent="zz"),
                            candidates=["a1", "a2"],
                            manifests={"a1": _mf(), "a2": _mf()})
        self.assertFalse(miss["ok"])
        self.assertEqual(miss["error"], "verifier_unavailable")


class TestDagValidation(unittest.TestCase):
    def test_schedule_fields_normalized(self):
        items = [{"id": "t1", "task": "do x", "agent_id": "claude",
                  "task_type": " code ", "schedule_mode": "AUTO",
                  "allowed_agents": "claude, jcode",
                  "required_caps": ["fs:read"], "verifier_agent": "jcode"}]
        out = tasks_dag._validate_dag(items, {"claude", "jcode"}, "claude")
        n = out[0]
        self.assertEqual(n["task_type"], "code")
        self.assertEqual(n["schedule_mode"], "auto")
        self.assertEqual(n["allowed_agents"], ["claude", "jcode"])
        self.assertEqual(n["required_caps"], ["fs:read"])
        self.assertEqual(n["verifier_agent"], "jcode")

    def test_unknown_mode_raises_400(self):
        items = [{"id": "t1", "task": "do x", "agent_id": "claude",
                  "schedule_mode": "magic"}]
        with self.assertRaises(HTTPException) as ctx:
            tasks_dag._validate_dag(items, {"claude"}, "claude")
        self.assertEqual(ctx.exception.status_code, 400)


class TestRunnerIntegration(unittest.TestCase):
    def setUp(self):
        import db
        import tasks
        import tasks_runner as runner

        self.db, self.tasks, self.runner = db, tasks, runner
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0sched-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_task_columns()
        self._saved_start = runner._start_runner
        runner._start_runner = lambda rid: None
        self._saved_ctx = sched.default_context
        self.calls = []

        async def chat(agent_id, message, trace_id=None):
            self.calls.append(agent_id)
            return {"success": True, "response": "real answer"}
        tasks.set_context(chat_fn=chat)
        self.addCleanup(self._restore)

    def _restore(self):
        sched.default_context = self._saved_ctx
        self.db._conn = self._saved
        self.runner._start_runner = self._saved_start
        self.tasks.set_context(chat_fn=None)

    def _insert(self, run_id, tid, **extra):
        now = self.tasks._now()
        cols = {"task_type": "", "schedule_mode": "", "allowed_agents": "[]",
                "required_caps": "[]", "verifier_agent": ""}
        cols.update(extra)
        self.db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,created_at,updated_at,task_type,schedule_mode,allowed_agents,"
            "required_caps,verifier_agent)"
            " VALUES(?,?,?,?,?,?,?,'pending','nonempty',?,?,?,?,?,?,?)",
            (run_id, tid, run_id, "g", "do " + tid, cols.pop("agent_id", "claude"),
             "[]", now, now, cols["task_type"], cols["schedule_mode"],
             cols["allowed_agents"], cols["required_caps"], cols["verifier_agent"]))
        if extra.get("attempts"):
            self.db.execute("UPDATE tasks SET attempts=? WHERE task_id=?",
                            (int(extra["attempts"]), tid))

    def _row(self, tid):
        return self.db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def _run(self, tid):
        row = self._row(tid)
        asyncio.run(self.tasks._run_task(row["run_id"], row))
        return self._row(tid)

    def _ctx(self, **over):
        ctx = {"candidates": ["a1", "a2"],
               "manifests": {"a1": _mf("read"), "a2": _mf("read_write")},
               "stats": {}, "loads": {}, "remaining_s": None}
        ctx.update(over)
        return lambda row, run_id=None, assigned_loads=None: dict(ctx)

    def test_capability_mismatch_never_dispatched(self):
        sched.default_context = self._ctx(
            candidates=["a1"], manifests={"a1": _mf("read")})
        self._insert("r1", "t1", agent_id="a1", schedule_mode="auto",
                     required_caps='["fs:write"]')
        row = self._run("t1")
        self.assertEqual(self.calls, [])
        self.assertEqual(row["status"], "failed")
        self.assertTrue(str(row["error"]).startswith("schedule_failed:"))
        self.assertIn("capability_mismatch", row["error"])
        self.assertEqual(row["agent_id"], "a1")

    def test_legacy_row_unchanged(self):
        def boom(*a, **k):
            raise AssertionError("legacy 行不应触发调度器查询")
        sched.default_context = boom
        self._insert("r1", "t1", agent_id="a1")
        row = self._run("t1")
        self.assertEqual(self.calls, ["a1"])
        self.assertFalse(str(row.get("schedule_reason") or "").startswith("auto:"))

    def test_success_reassigns_capable_agent(self):
        sched.default_context = self._ctx()
        self._insert("r1", "t1", agent_id="a1", schedule_mode="auto",
                     required_caps='["fs:write"]')
        row = self._run("t1")
        self.assertEqual(self.calls, ["a2"])
        self.assertEqual(row["agent_id"], "a2")
        self.assertTrue(str(row["schedule_reason"]).startswith("auto:"))

    def test_retry_attempts_skip_rescheduling(self):
        def boom(*a, **k):
            raise AssertionError("attempts>0 不应重新调度")
        sched.default_context = boom
        self._insert("r1", "t1", agent_id="a1", schedule_mode="auto",
                     required_caps='["fs:write"]', attempts=1)
        row = self._run("t1")
        self.assertEqual(self.calls, ["a1"])
        self.assertEqual(row["agent_id"], "a1")

    def test_apply_schedule_reentry_guard(self):
        def boom(*a, **k):
            raise AssertionError("_schedule_done 不应重复决策")
        sched.default_context = boom
        row = {"run_id": "r1", "task_id": "t1", "agent_id": "a1",
               "schedule_mode": "auto", "_schedule_done": True}
        self.assertTrue(self.runner._apply_schedule("r1", row))


if __name__ == "__main__":
    unittest.main()
