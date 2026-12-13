#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-33 双登记对账 + T-35 监听面自报 L0 闸门（2026-12-13）。

T-33：`datastore.BACKENDS`（代码声明面）与 `catalog.db` 的 `src.domain`（编目登记面）
是两份手工维护的域清单，此前谁也没跟谁对过账 ⇒ 「编目已启用」与「该域其实没进编目」
在 `/health` 上长得一样。判据三条：漏登要点名、多登要点名、例外表过期也要点名。

T-35：`HOST` 有三处真值（`config.host` / `DUAL_HOST` / uvicorn `--host`），只有
`run_dualstack.py` 那条真做 `V6ONLY=0`。裸跑 ⇒ IPv4-only 且服务端零报错，
现在必须由 `/health.listen.listen_degraded` 点名。

纪律：纯函数 + 静态接线断言，不联网、不写库；env 改动一律 setUp 存 / tearDown 还原。
"""
from __future__ import annotations

import os
import pathlib
import sys
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import config as config_mod  # noqa: E402
import datastore  # noqa: E402

#: 生产 `catalog.db` 实测域名集合（2026-12-13 14:35 读 `select distinct domain from src`）。
#: 写死是有意的：它变化时本用例必须被人看一眼（而不是跟着实现自动漂移）。
LIVE_CATALOG_DOMAINS = ["agent", "doc", "log", "memory",
                        "project", "session", "skill", "task"]


class TestDomainAliases(unittest.TestCase):
    def test_plural_keys_map_to_catalog_words(self):
        for key, want in (("agents", "agent"), ("skills", "skill"),
                          ("sessions", "session"), ("kb", "doc")):
            self.assertEqual(datastore.domain_of(key), want, key)

    def test_unknown_key_passes_through(self):
        self.assertEqual(datastore.domain_of("memory"), "memory")

    def test_declared_domains_are_singular_and_unique(self):
        declared = datastore.declared_domains()
        self.assertEqual(sorted(declared),
                         ["agent", "doc", "memory", "session", "skill"])
        self.assertTrue(all(declared.values()), "有空后端列表的域")


class TestDomainDrift(unittest.TestCase):
    def test_baseline_is_clean(self):
        # 生产现状必须对得上：对不上就说明有人只改了一侧
        d = datastore.domain_drift(LIVE_CATALOG_DOMAINS)
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["missing_in_catalog"], [])
        self.assertEqual(d["extra_in_catalog"], [])
        self.assertEqual(d["stale_exception"], [])

    def test_missing_domain_is_named(self):
        d = datastore.domain_drift([x for x in LIVE_CATALOG_DOMAINS if x != "agent"])
        self.assertFalse(d["ok"])
        self.assertEqual(d["missing_in_catalog"], ["agent"])

    def test_unexplained_catalog_domain_is_named(self):
        # 「编目在收一个既没声明也不在例外表里的域」必须报出来（T-33 要的正是这个）
        d = datastore.domain_drift(LIVE_CATALOG_DOMAINS + ["model"])
        self.assertFalse(d["ok"])
        self.assertEqual(d["extra_in_catalog"], ["model"])

    def test_stale_exception_is_named(self):
        d = datastore.domain_drift([x for x in LIVE_CATALOG_DOMAINS if x != "task"])
        self.assertFalse(d["ok"])
        self.assertEqual(d["stale_exception"], ["task"])

    def test_exception_table_does_not_shadow_code_domains(self):
        overlap = set(datastore.CATALOG_ONLY_DOMAINS) & set(datastore.declared_domains())
        self.assertFalse(overlap, f"例外表与声明面重叠：{overlap}")

    def test_none_and_empty_inputs_do_not_crash(self):
        for bad in (None, [], [""]):
            d = datastore.domain_drift(bad)
            self.assertFalse(d["ok"])
            self.assertEqual(len(d["missing_in_catalog"]),
                             len(datastore.declared_domains()))


class TestListenState(unittest.TestCase):
    def setUp(self):
        self._mode = os.environ.get("HUB_LISTEN_MODE")
        self._override = dict(config_mod._env_override)

    def tearDown(self):
        if self._mode is None:
            os.environ.pop("HUB_LISTEN_MODE", None)
        else:
            os.environ["HUB_LISTEN_MODE"] = self._mode
        config_mod._env_override.clear()
        config_mod._env_override.update(self._override)

    def test_dualstack_entry_is_not_degraded(self):
        os.environ["HUB_LISTEN_MODE"] = "dualstack"
        s = config_mod.listen_state()
        self.assertTrue(s["dual_stack"])
        self.assertFalse(s["listen_degraded"])
        self.assertIsNone(s["reason"])

    def test_bare_run_is_degraded_and_names_the_entry(self):
        # T-35 验收：裸跑必须显式降级，而不是"看起来全绿"
        os.environ.pop("HUB_LISTEN_MODE", None)
        s = config_mod.listen_state()
        self.assertTrue(s["listen_degraded"])
        self.assertEqual(s["mode"], "unknown")
        self.assertIn("run_dualstack", s["reason"])
        self.assertIn("HOST=", s["reason"])

    def test_host_comes_from_override_snapshot(self):
        # 「影子实例设了 HOST=127.0.0.1」必须能在 health 上被看见（来源可观测）
        config_mod._env_override["HOST"] = "127.0.0.1"
        self.assertEqual(config_mod.listen_state()["host"], "127.0.0.1")

    def test_behaviour_switch_is_in_whitelist(self):
        self.assertIn("HUB_AUTHZ_ENFORCE", config_mod.ENV_OVERRIDABLE)


class TestWiring(unittest.TestCase):
    def _text(self, rel):
        return (_REPO / rel).read_text(encoding="utf-8")

    def test_health_exposes_drift_and_listen(self):
        t = self._text("src/main.py")
        self.assertIn('out["catalog_domains"] = datastore.domain_drift(', t)
        self.assertIn('out["listen"] = listen_state()', t)

    def test_dualstack_stamps_the_mode(self):
        t = self._text("run_dualstack.py")
        self.assertIn('os.environ["HUB_LISTEN_MODE"] = "dualstack"', t)

    def test_contracts_records_models_decision(self):
        self.assertIn("模型域不进编目", self._text("docs/CONTRACTS.md"))

    def test_quickstart_names_single_entry(self):
        t = self._text("docs/QUICKSTART.md")
        self.assertIn("唯一生产入口", t)
        self.assertIn("listen_degraded", t)


if __name__ == "__main__":
    unittest.main()