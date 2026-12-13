#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-21 语义面显式化 L0 闸门（2026-12-13）。

背景：本机唯一语义后端 turbovec 已删（`kb.py:73-77,527`），语义只能来自远程 TDAI；
而旧口径「FTS + 向量 + RRF」还挂在 CONTRACTS/README 上，回包也没有字段能区分
「语义真跑了」和「只是词法命中」—— 结果非空就很像语义可用，这正是本仓反复治理的假绿。

钉住四条（缺一即 T-21 未闭合）：
1. TDAI 这一路真跑通 ⇒ `remote_tdai`；
2. TDAI 请求了但挂了 ⇒ `none_degraded`；
3. **没请求 TDAI、纯词法命中再多**也必须是 `none_degraded`（判据不能是「结果非空」）；
4. 两个检索端点 + 前端两处提示行都真的接了这个字段（不许只加函数没人用）。

纪律：纯函数 + 静态接线断言，不建库、不联网、不读生产数据。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import memory  # noqa: E402


def _fed(name, ok=True, count=0):
    return {"name": name, "ok": ok, "count": count, "ms": 1.0,
            "error": None if ok else "boom"}


class TestSemanticState(unittest.TestCase):
    def test_tdai_ok_is_remote(self):
        b = [_fed("local", True, 3), _fed("tdai_l1", True, 5)]
        self.assertEqual(memory.semantic_state_of(b, True), memory.SEMANTIC_REMOTE)

    def test_tdai_ok_zero_hits_still_remote(self):
        # 语义面在役但本次零命中 ≠ 语义不可用；两者不能糊成一个状态
        b = [_fed("tdai_l1", True, 0)]
        self.assertEqual(memory.semantic_state_of(b, True), memory.SEMANTIC_REMOTE)

    def test_tdai_failed_is_degraded(self):
        b = [_fed("local", True, 9), _fed("tdai_l1", False, 0)]
        self.assertEqual(memory.semantic_state_of(b, True), memory.SEMANTIC_DEGRADED)

    def test_tdai_not_requested_is_degraded(self):
        # 核心反证：词法路有大量命中也不得算语义可用
        b = [_fed("local", True, 20), _fed("xerj", True, 8), _fed("workspace", True, 4)]
        self.assertEqual(memory.semantic_state_of(b, False), memory.SEMANTIC_DEGRADED)

    def test_empty_backends_is_degraded(self):
        self.assertEqual(memory.semantic_state_of([], True), memory.SEMANTIC_DEGRADED)
        self.assertEqual(memory.semantic_state_of(None, True), memory.SEMANTIC_DEGRADED)

    def test_tdai_l0_only_also_counts(self):
        # tdai_l0（episodic 会话）也是 TDAI 远程语义：跑通即 remote，不因名字不同而漏判
        b = [_fed("tdai_l0", True, 2)]
        self.assertEqual(memory.semantic_state_of(b, True), memory.SEMANTIC_REMOTE)

    def test_notes_name_the_reality(self):
        self.assertIn("TDAI", memory.semantic_note(memory.SEMANTIC_REMOTE))
        degraded = memory.semantic_note(memory.SEMANTIC_DEGRADED)
        self.assertIn("未启用语义", degraded)
        self.assertIn("不构成语义融合", degraded)


class TestWiring(unittest.TestCase):
    """光有纯函数不算落地：端点与前端都得真接上。"""

    def _text(self, rel):
        return (_REPO / rel).read_text(encoding="utf-8")

    def test_memory_search_returns_state(self):
        t = self._text("src/memory.py")
        self.assertIn('"semantic_state": sem_state', t)
        self.assertIn('"semantic_note": semantic_note(sem_state)', t)

    def test_kb_search_returns_state_via_single_source(self):
        t = self._text("src/kb.py")
        self.assertIn('"semantic_state": sem_state', t)
        # 单一来源：kb 复用 memory 的判定，不另写一份判据
        self.assertIn("_m.semantic_state_of(", t)
        self.assertNotIn("def semantic_state_of", t)

    def test_frontend_shows_degraded_hint(self):
        for rel in ("static/hub/20-memory-page.js", "static/hub.js"):  # T-30：函数已迁至 20 分片
            t = self._text(rel)
            self.assertIn("function semStateHint", t, f"{rel} 缺语义面显示函数")
            self.assertIn("semStateHint(d)", t, f"{rel} 没把它接进检索提示行")

    def test_docs_do_not_claim_local_vector(self):
        for rel in ("docs/CONTRACTS.md", "README.md"):
            t = self._text(rel)
            self.assertNotIn("| FTS + 向量 + RRF", t,
                             f"{rel} 仍在宣称本机向量（T-21 要消灭的旧口径）")
            self.assertIn("TDAI 远程语义", t)


if __name__ == "__main__":
    unittest.main()