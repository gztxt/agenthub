# -*- coding: utf-8 -*-
"""Task 4 记忆中心：排序 + 截断文案 + 搜索防抖 + 矩阵 sticky（L0）。"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TPL = ROOT / "templates" / "index.html"
WS = ROOT / "static" / "hub" / "04-terminal-ws.js"


class TestMemoryCenterUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tpl = TPL.read_text(encoding="utf-8") + chr(10) + (ROOT / "static" / "hub.css").read_text(encoding="utf-8")  # T3 外提
        cls.js = WS.read_text(encoding="utf-8") + "\n" + (ROOT / "static" / "hub" / "20-memory-page.js").read_text(encoding="utf-8")

    def test_truncation_copy_shows_total_and_limit(self):
        self.assertIn("当前显示最近", self.js)
        self.assertIn("上限", self.js)

    def test_sort_select_recent_and_category(self):
        self.assertIn('id="memSort"', self.tpl)
        self.assertIn('value="recent"', self.tpl)
        self.assertIn('value="cat"', self.tpl)
        self.assertIn("memSort", self.js)

    def test_search_debounce_300ms(self):
        self.assertIn("memQDebounced", self.tpl)
        self.assertIn("300", self.js)

    def test_matrix_sticky_first_column(self):
        self.assertRegex(self.tpl, r"\.mx-matrix (th|td):first-child[^{]*\{[^}]*position:\s*sticky")

    def test_fed_result_expandable_full_text(self):
        # 联邦检索结果 300 字截断处保留全文入口（title 全文）
        self.assertIn("mem-item", self.js)

    def test_no_anomaly_is_appended_to_status_line(self):
        """2026-12-21 用户令：「无异常」是状态，跟在状态条同一行最后，不再单占一行。"""
        js = self.js
        self.assertIn("' · 无异常'", js, "状态行尾要追加 · 无异常")
        self.assertNotIn('<div class="hint">无异常。</div>', js,
                         "旧的独立「无异常。」空态行必须移除")
        self.assertIn("box.style.display", js, "无异常且无 notes 时 #mvAnoms 要隐藏，不能留空占位")

    def test_vitals_strip_single_line_layout(self):
        """2026-12-21 用户令：状态条「可用 / 源… / 探测于…」单行显示。

        .mv-main 必须是 flex 行（.mv-title 与 #mvAsOf 同排基线对齐），不能是默认
        block 让 #mvAsOf 掉到第二行；窄屏靠 flex-wrap 自然换行不溢出。
        """
        m = re.search(r"\.mv-main\s*\{([^}]*)\}", self.tpl)
        self.assertTrue(m, "缺 .mv-main 规则")
        css = m.group(1)
        self.assertIn("display: flex", css)
        self.assertIn("align-items: baseline", css)
        self.assertIn("flex-wrap: wrap", css, "窄屏要能自然换行，不能溢出错位")
        i = self.tpl.index('class="mv-main"')
        seg = self.tpl[i:i + 500]
        self.assertIn('class="mv-title"', seg)
        self.assertIn('id="mvAsOf"', seg, "as-of 必须与 title 并列在 .mv-main 里才同排")


if __name__ == "__main__":
    unittest.main()
