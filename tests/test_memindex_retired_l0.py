#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""投影退役（2026-12-05 用户裁定）的 L0 闸门。

为什么要这条闸门：退役的收益是「省 5.8GB + 不再假装索引在服务」，而它最容易被
改回「静默」的方式有两种，两种都必须确定性变红：

1. **把退休做成「文件消失」**：库一删，`probe()` 回 ok=False、memvitals 判
   「读不到投影库 = error」。于是面板永久一条红，用户会去「修」一个已经裁掉的
   东西 —— 退役变成故障。⇒ 必须回 `retired=True` + info 级。
2. **把退休做成「关闸门」**：marker 若按全局常量读，临时库上的九条投影闸门
   （短查询 / 脱敏 / 水位 / 缺索引 / 损坏）会全部短路成 retired。实测已发生过：
   2026-12-05 首版让 22 条用例转红。⇒ marker 必须跟着库文件走。

三条线：marker 跟随 db / search 走既有降级契约 / build 拒绝且给出恢复路径。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import memindex    # noqa: E402
import memvitals   # noqa: E402


class TestRetiredMarkerFollowsDb(unittest.TestCase):
    def test_marker_is_sibling_of_db(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "idx.db"
            self.assertEqual(memindex.retired_marker(p), pathlib.Path(str(p) + ".retired"))

    def test_default_marker_is_sibling_of_resolved_db(self):
        """不带参数时 marker 落在 `default_db_path()` 的同名旁路。

        **不写死 `memindex.db.retired`**：`run_tier.py` 在 L0 会把 `MEMINDEX_DB` 钉到
        一个不存在的路径（防用例读生产 1.6GiB 索引），写死字面量会让这条闸门
        在**正确的隔离环境里**变红 —— 那是判据量错对象。
        真正要守的不变量是「marker 跟着**解析后的**库走」，见上面的同级性断言。
        """
        db = memindex.default_db_path()
        self.assertEqual(memindex.retired_marker(), pathlib.Path(str(db) + ".retired"))

    def test_temp_db_is_not_retired_by_production_marker(self):
        """红向：生产已退役时，临时库必须仍然「未退役」，否则所有投影闸门被短路。"""
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "idx.db"
            self.assertIsNone(memindex.retired(p),
                              "临时库被生产 marker 命中了 ⇒ 索引层闸门会整体失效")


class TestRetiredSearchContract(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self._td.name) / "idx.db"
        self.marker = pathlib.Path(str(self.db) + ".retired")

    def tearDown(self):
        self._td.cleanup()

    def _retire(self, reason="测试退役"):
        self.marker.write_text(json.dumps({"at": "2026-12-05T00:00:00+08:00",
                                           "reason": reason}, ensure_ascii=False),
                               encoding="utf-8")

    def test_search_returns_retired_fallback_not_empty(self):
        """退役必须走 `fallback` 键（既有降级契约），不能回 ok=False 也不能静默空。"""
        self._retire()
        r = memindex.search("magpie", db_path=self.db)
        self.assertTrue(r["ok"])
        self.assertEqual(r["fallback"], "retired")
        self.assertEqual(r["count"], 0)

    def test_probe_reports_retired_instead_of_missing(self):
        self._retire("停更 15.8 天")
        p = memindex.probe(self.db)
        self.assertTrue(p.get("retired"), "退役态必须自报 retired，否则页面会报「索引不存在」")
        self.assertIn("停更", p.get("note") or "")

    def test_build_refuses_and_explains_restore(self):
        self._retire()
        rep = memindex.build("incremental", db_path=self.db)
        self.assertFalse(rep.ok, "退役态下重建必须被拒（否则又长回 5.8GB）")
        joined = " ".join(rep.notes or [])
        self.assertIn("退役", joined)
        self.assertIn("删除", joined, "拒绝时必须给出恢复路径，不能只说不行")

    def test_marker_removal_restores_original_behaviour(self):
        """可逆性：删 marker 即回到原行为（这里表现为不再短路，直接走到 no_index）。"""
        self._retire()
        self.assertEqual(memindex.search("magpie", db_path=self.db)["fallback"], "retired")
        self.marker.unlink()
        r = memindex.search("magpie", db_path=self.db)   # 库不存在
        self.assertEqual(r["fallback"], "no_index")


class TestMemvitalsRetired(unittest.TestCase):
    def test_retired_projection_is_info_not_error(self):
        """退役是设计，不是故障：必须是 info（既不染红也不算 ok 绿）。"""
        with tempfile.TemporaryDirectory() as td:
            db = pathlib.Path(td) / "idx.db"
            marker = pathlib.Path(str(db) + ".retired")
            marker.write_text(json.dumps({"reason": "用户裁定退役"}), encoding="utf-8")
            old = memvitals.PROJ_DB
            memvitals.PROJ_DB = db
            try:
                proj = memvitals.collect_projection()
                self.assertTrue(proj.get("retired"))
                rep = memvitals.build_report([], proj, [], None)
            finally:
                memvitals.PROJ_DB = old
        c = next(c for c in rep["checks"] if c["id"] == "l1:projection")
        self.assertEqual(c["status"], "info", "退役被渲染成 %s ⇒ 页面会出现修不掉的告警" % c["status"])
        self.assertIn("退役", c["reason"])

    def test_retired_skips_l3_row_consistency(self):
        """退役态不该再判「行数 vs meta.chunks」——没有投影就没有这条不变量。"""
        with tempfile.TemporaryDirectory() as td:
            db = pathlib.Path(td) / "idx.db"
            pathlib.Path(str(db) + ".retired").write_text("{}", encoding="utf-8")
            old = memvitals.PROJ_DB
            memvitals.PROJ_DB = db
            try:
                proj = memvitals.collect_projection()
                rep = memvitals.build_report([], proj, [], None)
            finally:
                memvitals.PROJ_DB = old
        self.assertFalse([c for c in rep["checks"] if c["id"] == "l3:rows"],
                         "退役态仍跑了行数一致性判定 ⇒ 多出一条恒真的假绿")


if __name__ == "__main__":
    unittest.main()
