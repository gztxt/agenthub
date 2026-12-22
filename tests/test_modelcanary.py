"""L0：逐模型 canary（`src/modelcanary.py`）—— /health 的 `model_canary` 情报源。

为什么值得单独钉闸门（2026-12-22 实测驱动）：
  · `gwprobe.watch` 只证「ID 在清单里」，11-02 `alibaba/decision-model-preview`
    在册却每次 400（modelgate 模块头 F6）⇒ 在册 ≠ 能出话。
  · 2026-12-22 实测 `openrouter/google/lyria-4` 回
    `400 ... requires "modalities" to include "audio"`：不是 chat 模型的响应
    必须归 soft，否则 canary 每天都会因为音乐/多模态模型翻红。

本文件属 L0 hermetic：**零网络**（`modelcanary._post_one` 被替换）、不 import `src.main`。
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import modelcanary  # noqa: E402

FAKE_KEY = "FAKE-KEY-VALUE-0123456789abcdef"


def _ok(ms=12.5):
    return {"ok": True, "http": 200, "ms": ms, "error": ""}


def _fail(code=400, err="http_400 model_not_found", ms=9.0):
    return {"ok": False, "http": code, "ms": ms, "error": err}


class TestChatUrl(unittest.TestCase):
    """base 三种写法都归一到 .../v1/chat/completions —— 同 gwprobe.models_url 的口径。"""

    def test_bare_host(self):
        self.assertEqual(modelcanary.chat_url("http://127.0.0.1:3425"),
                         "http://127.0.0.1:3425/v1/chat/completions")

    def test_with_v1(self):
        self.assertEqual(modelcanary.chat_url("http://127.0.0.1:3425/v1"),
                         "http://127.0.0.1:3425/v1/chat/completions")

    def test_already_full(self):
        self.assertEqual(modelcanary.chat_url("http://h/v1/chat/completions"),
                         "http://h/v1/chat/completions")

    def test_empty_is_none(self):
        self.assertIsNone(modelcanary.chat_url(""))


class TestAggregate(unittest.TestCase):
    def setUp(self):
        modelcanary.reset_cache_for_test()
        modelcanary.configure("http://127.0.0.1:3425/v1", FAKE_KEY)
        self._orig = modelcanary._post_one
        self.calls = []

    def tearDown(self):
        modelcanary._post_one = self._orig
        modelcanary.reset_cache_for_test()

    def _fake(self, mapping):
        def _p(model):
            self.calls.append(model)
            r = mapping.get(model)
            return dict(r) if isinstance(r, dict) else _ok()
        modelcanary._post_one = _p

    def test_all_ok_is_ok(self):
        self._fake({})
        d = modelcanary.probe_now(["a/1", "b/2"])
        self.assertEqual(d["state"], "ok")
        self.assertEqual(d["ok_count"], 2)
        self.assertEqual(d["fails"], {})
        self.assertEqual(d["paid_fail_count"], 0)

    def test_paid_failure_degrades(self):
        self._fake({"b/2": _fail()})
        d = modelcanary.probe_now(["a/1", "b/2"])
        self.assertEqual(d["state"], "degraded")
        self.assertEqual(d["paid_fail_count"], 1)
        self.assertIn("b/2", d["fails"])
        self.assertIn("model_not_found", d["fails"]["b/2"])

    def test_rate_limited_is_not_death(self):
        """429 / rate limit 是外部条件（同 vitals 的 flaky），不判死也不进 fails。

        2026-12-22 实测：lyria 三个模型回 `free-models-per-min` 限流，被算成 paid_fail 后
        告警 reason 前三条全是音乐模型，压住了 raccoon 积分 / dumate 403 这类真故障。
        """
        self._fake({"openrouter/google/lyria-4": _fail(
            429, "http_429 OpenRouter: Rate limit exceeded: free-models-per-min")})
        d = modelcanary.probe_now(["a/1", "openrouter/google/lyria-4"])
        self.assertEqual(d["state"], "ok")
        self.assertEqual(d["rate_limited_count"], 1)
        self.assertEqual(d["paid_fail_count"], 0)
        self.assertNotIn("openrouter/google/lyria-4", d["fails"])

    def test_free_failure_does_not_degrade(self):
        """免费池每天 12:00 轮换（军规第 4 条）⇒ 它的失败只计数，不判死。"""
        self._fake({"openrouter/x:free": _fail(402, "http_402 insufficient_quota")})
        d = modelcanary.probe_now(["a/1", "openrouter/x:free"])
        self.assertEqual(d["state"], "ok")
        self.assertEqual(d["free_fail_count"], 1)
        self.assertEqual(d["paid_fail_count"], 0)

    def test_non_chat_modality_is_soft(self):
        """2026-12-22 实测 lyria-4 的 400（requires modalities audio）不是死模型。"""
        self._fake({"openrouter/google/lyria-4": _fail(
            400, 'http_400 OpenRouter: google/lyria-4 requires "modalities" to include "audio"')})
        d = modelcanary.probe_now(["a/1", "openrouter/google/lyria-4"])
        self.assertEqual(d["state"], "ok")
        self.assertEqual(d["soft_fail_count"], 1)
        self.assertEqual(d["paid_fail_count"], 0)

    def test_all_paid_fail_still_degraded(self):
        self._fake({"a/1": _fail(401, "http_401 unauthorized"),
                    "b/2": _fail(401, "http_401 unauthorized")})
        d = modelcanary.probe_now(["a/1", "b/2"])
        self.assertEqual(d["state"], "degraded")
        self.assertEqual(d["ok_count"], 0)

    def test_gateway_unreachable_is_error_not_degraded(self):
        def _boom(model):
            return {"ok": False, "http": None, "ms": 1.0, "error": "URLError: refused"}
        modelcanary._post_one = _boom
        d = modelcanary.probe_now(["m%d" % i for i in range(8)])
        self.assertEqual(d["state"], "error")
        self.assertEqual(d["error"], "gateway_unreachable")
        self.assertEqual(d["ok_count"], 0)

    def test_no_base_url_is_error(self):
        modelcanary.configure("", FAKE_KEY)
        d = modelcanary.probe_now(["a/1"])
        self.assertEqual(d["state"], "error")
        self.assertEqual(d["error"], "no_base_url")

    def test_empty_catalog_is_unknown(self):
        d = modelcanary.probe_now([])
        self.assertEqual(d["state"], "unknown")
        self.assertEqual(d["error"], "catalog_empty")


class TestStatusIsNonBlocking(unittest.TestCase):
    """/health 被轮询 ⇒ status() 只读缓存；冷/过期时才排后台巡检（单飞）。"""

    def setUp(self):
        modelcanary.reset_cache_for_test()
        modelcanary.configure("http://127.0.0.1:3425/v1", FAKE_KEY)
        self.scheduled = []
        self._orig_sched = modelcanary._schedule
        self._orig_ttl = modelcanary.TTL_S
        self._orig_post = modelcanary._post_one
        modelcanary._schedule = lambda models: self.scheduled.append(list(models)) or False
        modelcanary._post_one = lambda m: _ok()

    def tearDown(self):
        modelcanary._schedule = self._orig_sched
        modelcanary._post_one = self._orig_post
        modelcanary.TTL_S = self._orig_ttl
        modelcanary.reset_cache_for_test()

    def test_cold_cache_schedules_and_is_unknown(self):
        d = modelcanary.status(["a/1"])
        self.assertEqual(d["state"], "unknown")
        self.assertTrue(d["stale"])
        self.assertEqual(self.scheduled, [["a/1"]])

    def test_warm_cache_does_not_reschedule(self):
        modelcanary.probe_now(["a/1"])
        self.scheduled.clear()
        d = modelcanary.status(["a/1"])
        self.assertEqual(d["state"], "ok")
        self.assertFalse(d["stale"])
        self.assertEqual(self.scheduled, [])

    def test_stale_cache_reschedules_but_returns_old(self):
        modelcanary.probe_now(["a/1"])
        # TTL 归零时 age_s 会 round 到 0.0，用 -1 表达「必然过期」（> 比较）
        modelcanary.TTL_S = -1
        self.scheduled.clear()
        d = modelcanary.status(["a/1"])
        self.assertEqual(d["state"], "ok")          # 先回旧值
        self.assertTrue(d["stale"])
        self.assertEqual(len(self.scheduled), 1)     # 刷新在后台

    def test_disabled_switch(self):
        orig = modelcanary.enabled
        modelcanary.enabled = lambda: False
        try:
            d = modelcanary.status(["a/1"])
        finally:
            modelcanary.enabled = orig
        self.assertEqual(d["state"], "disabled")
        self.assertEqual(self.scheduled, [])

    def test_credential_value_never_appears_in_output(self):
        modelcanary.probe_now(["a/1"])
        blob = json.dumps(modelcanary.status(["a/1"]), ensure_ascii=False)
        self.assertNotIn(FAKE_KEY, blob)
        self.assertIn('"key_present": true', blob)


if __name__ == "__main__":
    unittest.main(verbosity=2)