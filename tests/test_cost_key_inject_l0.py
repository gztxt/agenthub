#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：P2-1 cost key 注入适配器（不联网、不调真 CLI）。

用临时可执行脚本冒充 CLI：它把收到的环境变量与 argv 打印出来，验证
`cost_env` 真的进了子进程、`cost_argv` 插在 prompt 前且不含密钥值。
"""
import asyncio
import os
import pathlib
import stat
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import adapters.cli_agent as cli  # noqa: E402


class TestCostKeyInjection(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0costinj-"))
        self.script = self.tmp / "fake-cli"
        self.script.write_text(
            "#!/bin/sh\n"
            "printf 'ENV=%s\\n' \"${ANTHROPIC_API_KEY:-}\"\n"
            "printf 'ARGV=%s\\n' \"$@\"\n", encoding="utf-8")
        self.script.chmod(self.script.stat().st_mode | stat.S_IXUSR)
        self._saved = dict(cli.SPECS)
        cli.SPECS["fake-cost"] = {
            "bin": str(self.script),
            "argv": lambda p, m, x=(): ["--prompt", p],
            "clean": lambda out: (out.strip(), None),
            "model_path": "ccr",
        }
        self.addCleanup(self._restore)

    def _restore(self):
        cli.SPECS.clear()
        cli.SPECS.update(self._saved)
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cost_env_reaches_child_and_key_name_returned(self):
        ad = cli.CliAgentAdapter(None, "fake-cost")
        r = asyncio.run(ad.chat("hi", cost_env={"ANTHROPIC_API_KEY": "k-test"},
                                cost_key_name="hub-task-r1-t1"))
        self.assertTrue(r["success"], r)
        self.assertIn("ENV=k-test", r["response"])
        self.assertEqual(r["cost_key_name"], "hub-task-r1-t1")

    def test_cost_argv_inserted_before_prompt(self):
        cli.SPECS["fake-cost"]["argv"] = lambda p, m, x=(): ["--prompt", p]
        ad = cli.CliAgentAdapter(None, "fake-cost")
        r = asyncio.run(ad.chat(
            "hi", cost_argv=["-c", 'model_providers.magpie.env_key="MAGPIE_RUN_KEY"'],
            cost_env={"MAGPIE_RUN_KEY": "k-test"}))
        self.assertTrue(r["success"], r)
        self.assertIn('model_providers.magpie.env_key="MAGPIE_RUN_KEY"', r["response"])
        self.assertNotIn("k-test", r["response"].split("ARGV=")[-1],
                         "密钥不得出现在 argv")


if __name__ == "__main__":
    unittest.main(verbosity=2)
