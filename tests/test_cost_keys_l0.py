#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：P2-1 每任务 magpie gateway key（成本精确归因）。

判据：
1. **默认关闭**：`COST_EXACT_KEYS` 未设/0 ⇒ 不发任何 magpie 子进程；
2. **只对实测支持环境变量鉴权的 CLI**：claude-code / codex / dsh；pi/omp 等返回 None；
3. 签发失败不抛、不阻断（返回 None）；
4. key 只进 env；codex 的 argv 只带**变量名**，绝不含 key 值；
5. 同一 tag 复用（重试不重发）；非 `task-` tag 不签发。
"""
import os
import pathlib
import sys
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import cost_keys  # noqa: E402


class TestCostKeys(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        cost_keys._CACHE.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        os.environ.clear()
        os.environ.update(self._env)
        cost_keys._CACHE.clear()

    def test_default_off_does_not_spawn(self):
        os.environ.pop("COST_EXACT_KEYS", None)
        with mock.patch.object(cost_keys, "_issue",
                               side_effect=AssertionError("默认关闭时不许签发")) as issue:
            self.assertIsNone(cost_keys.prepare("claude-code", "task-r1-t1"))
        issue.assert_not_called()

    def test_unsupported_agent_returns_none(self):
        os.environ["COST_EXACT_KEYS"] = "1"
        for aid in ("pi", "omp", "codebuddy", "grok", "hermes", "cursor"):
            with mock.patch.object(cost_keys, "_issue",
                                   side_effect=AssertionError("不支持的家不许签发")):
                self.assertIsNone(cost_keys.prepare(aid, "task-r1-t1"), aid)

    def test_claude_env_key_not_in_argv(self):
        os.environ["COST_EXACT_KEYS"] = "1"
        with mock.patch.object(cost_keys, "_issue",
                               return_value=({"key": "k-test", "expires": "2999-01-01T00:00:00+08:00"}, "")):
            out = cost_keys.prepare("claude-code", "task-abc-t1")
        self.assertEqual(out["name"], "hub-task-abc-t1")
        self.assertEqual(out["env"], {"ANTHROPIC_API_KEY": "k-test"})
        self.assertEqual(out["argv"], [])

    def test_codex_argv_only_names_env_var(self):
        os.environ["COST_EXACT_KEYS"] = "1"
        with mock.patch.object(cost_keys, "_issue",
                               return_value=({"key": "k-test", "expires": "2999-01-01T00:00:00+08:00"}, "")):
            out = cost_keys.prepare("codex", "task-abc-t2")
        self.assertEqual(out["env"], {"MAGPIE_RUN_KEY": "k-test"})
        self.assertIn('model_providers.magpie.env_key="MAGPIE_RUN_KEY"', out["argv"])
        self.assertNotIn("k-test", " ".join(out["argv"]), "密钥不得进 argv")

    def test_dsh_env_key(self):
        os.environ["COST_EXACT_KEYS"] = "1"
        with mock.patch.object(cost_keys, "_issue",
                               return_value=({"key": "k-test", "expires": "2999-01-01T00:00:00+08:00"}, "")):
            out = cost_keys.prepare("dsh", "task-abc-t3")
        self.assertEqual(out["env"], {"MAGPIE_GATEWAY_KEY": "k-test"})

    def test_issue_failure_is_not_fatal(self):
        os.environ["COST_EXACT_KEYS"] = "1"
        with mock.patch.object(cost_keys, "_issue", return_value=(None, "boom")):
            self.assertIsNone(cost_keys.prepare("claude-code", "task-abc-t4"))

    def test_same_tag_is_reused(self):
        os.environ["COST_EXACT_KEYS"] = "1"
        with mock.patch.object(cost_keys, "_issue",
                               return_value=({"key": "k-test",
                                              "expires": "2999-01-01T00:00:00+08:00"}, "")) as issue:
            a = cost_keys.prepare("dsh", "task-abc-t5")
            b = cost_keys.prepare("dsh", "task-abc-t5")
        self.assertEqual(a, b)
        issue.assert_called_once()

    def test_non_task_tag_not_issued(self):
        os.environ["COST_EXACT_KEYS"] = "1"
        with mock.patch.object(cost_keys, "_issue",
                               side_effect=AssertionError("非任务 tag 不许签发")):
            self.assertIsNone(cost_keys.prepare("claude-code", "chat-xyz"))

    def test_task_of_tag(self):
        self.assertEqual(cost_keys.task_of_tag("task-abc123-t2"), ("abc123", "t2"))
        self.assertIsNone(cost_keys.task_of_tag("task-abc"))
        self.assertIsNone(cost_keys.task_of_tag("chat-abc-t2"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
