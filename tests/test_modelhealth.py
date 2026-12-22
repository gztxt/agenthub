"""L0：watch × canary × L4 合成（`src/modelhealth.py`）—— /health 的 `model_health`。

三层判据的「红/绿/未知」必须各自可解释：registry 缺 = 配置写了网关没有；
canary 缺 = 在册但调不通；l4 rejected = CLI 自己拦下、根本没到模型。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import modelhealth  # noqa: E402


def _canary(state="ok", fails=None):
    return {"state": state, "ok_count": 3, "paid_fail_count": len(fails or {}),
            "fails": dict(fails or {})}


class TestVerdicts(unittest.TestCase):
    def test_green_when_all_three_agree(self):
        d = modelhealth.build(
            watch={"m/1": True, "m/2": True},
            canary=_canary(),
            l4={"omp": {"rt_state": "answered", "rt_model": "m/1"}})
        self.assertEqual(d["verdict"], "green")
        self.assertEqual(d["problems"], [])
        self.assertEqual(d["layers"], {"registry": "ok", "canary": "ok", "l4": "ok"})

    def test_registry_missing_degrades(self):
        d = modelhealth.build(watch={"m/1": True, "gone/2": False}, canary=_canary(), l4={})
        self.assertEqual(d["verdict"], "degraded")
        self.assertEqual(d["layers"]["registry"], "missing")
        prob = d["problems"][0]
        self.assertEqual((prob["layer"], prob["model"]), ("registry", "gone/2"))

    def test_canary_failure_degrades(self):
        d = modelhealth.build(watch={"m/1": True},
                              canary=_canary("degraded", {"m/2": "http_400 model_not_found"}),
                              l4={})
        self.assertEqual(d["verdict"], "degraded")
        self.assertEqual(d["problems"][0]["layer"], "canary")
        self.assertIn("m/2", d["problems"][0]["model"])

    def test_l4_probe_rejected_is_not_registry_red(self):
        d = modelhealth.build(
            watch={"m/1": True}, canary=_canary(),
            l4={"codebuddy": {"rt_state": "probe_rejected", "rt_model": "m/1"}})
        self.assertEqual(d["verdict"], "degraded")
        self.assertEqual(d["layers"]["l4"], "rejected")
        self.assertEqual(d["problems"][0]["layer"], "l4")
        self.assertEqual(d["counts"]["registry_missing"], 0)

    def test_unknown_when_no_layer_known(self):
        d = modelhealth.build(watch={"m/1": None}, canary={"state": "unknown"}, l4={})
        self.assertEqual(d["verdict"], "unknown")
        self.assertEqual(d["problems"], [])
        self.assertEqual(d["layers"]["registry"], "unknown")

    def test_none_watch_is_not_missing(self):
        """网关不可达时 watch 全是 None —— 必须读成未知，不能判死（2026-12-22 修）。"""
        d = modelhealth.build(watch={"m/1": None, "m/2": None}, canary=_canary(), l4={})
        self.assertEqual(d["verdict"], "green")
        self.assertEqual(d["layers"]["registry"], "unknown")

    def test_l4_flaky_does_not_degrade(self):
        """timeout/rate_limited 是外部条件（vitals 的 rt_flaky），24h 窗内会复测。"""
        d = modelhealth.build(
            watch={"m/1": True}, canary=_canary(),
            l4={"omp": {"rt_state": "rate_limited", "rt_model": "m/1"},
                "claude": {"rt_state": "timeout", "rt_model": "m/1"}})
        self.assertEqual(d["verdict"], "green")
        self.assertEqual(d["counts"]["l4_agents_measured"], 2)

    def test_skipped_is_not_measured(self):
        d = modelhealth.build(watch={"m/1": None}, canary={"state": "unknown"},
                              l4={"jcode": {"rt_state": "skipped"}})
        self.assertEqual(d["verdict"], "unknown")
        self.assertEqual(d["counts"]["l4_agents_measured"], 0)

    def test_labels_passthrough(self):
        labels = {"manager": "workbuddy/deepseek-v4.1-flash"}
        d = modelhealth.build(watch={"workbuddy/deepseek-v4.1-flash": True},
                              canary=_canary(), labels=labels)
        self.assertEqual(d["labels"], labels)


if __name__ == "__main__":
    unittest.main(verbosity=2)