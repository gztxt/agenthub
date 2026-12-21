"""Capability Manifest（T3-02）的 L0 契约测试。

钉的是：
  · 每个 manifest 必须含齐 15 个字段，顺序稳定；
  · 缺失/无证据字段显式写 "unknown"，绝不省略、绝不编造；
  · 值来自现有配置（profile / adapter / custom_agents），不另建注册表；
  · 现有主要 agent 都能生成 manifest；无凭据泄漏。
"""
import json
import pathlib
import sys
import types
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

from adapters.base import PROTOCOL_VERSION  # noqa: E402
from adapters.cli_agent import CliAgentAdapter  # noqa: E402
from adapters.manifest import (  # noqa: E402
    MANIFEST_FIELDS,
    UNKNOWN,
    all_manifests,
    build_manifest,
)
from adapters.openai_compat import OpenAICompatAdapter  # noqa: E402
from adapters.tdai import TDAIAdapter  # noqa: E402

EXPECTED_FIELDS = (
    "agent_id", "provider", "adapter_type", "protocol_version",
    "supported_modes", "tools", "filesystem_access", "shell_access",
    "supported_models", "context_limit", "streaming", "resumable",
    "concurrency_limit", "execution_timeout", "permission_profile",
)


def _config():
    return types.SimpleNamespace(
        gateway_url="http://127.0.0.1:1",
        jcode_url="http://127.0.0.1:1",
        tdaI_url="http://127.0.0.1:1",
        claude_model="",
        jcode_model="",
    )


class ManifestShapeTests(unittest.TestCase):
    def test_field_list_matches_contract(self):
        self.assertEqual(tuple(MANIFEST_FIELDS), EXPECTED_FIELDS)

    def test_profile_only_manifest_fills_unknown(self):
        m = build_manifest(profile={"id": "cloudcli", "kind": "agent"})
        self.assertEqual(tuple(m), EXPECTED_FIELDS)
        self.assertEqual(m["agent_id"], "cloudcli")
        for key in EXPECTED_FIELDS:
            if key != "agent_id":
                self.assertEqual(m[key], UNKNOWN, key)

    def test_missing_agent_id_raises(self):
        with self.assertRaises(ValueError):
            build_manifest()

    def test_terminal_only_profile_has_terminal_mode(self):
        m = build_manifest(profile={
            "id": "agy", "kind": "agent", "terminal": {"cmd": "agy"}})
        self.assertEqual(m["supported_modes"], ["terminal"])
        self.assertEqual(m["streaming"], UNKNOWN)
        self.assertEqual(m["supported_models"], UNKNOWN)


class AdapterManifestTests(unittest.TestCase):
    def test_openai_compat_manifest(self):
        ad = OpenAICompatAdapter(
            _config(), "claude", "http://127.0.0.1:1",
            auth_token="SECRET-TOKEN", default_model="qwen3.8-flash",
            display_name="Claude Code (magpie)")
        m = build_manifest("claude", adapter=ad,
                           profile={"id": "claude", "kind": "agent",
                                    "terminal": {"cmd": "claude"}})
        self.assertEqual(m["provider"], "magpie")
        self.assertEqual(m["adapter_type"], "OpenAICompatAdapter")
        self.assertEqual(m["protocol_version"], PROTOCOL_VERSION)
        self.assertEqual(m["supported_modes"],
                         ["chat", "terminal", "execute", "stream"])
        self.assertEqual(m["supported_models"], ["qwen3.8-flash"])
        self.assertIs(m["streaming"], True)
        self.assertIs(m["resumable"], False)
        self.assertEqual(m["execution_timeout"], 120)
        self.assertEqual(m["permission_profile"], UNKNOWN)
        self.assertNotIn("SECRET-TOKEN", json.dumps(m))

    def test_cli_adapter_with_permission_profile(self):
        ad = CliAgentAdapter(_config(), "codex")
        m = build_manifest("codex", adapter=ad)
        self.assertEqual(m["adapter_type"], "CliAgentAdapter")
        self.assertEqual(m["protocol_version"], PROTOCOL_VERSION)
        self.assertIn("chat", m["supported_modes"])
        self.assertIn("execute", m["supported_modes"])
        self.assertIn("stream", m["supported_modes"])
        self.assertIn("cancel", m["supported_modes"])
        self.assertIs(m["streaming"], True)
        self.assertEqual(m["execution_timeout"], 600)
        self.assertEqual(m["permission_profile"], ["-s", "workspace-write"])
        self.assertEqual(m["tools"], UNKNOWN)
        self.assertEqual(m["filesystem_access"], UNKNOWN)
        self.assertEqual(m["shell_access"], UNKNOWN)
        self.assertEqual(m["context_limit"], UNKNOWN)
        self.assertEqual(m["concurrency_limit"], UNKNOWN)

    def test_cli_adapter_without_approve_is_unknown(self):
        ad = CliAgentAdapter(_config(), "pi")
        m = build_manifest("pi", adapter=ad)
        self.assertEqual(m["permission_profile"], UNKNOWN)
        self.assertEqual(m["execution_timeout"], 600)

    def test_tdai_manifest_is_meta_only(self):
        ad = TDAIAdapter(_config())
        m = build_manifest("tdai", adapter=ad)
        self.assertEqual(m["provider"], "tdai")
        self.assertEqual(m["adapter_type"], "TDAIAdapter")
        self.assertEqual(m["supported_modes"], UNKNOWN)
        self.assertIs(m["streaming"], False)
        self.assertIs(m["resumable"], False)
        self.assertEqual(m["execution_timeout"], UNKNOWN)
        self.assertEqual(m["supported_models"], UNKNOWN)
        self.assertEqual(m["permission_profile"], UNKNOWN)

    def test_hub_model_merges_with_default_model(self):
        ad = OpenAICompatAdapter(
            _config(), "claude", "http://127.0.0.1:1",
            default_model="qwen3.8-flash", display_name="Claude Code (magpie)")
        m = build_manifest("claude", adapter=ad, hub_model="qwen3.8-flash")
        self.assertEqual(m["supported_models"], ["qwen3.8-flash"])
        m2 = build_manifest("claude", adapter=ad, hub_model="other-model")
        self.assertEqual(m2["supported_models"], ["other-model", "qwen3.8-flash"])


class CollectionTests(unittest.TestCase):
    def test_all_manifests_merges_sources_without_second_registry(self):
        profiles = [
            {"id": "claude", "kind": "agent", "terminal": {"cmd": "claude"}},
            {"id": "codex", "kind": "agent", "terminal": {"cmd": "codex"}},
            {"id": "tdai", "kind": "service"},
        ]
        adapters = {
            "claude": OpenAICompatAdapter(
                _config(), "claude", "http://127.0.0.1:1",
                default_model="qwen3.8-flash",
                display_name="Claude Code (magpie)"),
            "codex": CliAgentAdapter(_config(), "codex"),
            "tdai": TDAIAdapter(_config()),
            "orphan": CliAgentAdapter(_config(), "pi"),
        }
        rows = [{"id": "my-custom", "kind": "agent", "command": "/bin/foo"}]
        out = all_manifests(profiles=profiles, adapters=adapters,
                            custom_agents=rows,
                            hub_model_fn=lambda aid: "")
        self.assertEqual(list(out), ["claude", "codex", "my-custom", "tdai", "orphan"])
        for aid, m in out.items():
            self.assertEqual(tuple(m), EXPECTED_FIELDS)
            self.assertEqual(m["agent_id"], aid)
        self.assertEqual(out["my-custom"]["adapter_type"], UNKNOWN)
        self.assertEqual(out["my-custom"]["supported_models"], UNKNOWN)
        self.assertEqual(out["claude"]["provider"], "magpie")
        self.assertEqual(out["orphan"]["execution_timeout"], 600)

    def test_all_manifests_is_deterministic(self):
        profiles = [{"id": "claude", "kind": "agent", "terminal": {"cmd": "claude"}}]
        adapters = {"claude": OpenAICompatAdapter(
            _config(), "claude", "http://127.0.0.1:1",
            default_model="qwen3.8-flash",
            display_name="Claude Code (magpie)")}
        a = all_manifests(profiles=profiles, adapters=adapters,
                          custom_agents=[], hub_model_fn=lambda aid: "")
        b = all_manifests(profiles=profiles, adapters=adapters,
                          custom_agents=[], hub_model_fn=lambda aid: "")
        self.assertEqual(a, b)

    def test_existing_main_agents_have_manifest(self):
        import profiles as profiles_mod
        import registry
        from config import Config
        out = all_manifests(profiles=profiles_mod.all_profiles(),
                            adapters=registry.build_adapters(Config()),
                            custom_agents=[],
                            hub_model_fn=lambda aid: "")
        for aid in ("claude", "codex", "pi", "hermes", "grok",
                    "claude-code", "tdai"):
            self.assertIn(aid, out)
            m = out[aid]
            self.assertEqual(tuple(m), EXPECTED_FIELDS)
            self.assertEqual(m["agent_id"], aid)


if __name__ == "__main__":
    unittest.main()
