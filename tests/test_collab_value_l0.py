#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：协同收益评估 907 的落地契约（2026-12-16）。

1. 默认单 agent：mode=single 不调 LLM 拆解/评审，只出 1 个任务；默认选带工具环的执行者。
2. 成本闸门：预估按难度量级（非 900 token/任务），超阈值 dry_run 标 requires_confirm、
   非 dry_run 缺 confirm_cost 409。
3. 默认任务数上限收紧到 COLLAB_MAX_TASKS（默认 4，含汇总）。
4. 规划/探索类（role=research）自动走便宜档 collab-cheap。
5. token 记账：估算区分 CJK；tokens_source 三态 exact/estimated/unknown。
"""
import asyncio
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

from fastapi import HTTPException

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import tasks_dag as dag  # noqa: E402
import tasks_gate as gate  # noqa: E402
import tasks_runner as runner  # noqa: E402
import tasks_tiers as tiers  # noqa: E402
import tiercfg  # noqa: E402

KNOWN = {"claude-code", "codex", "jcode"}


class TestSingleMode(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0single-"))
        self._saved_ctx = dict(tiers._ctx)
        tiers._ctx["agent_ids_fn"] = lambda: set(KNOWN)
        self._saved_work = dag._work_root
        dag._work_root = lambda: str(self.tmp)
        self.addCleanup(self._restore)

    def _restore(self):
        tiers._ctx.clear()
        tiers._ctx.update(self._saved_ctx)
        dag._work_root = self._saved_work

    def test_single_agent_prefers_tool_agent(self):
        self.assertEqual("claude-code", dag._single_agent("", [], KNOWN, "jcode"))
        self.assertEqual("codex", dag._single_agent("codex", ["claude-code"], KNOWN, "jcode"))
        self.assertEqual("claude-code", dag._single_agent("", ["claude-code"], KNOWN, "jcode"))

    def test_single_plan_items_one_leaf_no_synth(self):
        items = dag._single_plan_items("修复失败用例并给出证据", "codex")
        self.assertEqual(1, len(items))
        self.assertEqual("codex", items[0]["agent_id"])
        out, note = dag.ensure_synthesis(items, "codex")
        self.assertFalse(note["added"])
        self.assertEqual("single_leaf", note["reason"])

    def test_single_dry_run_skips_llm(self):
        body = dag.DecomposeIn(goal="单 agent 执行一个明确任务", mode="single",
                              dry_run=True, default_agent="codex")
        with mock.patch("llm.configured", side_effect=AssertionError("单模式不许调 LLM")), \
                mock.patch("llm.chat_tools_loop", side_effect=AssertionError("单模式不许拆解")):
            doc = asyncio.run(dag.decompose(body))
        self.assertEqual("single", doc["mode"])
        self.assertEqual(1, len(doc["tasks"]))
        self.assertEqual("codex", doc["tasks"][0]["agent_id"])
        self.assertTrue(doc["review"].get("skipped"))
        self.assertIn("cost_gate", doc)


class TestCostGate(unittest.TestCase):
    def test_estimate_is_order_of_magnitude_not_900(self):
        est = dag._estimate_plan("目标", [{"difficulty": 2}, {"difficulty": 2}])
        self.assertGreater(est["tokens"], 400_000)
        self.assertEqual("low", est["confidence"])
        single = dag._estimate_plan("目标", [{"difficulty": 2}])
        self.assertGreaterEqual(single["tokens"], 250_000)

    def test_rounds_multiply_estimate(self):
        items = [{"difficulty": 2}]
        self.assertGreater(dag._estimate_plan("g", items, 2)["tokens"],
                           dag._estimate_plan("g", items, 1)["tokens"])

    def test_gate_requires_confirm_over_threshold(self):
        with mock.patch.dict(os.environ, {"TASK_COST_GATE_TOKENS": "1000"}):
            gate = dag._cost_gate({"tokens": 5000}, confirm=False)
            self.assertTrue(gate["requires_confirm"])
            self.assertFalse(gate["confirmed"])
            self.assertIn("confirm_cost", gate["message"])
            ok = dag._cost_gate({"tokens": 5000}, confirm=True)
            self.assertTrue(ok["confirmed"])
            self.assertEqual("", ok["message"])
            low = dag._cost_gate({"tokens": 500}, confirm=False)
            self.assertFalse(low["requires_confirm"])

    def test_gate_disabled_when_threshold_zero(self):
        with mock.patch.dict(os.environ, {"TASK_COST_GATE_TOKENS": "0"}):
            self.assertFalse(dag._cost_gate({"tokens": 10 ** 9})["requires_confirm"])

    def test_plan_run_without_confirm_hits_409(self):
        tasks = [{"id": "t1", "task": "做 a", "agent_id": "codex", "deps": []},
                 {"id": "t2", "task": "做 b", "agent_id": "codex", "deps": []}]
        body = dag.DecomposeIn(goal="需要确认的计划", tasks=tasks, dry_run=False,
                               plan_review=False, confirm_cost=False)
        with mock.patch.dict(os.environ, {"TASK_COST_GATE_TOKENS": "1000"}):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(dag.decompose(body))
        self.assertEqual(409, ctx.exception.status_code)
        self.assertIn("confirm_cost", ctx.exception.detail)


class TestCollabCap(unittest.TestCase):
    def test_default_cap_is_four_and_leader_reserves_slot(self):
        self.assertEqual(4, tiers.COLLAB_MAX_TASKS)
        self.assertEqual(3, tiers.LEADER_MAXN)


class TestResearchCheap(unittest.TestCase):
    def _plan(self, items):
        cat = {"group/collab-cheap", "group/collab-standard", "group/collab-strong"}
        out, _note = tiercfg.plan(items, catalog=cat, checked=True,
                                  ccr_agents={"claude-code"}, pool={"claude-code"})
        return out[0]

    def test_research_auto_becomes_cheap_tier(self):
        it = self._plan([{"id": "t1", "task": "调研 A", "agent_id": "claude-code",
                          "role": "research", "difficulty": 2, "model_class": "auto"}])
        self.assertEqual("t1", it["tier"])
        self.assertEqual("group/collab-cheap", it["model_planned"])
        self.assertEqual("cheap", it["model_class"])

    def test_implement_auto_keeps_difficulty_tier(self):
        it = self._plan([{"id": "t1", "task": "改代码", "agent_id": "claude-code",
                          "role": "implement", "difficulty": 2, "model_class": "auto"}])
        self.assertEqual("t2", it["tier"])


class TestTokenAccounting(unittest.TestCase):
    def test_cjk_not_underestimated_fourfold(self):
        self.assertEqual(100, runner._estimate_tokens("中" * 100, ""))
        self.assertEqual(100, runner._estimate_tokens("中" * 50 + "a" * 200, ""))

    def test_tokens_source_column_declared(self):
        cols = dict(runner._TASK_COLUMNS_EXTRA)
        self.assertIn("tokens_source", cols)
        self.assertIn("tokens_estimated", cols)
        import tasks
        self.assertIn("tokens_source", dict(tasks._TASK_COLUMNS))

    def test_fix_retry_columns_sets_source(self):
        calls = []
        with mock.patch.object(gate, "db") as m:
            m.execute.side_effect = lambda sql, params=None: calls.append((sql, params))
            runner._fix_retry_columns("r", "t1", "m", None, 1, None)
            runner._fix_retry_columns("r", "t1", "m", None, 0, "timeout",
                                      tokens_source="unknown")
        self.assertIn("tokens_source=?", calls[0][0])
        self.assertIn("estimated", calls[0][1])
        self.assertIn("unknown", calls[1][1])


if __name__ == "__main__":
    unittest.main()
