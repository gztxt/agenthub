"""L0 · hub.css token 纪律闸门（UI Phase 1，2026-12-29）。

① 字面色闸门：DESIGN 硬约束「字面色只能出现在 :root」机器化 ——
   剥注释后 :root 块外出现 hex / rgb() / rgba() 即失败（.cb-* 第二色板
   已映射回 --ok/--warn/--danger，var() 字面 fallback 一并清零）。
② hub.css ?v= 哈希一致性：templates/index.html 引用的 ?v= 必须是
   static/hub.css 当前 md5 前 8 位，改 CSS 忘同步哈希 ⇒ 浏览器吃旧缓存。
"""
import hashlib
import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
CSS = REPO / "static" / "hub.css"
TPL = REPO / "templates" / "index.html"


def _outside_root(css: str) -> str:
    nc = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    m = re.search(r":root\s*\{", nc)
    assert m, "hub.css 缺 :root"
    depth, i = 1, m.end()
    while depth:
        if nc[i] == "{":
            depth += 1
        elif nc[i] == "}":
            depth -= 1
        i += 1
    return nc[i:]


class TestCssTokens(unittest.TestCase):
    def test_no_literal_color_outside_root(self):
        rest = _outside_root(CSS.read_text(encoding="utf-8"))
        hits = re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)", rest)
        self.assertEqual(hits, [], f":root 外字面色 {hits[:10]}，请映射回 token")

    def test_hub_css_version_hash_matches(self):
        tpl = TPL.read_text(encoding="utf-8")
        m = re.search(r"hub\.css\?v=([0-9a-f]+)", tpl)
        self.assertIsNotNone(m, "index.html 未引用 hub.css?v=")
        actual = hashlib.md5(CSS.read_bytes()).hexdigest()[:8]
        self.assertEqual(m.group(1), actual,
                         "hub.css ?v= 与文件 md5 前8位不一致，改 CSS 后须同步哈希")


if __name__ == "__main__":
    unittest.main()
