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

# 2026-12-12（Wave-5 集成期修）：原先在**模块顶层**直接写 os.environ["TASK_TIERS"]，
# 这是 import 即生效的全局副作用 —— 同一进程里后跑的 test_timeout_tier_l0 /
# test_token_model_l0 会拿到只有 t1/t2 的坏档位表，prev_tier("t3") 全变 None，
# 表现为 3 failures + 1 error（"不该走升档"）。教训：测试的 env 改动必须局限在
# setUp/tearDown（或用 mock.patch.dict），不许留在模块顶层。
os.environ["HUB_MODEL_CATALOG"] = "off"   # 这两条是只读开关，不污染档位表
os.environ["HUB_TEST_MODE"] = "1"

#: 本文件专用的档位表（setUp 里装上、tearDown 里还原）。
_TIERS_FOR_THIS_FILE = "t1=workbuddy/renamed-fast;t2=workbuddy/slow"
_SAVED_TIERS = None
_SAVED_TIERS_SRC = None

import db               # noqa: E402
import tasks            # noqa: E402
import tasks_dag as dag  # noqa: E402


def _ratios(cost):
    return cost["ratios"]["exact"], cost["ratios"]["approx"], cost["ratios"]["unmatched"]


class CostNormalizeCase(unittest.TestCase):
    def setUp(self):
        # 档位表只在本类用例执行期间生效，补丁式装入/还原（不许留在模块顶层）。
        global _SAVED_TIERS, _SAVED_TIERS_SRC
        _SAVED_TIERS = os.environ.get("TASK_TIERS")
        _SAVED_TIERS_SRC = os.environ.get("TASK_TIERS_SOURCE")
        os.environ["TASK_TIERS"] = _TIERS_FOR_THIS_FILE
        os.environ.pop("TASK_TIERS_SOURCE", None)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="t15-cost-"))
        self.saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        import cost_backfill
        cost_backfill.ensure_schema(db)
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self.saved_conn
        # 还原档位表：不还原就是跨文件污染（本文件的头号回归成因）。
        for key, val in (("TASK_TIERS", _SAVED_TIERS),
                         ("TASK_TIERS_SOURCE", _SAVED_TIERS_SRC)):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val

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
