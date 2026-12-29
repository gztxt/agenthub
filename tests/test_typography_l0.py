"""L0 · 前端排版防回潮闸门（排版批次3，2026-12-29）。

批次0-2 把内联 style 498→329、字面行高 38→6、黑话文案清零后，
用上限计数钉住成果：只降不升，降了请同步调低上限。
判卷对象：templates/index.html + static/hub/*.js 分片 + static/hub.css。
黑名单只查用户可见文案：HTML/JS 注释先剥掉（注释里可写实现词）。
"""
import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
TPL = REPO / "templates" / "index.html"
CSS = REPO / "static" / "hub.css"
SHARDS = sorted((REPO / "static" / "hub").glob("*.js"))

# 上限 = 批次2 完成时实测值（2026-12-29）。只降不升。
MAX_INDEX_INLINE = 94
MAX_JS_INLINE = 235
MAX_CSS_LITERAL_FONT_SIZE = 1
MAX_CSS_LITERAL_LINE_HEIGHT = 6
MAX_MIDDOT = 31  # index 可见文案中「 · 」出现次数
BLACKLIST = ["重扫", "重新加载", "重新读取", "联邦检索", "profile_events"]


def _visible_index() -> str:
    s = TPL.read_text(encoding="utf-8")
    return re.sub(r"<!--.*?-->", "", s, flags=re.S)


def _visible_js() -> str:
    out = []
    for p in SHARDS:
        s = p.read_text(encoding="utf-8")
        s = re.sub(r"/\*.*?\*/", "", s, flags=re.S)
        s = "\n".join(l for l in s.splitlines()
                      if not l.lstrip().startswith("//"))
        out.append(s)
    return "\n".join(out)


class TestTypographyGate(unittest.TestCase):
    def test_index_inline_style_cap(self):
        n = len(re.findall(r"style\s*=", TPL.read_text(encoding="utf-8")))
        self.assertLessEqual(
            n, MAX_INDEX_INLINE,
            f"index 内联 style {n} > 上限 {MAX_INDEX_INLINE}，请回收到 hub.css 工具类")

    def test_js_inline_style_cap(self):
        n = sum(len(re.findall(r"style\s*=", p.read_text(encoding="utf-8")))
                for p in SHARDS)
        self.assertLessEqual(
            n, MAX_JS_INLINE,
            f"JS 模板内联 style {n} > 上限 {MAX_JS_INLINE}，请回收到 hub.css 工具类")

    def test_css_literal_font_size_cap(self):
        css = re.sub(r"/\*.*?\*/", "", CSS.read_text(encoding="utf-8"), flags=re.S)
        n = len(re.findall(r"font-size\s*:\s*[0-9.]+px", css))
        self.assertLessEqual(
            n, MAX_CSS_LITERAL_FONT_SIZE,
            f"hub.css 字面 font-size {n} > 上限 {MAX_CSS_LITERAL_FONT_SIZE}，请用 --fs-* token")

    def test_css_literal_line_height_cap(self):
        css = re.sub(r"/\*.*?\*/", "", CSS.read_text(encoding="utf-8"), flags=re.S)
        n = len(re.findall(r"line-height\s*:\s*[0-9.]+(?:px)?\s*;", css))
        self.assertLessEqual(
            n, MAX_CSS_LITERAL_LINE_HEIGHT,
            f"hub.css 字面 line-height {n} > 上限 {MAX_CSS_LITERAL_LINE_HEIGHT}，请用 --lh-* token")

    def test_terminology_blacklist(self):
        visible = _visible_index() + _visible_js()
        hits = {w: visible.count(w) for w in BLACKLIST if w in visible}
        self.assertEqual(
            hits, {},
            f"用户文案出现黑名单词 {hits}（术语表见 docs/TYPOGRAPHY.md；注释不受限）")

    def test_no_page_head_titles(self):
        # 2026-12-29 用户令：所有页面删主标题+副标题（page-head），内容贴顶；
        # 面包屑顶栏已标明位置。防回潮：模板与 CSS 均不得再出现。
        visible = _visible_index()
        for bad in ('class="page-head', "page-title", "page-desc"):
            self.assertNotIn(bad, visible, f"页头标题回潮：{bad}")
        css = CSS.read_text(encoding="utf-8")
        for bad in (".page-head", ".page-title", ".page-desc"):
            self.assertNotIn(bad, css, f"页头样式回潮：{bad}")

    def test_middot_cap(self):
        n = _visible_index().count(" · ")
        self.assertLessEqual(
            n, MAX_MIDDOT,
            f"index 中点串 {n} > 上限 {MAX_MIDDOT}，描述改一句用户说明，细节进 title")


class TestDualstackEnvPath(unittest.TestCase):
    def test_no_hardcoded_repo_path(self):
        src = (REPO / "run_dualstack.py").read_text(encoding="utf-8")
        self.assertNotIn("/fs/1000", src,
                         "run_dualstack.py 写死本机路径，干净安装会读错 .env")
        self.assertIn("Path(__file__)", src,
                      "ENV_FILE 应相对脚本目录定位 .env")


if __name__ == "__main__":
    unittest.main()
