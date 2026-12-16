#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：协同 v3 后端（2026-12-16）—— 更省 token、更稳结果的可测契约。

1. 零 LLM 的 `recommend` 模式：单 Agent 为默认，只有明确并列/并行信号才建议协同；
   给出两臂 token 量级（供前端展示，不替用户花钱）。
2. 上游交接总预算：多上游超过 `TASK_HANDOFF_TOTAL_CHARS` 时按块压缩、头尾保留、
   带显式省略标记（不静默砍）。
3. 重试预算余量：剩余预算覆盖不了上次尝试时禁止自动重试。
4. 汇总节点失败时，用已完成子任务的确定性摘录（标注未经二次综合）而非某个 worker 冒充结论。
5. `/summary` 返回 budget/spent（前端进度条唯一口径）。
"""
import asyncio
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db  # noqa: E402
import run_summary as rs  # noqa: E402
import tasks  # noqa: E402
import tasks_dag as dag  # noqa: E402
import tasks_tiers as tiers  # noqa: E402


class TestRecommendMode(unittest.TestCase):
    def test_default_single_for_sequential_goal(self):
        r = dag.recommend_mode("修复登录页面的一个 bug 并写上测试")
        self.assertEqual("single", r["recommended"])
        self.assertIn("estimates", r)
        self.assertGreater(r["estimates"]["collab"], r["estimates"]["single"])

    def test_collab_for_parallel_enumerated_goal(self):
        goal = "1. 调研 A 模块的接口\n2. 调研 B 模块的接口\n3. 对比两者差异"
        r = dag.recommend_mode(goal)
        self.assertEqual("collab", r["recommended"])
        self.assertTrue(r["signals"])
        self.assertGreater(r["ratio"], 1)

    def test_recommend_endpoint_never_calls_llm(self):
        body = dag.DecomposeIn(goal="分别调研 A 和 B 两个模块并对比差异", mode="recommend")
        with mock.patch("llm.configured", side_effect=AssertionError("recommend 不许调 LLM")), \
                mock.patch("llm.chat_tools_loop", side_effect=AssertionError("recommend 不许调 LLM")):
            out = asyncio.run(dag.decompose(body))
        self.assertEqual("recommend", out["mode"])
        self.assertIn(out["recommended"], ("single", "collab"))


class TestCompactHandoff(unittest.TestCase):
    def test_short_blocks_unchanged(self):
        blocks = ["—— 任务 t1 的结果 ——\na", "—— 任务 t2 的结果 ——\nb"]
        out = tiers.compact_handoff_blocks(blocks, total_limit=1000)
        self.assertEqual("\n\n".join(blocks), out)

    def test_over_budget_has_marker_and_preserves_tail(self):
        blocks = [("HEAD%d " % i) + ("x" * 2000) + (" TAIL%d" % i) for i in range(3)]
        out = tiers.compact_handoff_blocks(blocks, total_limit=1500)
        self.assertIn("交接总预算 1500 字符", out)
        self.assertIn("已省略中间", out)
        self.assertIn("TAIL0", out)
        self.assertIn("TAIL2", out)
        self.assertLessEqual(len(out), 1500 + 90 * 3 + 100)

    def test_limit_zero_disables_compaction(self):
        blocks = ["a" * 500, "b" * 500]
        self.assertEqual("\n\n".join(blocks),
                         tiers.compact_handoff_blocks(blocks, total_limit=0))


class _DBBase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0v3-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()

    def tearDown(self):
        db._conn = self._saved


class TestBudgetGuard(_DBBase):
    def test_no_budget_allows(self):
        self.assertEqual((True, ""), tiers.run_budget_allows("no-such"))

    def test_remaining_covers_last_attempt(self):
        tiers.set_run_budget("r1", budget_tokens=1000)
        self.assertEqual((True, ""), tiers.run_budget_allows("r1", next_tokens=500))

    def test_remaining_too_small_blocks_retry(self):
        tiers.set_run_budget("r2", budget_tokens=1000)
        db.execute("INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
                   "verify_kind,spent_tokens,created_at,updated_at)"
                   " VALUES('r2','t1','r2','g','p','a','[]','success','nonempty',700,'t','t')")
        ok, why = tiers.run_budget_allows("r2", next_tokens=500)
        self.assertFalse(ok)
        self.assertIn("剩余 token 预算", why)

    def test_exhausted_blocks_retry(self):
        tiers.set_run_budget("r3", budget_ms=0)
        ok, why = tiers.run_budget_allows("r3")
        self.assertFalse(ok)
        self.assertIn("耗时预算", why)


class TestSummaryDigest(unittest.TestCase):
    def _row(self, tid, status, out, role="implement", deps=None):
        return {"task_id": tid, "status": status, "output": out, "error": "",
                "role": role, "deps": deps or "[]", "title": tid + "任务",
                "deliverable": ""}

    def test_failed_synthesis_returns_marked_digest(self):
        rows = [self._row("t1", "success", "结论 A"),
                self._row("t2", "success", "结论 B"),
                self._row("t_sum", "failed", "超时熔断", role="synthesize",
                          deps='["t1","t2"]')]
        tid, text = rs.pick_synthesis(rows)
        self.assertEqual("t_sum", tid)
        self.assertIn("未经二次综合", text)
        self.assertIn("结论 A", text)
        self.assertIn("结论 B", text)
        self.assertNotIn("超时熔断", text)

    def test_successful_synthesis_still_wins(self):
        rows = [self._row("t1", "success", "A"),
                self._row("t_sum", "success", "最终结论", role="synthesize",
                          deps='["t1"]')]
        tid, text = rs.pick_synthesis(rows)
        self.assertEqual(("t_sum", "最终结论"), (tid, text))


class TestSummaryBudgetFields(_DBBase):
    def test_summary_exposes_budget_and_spent(self):
        now = tasks._now()
        db.execute("INSERT INTO task_runs(run_id,goal,origin,created_at)"
                   " VALUES('rb','g','test',?)", (now,))
        db.execute("INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
                   "verify_kind,spent_ms,spent_tokens,created_at,updated_at)"
                   " VALUES('rb','t1','rb','g','p','a','[]','success','nonempty',1200,300,?,?)",
                   (now, now))
        tiers.set_run_budget("rb", budget_tokens=1000, budget_ms=5000)
        out = asyncio.run(tasks.run_summary("rb"))
        self.assertEqual({"ms": 5000, "tokens": 1000}, out["budget"])
        self.assertEqual(1200, out["spent"]["ms"])
        self.assertEqual(300, out["spent"]["tokens"])
        self.assertAlmostEqual(0.3, out["spent"]["tokens_ratio"], places=3)
        self.assertAlmostEqual(0.24, out["spent"]["ms_ratio"], places=3)


class TestFrontendV3Contract(unittest.TestCase):
    _js = (_REPO / "static" / "hub" / "18-collab.js").read_text(encoding="utf-8")
    _html = (_REPO / "templates" / "index.html").read_text(encoding="utf-8")

    def test_template_has_mode_cards_advice_budget_and_metrics(self):
        for token in ('id="cbAdvice"', 'class="cb-modes"', 'data-cb-mode="single"',
                      'data-cb-budget=', 'id="cbRunMetrics"', 'id="cbStatsKpi"',
                      'id="cbTaskMode" value="single"'):
            self.assertIn(token, self._html)
        self.assertIn("id=\"page-tasks\"", self._html)

    def test_js_uses_zero_llm_recommend_and_no_auto_preview_loop(self):
        self.assertIn("mode: 'recommend'", self._js)
        self.assertNotIn("round <= MAX_FIX", self._js, "预览不许自动连刷 3 轮 LLM")

    def test_budget_and_result_contracts(self):
        for token in ("cbAdvice", "cbLoadAdvice", "cbRunMetrics", "cbStatsKpi",
                      "cbLoadStatsKpi", "/api/tasks/plan/run", "T-36",
                      "回退提示", "系统只对单文件写类做快照恢复"):
            self.assertIn(token, self._js)
        self.assertIn("cbRenderRunMetrics", self._js)


if __name__ == "__main__":
    unittest.main()
