#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-15 L0：成本三账归一（档位成员 + exact/approx/unmatched 占比）。"""
import asyncio
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import os  # noqa: E402

os.environ["HUB_MODEL_CATALOG"] = "off"
os.environ["HUB_TEST_MODE"] = "1"
os.environ["TASK_TIERS"] = "t1=workbuddy/renamed-fast;t2=workbuddy/slow"
os.environ.pop("TASK_TIERS_SOURCE", None)

import db               # noqa: E402
import tasks            # noqa: E402
import tasks_dag as dag  # noqa: E402


def _ratios(cost):
    return cost["ratios"]["exact"], cost["ratios"]["approx"], cost["ratios"]["unmatched"]


class CostNormalizeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="t15-cost-"))
        self.saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        import cost_backfill
        cost_backfill.ensure_schema(db)
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self.saved_conn

    def _run(self, models, confidences):
        items = [{"id": "t%d" % i, "task": "做", "agent_id": "claude-code",
                  "deps": [], "difficulty": 1, "model": None}
                 for i in range(1, len(models) + 1)]
        run_id = dag._create_run("T-15", items, verify_kind="nonempty",
                                 budget_ms=None, budget_tokens=None)
        for i, (model, confidence) in enumerate(zip(models, confidences), 1):
            db.execute(
                "UPDATE tasks SET status='success',model=?,model_planned=?,"
                "cost_confidence=?,credits=1,cost_usd=0.001 WHERE run_id=? AND task_id=?",
                (model, model, confidence, run_id, "t%d" % i))
        return run_id

    def test_overview_flash_ratio_uses_tier_membership_not_name(self):
        run_id = self._run(["workbuddy/renamed-fast", "workbuddy/slow"],
                           ["exact", "approx"])
        out = asyncio.run(tasks.tasks_overview(days=90))
        self.assertEqual(1.0, out["flash"]["planned"]["ratio"])
        self.assertEqual(1.0, out["flash"]["observed"]["ratio"])
        self.assertTrue(run_id)

    def test_overview_cost_ratios_sum_to_one(self):
        self._run(["workbuddy/renamed-fast", "workbuddy/slow", "workbuddy/slow"],
                  ["exact", "approx", ""])
        out = asyncio.run(tasks.tasks_overview(days=90))
        self.assertEqual((0.333, 0.333, 0.333), _ratios(out["cost"]))

    def test_summary_cost_ratios_sum_to_one_or_all_none(self):
        run_id = self._run(["workbuddy/renamed-fast", "workbuddy/slow", "workbuddy/slow"],
                           ["exact", "approx", ""])
        out = asyncio.run(tasks.run_summary(run_id))
        self.assertEqual((0.333, 0.333, 0.333), _ratios(out["cost"]))

    def test_costs_response_has_overall_cost_ratios(self):
        self._run(["workbuddy/renamed-fast", "workbuddy/slow", "workbuddy/slow"],
                  ["exact", "approx", ""])
        out = asyncio.run(tasks.task_costs(run_id="", group_by="model"))
        self.assertEqual((0.333, 0.333, 0.333), _ratios(out["cost"]))


if __name__ == "__main__":
    unittest.main()
