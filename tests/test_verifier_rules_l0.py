#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T2-07 验收规则强化（按任务类型分规则 / 故障注入 / 口径一致）。

守的判据（台账 T2-07）：
1. 任务类型推断：显式合法值优先；prompt 关键词 + files 扩展名打分；无信号/并列 ⇒ generic；
2. 三类型规则：code/doc/ops 各有必须证据，缺失 ⇒ fail 且可重试；generic 不叠加；
   未知显式 task_type ⇒ insufficient（绝不判 pass）；类型规则只降级不升级；
3. 故障注入：类型规则自身抛异常 ⇒ insufficient（rule_error），不冒充 pass；
4. verdict 与 submitted/accepted 口径一致：success / submitted / pending / failed
   四态下 submitted_at、accepted_at、accepted_by、finished_at、verdict、verify_reason 组合固定；
5. 完整执行证据：profile_events(task_exec) 的 detail 带 task_type/rule；task_attempts
   落 execution_result 与 verification_result（pass 路径仍为字面 "pass"）；
6. 重启后不重复外部操作：终态任务不被 recover_interrupted_tasks 拉起重派。

分层口径（tests/tiers.py）：临时 db + 假 chat_fn + 打桩 classify_output/_start_runner，
零网络、不起服务。
"""
import asyncio
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import chain_judge             # noqa: E402
import db                      # noqa: E402
import tasks                   # noqa: E402
import tasks_tiers as tiers    # noqa: E402
import tasks_runner as runner  # noqa: E402
import verifier                # noqa: E402

_COMPLETED = {"ok": True, "label": "completed", "evidence": "real answer",
              "ms": 1, "model": "stub", "why": "", "skipped": False}

_CODE_PROMPT = "实现一个函数并补充单元测试"
_CODE_OUTPUT = "```python\ndef add(a, b):\n    return a + b\n```\nRan 1 test in 0.01s\nOK"
_DOC_PROMPT = "写一份项目调研报告"
_DOC_OUTPUT = ("本项目调研结论：现有验收链路具备三态判据，"
               "但缺少按任务类型分化的规则；建议补齐代码、文档与运维三类证据口径，"
               "并将 unknown 收束为 insufficient，确保不会自动放行。")
_OPS_PROMPT = "重启 nginx 并检查服务状态"
_OPS_OUTPUT = "已执行 systemctl restart nginx，退出码 0，服务状态 active (running)"


class TestInferTaskType(unittest.TestCase):
    def test_explicit_valid_wins_over_prompt(self):
        self.assertEqual("code", verifier.infer_task_type(
            prompt="写一份年度总结报告", task_type="code"))
        self.assertEqual("doc", verifier.infer_task_type(
            prompt="实现函数", task_type=" DOC "))

    def test_prompt_keywords(self):
        self.assertEqual("code", verifier.infer_task_type(prompt=_CODE_PROMPT))
        self.assertEqual("doc", verifier.infer_task_type(prompt=_DOC_PROMPT))
        self.assertEqual("ops", verifier.infer_task_type(prompt=_OPS_PROMPT))
        self.assertEqual("code", verifier.infer_task_type(
            prompt="fix the bug and implement function"))

    def test_files_extension_hints(self):
        self.assertEqual("code", verifier.infer_task_type(
            prompt="do t1", files=["src/a.py"]))
        self.assertEqual("doc", verifier.infer_task_type(
            prompt="do t1", files="[\"docs/a.md\"]"))
        self.assertEqual("ops", verifier.infer_task_type(
            prompt="do t1", files=[{"path": "deploy/agenthub.service"}]))

    def test_no_signal_or_tie_is_generic(self):
        self.assertEqual("generic", verifier.infer_task_type(prompt="do t1"))
        self.assertEqual("generic", verifier.infer_task_type(prompt=""))
        # 文档 1 分 + 运维 1 分并列 ⇒ 歧义不判
        self.assertEqual("generic", verifier.infer_task_type(
            prompt="写文档并部署服务"))
        # 显式非法值不瞎猜，无信号回 generic
        self.assertEqual("generic", verifier.infer_task_type(
            prompt="do t1", task_type="mystery"))


class TestTaskTypeRules(unittest.TestCase):
    def _gids(self, v):
        return [g["id"] for g in v["gaps"]]

    def test_code_rule_requires_code_evidence(self):
        bad = verifier.verify("nonempty", output="已处理完毕", task_type="code")
        self.assertEqual(verifier.STATUS_FAIL, bad["status"])
        self.assertIn("code_evidence_missing", self._gids(bad))
        self.assertTrue(bad["repairable"])
        self.assertEqual("code", bad["task_type"])
        self.assertEqual("code_evidence", bad["rule"])
        good = verifier.verify("nonempty", output=_CODE_OUTPUT, task_type="code")
        self.assertEqual(verifier.STATUS_PASS, good["status"])
        self.assertEqual("code_evidence", good["rule"])
        self.assertEqual([], good["gaps"])

    def test_doc_rule_requires_min_length(self):
        bad = verifier.verify("nonempty", output="太短了", task_type="doc")
        self.assertEqual(verifier.STATUS_FAIL, bad["status"])
        self.assertIn("doc_evidence_missing", self._gids(bad))
        self.assertTrue(bad["repairable"])
        self.assertEqual("doc_evidence", bad["rule"])
        good = verifier.verify("nonempty", output=_DOC_OUTPUT, task_type="doc")
        self.assertEqual(verifier.STATUS_PASS, good["status"])
        self.assertEqual("doc_evidence", good["rule"])

    def test_ops_rule_requires_execution_evidence(self):
        bad = verifier.verify("nonempty", output="操作完成", task_type="ops")
        self.assertEqual(verifier.STATUS_FAIL, bad["status"])
        self.assertIn("ops_evidence_missing", self._gids(bad))
        self.assertTrue(bad["repairable"])
        self.assertEqual("ops_evidence", bad["rule"])
        good = verifier.verify("nonempty", output=_OPS_OUTPUT, task_type="ops")
        self.assertEqual(verifier.STATUS_PASS, good["status"])
        self.assertEqual("ops_evidence", good["rule"])

    def test_generic_adds_no_extra_rule(self):
        v = verifier.verify("nonempty", output="ok", task_type="generic")
        self.assertEqual(verifier.STATUS_PASS, v["status"])
        self.assertEqual("generic", v["rule"])
        self.assertEqual("generic", v["task_type"])

    def test_unknown_task_type_is_insufficient(self):
        v = verifier.verify("nonempty", output=_CODE_OUTPUT, task_type="mystery")
        self.assertEqual(verifier.STATUS_INSUFFICIENT, v["status"],
                         "未知类型绝不放行成 pass")
        self.assertIn("unknown_task_type", self._gids(v))
        self.assertFalse(v["repairable"])
        self.assertEqual("unknown_task_type", v["rule"])

    def test_type_rule_only_downgrades_never_upgrades(self):
        # 基础 kind 已 fail：类型规则不得把状态洗成 pass
        v = verifier.verify("json_array", output="not json", task_type="doc")
        self.assertEqual(verifier.STATUS_FAIL, v["status"])
        self.assertIn("invalid_json", self._gids(v))
        # 未知 kind 仍是 insufficient unknown_kind
        v2 = verifier.verify("no_such_kind", output=_CODE_OUTPUT, task_type="code")
        self.assertEqual(verifier.STATUS_INSUFFICIENT, v2["status"])
        self.assertIn("unknown_kind", self._gids(v2))

    def test_no_task_type_keeps_legacy_behavior(self):
        v = verifier.verify("nonempty", output="x")
        self.assertEqual(verifier.STATUS_PASS, v["status"])
        self.assertEqual("base", v["rule"])
        self.assertEqual("generic", v["task_type"])
        # output=None 仍是 insufficient no_output，不跑类型规则
        v2 = verifier.verify("nonempty", output=None, task_type="code")
        self.assertEqual(verifier.STATUS_INSUFFICIENT, v2["status"])
        self.assertIn("no_output", self._gids(v2))

    def test_verdict_shape_has_task_type_and_rule(self):
        v = verifier.verify("nonempty", output=_OPS_OUTPUT, task_type="ops")
        for key in ("status", "kind", "gaps", "repairable", "detail",
                    "reviewer_same_model", "task_type", "rule"):
            self.assertIn(key, v)

    def test_rule_exception_becomes_insufficient(self):
        def boom(*a, **k):
            raise RuntimeError("rule exploded")
        with mock.patch.object(verifier, "_apply_task_type_rules", side_effect=boom):
            v = verifier.verify("nonempty", output=_DOC_OUTPUT, task_type="doc")
        self.assertEqual(verifier.STATUS_INSUFFICIENT, v["status"])
        self.assertIn("rule_error", self._gids(v))
        self.assertEqual("error", v["rule"])
        self.assertFalse(v["repairable"])


class _RunnerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0vrule-"))
        self._saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        self._saved_conc = tiers.MAX_CONCURRENCY
        self._saved_sleep = tiers.LOOP_SLEEP_S
        self._saved_auto = tiers.AUTO_ACCEPT
        self._saved_retry = tiers.MAX_AUTO_RETRY
        tiers.MAX_CONCURRENCY = 1
        tiers.LOOP_SLEEP_S = 0.01
        self.started = []
        self._saved_start = runner._start_runner
        runner._start_runner = lambda rid: self.started.append(rid)
        self._saved_cls = chain_judge.classify_output
        # 屏蔽环境变量 CHAIN_JUDGE：L0 不连网、不依赖当前 shell
        chain_judge.classify_output = lambda task, out, **kw: dict(_COMPLETED)
        self.chat_calls = 0
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved_conn
        tiers.MAX_CONCURRENCY = self._saved_conc
        tiers.LOOP_SLEEP_S = self._saved_sleep
        tiers.AUTO_ACCEPT = self._saved_auto
        tiers.MAX_AUTO_RETRY = self._saved_retry
        runner._start_runner = self._saved_start
        chain_judge.classify_output = self._saved_cls
        tasks.set_context(chat_fn=None)

    def _insert(self, run_id, tid, prompt="do t1", verify_kind="nonempty"):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,'pending',?,?,?)",
            (run_id, tid, run_id, prompt, prompt, "claude",
             tasks.json.dumps([]), verify_kind, now, now))

    def _row(self, tid):
        return db.query("SELECT * FROM tasks WHERE task_id=?", (tid,))[0]

    def _set_chat(self, response):
        async def chat(agent_id, message, trace_id=None):
            self.chat_calls += 1
            return {"success": True, "response": response}
        tasks.set_context(chat_fn=chat)

    def _run_task_once(self, tid):
        row = self._row(tid)
        asyncio.run(tasks._run_task(row["run_id"], row))

    def _events(self, kind=None):
        if kind is None:
            return db.query("SELECT * FROM profile_events WHERE source='task_exec'")
        return db.query(
            "SELECT * FROM profile_events WHERE source='task_exec' AND status=?",
            (kind,))

    def _attempts(self):
        return db.query("SELECT * FROM task_attempts ORDER BY attempt_id")


class TestRunnerVerdictConsistency(_RunnerBase):
    def test_auto_accept_code_pass_is_accepted_with_evidence(self):
        self._insert("r1", "t1", prompt=_CODE_PROMPT)
        self._set_chat(_CODE_OUTPUT)
        self._run_task_once("t1")
        row = self._row("t1")
        self.assertEqual("success", row["status"])
        self.assertEqual("pass", row["verdict"])
        self.assertIsNotNone(row["submitted_at"])
        self.assertIsNotNone(row["accepted_at"])
        self.assertEqual("auto", row["accepted_by"])
        self.assertIsNotNone(row["finished_at"])
        self.assertIsNone(row["verify_reason"])
        self.assertIsNotNone(row["verify_ms"])
        self.assertIsNotNone(row["judge_json"])
        ev = self._events("success")
        self.assertEqual(1, len(ev), "成功必须有 task_exec 证据事件")
        detail = json.loads(ev[0]["detail"])
        self.assertEqual("code", detail["task_type"])
        self.assertEqual("code_evidence", detail["rule"])
        self.assertEqual("nonempty", detail["verify"])
        atts = self._attempts()
        self.assertEqual(1, len(atts))
        self.assertEqual("success", atts[0]["status"])
        self.assertEqual("pass", atts[0]["verification_result"])
        self.assertTrue(atts[0]["execution_result"])

    def test_manual_accept_doc_pass_stops_at_submitted(self):
        tiers.AUTO_ACCEPT = False
        self._insert("r2", "t1", prompt=_DOC_PROMPT)
        self._set_chat(_DOC_OUTPUT)
        self._run_task_once("t1")
        row = self._row("t1")
        self.assertEqual("submitted", row["status"])
        self.assertEqual("pass", row["verdict"])
        self.assertIsNotNone(row["submitted_at"])
        self.assertIsNone(row["accepted_at"])
        self.assertIsNone(row["accepted_by"])
        self.assertIsNone(row["finished_at"])
        ev = self._events("submitted")
        self.assertEqual(1, len(ev))
        detail = json.loads(ev[0]["detail"])
        self.assertEqual("doc", detail["task_type"])
        self.assertEqual("doc_evidence", detail["rule"])
        atts = self._attempts()
        self.assertEqual(1, len(atts))
        self.assertEqual("submitted", atts[0]["status"])

    def test_code_rule_fail_auto_retry_pending_without_submit(self):
        self._insert("r3", "t1", prompt=_CODE_PROMPT)
        self._set_chat("已处理完毕，没有代码也没有测试")
        self._run_task_once("t1")
        row = self._row("t1")
        self.assertEqual("pending", row["status"])
        self.assertEqual("fail", row["verdict"])
        self.assertIn("code_evidence_missing", row["verify_reason"] or "")
        self.assertIsNone(row["submitted_at"])
        self.assertIsNone(row["accepted_at"])
        self.assertIsNone(row["accepted_by"])
        self.assertEqual(1, int(row["attempts"] or 0))
        ev = self._events("retry")
        self.assertEqual(1, len(ev))
        detail = json.loads(ev[0]["detail"])
        self.assertEqual("code", detail["task_type"])
        self.assertEqual("code_evidence", detail["rule"])
        self.assertEqual("fail", detail["verify_status"])
        atts = self._attempts()
        self.assertEqual("retry", atts[0]["status"])
        self.assertIn("code_evidence_missing", atts[0]["verification_result"] or "")

    def test_ops_rule_fail_exhausted_is_failed(self):
        tiers.MAX_AUTO_RETRY = 0
        self._insert("r4", "t1", prompt=_OPS_PROMPT)
        self._set_chat("操作完成")
        self._run_task_once("t1")
        row = self._row("t1")
        self.assertEqual("failed", row["status"])
        self.assertEqual("fail", row["verdict"])
        self.assertIn("ops_evidence_missing", row["verify_reason"] or "")
        self.assertIsNone(row["submitted_at"])
        self.assertIsNone(row["accepted_at"])
        self.assertIsNotNone(row["finished_at"])
        ev = self._events("fail")
        self.assertEqual(1, len(ev))
        detail = json.loads(ev[0]["detail"])
        self.assertEqual("ops", detail["task_type"])
        self.assertEqual("ops_evidence", detail["rule"])
        self.assertEqual("fail", detail["verify_status"])
        self.assertEqual("failed", self._attempts()[0]["status"])

    def test_insufficient_never_submitted_or_accepted(self):
        self._insert("r5", "t1", prompt="do t1", verify_kind="mystery_kind")
        self._set_chat("whatever answer")
        self._run_task_once("t1")
        row = self._row("t1")
        self.assertEqual("failed", row["status"], "unknown kind 不得通过")
        self.assertEqual("insufficient", row["verdict"])
        self.assertIn("unknown_kind", row["verify_reason"] or "")
        self.assertIsNone(row["submitted_at"])
        self.assertIsNone(row["accepted_at"])
        self.assertIsNone(row["accepted_by"])
        ev = self._events("fail")
        self.assertEqual(1, len(ev))
        self.assertEqual("insufficient", json.loads(ev[0]["detail"])["verify_status"])

    def test_rule_exception_in_runner_is_insufficient_not_pass(self):
        self._insert("r6", "t1", prompt=_DOC_PROMPT)
        self._set_chat(_DOC_OUTPUT)

        def boom(*a, **k):
            raise RuntimeError("rule exploded")
        with mock.patch.object(verifier, "_apply_task_type_rules", side_effect=boom):
            self._run_task_once("t1")
        row = self._row("t1")
        self.assertEqual("failed", row["status"])
        self.assertEqual("insufficient", row["verdict"])
        self.assertIn("rule_error", row["verify_reason"] or "")
        self.assertIsNone(row["submitted_at"])
        self.assertIsNone(row["accepted_at"])
        ev = self._events("fail")
        detail = json.loads(ev[0]["detail"])
        self.assertEqual("doc", detail["task_type"])
        self.assertEqual("error", detail["rule"])

    def test_recovery_does_not_repeat_terminal_external_action(self):
        self._insert("r7", "t1", prompt=_CODE_PROMPT)
        self._set_chat(_CODE_OUTPUT)
        self._run_task_once("t1")
        self.assertEqual("success", self._row("t1")["status"])
        self.assertEqual(1, self.chat_calls)
        # 模拟重启：终态行不得被拉起重派，外部动作次数保持 1
        self.assertEqual(0, runner.recover_interrupted_tasks())
        self.assertEqual(1, self.chat_calls, "终态任务重启后不得重复外部操作")
        self.assertEqual([], self._events("retry"))


if __name__ == "__main__":
    unittest.main()
