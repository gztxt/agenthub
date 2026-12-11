#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-08 写类任务默认验收升级 + 同模型自审标注。

钉住三件事（与 ticket T-08 验收一一对应）：
(a) 写类假绿样例：只回长文不落文件 —— `nonempty` 仍 pass，但 `artifacts`
    （带文件上下文）判 fail/insufficient，绝不放行；
(b) 同模型自审标注 `reviewer_same_model` 可见：三方比对口径与缺数据⇒None；
(c) 无 deliverable 降级 `nonempty` 并显式记 `weak_verify`；有 deliverable
    默认升级 `artifacts`；显式指定 verify_kind 的路径不被改动（兼容铁律）。

分层口径（tests/tiers.py）：纯函数 + 临时目录，不起服务、不连网、零 SKIP。
"""
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import tasks_dag as dag  # noqa: E402
import verifier  # noqa: E402

LONG_TEXT = "已完成全部工作，产物如下：" + "这是很长的正文内容，用来证明非空长文。" * 20


class TestFalseGreenSample(unittest.TestCase):
    """(a) 只回长文不落文件：nonempty 放行，artifacts（带 files）判 fail。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="t08-")
        self.root = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_nonempty_passes_long_text_as_before(self):
        v = verifier.verify("nonempty", output=LONG_TEXT)
        self.assertEqual(verifier.STATUS_PASS, v["status"])

    def test_artifacts_missing_file_fails_not_pass(self):
        v = verifier.verify("artifacts", output=LONG_TEXT,
                            files=["out/report.md"], cwd=str(self.root),
                            prompt="写入 out/report.md")
        self.assertEqual(verifier.STATUS_FAIL, v["status"])
        self.assertNotEqual(verifier.STATUS_PASS, v["status"])
        self.assertTrue(v["gaps"], "fail 须附结构化缺口")

    def test_artifacts_passes_when_file_actually_lands(self):
        (self.root / "report.md").write_text("真正落盘的内容", encoding="utf-8")
        v = verifier.verify("artifacts", output=LONG_TEXT,
                            files=["report.md"], cwd=str(self.root),
                            prompt="写入 report.md")
        self.assertEqual(verifier.STATUS_PASS, v["status"], v)

    def test_artifacts_empty_files_is_insufficient_not_pass(self):
        v = verifier.verify("artifacts", output=LONG_TEXT, files=[],
                            cwd=str(self.root), prompt="写入 report.md")
        self.assertEqual(verifier.STATUS_INSUFFICIENT, v["status"])

    def test_artifacts_without_files_context_admits_not_judging_landing(self):
        # runner 主链形态：只给 output/expect。文本门 pass，但 detail 须明示
        # 未判落地（不得冒充已验产物），落地由 runner overlay 负责。
        v = verifier.verify("artifacts", output=LONG_TEXT)
        self.assertEqual(verifier.STATUS_PASS, v["status"])
        self.assertIn("未判", v["detail"])

    def test_artifacts_registered(self):
        self.assertIn("artifacts", verifier.known_kinds())


class TestReviewerSameModel(unittest.TestCase):
    """(b) reviewer_same_model 三方比对口径：≥2 全等⇒True，任一相异⇒False，<2⇒None。"""

    def test_all_same_is_true(self):
        self.assertIs(True, verifier.reviewer_same_model(
            "glm-5.2", "GLM-5.2", " glm-5.2 "))
        v = verifier.verify("nonempty", output="done",
                            leader_model="m1", judge_model="m1", executor_model="M1")
        self.assertIs(True, v["reviewer_same_model"])

    def test_any_distinct_is_false(self):
        self.assertIs(False, verifier.reviewer_same_model("m1", "m2", "m1"))
        self.assertIs(False, verifier.reviewer_same_model("m1", "m1", "m2"))

    def test_fewer_than_two_known_is_none_never_fabricated(self):
        self.assertIsNone(verifier.reviewer_same_model(None, None, "m1"))
        self.assertIsNone(verifier.reviewer_same_model(None, None, None))
        self.assertIsNone(verifier.reviewer_same_model("", "  ", None))
        v = verifier.verify("nonempty", output="done", executor_model="m1")
        self.assertIsNone(v["reviewer_same_model"])

    def test_no_alias_inference(self):
        # 只做去空白+大小写归一：`claude/x` 与 `x` 视为不同名（口径见 verifier 头注）。
        self.assertIs(False, verifier.reviewer_same_model("claude/x", "x", "x"))

    def test_models_do_not_change_three_state_verdict(self):
        a = verifier.verify("nonempty", output="done")
        b = verifier.verify("nonempty", output="done",
                            leader_model="m1", judge_model="m1", executor_model="m1")
        self.assertEqual(a["status"], b["status"])
        self.assertEqual(a["gaps"], b["gaps"])

    def test_annotate_items_visible(self):
        items = [{"id": "t1", "model": "glm-5.2"},
                 {"id": "t2", "model_planned": "other-1"},
                 {"id": "t3"}]
        dag._annotate_reviewer_models(items, leader_model=None, judge_model="glm-5.2")
        # t1: judge 与 executor 同模型（leader 未知）⇒ True
        self.assertIs(True, items[0]["reviewer_same_model"])
        self.assertEqual("glm-5.2", items[0]["reviewer_models"]["executor"])
        # t2: judge 与 executor 相异 ⇒ False
        self.assertIs(False, items[1]["reviewer_same_model"])
        # t3: 已知仅 judge 一方 ⇒ None，不编造
        self.assertIsNone(items[2]["reviewer_same_model"])
        self.assertIsNone(items[2]["reviewer_models"]["executor"])


class TestValidateDagVerifyDefaults(unittest.TestCase):
    """(c) 拆解期默认验收类型：含 deliverable⇒artifacts，无⇒nonempty+weak_verify，
    显式指定不改。"""

    def _one(self, raw, **kw):
        items = dag._validate_dag([raw], {"codex"}, "codex", **kw)
        self.assertEqual(1, len(items))
        return items[0]

    def test_write_task_with_deliverable_defaults_to_artifacts(self):
        t = self._one({
            "id": "t1", "task": "把结果写入 work/a.md。", "agent_id": "codex",
            "deps": [], "files": ["work/a.md"], "deliverable": "work/a.md",
        })
        self.assertEqual("artifacts", t["verify_kind"])
        self.assertNotIn("weak_verify", t.get("verify_note") or "")

    def test_write_task_auto_deliverable_from_files_defaults_to_artifacts(self):
        t = self._one({
            "id": "t1", "task": "创建并写入 work/b.md", "agent_id": "codex",
            "deps": [], "files": ["work/b.md"],
        })
        self.assertEqual("work/b.md", t["deliverable"])
        self.assertEqual("artifacts", t["verify_kind"])

    def test_no_deliverable_downgrades_to_nonempty_with_weak_verify(self):
        t = self._one({
            "id": "t1", "task": "阅读 README 并总结要点", "agent_id": "codex",
            "deps": [], "files": ["README.md"],
        })
        self.assertEqual("", t["deliverable"])
        self.assertEqual("nonempty", t["verify_kind"])
        self.assertIn("weak_verify(default)", t["verify_note"])

    def test_explicit_nonempty_on_write_task_is_preserved(self):
        t = self._one({
            "id": "t1", "task": "把结果写入 work/a.md。", "agent_id": "codex",
            "deps": [], "files": ["work/a.md"], "deliverable": "work/a.md",
            "verify_kind": "nonempty",
        })
        self.assertEqual("nonempty", t["verify_kind"], "显式指定路径一律不改")

    def test_explicit_nonempty_without_deliverable_notes_explicit_weak(self):
        t = self._one({
            "id": "t1", "task": "阅读 README 并总结要点", "agent_id": "codex",
            "deps": [], "files": ["README.md"], "verify_kind": "nonempty",
        })
        self.assertEqual("nonempty", t["verify_kind"])
        self.assertIn("weak_verify(explicit)", t["verify_note"])

    def test_explicit_json_array_is_preserved(self):
        t = self._one({
            "id": "t1", "task": "输出 JSON 数组", "agent_id": "codex",
            "deps": [], "verify_kind": "json_array",
        })
        self.assertEqual("json_array", t["verify_kind"])

    def test_run_level_non_default_kind_applies_when_item_unspecified(self):
        t = self._one({
            "id": "t1", "task": "把结果写入 work/a.md。", "agent_id": "codex",
            "deps": [], "files": ["work/a.md"], "deliverable": "work/a.md",
        }, default_verify_kind="json_array")
        self.assertEqual("json_array", t["verify_kind"],
                         "run 级显式非默认 kind 优先于机械默认")

    def test_run_level_default_nonempty_is_treated_as_unspecified(self):
        # DecomposeIn.verify_kind 默认 "nonempty" 不可分辨显式/默认，
        # 故 run 级传 nonempty 仍走机械默认（写类⇒artifacts）。
        t = self._one({
            "id": "t1", "task": "把结果写入 work/a.md。", "agent_id": "codex",
            "deps": [], "files": ["work/a.md"], "deliverable": "work/a.md",
        }, default_verify_kind="nonempty")
        self.assertEqual("artifacts", t["verify_kind"])

    def test_unknown_per_item_kind_falls_through_to_default(self):
        t = self._one({
            "id": "t1", "task": "把结果写入 work/a.md。", "agent_id": "codex",
            "deps": [], "files": ["work/a.md"], "deliverable": "work/a.md",
            "verify_kind": "bogus_kind",
        })
        self.assertEqual("artifacts", t["verify_kind"])


class TestSynthesisWeakVerifyNote(unittest.TestCase):
    def test_synthesis_node_carries_weak_verify_note(self):
        items = [{"id": "t1", "task": "写 a", "deps": [], "role": "implement"},
                 {"id": "t2", "task": "写 b", "deps": [], "role": "implement"}]
        out, _note = dag.ensure_synthesis(items, "codex")
        synth = out[-1]
        self.assertEqual("nonempty", synth.get("verify_kind"))
        self.assertIn("weak_verify(default)", synth.get("verify_note") or "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
