#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：判官自愈升级 + 执行者自愈换人（2026-11-30）。

守的判据（用户令「换更大判官 agent 和模型选择也要自愈、智能重试」）：

1. **判官只在「拦人」方向升级**：首判 `off_topic` ⇒ 换更强模型重判；任一档摘到证据
   即 `completed`，并记 `escalated_from` / `models_tried`。反向（`completed`）不升级。
2. **全档都判不出 ⇒ 不拦**（`ok=True` 且 `off_topic` 时调用方仍按旧行为走 `submitted`；
   未判成 `ok=False` 一律不拦）。
3. **执行者自愈**：执行者不在可用池 ⇒ `_schedule_exec_retry` 立刻换人（不占 attempts），
   同时清空 `model_planned` 让新 agent 用自己的模型域。
4. **换人按实测成功率排序**：`pick_healthy_agent` 用 `tier_perf.agent_perf()` 的
   Wilson 下界降序，无数据时保持声明序（不拍脑袋）。

分层口径：临时 db + 假生成函数 + 打桩 `_gen`，不起服务、不连网、零 SKIP。
"""
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import chain_judge as cj        # noqa: E402
import db                       # noqa: E402
import tasks                    # noqa: E402
import tasks_tiers as tiers     # noqa: E402

QUOTE = "产物已落盘并验证：work/artifacts/run/t1/report.md"
TASK = "把分析结论写到 work/artifacts/run/t1/report.md，并回报路径"
BODY = "完成 t1。产物已落盘并验证：work/artifacts/run/t1/report.md\n" + "补充说明。" * 20


class TestJudgeEscalation(unittest.TestCase):
    def setUp(self):
        self._saved = (cj.ESCALATE_MODELS, cj.ESCALATE_MAX, cj.MODEL, cj.ENABLED)
        cj.ESCALATE_MODELS = ["strong/model"]
        cj.ESCALATE_MAX = 1
        cj.MODEL = "fast/model"
        cj.ENABLED = True          # 测试进程里默认 CHAIN_JUDGE=0（不判），这里显式打开

    def tearDown(self):
        cj.ESCALATE_MODELS, cj.ESCALATE_MAX, cj.MODEL, cj.ENABLED = self._saved

    def _fake_gen(self, weak_text):
        calls = []

        def gen(prompt, timeout_s=None, model=None):
            calls.append(model)
            return QUOTE if model == "strong/model" else weak_text
        return gen, calls

    def test_off_topic_escalates_and_accepts_strong_evidence(self):
        gen, calls = self._fake_gen("NONE")
        with mock.patch.object(cj, "_gen", gen):
            v = cj.classify_output(TASK, BODY)
        self.assertEqual(v["label"], "completed", "强模型摘到证据就必须放行")
        self.assertEqual(v["model"], "strong/model")
        self.assertEqual(v["escalated_from"], "fast/model")
        # 首判传 model=None ⇒ 用模块 MODEL（fast/model）；升级档显式传强模型
        self.assertEqual(calls, [None, "strong/model"], "只升一档，不多问")

    def test_completed_does_not_escalate(self):
        gen, calls = self._fake_gen("NONE")
        with mock.patch.object(cj, "_gen", gen):
            v = cj.classify_output(TASK, BODY)
        # 反向对照：把主模型也改成会摘证据，则不应有第二次调用
        calls2 = []

        def gen3(prompt, timeout_s=None, model=None):
            calls2.append(model)
            return QUOTE
        with mock.patch.object(cj, "_gen", gen3):
            v2 = cj.classify_output(TASK, BODY)
        self.assertEqual(v2["label"], "completed")
        self.assertEqual(calls2, [None], "completed 方向不升级（不白烧钱）")

    def test_all_models_none_stays_off_topic_with_trace(self):
        calls = []

        def gen(prompt, timeout_s=None, model=None):
            calls.append(model)
            return "NONE"
        with mock.patch.object(cj, "_gen", gen):
            v = cj.classify_output(TASK, BODY)
        self.assertEqual(v["label"], "off_topic")
        self.assertTrue(v.get("escalated"))
        self.assertEqual(v["models_tried"], ["fast/model", "strong/model"])


class TestAgentSelfHeal(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0selfheal-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        import tasks_runner
        tasks_runner.ensure_task_columns()   # model_sent / last_fail_kind 等观测列
        self._saved_ctx = dict(tiers._ctx)

    def tearDown(self):
        db._conn = self._saved
        tiers._ctx.clear()
        tiers._ctx.update(self._saved_ctx)

    def _insert(self, tid="t1", agent="gone-agent"):
        now = tiers._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,model_planned,attempts,created_at,updated_at)"
            " VALUES('r1',?,'r1','g','do','gone-agent','[]','running','nonempty',"
            "'m/one',0,?,?)", (tid, now, now))

    def test_pick_healthy_agent_orders_by_perf_and_skips_current(self):
        known = {"a", "b", "c"}
        perf = {"a": {"score": 0.2}, "b": {"score": 0.9}, "c": {"score": 0.5}}
        self.assertEqual(tiers.pick_healthy_agent("a", known, perf), "b")
        self.assertEqual(tiers.pick_healthy_agent("b", known, perf), "c")
        self.assertIsNone(tiers.pick_healthy_agent("a", {"a"}, perf))

    def test_unavailable_agent_is_replaced_without_spending_attempt(self):
        self._insert()
        tiers._ctx["agent_ids_fn"] = lambda: {"codex", "pi"}
        with mock.patch.object(tiers, "_agent_scores",
                               return_value={"codex": {"score": 0.8}, "pi": {"score": 0.4}}), \
                mock.patch.object(tiers.db, "log_profile_event"):
            row = db.query("SELECT * FROM tasks WHERE task_id='t1'")[0]
            ok = tiers._schedule_exec_retry("r1", dict(row), "CLI 不存在", "agent gone",
                                            int(row["attempts"] or 0), "gone-agent", "m/one")
        self.assertTrue(ok, "执行者不在池里必须自愈重排")
        r = db.query("SELECT * FROM tasks WHERE task_id='t1'")[0]
        self.assertEqual(r["status"], "pending")
        self.assertEqual(r["agent_id"], "codex", "按实测成功率换人")
        self.assertIsNone(r["model_planned"], "换 agent 必须清模型（否则新 agent 收到域外 ID）")
        self.assertEqual(int(r["attempts"] or 0), 0, "自愈不占验证重试额度")

    def test_healthy_agent_untouched(self):
        """agent 在池里 ⇒ 不走自愈分支（换人只由自愈负责；正常失败交给升档/模型回退）。"""
        self._insert()
        tiers._ctx["agent_ids_fn"] = lambda: {"gone-agent", "codex"}
        with mock.patch.object(tiers, "_agent_scores", return_value={}), \
                mock.patch.object(tiers.db, "log_profile_event"):
            row = db.query("SELECT * FROM tasks WHERE task_id='t1'")[0]
            tiers._schedule_exec_retry("r1", dict(row), "boom", "x", 0, "gone-agent", "m/one")
        r = db.query("SELECT * FROM tasks WHERE task_id='t1'")[0]
        self.assertNotEqual(r["tier_reason"], "agent_selfheal:not_in_pool",
                            "自愈不该在 agent 可用时触发")
        self.assertNotIn("已自愈换人", str(r["error"] or ""))


if __name__ == "__main__":
    unittest.main()