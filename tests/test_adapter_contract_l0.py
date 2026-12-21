"""统一 Adapter 契约（T3-01）的 L0 契约测试。

钉的是「10 项能力逐一有明确答案」：
  · 每个 adapter 都实现 discover/health/capabilities/list_models/create_session/
    resume_session/execute/stream/cancel/get_usage；
  · capabilities() 声明与真实行为一致：声明 unsupported 的必须显式返回 unsupported，
    绝不伪装成空成功；声明 supported 的返回 ok/error 真实状态；
  · 现有 chat()/chat_stream()/chat_events()/get_models()/health_check() 向后兼容。

全程离线：CLI 用临时 shell 脚本替身，网关/TDAI 用 127.0.0.1:1 拒绝连接，
OpenAI 兼容适配器的网络接缝用实例方法打桩。
"""
import json
import os
import pathlib
import stat
import sys
import tempfile
import types
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import events  # noqa: E402
from adapters import base  # noqa: E402
from adapters.base import BaseAdapter, PROTOCOL_VERSION  # noqa: E402
from adapters.cli_agent import CliAgentAdapter, SPECS  # noqa: E402
from adapters.openai_compat import OpenAICompatAdapter  # noqa: E402
from adapters.tdai import TDAIAdapter  # noqa: E402

DEAD_URL = "http://127.0.0.1:1"


class FakeAdapter(BaseAdapter):
    """只具备基类元能力的假适配器。"""

    def __init__(self, agent_id="fake"):
        super().__init__(types.SimpleNamespace())
        self.agent_id = agent_id

    async def chat(self, message, session_id=None, model=None, history=None,
                   cwd=None, **kwargs):
        return {"success": True, "agent": self.agent_id,
                "response": "echo:" + message, "model": model, "usage": None}

    async def chat_stream(self, message, session_id=None, model=None,
                          history=None, cwd=None, **kwargs):
        yield "echo:" + message

    async def get_sessions(self, limit=10):
        return []

    async def get_models(self):
        return ["fake-model"]


class FullFakeAdapter(FakeAdapter):
    """声明并实现了 execute/stream/list_models 的假适配器。"""

    _CONTRACT_SUPPORTED = frozenset({
        "discover", "health", "capabilities",
        "list_models", "execute", "stream",
    })

    async def execute(self, message, session_id=None, model=None, history=None,
                      cwd=None, **kwargs):
        return self._execute_result(await self.chat(
            message, session_id=session_id, model=model, history=history, cwd=cwd))

    async def stream(self, message, session_id=None, model=None, history=None,
                     cwd=None, **kwargs):
        async for ev in self.chat_events(message, session_id=session_id, model=model,
                                         history=history, cwd=cwd, **kwargs):
            yield ev

    async def list_models(self, **kwargs):
        return self._contract_result("list_models", models=await self.get_models())


class ContractAssertions:
    """契约断言 mixin：子类给出 adapter 与声明支持的能力集。"""

    async def assert_contract(self, ad, supported):
        supported = set(supported)
        # 10 个契约方法必须全部存在
        for name in base.CONTRACT_CAPABILITIES:
            self.assertTrue(callable(getattr(ad, name, None)),
                            "%s 缺少契约方法 %s" % (ad.agent_id, name))

        caps = await ad.capabilities()
        self.assertEqual(caps["status"], "ok")
        self.assertTrue(caps["ok"])
        self.assertTrue(caps["supported"])
        self.assertEqual(caps["capability"], "capabilities")
        self.assertEqual(caps["agent_id"], ad.agent_id)
        self.assertEqual(caps["protocol_version"], PROTOCOL_VERSION)
        self.assertEqual(set(caps["capabilities"]), set(base.CONTRACT_CAPABILITIES))
        for name, val in caps["capabilities"].items():
            self.assertEqual(
                val, base.SUPPORTED if name in supported else base.UNSUPPORTED,
                "%s:%s 能力声明不符" % (ad.agent_id, name))

        disc = await ad.discover()
        self.assertEqual(disc["status"], "ok")
        self.assertTrue(disc["ok"])
        self.assertEqual(disc["capability"], "discover")
        self.assertEqual(disc["agent_id"], ad.agent_id)
        self.assertEqual(disc["protocol_version"], PROTOCOL_VERSION)
        self.assertEqual(disc["capabilities"], caps["capabilities"])

        h = await ad.health()
        self.assertIn(h["status"], ("ok", "error", "unknown"))
        self.assertEqual(h["capability"], "health")
        self.assertTrue(h["supported"])
        self.assertEqual(h["ok"], h["status"] == "ok")
        self.assertEqual(h["agent_id"], ad.agent_id)

        calls = {
            "list_models": lambda: ad.list_models(),
            "create_session": lambda: ad.create_session(),
            "resume_session": lambda: ad.resume_session("sid-1"),
            "execute": lambda: ad.execute("ping"),
            "cancel": lambda: ad.cancel(),
            "get_usage": lambda: ad.get_usage(),
        }
        for name, fn in calls.items():
            if name in supported:
                continue
            r = await fn()
            self.assertEqual(r["status"], base.UNSUPPORTED, name)
            self.assertIs(r["ok"], False, name)
            self.assertIs(r["supported"], False, name)
            self.assertEqual(r["capability"], name)
            self.assertEqual(r["agent_id"], ad.agent_id)
            self.assertTrue(r.get("error"), name)

        if "stream" not in supported:
            evs = [e async for e in ad.stream("ping")]
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0]["status"], base.UNSUPPORTED)
            self.assertIs(evs[0]["supported"], False)
            self.assertEqual(evs[0]["capability"], "stream")
            self.assertIs(evs[0]["ok"], False)


class TestFakeAdapters(unittest.TestCase):
    def test_fake_implements_base_contract(self):
        self.assertTrue(issubclass(FakeAdapter, BaseAdapter))

    def test_contract_capabilities_exact_order(self):
        self.assertEqual(base.CONTRACT_CAPABILITIES, (
            "discover", "health", "capabilities", "list_models",
            "create_session", "resume_session", "execute", "stream",
            "cancel", "get_usage",
        ))


class TestFakeContracts(ContractAssertions, unittest.IsolatedAsyncioTestCase):
    async def test_base_defaults_never_fake(self):
        ad = FakeAdapter()
        await self.assert_contract(ad, {"discover", "health", "capabilities"})
        # 即使 chat() 可用，未声明的 execute 仍必须显式 unsupported
        self.assertEqual((await ad.execute("hi"))["status"], base.UNSUPPORTED)

    async def test_declared_fake_supports_execute_stream_list_models(self):
        ad = FullFakeAdapter()
        await self.assert_contract(ad, {
            "discover", "health", "capabilities",
            "list_models", "execute", "stream",
        })
        r = await ad.execute("hi", model="m1")
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["capability"], "execute")
        self.assertEqual(r["response"], "echo:hi")
        self.assertEqual(r["model"], "m1")
        evs = [e async for e in ad.stream("hi")]
        types_ = [e.get("type") for e in evs]
        self.assertEqual(types_[0], "turn_started")
        self.assertIn("message_delta", types_)
        self.assertEqual(types_[-1], "turn_completed")
        self.assertTrue(evs[-1].get("success"))
        lm = await ad.list_models()
        self.assertTrue(lm["ok"])
        self.assertEqual(lm["models"], ["fake-model"])


class TestTDAIContract(ContractAssertions, unittest.IsolatedAsyncioTestCase):
    def _ad(self):
        return TDAIAdapter(types.SimpleNamespace(tdaI_url=DEAD_URL))

    async def test_contract(self):
        ad = self._ad()
        await self.assert_contract(ad, {"discover", "health", "capabilities"})
        disc = await ad.discover()
        self.assertEqual(disc["kind"], "memory")
        self.assertEqual(disc["base_url"], DEAD_URL)

    async def test_legacy_chat_unchanged(self):
        r = await self._ad().chat("hi")
        self.assertFalse(r["success"])
        self.assertIn("记忆中心", r["error"])


class TestOpenAICompatContract(ContractAssertions, unittest.IsolatedAsyncioTestCase):
    def _ad(self, **kw):
        args = dict(config=types.SimpleNamespace(), agent_id="fake-gw",
                    base_url=DEAD_URL, auth_token="secret-token-xyz",
                    default_model="m-default", display_name="Fake GW")
        args.update(kw)
        return OpenAICompatAdapter(**args)

    async def test_contract(self):
        ad = self._ad()
        await self.assert_contract(ad, {
            "discover", "health", "capabilities",
            "list_models", "execute", "stream",
        })
        disc = await ad.discover()
        self.assertEqual(disc["kind"], "openai_compat")
        self.assertEqual(disc["default_model"], "m-default")
        self.assertEqual(disc["auth_style"], "bearer")
        self.assertNotIn("secret-token-xyz", json.dumps(disc),
                         "discover 不得泄露认证 token")

    async def test_list_models_real_failure_is_error_not_empty_success(self):
        r = await self._ad().list_models()
        self.assertIs(r["ok"], False)
        self.assertEqual(r["status"], "error")
        self.assertTrue(r["supported"])
        self.assertTrue(r.get("error"))

    async def test_execute_maps_chat_result(self):
        ad = self._ad()

        async def fake_post(url, body, total_s=120.0):
            self.assertTrue(url.endswith("/v1/chat/completions"))
            return {"model": "m-default",
                    "choices": [{"message": {"content": "pong"}}],
                    "usage": {"total_tokens": 3}}

        ad._post_once = fake_post
        r = await ad.execute("ping", model="m-default")
        self.assertTrue(r["ok"])
        self.assertTrue(r["success"])
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["capability"], "execute")
        self.assertEqual(r["response"], "pong")
        self.assertEqual(r["agent_id"], "fake-gw")

    async def test_stream_delegates_to_chat_events(self):
        ad = self._ad()

        async def fake_stream(*a, **kw):
            for d in ("你", "好"):
                yield "data: " + json.dumps({"delta": d}, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        ad.chat_stream = fake_stream
        evs = [e async for e in ad.stream("hi")]
        types_ = [e.get("type") for e in evs]
        self.assertEqual(types_[0], "turn_started")
        self.assertEqual(types_.count("message_delta"), 2)
        self.assertEqual(types_[-1], "turn_completed")
        self.assertTrue(evs[-1].get("success"))
        self.assertEqual(evs[-1].get("chars"), 2)


class TestCliAgentContract(ContractAssertions, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _fake(self, body="echo ok", name="fake"):
        p = self.dir / name
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return str(p)

    def _ad(self, agent="claude-code", bin_path=None):
        ad = CliAgentAdapter(types.SimpleNamespace(), agent)
        ad.spec = dict(SPECS[agent], bin=bin_path or self._fake(),
                       argv=lambda p, m, x=(): [p])
        ad._bin = None
        return ad

    async def test_contract(self):
        ad = self._ad()
        await self.assert_contract(ad, {
            "discover", "health", "capabilities",
            "execute", "stream", "cancel",
        })
        disc = await ad.discover()
        self.assertEqual(disc["kind"], "cli")
        self.assertTrue(disc["available"])
        self.assertEqual(disc["binary"], ad.bin_path())

    async def test_discover_reports_unavailable_binary(self):
        ad = self._ad(bin_path=str(self.dir / "missing-bin"))
        disc = await ad.discover()
        self.assertFalse(disc["available"])
        self.assertTrue(disc["unavailable_reason"])
        h = await ad.health()
        self.assertEqual(h["status"], "error")
        self.assertTrue(h["supported"])

    async def test_execute_runs_fake_binary(self):
        ad = self._ad(bin_path=self._fake('echo "结果 42"'))
        r = await ad.execute("算一下", timeout_s=5)
        self.assertTrue(r["ok"])
        self.assertTrue(r["success"])
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["capability"], "execute")
        self.assertIn("结果 42", r["response"])

    async def test_execute_failure_is_explicit_error(self):
        ad = self._ad(bin_path=self._fake("echo boom >&2; exit 3"))
        r = await ad.execute("x", timeout_s=5)
        self.assertIs(r["ok"], False)
        self.assertFalse(r["success"])
        self.assertEqual(r["status"], "error")
        self.assertTrue(r["supported"])
        self.assertIn("exit:3", r["error"])

    async def test_stream_yields_events(self):
        ad = self._ad(bin_path=self._fake('echo "流式正文"'))
        evs = [e async for e in ad.stream("hi", timeout_s=5)]
        types_ = [e.get("type") for e in evs]
        self.assertEqual(types_[0], "turn_started")
        self.assertIn("message_delta", types_)
        self.assertEqual(types_[-1], "turn_completed")
        self.assertTrue(evs[-1].get("success"))

    async def test_cancel_unknown_run_is_explicit_error(self):
        ad = self._ad()
        r = await ad.cancel(run_id="no-such-run-t301")
        self.assertIs(r["ok"], False)
        self.assertEqual(r["status"], "error")
        self.assertTrue(r["supported"])
        self.assertEqual(r["error"], "run_not_found")

    async def test_cancel_invokes_registered_interrupt(self):
        ad = self._ad()
        called = []
        run_id = "run-t301-interrupt"
        events.register_run(run_id, ad.agent_id, "sid-1",
                            interrupt=lambda: called.append(True))
        try:
            r = await ad.cancel(run_id=run_id)
        finally:
            events.unregister_run(run_id)
        self.assertTrue(r["ok"])
        self.assertTrue(r["cancelled"])
        self.assertEqual(r["run_id"], run_id)
        self.assertEqual(called, [True])

    async def test_cancel_without_interrupt_is_not_faked(self):
        ad = self._ad()
        run_id = "run-t301-no-interrupt"
        events.register_run(run_id, ad.agent_id, "sid-2", interrupt=None)
        try:
            r = await ad.cancel(run_id=run_id)
        finally:
            events.unregister_run(run_id)
        self.assertIs(r["ok"], False)
        self.assertEqual(r["status"], "error")
        self.assertEqual(r["error"], "interrupt_unavailable")

    async def test_cancel_with_unknown_tag_returns_not_cancelled(self):
        ad = self._ad()
        r = await ad.cancel(tag="no-such-tag-t301")
        self.assertTrue(r["ok"])
        self.assertFalse(r["cancelled"])
        self.assertEqual(r["results"], [])


if __name__ == "__main__":
    unittest.main()
