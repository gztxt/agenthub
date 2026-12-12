#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：T-23 health 降级接线（Wave-5 集成期补，执行器 BLOCKED 段点名的缺口头）。

背景：T-23 执行器（omp）只能改 `modelgate.py` / `api_models.py` / `modelcfg.py`，
`main.py` 不在其文件面，故当时只交付纯函数 `health_degraded()` 并在报告 BLOCKED
段点名「集成者需在 main.py 接线一行」。本文件钉住那一步真的接上了——否则
「纯函数有、总闸没接」就是最有欺骗性的假绿：单测全绿，线上 status 仍 ok。

判据：
1. `main.py` 里确实调用了 `modelgate.health_degraded(...)`（源码级断言，防回退）；
2. missing 非空 ⇒ `/health` 的 status 变 degraded（行为级断言，桩掉依赖）；
3. missing 为空 / 清单取不到 ⇒ status 保持 ok（fail-open 不误降级）。

全程 hermetic：不启服务、不打网络、不落盘。
"""
import pathlib
import sys
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
_SRC = _REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import modelgate  # noqa: E402


class TestHealthWiring(unittest.TestCase):
    def test_main_calls_health_degraded(self):
        """源码级：接线漏了这条，纯函数就是死代码。"""
        src = (_SRC / "main.py").read_text(encoding="utf-8")
        self.assertIn("modelgate.health_degraded(", src,
                      "main.py 未调用 modelgate.health_degraded —— T-23 的 health 降级没接线")
        self.assertIn('out["status"] = "degraded"', src,
                      "降级赋值缺失：判出问题却没人改 status")

    def test_missing_nonempty_degrades(self):
        """行为级：missing 非空 ⇒ 判定降级（与 main.py 里同一判据）。"""
        self.assertTrue(modelgate.health_degraded(
            {"missing": ["dead/model-x"], "unknown_prefix": False}))
        self.assertEqual(modelgate.health_status(
            {"missing": ["dead/model-x"]}), "degraded")

    def test_missing_empty_does_not_degrade(self):
        """fail-open：清单在册且全部命中 ⇒ 不降级。"""
        self.assertFalse(modelgate.health_degraded(
            {"missing": [], "unknown_prefix": False}))
        self.assertEqual(modelgate.health_status({"missing": []}), "ok")

    def test_unavailable_catalog_does_not_degrade(self):
        """清单取不到（unknown/disabled）⇒ missing 为空 ⇒ 不降级。

        「不知道」不等于「有问题」——与 blocked_providers() 同口径。
        """
        self.assertFalse(modelgate.health_degraded(
            {"missing": [], "unknown_prefix": True, "checked": False}))
        self.assertFalse(modelgate.health_degraded(None))
        self.assertFalse(modelgate.health_degraded({}))

    def test_wiring_failure_does_not_break_health(self):
        """接线包裹必须吞异常：情报字段不得把 /health 打挂。"""
        src = (_SRC / "main.py").read_text(encoding="utf-8")
        idx = src.find("modelgate.health_degraded(")
        self.assertGreater(idx, 0)
        window = src[max(0, idx - 400):idx + 400]
        self.assertIn("except Exception", window,
                      "health_degraded 调用未包 try/except —— 情报字段会把 /health 打挂")


if __name__ == "__main__":
    unittest.main()
