#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-34 refscout 缓存轮换 + catalog 单轮预算 L0 闸门（2026-12-13）。

判据（缺一即 T-34 未闭合）：
1. 缓存**只进不出**的旧态必须被打破：超龄与超量都能算出删除计划；
2. 默认**报告模式**：`apply=False` 一个文件都不删（删除不可逆，先看数）；
3. `apply=True` 时按「先超龄、后超量、最旧优先、删到 watermark」执行，且有删除计数；
4. `.tmp`（cache_put 半截写入残留）一并清理；
5. 单轮预算：超预算后剩余源本轮跳过（`budget_exhausted` 纯函数）；
6. 滞后分位：p50/p90 与最差源，且最差源口径与 `/health.catalog_worst_src` 一致
   （同一 SQL 过滤：`enabled=1` + 排除 `adapter=migrate`）。

纪律：全部在 `tempfile` 临时目录里造文件，绝不碰生产 `data/refscout-cache`。
"""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import refscout_base as rb  # noqa: E402
from catalog import schedule as sched  # noqa: E402


class TestPruneCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old_dir = rb._cache_dir
        rb._cache_dir = lambda: self.tmp.name        # 只改本模块的取目录函数
        self.addCleanup(lambda: setattr(rb, "_cache_dir", self._old_dir))

    def _mk(self, name, size, age_s):
        p = os.path.join(self.tmp.name, name)
        with open(p, "wb") as fh:
            fh.write(b"x" * size)
        os.utime(p, (1_700_000_000 - age_s, 1_700_000_000 - age_s))
        return p

    def test_report_mode_deletes_nothing(self):
        old = self._mk("old.json", 10, 8 * 24 * 3600)
        fresh = self._mk("fresh.json", 10, 60)
        res = rb.prune_cache(cap_bytes=1 << 30, max_age_s=7 * 24 * 3600,
                             apply=False, now=1_700_000_000)
        self.assertTrue(res["ok"])
        self.assertFalse(res["applied"])
        self.assertEqual(res["expired"], 1)
        self.assertEqual(res["would_delete"], 1)
        self.assertEqual(res["deleted"], 0)
        self.assertTrue(os.path.exists(old), "报告模式不许删文件")
        self.assertTrue(os.path.exists(fresh))

    def test_apply_deletes_expired(self):
        old = self._mk("old.json", 10, 8 * 24 * 3600)
        fresh = self._mk("fresh.json", 10, 60)
        res = rb.prune_cache(cap_bytes=1 << 30, max_age_s=7 * 24 * 3600,
                             apply=True, now=1_700_000_000)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(res["reason"], "expired")
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))

    def test_over_cap_deletes_oldest_first_to_watermark(self):
        # 4 个 100B 文件、上限 250B ⇒ watermark 225B ⇒ 需删 2 个最旧的（400→200）
        paths = [self._mk("f%d.json" % i, 100, 1000 - i * 10) for i in range(4)]
        res = rb.prune_cache(cap_bytes=250, max_age_s=10 ** 9,
                             apply=True, now=1_700_000_000)
        self.assertEqual(res["reason"], "over_cap")
        self.assertEqual(res["deleted"], 2)
        self.assertFalse(os.path.exists(paths[0]), "最旧的必须先删")
        self.assertFalse(os.path.exists(paths[1]), "次旧的接着删到 watermark")
        self.assertTrue(os.path.exists(paths[2]))
        self.assertTrue(os.path.exists(paths[3]), "最新的必须留下")
        self.assertLessEqual(res["remain_bytes"], 250)

    def test_tmp_files_are_cleaned(self):
        tmpf = self._mk("halfwrite.json.tmp", 5, 10)
        res = rb.prune_cache(cap_bytes=1 << 30, max_age_s=10 ** 9,
                             apply=True, now=1_700_000_000)
        self.assertEqual(res["tmp_files"], 1)
        self.assertFalse(os.path.exists(tmpf))

    def test_under_cap_and_fresh_is_noop(self):
        self._mk("a.json", 10, 10)
        res = rb.prune_cache(cap_bytes=1 << 30, max_age_s=7 * 24 * 3600,
                             apply=True, now=1_700_000_000)
        self.assertEqual(res["reason"], "under_cap")
        self.assertEqual(res["deleted"], 0)
        self.assertTrue(res["ok"])

    def test_stats_expose_cap_and_last_prune(self):
        self._mk("a.json", 10, 10)
        st = rb.cache_stats()
        self.assertEqual(st["files"], 1)
        self.assertIn("cap_bytes", st)
        self.assertIn("over_cap", st)
        self.assertIn("last_prune", st)
        self.assertIn("prune_apply", st, "报告模式开关必须可见，否则用户以为已经在删")

    def test_maybe_prune_respects_interval(self):
        old_every = rb.CACHE_PRUNE_EVERY
        rb.CACHE_PRUNE_EVERY = 3
        try:
            self._mk("a.json", 10, 10)
            self.assertIsNone(rb.maybe_prune())      # 1
            self.assertIsNone(rb.maybe_prune())      # 2
            self.assertIsNotNone(rb.maybe_prune())   # 3 ⇒ 触发
            self.assertIsNotNone(rb.maybe_prune(force=True))
        finally:
            rb.CACHE_PRUNE_EVERY = old_every


class TestRoundBudget(unittest.TestCase):
    def test_budget_exhausted(self):
        self.assertFalse(sched.budget_exhausted(100.0, budget_s=10, now=105.0))
        self.assertTrue(sched.budget_exhausted(100.0, budget_s=10, now=111.0))

    def test_default_budget_from_env_shape(self):
        self.assertGreater(sched.ROUND_BUDGET_S, 0)

    def test_round_status_is_copy(self):
        st = sched.round_status()
        st["injected"] = 1
        self.assertNotIn("injected", sched.round_status())


class TestLagSummary(unittest.TestCase):
    def test_percentile_interpolates(self):
        self.assertEqual(sched.percentile([], 0.5), None)
        self.assertEqual(sched.percentile([5], 0.9), 5)
        self.assertEqual(sched.percentile([0, 10], 0.5), 5)
        self.assertEqual(sched.percentile([0, 10], 0.9), 9)

    def test_summarize_names_worst(self):
        s = sched.summarize_lags([(10, "a"), (3600, "b"), (60, "c"), (None, "d")])
        self.assertEqual(s["n"], 3)
        self.assertEqual(s["worst_src"], "b")
        self.assertEqual(s["worst_s"], 3600)
        self.assertLessEqual(s["p50_s"], s["p90_s"])

    def test_empty_summary_is_none_not_zero(self):
        s = sched.summarize_lags([])
        self.assertIsNone(s["p50_s"])
        self.assertIsNone(s["worst_src"], "取不到必须报 null，不能报 0（0 与测不到是两件事）")


class TestWiring(unittest.TestCase):
    def _text(self, rel):
        return (_REPO / rel).read_text(encoding="utf-8")

    def test_cache_put_triggers_prune(self):
        self.assertIn("maybe_prune()", self._text("src/refscout_base.py"))

    def test_scheduler_reports_percentiles_and_skips(self):
        t = self._text("src/catalog/schedule.py")
        self.assertIn("budget_exhausted(", t)
        self.assertIn("skipped_budget", t)
        self.assertIn("p90_s", t)

    def test_worst_src_uses_same_filter_as_health(self):
        # /health 的契约：enabled=1 且排除 adapter=migrate；调度侧必须同口径
        t = self._text("src/catalog/schedule.py")
        self.assertIn("WHERE enabled=1", t)
        self.assertIn("MANUAL_ADAPTERS", t)


if __name__ == "__main__":
    unittest.main()