"""T3-03 分阶段接适配器（L0）。

验收口径：
  · 接入顺序 Claude / Hermes / OpenClaw / Codex / OpenCode / Pi；
  · 每个 agent 都有 health + 一个最小 execute 用例（离线：临时 shell 替身）；
  · 暂存接入（openclaw / opencode）不进 SPECS、不注册 registry，
    因此不改变既有 dispatchable_ids() / 调度行为。
"""
import os
import pathlib
import stat
import sys
import tempfile
import types
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

from adapters import cli_agent  # noqa: E402
from adapters.cli_agent import (  # noqa: E402
    CliAgentAdapter, SPECS, STAGED_SPECS, STAGING_ORDER, staged_adapter,
)


def _cfg():
    return types.SimpleNamespace()


class TestStagingOrder(unittest.TestCase):
    def test_order_is_priority_sequence(self):
        self.assertEqual(STAGING_ORDER, (
            "claude-code", "hermes", "openclaw", "codex", "opencode", "pi"))

    def test_every_staged_agent_has_a_definition(self):
        for aid in STAGING_ORDER:
            self.assertTrue(aid in SPECS or aid in STAGED_SPECS, aid)

    def test_staged_specs_are_disjoint_from_dispatch_specs(self):
        self.assertEqual(set(SPECS) & set(STAGED_SPECS), set())

    def test_staged_specs_have_binary_argv_cleaner(self):
        for aid, sp in STAGED_SPECS.items():
            self.assertTrue(sp.get("bin"), aid)
            self.assertTrue(callable(sp.get("argv")), aid)
            self.assertTrue(callable(sp.get("clean")), aid)
            self.assertTrue(sp.get("staged"), aid)

    def test_staged_argv_keeps_prompt_single_element(self):
        prompt = "读 /tmp/a; rm -rf /  # `boom`"
        for aid, sp in STAGED_SPECS.items():
            argv = sp["argv"](prompt, None)
            self.assertIn(prompt, argv, aid)
            self.assertFalse(any(a == "sh" or a.endswith("/sh") for a in argv), aid)

    def test_openclaw_argv_shape(self):
        self.assertEqual(
            STAGED_SPECS["openclaw"]["argv"]("P", None),
            ["agent", "--message", "P"])
        self.assertEqual(
            STAGED_SPECS["openclaw"]["argv"]("P", "m1"),
            ["agent", "--message", "P", "--model", "m1"])

    def test_opencode_argv_shape(self):
        self.assertEqual(
            STAGED_SPECS["opencode"]["argv"]("P", None),
            ["run", "P"])
        self.assertEqual(
            STAGED_SPECS["opencode"]["argv"]("P", "m1"),
            ["run", "-m", "m1", "P"])

    def test_staged_factory_rejects_unknown_agent(self):
        with self.assertRaises(KeyError):
            staged_adapter(_cfg(), "not-a-staged-agent")


class TestStagedAgentsHealthAndExecute(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _fake(self, body, name="fake"):
        p = self.dir / name
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return str(p)

    def _adapter(self, agent_id, bin_path):
        if agent_id in STAGED_SPECS:
            ad = staged_adapter(_cfg(), agent_id)
        else:
            ad = CliAgentAdapter(_cfg(), agent_id)
        ad.spec = dict(ad.spec, bin=bin_path)
        ad._bin = None
        return ad

    async def test_each_agent_health_and_minimal_execute(self):
        for idx, aid in enumerate(STAGING_ORDER):
            with self.subTest(agent=aid):
                fake = self._fake('echo "staged-ok-%s"' % idx, name="fake-%d" % idx)
                ad = self._adapter(aid, fake)
                h = await ad.health()
                self.assertEqual(h["status"], "ok", aid)
                self.assertTrue(h["ok"], aid)
                self.assertTrue(h["supported"], aid)
                r = await ad.execute("ping", timeout_s=5)
                self.assertTrue(r["ok"], aid)
                self.assertTrue(r["success"], aid)
                self.assertEqual(r["status"], "ok", aid)
                self.assertEqual(r["capability"], "execute", aid)
                self.assertIn("staged-ok-%s" % idx, r["response"], aid)

    async def test_missing_binary_health_is_explicit_error(self):
        missing = str(self.dir / "missing-bin")
        for aid in STAGING_ORDER:
            with self.subTest(agent=aid):
                ad = self._adapter(aid, missing)
                h = await ad.health()
                self.assertEqual(h["status"], "error", aid)
                self.assertFalse(h["ok"], aid)
                self.assertIn("binary_not_found", h["reason"] or "", aid)
                r = await ad.execute("ping", timeout_s=5)
                self.assertFalse(r["ok"], aid)
                self.assertEqual(r["status"], "error", aid)

    async def test_staged_approval_flags_read_from_own_spec(self):
        old = os.environ.get("TASK_CLI_YOLO")
        os.environ["TASK_CLI_YOLO"] = "1"
        try:
            ad = staged_adapter(_cfg(), "openclaw")
            self.assertEqual(cli_agent._approve_flags_for_spec(ad.spec), [])
            with_spec = staged_adapter(_cfg(), "opencode")
            with_spec.spec = dict(with_spec.spec, approve=("--auto",))
            self.assertEqual(
                cli_agent._approve_flags_for_spec(with_spec.spec), ["--auto"])
        finally:
            if old is None:
                os.environ.pop("TASK_CLI_YOLO", None)
            else:
                os.environ["TASK_CLI_YOLO"] = old

    async def test_staged_execute_honors_staged_approve_flag(self):
        old = os.environ.get("TASK_CLI_YOLO")
        os.environ["TASK_CLI_YOLO"] = "1"
        try:
            fake = self._fake('echo "$@"', name="fake-args")
            ad = staged_adapter(_cfg(), "opencode")
            captured = {}

            def argv(p, m, x=()):
                captured["flags"] = list(x)
                return ["run", p]

            ad.spec = dict(ad.spec, bin=fake, argv=argv, approve=("--auto",))
            ad._bin = None
            r = await ad.execute("ping", timeout_s=5)
            self.assertTrue(r["ok"], r)
            self.assertEqual(captured.get("flags"), ["--auto"])
        finally:
            if old is None:
                os.environ.pop("TASK_CLI_YOLO", None)
            else:
                os.environ["TASK_CLI_YOLO"] = old


class TestStagingDoesNotChangeScheduling(unittest.TestCase):
    def test_staged_agents_are_not_registered(self):
        import registry
        from config import Config
        saved = dict(registry._adapters)
        try:
            adapters = registry.build_adapters(Config())
            for aid in STAGED_SPECS:
                self.assertNotIn(aid, adapters,
                                 "%s 只允许显式 staged_adapter 接入" % aid)
                self.assertNotIn(aid, registry._adapters)
        finally:
            registry._adapters.clear()
            registry._adapters.update(saved)

    def test_dispatchable_pool_excludes_staged_agents(self):
        import registry
        from config import Config
        saved = dict(registry._adapters)
        try:
            registry.build_adapters(Config())
            ids = registry.dispatchable_ids()
            for aid in STAGED_SPECS:
                self.assertNotIn(aid, ids)
        finally:
            registry._adapters.clear()
            registry._adapters.update(saved)


if __name__ == "__main__":
    unittest.main()
