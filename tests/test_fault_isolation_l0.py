#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T3-05 故障隔离（src/resilience.py FaultIsolation + 调度/runner/llm 接线）。

守的判据：
1. **熔断与恢复探测**：连续失败到阈值即 OPEN 拒派；冷却到期转 HALF_OPEN 只放一个探针；
   探针失败立刻重新 OPEN；探针连续成功到阈值合闸。
2. **不影响未熔断 agent**：a1 熔断时 a2 的 `allow()`、健康分、隔离原因都不变。
3. **429 不熔断**：限流只记 `rate_limited`，不计入失败窗口、不触发 OPEN。
4. **健康分/失败率/隔离原因**：窗口滑动、min_samples 门槛、failure_rate_high 与
   health_low 两条判定均可命中。
5. **provider 限流窗**：默认窗口、Retry-After 优先并封顶、只延长不缩短、过期归零。
6. **单 agent 并发上限**：set/get/clear；调度器 `agent_caps` 覆盖 manifest 上限；
   runner `_agent_gate` 优先采用隔离层帽值。
7. **env 闸门默认关闭**：未设 `HUB_FAULT_ISOLATION` 时调度/runner 接线零副作用；
   直调 `FaultIsolation` API 不受影响。
8. **调度跳过隔离 agent**：`faults` 命中的 agent 记 `isolated:<reason>`，其余照常选；
   全隔离时失败原因带隔离原因。
9. **provider 等待**：限流窗未解除时落 `provider_blocked_wait` 并等待；预算耗尽落
   `provider_blocked_timeout` 后照常派发。
10. **llm 429 登记**：开启隔离时 `_create_message` 遇 429 把 provider 写进限流窗。
"""
import asyncio
import os
import pathlib
import sys
import time
import types
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import llm                    # noqa: E402
import resilience             # noqa: E402
import task_scheduler as sched  # noqa: E402
import tasks_gate as gate_mod
import tasks_runner as runner   # noqa: E402


class FakeClock:
    def __init__(self, t0: float = 1000.0):
        self.t = t0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class _RateLimitError(Exception):
    def __init__(self, status: int = 429, msg: str = "rate limited"):
        super().__init__(msg)
        self.status = status


def _iso(clk=None, **kw):
    """小阈值、可注入时钟的隔离层，默认参数贴近生产语义。"""
    params = dict(clock=clk or FakeClock(), window=10, failure_threshold=3,
                  recovery_timeout_s=30, success_threshold=2,
                  failure_rate_high=0.6, health_low=0.3, min_samples=3,
                  provider_rate_limit_s=30)
    params.update(kw)
    return resilience.FaultIsolation(**params)


def _mf(limit=2):
    return {"filesystem_access": "read", "shell_access": False,
            "tools": ["read"], "supported_modes": ["plan"],
            "supported_models": ["m1"], "permission_profile": "safe",
            "execution_timeout": 60, "concurrency_limit": limit}


class TestBreakerAndRecovery(unittest.TestCase):
    def setUp(self):
        self.clk = FakeClock()
        self.iso = _iso(self.clk)

    def test_trips_at_threshold_and_does_not_affect_other_agent(self):
        for _ in range(3):
            self.iso.record_failure("a1", RuntimeError("boom"))
        self.assertEqual(resilience.OPEN, self.iso.state_of("a1"))
        self.assertFalse(self.iso.allow("a1"))
        self.assertEqual("circuit_open", self.iso.isolated_reason("a1"))
        # 未熔断的 agent 完全不受影响：无记录/有成功记录都放行且健康分 1.0
        self.assertTrue(self.iso.allow("a2"))
        self.assertEqual(resilience.CLOSED, self.iso.state_of("a2"))
        self.assertEqual(1.0, self.iso.health_score("a2"))
        self.assertEqual("", self.iso.isolated_reason("a2"))
        self.iso.record_success("a2")
        self.assertTrue(self.iso.allow("a2"))
        self.assertEqual(1.0, self.iso.health_score("a2"))
        self.assertEqual("", self.iso.isolated_reason("a2"))

    def test_below_threshold_stays_closed(self):
        for _ in range(2):
            self.iso.record_failure("a1", RuntimeError("boom"))
        self.assertEqual(resilience.CLOSED, self.iso.state_of("a1"))
        self.assertTrue(self.iso.allow("a1"))
        # min_samples=3 未达门槛：失败率再高也不给出隔离原因
        self.assertEqual("", self.iso.isolated_reason("a1"))

    def test_rate_limited_failures_never_open(self):
        for _ in range(5):
            self.iso.record_failure("a1", _RateLimitError(), rate_limited=True)
        self.assertEqual(resilience.CLOSED, self.iso.state_of("a1"))
        self.assertTrue(self.iso.allow("a1"))
        self.assertEqual(0.0, self.iso.failure_rate("a1"))
        self.assertEqual(1.0, self.iso.health_score("a1"))
        self.assertEqual("", self.iso.isolated_reason("a1"))
        row = self.iso.snapshot()["agents"][0]
        self.assertEqual(5, row["rate_limited"])
        self.assertEqual(0.0, row["failure_rate"])

    def test_open_rejects_until_cooldown_then_single_probe(self):
        for _ in range(3):
            self.iso.record_failure("a1", RuntimeError("boom"))
        self.clk.advance(29.0)
        self.assertEqual(resilience.OPEN, self.iso.state_of("a1"))
        self.assertFalse(self.iso.allow("a1"))
        self.clk.advance(1.0)
        self.assertEqual(resilience.HALF_OPEN, self.iso.state_of("a1"))
        self.assertTrue(self.iso.allow("a1"))
        self.assertFalse(self.iso.allow("a1"))
        self.assertEqual("recovery_probe_busy", self.iso.isolated_reason("a1"))

    def test_probe_failure_reopens_immediately(self):
        for _ in range(3):
            self.iso.record_failure("a1", RuntimeError("boom"))
        self.clk.advance(30.0)
        self.assertTrue(self.iso.allow("a1"))
        self.iso.record_failure("a1", RuntimeError("probe failed"))
        self.assertEqual(resilience.OPEN, self.iso.state_of("a1"))
        self.assertFalse(self.iso.allow("a1"))
        self.assertEqual("circuit_open", self.iso.isolated_reason("a1"))
        self.assertGreater(self.iso.cooldown_remaining_s("a1"), 0.0)

    def test_probe_successes_close_circuit_and_health_recovers(self):
        for _ in range(3):
            self.iso.record_failure("a1", RuntimeError("boom"))
        self.clk.advance(30.0)
        self.assertTrue(self.iso.allow("a1"))
        self.iso.record_success("a1")
        # 成功阈值 2：一次探针成功仍处于 HALF_OPEN
        self.assertEqual(resilience.HALF_OPEN, self.iso.state_of("a1"))
        self.iso.record_success("a1")
        self.assertEqual(resilience.CLOSED, self.iso.state_of("a1"))
        self.assertTrue(self.iso.allow("a1"))
        # 健康窗口里 3 败 2 成 = 0.6 仍触达 failure_rate_high
        self.assertEqual("failure_rate_high", self.iso.isolated_reason("a1"))
        for _ in range(3):
            self.iso.record_success("a1")
        self.assertEqual("", self.iso.isolated_reason("a1"))
        self.assertLess(self.iso.failure_rate("a1"), 0.6)

    def test_empty_agent_is_noop(self):
        self.assertTrue(self.iso.allow(""))
        self.iso.record_failure("", RuntimeError("x"))
        self.iso.record_success("   ")
        self.assertEqual(resilience.CLOSED, self.iso.state_of(""))
        self.assertEqual(0.0, self.iso.failure_rate(""))
        self.assertEqual(1.0, self.iso.health_score(""))
        self.assertEqual(0.0, self.iso.cooldown_remaining_s(""))
        self.assertEqual("", self.iso.isolated_reason(""))
        self.assertEqual([], self.iso.snapshot()["agents"])


class TestHealthAndReason(unittest.TestCase):
    def test_window_slides_and_health_rounds(self):
        iso = _iso(window=4, failure_threshold=100)
        self.assertEqual(0.0, iso.failure_rate("a1"))
        self.assertEqual(1.0, iso.health_score("a1"))
        iso.record_failure("a1", RuntimeError("f"))
        iso.record_failure("a1", RuntimeError("f"))
        iso.record_success("a1")
        self.assertEqual(0.6667, iso.failure_rate("a1"))
        self.assertEqual(0.3333, iso.health_score("a1"))
        for _ in range(2):
            iso.record_success("a1")
        # 窗口 4：F,F,S,S,S 保留最近 F,S,S,S ⇒ 失败率 0.25、健康分 0.75
        self.assertEqual(0.25, iso.failure_rate("a1"))
        self.assertEqual(0.75, iso.health_score("a1"))

    def test_min_samples_gate(self):
        iso = _iso(min_samples=3, failure_threshold=100)
        iso.record_failure("a1", RuntimeError("f"))
        iso.record_failure("a1", RuntimeError("f"))
        self.assertEqual("", iso.isolated_reason("a1"))
        iso.record_failure("a1", RuntimeError("f"))
        self.assertEqual("failure_rate_high", iso.isolated_reason("a1"))

    def test_health_low_custom_threshold(self):
        iso = _iso(failure_threshold=100, failure_rate_high=0.9,
                   health_low=0.3, min_samples=3, window=10)
        for _ in range(3):
            iso.record_failure("a1", RuntimeError("f"))
        iso.record_success("a1")
        # 失败率 0.75 < 0.9，但健康分 0.25 <= 0.3 ⇒ health_low
        self.assertEqual("health_low", iso.isolated_reason("a1"))
        iso2 = _iso(failure_threshold=100, failure_rate_high=0.9,
                    health_low=0.3, min_samples=3, window=10)
        iso2.record_failure("a1", RuntimeError("f"))
        for _ in range(3):
            iso2.record_success("a1")
        self.assertEqual("", iso2.isolated_reason("a1"))


class TestProviderWindow(unittest.TestCase):
    def test_default_wait_and_decay(self):
        clk = FakeClock()
        iso = _iso(clk, provider_rate_limit_s=30)
        self.assertEqual(30.0, iso.mark_provider_rate_limited("p1"))
        self.assertEqual(30.0, iso.provider_remaining_s("p1"))
        self.assertTrue(iso.provider_limited("p1"))
        self.assertEqual([{"provider": "p1", "remaining_s": 30.0}],
                         iso.snapshot()["provider_limited"])
        clk.advance(10.0)
        self.assertEqual(20.0, iso.provider_remaining_s("p1"))
        clk.advance(25.0)
        self.assertEqual(0.0, iso.provider_remaining_s("p1"))
        self.assertFalse(iso.provider_limited("p1"))
        self.assertEqual([], iso.snapshot()["provider_limited"])

    def test_retry_after_wins_and_is_capped(self):
        iso = _iso(provider_rate_limit_s=30)
        self.assertEqual(5.0, iso.mark_provider_rate_limited("p2", retry_after_s=5))
        self.assertEqual(5.0, iso.provider_remaining_s("p2"))
        self.assertEqual(30.0, iso.mark_provider_rate_limited("p3", retry_after_s=3600))
        self.assertEqual(30.0, iso.provider_remaining_s("p3"))

    def test_only_extends_and_blank_is_noop(self):
        clk = FakeClock()
        iso = _iso(clk, provider_rate_limit_s=30)
        self.assertEqual(10.0, iso.mark_provider_rate_limited("p4", retry_after_s=10))
        clk.advance(5.0)
        self.assertEqual(2.0, iso.mark_provider_rate_limited("p4", retry_after_s=2))
        self.assertEqual(5.0, iso.provider_remaining_s("p4"))
        self.assertEqual(0.0, iso.mark_provider_rate_limited(""))
        self.assertEqual(0.0, iso.provider_remaining_s(""))
        self.assertFalse(iso.provider_limited(""))
        zero = _iso(provider_rate_limit_s=0)
        self.assertEqual(0.0, zero.mark_provider_rate_limited("p"))


class TestAgentCapsSnapshotReset(unittest.TestCase):
    def test_caps_set_get_clear(self):
        iso = _iso()
        self.assertEqual(0, iso.agent_cap("a1"))
        iso.set_agent_cap("a1", 4)
        self.assertEqual(4, iso.agent_cap("a1"))
        iso.set_agent_cap("a1", 0)
        self.assertEqual(0, iso.agent_cap("a1"))
        iso.set_agent_cap("a1", 2)
        iso.set_agent_cap("a1", -1)
        self.assertEqual(0, iso.agent_cap("a1"))
        iso.set_agent_cap("", 5)
        self.assertEqual(0, iso.agent_cap(""))

    def test_snapshot_shape_and_reset(self):
        iso = _iso()
        iso.record_success("a1")
        iso.record_failure("a1", RuntimeError("boom"))
        iso.mark_provider_rate_limited("provA", retry_after_s=5)
        iso.set_agent_cap("a1", 2)
        iso.set_agent_cap("b1", 1)
        snap = iso.snapshot()
        self.assertEqual(["a1", "b1"], [r["agent_id"] for r in snap["agents"]])
        a1, b1 = snap["agents"]
        self.assertEqual(resilience.CLOSED, a1["state"])
        self.assertEqual(0.5, a1["failure_rate"])
        self.assertEqual(0.5, a1["health_score"])
        self.assertEqual(0, a1["rate_limited"])
        self.assertEqual(2, a1["concurrency_limit"])
        self.assertEqual("", a1["isolated_reason"])
        self.assertEqual(1, b1["concurrency_limit"])
        self.assertEqual(1.0, b1["health_score"])
        self.assertEqual([{"provider": "provA", "remaining_s": 5.0}],
                         snap["provider_limited"])
        self.assertEqual({"window", "failure_rate_high", "health_low",
                          "min_samples", "provider_rate_limit_s"},
                         set(snap["policy"]))
        iso.reset()
        snap = iso.snapshot()
        self.assertEqual([], snap["agents"])
        self.assertEqual([], snap["provider_limited"])
        self.assertEqual(0, iso.agent_cap("a1"))
        self.assertTrue(iso.allow("a1"))


class TestSchedulerIsolation(unittest.TestCase):
    def test_isolated_agent_skipped_healthy_chosen(self):
        row = {"agent_id": "a1", "schedule_mode": "auto"}
        dec = sched.decide(row, candidates=["a1", "a2"],
                           manifests={"a1": _mf(), "a2": _mf()},
                           faults={"a1": "circuit_open"})
        self.assertTrue(dec["ok"], dec)
        self.assertEqual("a2", dec["agent_id"])
        self.assertEqual("isolated:circuit_open", dec["skipped"]["a1"])
        self.assertNotIn("a2", dec["skipped"])

    def test_all_isolated_fails_with_reason(self):
        row = {"agent_id": "a1", "schedule_mode": "auto"}
        dec = sched.decide(row, candidates=["a1"],
                           manifests={"a1": _mf()},
                           faults={"a1": "failure_rate_high"})
        self.assertFalse(dec["ok"])
        self.assertIsNone(dec["agent_id"])
        self.assertEqual("no_eligible_agent:isolated:failure_rate_high", dec["error"])

    def test_agent_cap_overrides_manifest_limit(self):
        row = {"agent_id": "a1", "schedule_mode": "auto"}
        mfs = {"a1": _mf(limit=5)}
        # manifest 上限 5、负载 2：无覆盖时放行
        dec = sched.decide(row, candidates=["a1"], manifests=mfs, loads={"a1": 2})
        self.assertTrue(dec["ok"], dec)
        # 隔离层帽值 2：覆盖 manifest 上限 ⇒ 跳过
        dec = sched.decide(row, candidates=["a1"], manifests=mfs, loads={"a1": 2},
                           agent_caps={"a1": 2})
        self.assertFalse(dec["ok"])
        self.assertEqual("concurrency_limit_reached", dec["skipped"]["a1"])
        dec = sched.decide(row, candidates=["a1"], manifests=mfs, loads={"a1": 2},
                           agent_caps={"a1": 3})
        self.assertTrue(dec["ok"], dec)

    def test_no_faults_equals_legacy(self):
        row = {"agent_id": "a1", "schedule_mode": "auto", "required_caps": ["fs:read"]}
        args = dict(candidates=["a1", "a2"],
                    manifests={"a1": _mf(), "a2": _mf()},
                    stats={"a1": {"runs": 4, "ok": 4}}, loads={"a1": 1, "a2": 0})
        legacy = sched.decide(row, **args)
        with_empty = sched.decide(row, **args, faults={}, agent_caps={})
        self.assertEqual(legacy, with_empty)

    def test_load_faults_and_caps_env_gate(self):
        clk = FakeClock()
        iso = _iso(clk, failure_threshold=2, recovery_timeout_s=30)
        iso.record_failure("a1", RuntimeError("f"))
        iso.record_failure("a1", RuntimeError("f"))
        iso.set_agent_cap("a2", 3)
        saved = os.environ.pop("HUB_FAULT_ISOLATION", None)
        try:
            with mock.patch.object(resilience, "isolation", iso):
                self.assertEqual(({}, {}), sched._load_faults_and_caps(["a1", "a2", ""]))
                os.environ["HUB_FAULT_ISOLATION"] = "1"
                faults, caps = sched._load_faults_and_caps(["a1", "a2", "  "])
                self.assertEqual({"a1": "circuit_open"}, faults)
                self.assertEqual({"a2": 3}, caps)
        finally:
            os.environ.pop("HUB_FAULT_ISOLATION", None)
            if saved is not None:
                os.environ["HUB_FAULT_ISOLATION"] = saved


class TestRunnerHooks(unittest.TestCase):
    _ENV = ("HUB_FAULT_ISOLATION", "TASK_PROVIDER_WAIT_S")

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self._ENV}
        for k in self._ENV:
            os.environ.pop(k, None)
        self._saved_iso = resilience.isolation
        self._saved_tiercfg_mod = gate_mod._tiercfg_mod
        gate_mod._agent_gates.clear()

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        resilience.isolation = self._saved_iso
        gate_mod._tiercfg_mod = self._saved_tiercfg_mod
        gate_mod._agent_gates.clear()

    def test_iso_record_disabled_by_default(self):
        iso = _iso()
        resilience.isolation = iso
        runner._iso_record("a1", False, RuntimeError("boom"))
        runner._iso_record("a1", True)
        runner._iso_record("a1", False, _RateLimitError())
        self.assertEqual([], iso.snapshot()["agents"])

    def test_iso_record_enabled_records_outcomes(self):
        os.environ["HUB_FAULT_ISOLATION"] = "1"
        iso = _iso(failure_threshold=2)
        resilience.isolation = iso
        runner._iso_record("a1", True)
        runner._iso_record("a1", False, RuntimeError("boom"))
        row = iso.snapshot()["agents"][0]
        self.assertEqual("a1", row["agent_id"])
        self.assertEqual(0.5, row["failure_rate"])
        self.assertEqual(0, row["rate_limited"])
        # 429 计限流不计失败
        runner._iso_record("a1", False, _RateLimitError())
        row = iso.snapshot()["agents"][0]
        self.assertEqual(1, row["rate_limited"])
        self.assertEqual(0.5, row["failure_rate"])
        # 显式 rate_limited=True 同口径
        runner._iso_record("a1", False, RuntimeError("quota"), rate_limited=True)
        row = iso.snapshot()["agents"][0]
        self.assertEqual(2, row["rate_limited"])
        self.assertEqual(0.5, row["failure_rate"])
        # 第二次普通失败到阈值 ⇒ 熔断
        runner._iso_record("a1", False, RuntimeError("boom2"))
        self.assertEqual("circuit_open", iso.isolated_reason("a1"))

    def test_iso_provider_remaining_env_gate(self):
        iso = _iso(provider_rate_limit_s=30)
        iso.mark_provider_rate_limited("provA", retry_after_s=10)
        resilience.isolation = iso
        self.assertEqual(0.0, runner._iso_provider_remaining("provA"))
        os.environ["HUB_FAULT_ISOLATION"] = "1"
        self.assertGreater(runner._iso_provider_remaining("provA"), 0.0)

    def test_agent_gate_uses_iso_cap_without_tiercfg(self):
        os.environ["HUB_FAULT_ISOLATION"] = "1"
        iso = _iso()
        iso.set_agent_cap("a1", 2)
        resilience.isolation = iso
        gate_mod._tiercfg_mod = lambda: None

        async def _call():
            return runner._agent_gate("a1")

        gate, cap, err = asyncio.run(_call())
        self.assertIsInstance(gate, asyncio.Semaphore)
        self.assertEqual(2, cap)
        self.assertEqual("", err)

    def test_agent_gate_iso_cap_overrides_tiercfg(self):
        os.environ["HUB_FAULT_ISOLATION"] = "1"
        iso = _iso()
        iso.set_agent_cap("a1", 2)
        resilience.isolation = iso
        gate_mod._tiercfg_mod = lambda: types.SimpleNamespace(
            agent_concurrency_cap=lambda: (5, ""))

        async def _call():
            return runner._agent_gate("a1")

        gate, cap, err = asyncio.run(_call())
        self.assertIsInstance(gate, asyncio.Semaphore)
        self.assertEqual(2, cap)
        self.assertEqual("", err)

    def test_agent_gate_disabled_no_tiercfg_returns_none(self):
        gate_mod._tiercfg_mod = lambda: types.SimpleNamespace()

        async def _call():
            return runner._agent_gate("a1")

        self.assertEqual((None, 0, ""), asyncio.run(_call()))

    def test_wait_provider_clear_waits_until_window_clears(self):
        os.environ["HUB_FAULT_ISOLATION"] = "1"
        os.environ["TASK_PROVIDER_WAIT_S"] = "1.0"
        iso = resilience.FaultIsolation(clock=time.monotonic,
                                        provider_rate_limit_s=30)
        self.assertEqual(0.05, iso.mark_provider_rate_limited("provA", retry_after_s=0.05))
        resilience.isolation = iso
        gate_mod._tiercfg_mod = lambda: types.SimpleNamespace(blocked_providers=lambda: {})
        row = {"task_id": "t1", "trace_id": "tr1", "model_planned": "provA/m1"}
        with mock.patch.object(runner.db, "log_profile_event") as log:
            started = time.monotonic()
            asyncio.run(runner._wait_provider_clear("run1", row, "agentA"))
            elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.04)
        self.assertLess(elapsed, 1.0)
        reasons = [c.kwargs["detail"]["reason"] for c in log.call_args_list]
        self.assertIn("provider_blocked_wait", reasons)
        self.assertNotIn("provider_blocked_timeout", reasons)
        first = log.call_args_list[0]
        self.assertEqual("agentA", first.args[1])
        self.assertEqual("tr1", first.kwargs["trace_id"])
        self.assertEqual("provA", first.kwargs["detail"]["provider"])

    def test_wait_provider_clear_times_out_and_dispatches(self):
        os.environ["HUB_FAULT_ISOLATION"] = "1"
        os.environ["TASK_PROVIDER_WAIT_S"] = "0.05"
        iso = resilience.FaultIsolation(clock=time.monotonic,
                                        provider_rate_limit_s=30)
        iso.mark_provider_rate_limited("provA", retry_after_s=5)
        resilience.isolation = iso
        gate_mod._tiercfg_mod = lambda: types.SimpleNamespace(blocked_providers=lambda: {})
        row = {"task_id": "t1", "model_planned": "provA/m1"}
        with mock.patch.object(runner.db, "log_profile_event") as log:
            started = time.monotonic()
            asyncio.run(runner._wait_provider_clear("run1", row, "agentA"))
            elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.04)
        self.assertLess(elapsed, 1.0)
        reasons = [c.kwargs["detail"]["reason"] for c in log.call_args_list]
        self.assertIn("provider_blocked_wait", reasons)
        self.assertIn("provider_blocked_timeout", reasons)

    def test_wait_provider_clear_zero_budget_passes_through(self):
        os.environ["HUB_FAULT_ISOLATION"] = "1"
        os.environ["TASK_PROVIDER_WAIT_S"] = "0"
        iso = resilience.FaultIsolation(clock=time.monotonic)
        iso.mark_provider_rate_limited("provA", retry_after_s=5)
        resilience.isolation = iso
        gate_mod._tiercfg_mod = lambda: types.SimpleNamespace(blocked_providers=lambda: {})
        row = {"task_id": "t1", "model_planned": "provA/m1"}
        with mock.patch.object(runner.db, "log_profile_event") as log:
            asyncio.run(runner._wait_provider_clear("run1", row, "agentA"))
        log.assert_not_called()


class TestLLMProviderMarking(unittest.TestCase):
    def setUp(self):
        self._saved_inst = resilience.instance
        self._saved_post = llm._post_once
        self._saved_cand = llm.model_candidates
        self._saved_rec = llm._record_attempt
        self._saved_att = llm.LLM_ATTEMPTS
        self._saved_fb = llm.LLM_MODEL_FALLBACKS
        self._saved_iso = resilience.isolation
        resilience.instance = resilience.CircuitBreakers(
            clock=lambda: 0.0, sleep=lambda s: None, rand=lambda: 0.0)
        llm.LLM_ATTEMPTS = 1
        llm.LLM_MODEL_FALLBACKS = 1
        llm._record_attempt = lambda rec: None
        llm.model_candidates = lambda preferred=None, limit=None: []

    def tearDown(self):
        resilience.instance = self._saved_inst
        llm._post_once = self._saved_post
        llm.model_candidates = self._saved_cand
        llm._record_attempt = self._saved_rec
        llm.LLM_ATTEMPTS = self._saved_att
        llm.LLM_MODEL_FALLBACKS = self._saved_fb
        resilience.isolation = self._saved_iso

    def _run_429(self):
        async def post(body, request_id):
            raise llm.LLMGatewayError(429, "slow down", headers={"Retry-After": "5"})

        llm._post_once = post
        with self.assertRaises(llm.LLMGatewayError):
            asyncio.run(llm._create_message(
                None, [{"role": "user", "content": "x"}], model="provA/m1"))

    def test_create_message_429_marks_provider_window(self):
        iso = _iso(provider_rate_limit_s=30)
        resilience.isolation = iso
        saved = os.environ.get("HUB_FAULT_ISOLATION")
        os.environ["HUB_FAULT_ISOLATION"] = "1"
        try:
            self._run_429()
        finally:
            if saved is None:
                os.environ.pop("HUB_FAULT_ISOLATION", None)
            else:
                os.environ["HUB_FAULT_ISOLATION"] = saved
        rem = iso.provider_remaining_s("provA")
        self.assertGreater(rem, 3.0)
        self.assertLessEqual(rem, 5.0)

    def test_disabled_does_not_mark(self):
        iso = _iso(provider_rate_limit_s=30)
        resilience.isolation = iso
        saved = os.environ.pop("HUB_FAULT_ISOLATION", None)
        try:
            self._run_429()
        finally:
            if saved is not None:
                os.environ["HUB_FAULT_ISOLATION"] = saved
        self.assertEqual(0.0, iso.provider_remaining_s("provA"))


if __name__ == "__main__":
    unittest.main()
