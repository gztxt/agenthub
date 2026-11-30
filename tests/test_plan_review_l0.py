#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：计划评审与「重新生成直到无提醒」的两块纯逻辑（src/tasks_dag.py）。

用户令（2026-11-30）：「重新生成应该把 parallel · 1 条提醒全部优化完善，直到没有提醒才能启动任务」。

守的判据：
1. 上一轮提醒必须**写回 Leader 提示**（否则重拆得到同一份计划，提醒永不消失）；
2. 评审超时有**第二次机会**，两次都失败才 `ok=False`；
3. 评审成功时带回 `attempts`（看得见用了几次），不再静默。

不起服务、不花钱：只打纯函数与打桩的 `llm.chat_tools_loop`。
"""
import asyncio
import pathlib
import sys
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import tasks_dag  # noqa: E402


class TestFixWarningsBlock(unittest.TestCase):
    def test_empty_is_empty(self):
        self.assertEqual(tasks_dag._fix_warnings_block(None), "")
        self.assertEqual(tasks_dag._fix_warnings_block([]), "")
        self.assertEqual(tasks_dag._fix_warnings_block(["  ", ""]), "")

    def test_warnings_become_hard_constraints(self):
        out = tasks_dag._fix_warnings_block(
            ["并行度偏低：3/7 个任务无依赖", "验收条件缺失：t2"])
        self.assertIn("上一轮计划被指出的问题", out)
        self.assertIn("- 并行度偏低：3/7 个任务无依赖", out)
        self.assertIn("- 验收条件缺失：t2", out)

    def test_dedup_and_cap(self):
        many = ["w%d" % i for i in range(30)] + ["w0", "w0"]
        out = tasks_dag._fix_warnings_block(many)
        self.assertEqual(out.count("- w0\n"), 1, "重复项必须去重")
        self.assertEqual(out.count("- w"), 12, "最多 12 条，防止提示膨胀")


class TestReviewRetry(unittest.TestCase):
    def setUp(self):
        import llm
        self.llm = llm
        self._saved = llm.chat_tools_loop

    def tearDown(self):
        self.llm.chat_tools_loop = self._saved

    def _run(self, fn):
        return asyncio.run(tasks_dag._review_plan("go", "brief", [{"id": "t1"}]))

    def test_timeout_twice_reports_not_ok(self):
        calls = {"n": 0}

        async def boom(*a, **kw):
            calls["n"] += 1
            raise asyncio.TimeoutError()
        self.llm.chat_tools_loop = boom
        out = self._run(self.llm)
        self.assertFalse(out["ok"])
        self.assertEqual(calls["n"], 2, "超时必须有第二次机会")
        self.assertIn("TimeoutError", out["error"])

    def test_second_attempt_can_succeed(self):
        calls = {"n": 0}

        async def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise asyncio.TimeoutError()
            return ('{"verdict":"ok","issues":[]}', {})
        self.llm.chat_tools_loop = flaky
        out = self._run(self.llm)
        self.assertTrue(out["ok"])
        self.assertEqual(out["attempts"], 2)

    def test_bad_json_is_not_ok(self):
        async def junk(*a, **kw):
            return ("不是 JSON", {})
        self.llm.chat_tools_loop = junk
        out = self._run(self.llm)
        self.assertFalse(out["ok"])
        self.assertIn("不可解析", out["error"])


class TestAutofillContracts(unittest.TestCase):
    """写类任务缺 deliverable/accept ⇒ 机械补齐（评审 issue 里最大的一类）。"""

    def test_write_task_gets_deliverable_and_accept(self):
        items = [{"id": "t1", "task": "写入 reports/a.md", "files": ["reports/a.md"]}]
        out, note = tasks_dag.autofill_contracts(items)
        self.assertEqual(out[0]["deliverable"], "reports/a.md")
        self.assertEqual(out[0]["accept"], [{"kind": "artifact", "path": "reports/a.md"}])
        self.assertEqual(note["filled"], ["t1"])

    def test_read_task_is_untouched(self):
        items = [{"id": "t1", "task": "读 README.md 后归纳", "files": ["README.md"]}]
        out, note = tasks_dag.autofill_contracts(items)
        self.assertEqual(out[0].get("deliverable", ""), "")
        self.assertEqual(out[0].get("accept", []), [])
        self.assertEqual(note, {})

    def test_existing_contract_not_overwritten(self):
        items = [{"id": "t1", "task": "写入 x.md", "files": ["x.md"],
                  "deliverable": "out/y.md", "accept": [{"kind": "text", "contains": "ok"}]}]
        out, _ = tasks_dag.autofill_contracts(items)
        self.assertEqual(out[0]["deliverable"], "out/y.md")
        self.assertEqual(out[0]["accept"][0]["kind"], "text")


class TestClientPlanIsReviewed(unittest.TestCase):
    def test_review_not_skipped_for_client_plan(self):
        src = (_REPO / "src" / "tasks_dag.py").read_text(encoding="utf-8")
        self.assertIn("if body.plan_review:", src)
        self.assertNotIn("if not client_plan and body.plan_review:", src)


if __name__ == "__main__":
    unittest.main()
