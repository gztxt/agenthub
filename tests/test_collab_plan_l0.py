#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：协同 v2 计划契约（2026-11-29）。

钉住四件事：
1. 计划字段（title/action/role/deliverable/accept/model_class/max_minutes）不被校验层丢掉；
2. 写类任务没写 deliverable 时，从 files 自动补一个可判定的 artifact 验收；
3. 单叶子不再无脑钉顶档（D2）；只有真汇总/>=3 任务的结论出口才钉；
4. 执行契约 accept 能对 artifact/text/json 给出确定反证。
"""
import json
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import tasks_dag as dag  # noqa: E402
import tasks_runner as runner  # noqa: E402
import tasks_settle as settle_mod  # noqa: E402  拆分阶段4 patch 点
import verifier  # noqa: E402
import cost_backfill  # noqa: E402
import datetime  # noqa: E402


class TestValidatePlan(unittest.TestCase):
    def test_contract_fields_survive(self):
        items = dag._validate_dag([{
            "id": "t1", "task": "把结果写入 work/a.md。", "agent_id": "codex",
            "deps": [], "files": ["work/a.md"], "role": "implement",
            "deliverable": "work/a.md", "accept": [{"kind": "artifact", "path": "work/a.md"}],
            "rollback": "不改仓库", "checkpoint": "每 5 文件", "model_class": "cheap",
            "max_minutes": 12,
        }], {"codex"}, "codex")
        t = items[0]
        self.assertEqual("t1", t["id"])
        self.assertEqual("work/a.md", t["deliverable"])
        self.assertEqual("cheap", t["model_class"])
        self.assertEqual(12, t["max_minutes"])
        self.assertEqual("不改仓库", t["rollback"])
        self.assertEqual("每 5 文件", t["checkpoint"])
        self.assertEqual([{"kind": "artifact", "path": "work/a.md"}], t["accept"])

    def test_auto_deliverable_from_files_for_write_task(self):
        items = dag._validate_dag([{
            "id": "t1", "task": "创建并写入 work/b.md", "agent_id": "codex",
            "deps": [], "files": ["work/b.md"],
        }], {"codex"}, "codex")
        t = items[0]
        self.assertEqual("work/b.md", t["deliverable"])
        self.assertEqual([{"kind": "artifact", "path": "work/b.md"}], t["accept"])

    def test_readonly_task_does_not_guess_deliverable(self):
        items = dag._validate_dag([{
            "id": "t1", "task": "阅读 README 并总结要点", "agent_id": "codex",
            "deps": [], "files": ["README.md"],
        }], {"codex"}, "codex")
        self.assertEqual("", items[0]["deliverable"])
        self.assertEqual([], items[0]["accept"])

    def test_short_title_does_not_cut_mid_sentence(self):
        items = dag._validate_dag([{
            "id": "t1", "task": "先读取文件。然后写一份报告到 work/c.md",
            "agent_id": "codex", "deps": [], "files": ["work/c.md"],
        }], {"codex"}, "codex")
        self.assertEqual("先读取文件。", items[0]["title"])


class TestSynthesisPin(unittest.TestCase):
    def test_single_task_not_pinned(self):
        items = [{"id": "t1", "task": "写 ok", "deps": [], "role": "implement"}]
        out, note = dag.ensure_synthesis(items, "codex")
        self.assertEqual("single_leaf", note["reason"])
        self.assertNotIn("pinned_tier", out[0])

    def test_true_synthesis_pinned(self):
        items = [{"id": "t1", "task": "汇总下面结果", "deps": [], "role": "synthesize"}]
        out, _ = dag.ensure_synthesis(items, "codex")
        self.assertEqual("top", out[0].get("pinned_tier"))

    def test_three_task_leaf_pinned(self):
        items = [{"id": "t1", "deps": []}, {"id": "t2", "deps": []},
                 {"id": "t3", "deps": ["t1", "t2"]}]
        out, _ = dag.ensure_synthesis(items, "codex")
        self.assertEqual("top", out[2].get("pinned_tier"), "覆盖全部上游的结论出口可钉")


class TestAcceptCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0accept-"))
        self._old = settle_mod._artifact_cwd
        settle_mod._artifact_cwd = lambda: str(self.tmp)

    def tearDown(self):
        settle_mod._artifact_cwd = self._old

    def _row(self, accept):
        return {"accept_json": json.dumps(accept, ensure_ascii=False),
                "deliverable": "", "role": "implement"}

    def test_artifact_missing_fails(self):
        v = runner._check_accept(self._row([{"kind": "artifact", "path": "a.md"}]), "done")
        self.assertEqual(verifier.STATUS_FAIL, v["status"])

    def test_artifact_contains(self):
        (self.tmp / "a.md").write_text("hello ok", encoding="utf-8")
        v = runner._check_accept(
            self._row([{"kind": "artifact", "path": "a.md", "contains": "ok"}]), "")
        self.assertEqual(verifier.STATUS_PASS, v["status"])

    def test_artifact_wrong_contains_fails(self):
        (self.tmp / "a.md").write_text("nope", encoding="utf-8")
        v = runner._check_accept(
            self._row([{"kind": "artifact", "path": "a.md", "contains": "ok"}]), "")
        self.assertEqual(verifier.STATUS_FAIL, v["status"])

    def test_text_and_json(self):
        v = runner._check_accept(self._row([{"kind": "text", "contains": "done"}]), "done")
        self.assertEqual(verifier.STATUS_PASS, v["status"])
        v = runner._check_accept(self._row([{"kind": "json", "keys": ["ok"]}]), '{"ok":true}')
        self.assertEqual(verifier.STATUS_PASS, v["status"])
        v = runner._check_accept(self._row([{"kind": "json", "keys": ["ok"]}]), 'not json')
        self.assertEqual(verifier.STATUS_FAIL, v["status"])

    def test_no_accept_is_none(self):
        self.assertIsNone(runner._check_accept({"accept_json": "", "deliverable": ""}, "x"))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestCostMatch(unittest.TestCase):
    def test_csv_row_exact_cost_usd_credits(self):
        t = datetime.datetime(2026, 11, 29, 16, 0, 0,
                              tzinfo=datetime.timezone.utc)
        row = {"_t": t.timestamp(), "status": "200", "agent": "claude-code",
               "requested_model": "workbuddy/glm-5.3", "served_model": "glm-5.3",
               "model": "glm-5.3", "cost_usd": 0.00084, "credits": 0.13,
               "ttft_ms": 120}
        task = {"model": "workbuddy/glm-5.3", "agent_id": "claude-code",
                "started_at": t.isoformat(), "finished_at": t.isoformat()}
        out = cost_backfill.match_task(task, [row])
        self.assertEqual("exact", out["cost_confidence"])
        self.assertAlmostEqual(0.00084, out["cost_usd"], places=6)
        self.assertAlmostEqual(0.13, out["credits"], places=6)
        self.assertEqual(120, out["ttft_ms"])

    def test_no_row_is_none_not_zero(self):
        task = {"model": "x/y", "started_at": "2026-11-29T16:00:00+00:00"}
        out = cost_backfill.match_task(task, [])
        self.assertEqual("none", out["cost_confidence"])
        self.assertNotIn("cost_usd", out)
