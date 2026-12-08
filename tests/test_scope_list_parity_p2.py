# -*- coding: utf-8 -*-
"""P2 前端/后端 scope 清单一致性闸门（2026-12-08）。

背景：P2 给签发令牌加了「scope 白名单 + 有效期」，前端
`static/hub/01-core-boot.js` 的 `SCOPE_LABELS` 必须与后端 `src/authz.py`
的 `SCOPES` **逐条相同**。

不一致的两种后果都是「功能静默不可用」：
- 前端多一项 ⇒ 用户勾了它，后端返 400「未知 scope」，令牌签不出来
- 前端少一项 ⇒ 那个 scope 在 UI 上永远选不到，等于该能力对 UI 用户不存在

`tests/test_authz_scopes.py` 只守后端路由表，守不到前端清单 —— 所以单列本文件。
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class ScopeListParity(unittest.TestCase):
    def test_frontend_scope_labels_match_backend_scopes(self):
        """前端 SCOPE_LABELS 的键集合 == 后端 authz.SCOPES。"""
        js = (REPO / "static" / "hub" / "01-core-boot.js").read_text(encoding="utf-8")
        # 只取 usersIssue 里的 SCOPE_LABELS 段
        m = re.search(r"const SCOPE_LABELS = \[(.*?)\];", js, re.S)
        self.assertIsNotNone(m, "前端找不到 SCOPE_LABELS（P2 的 scope 勾选清单）")
        fe = set(re.findall(r"\['(hub\.[a-z.]+\.[a-z]+)'", m.group(1)))

        import sys
        sys.path.insert(0, str(REPO / "src"))
        import authz
        be = set(authz.SCOPES)

        self.assertEqual(sorted(fe - be), [], "前端有、后端没有（勾了会 400）")
        self.assertEqual(sorted(be - fe), [], "后端有、前端没有（UI 上选不到）")
        self.assertEqual(fe, be)

    def test_issue_token_sends_built_body(self):
        """签发请求不得再硬编码空 body（P2 之前的实现就是 body: '{}'）。

        ⚠️ 必须先剥掉注释再查：本函数的注释里**引用了** `body: '{}'` 作为反例，
        不剥就会把反例当成现状（护栏量错对象）。此处只查可执行代码。
        """
        js = (REPO / "static" / "hub" / "01-core-boot.js").read_text(encoding="utf-8")
        m = re.search(r"async function usersIssue\(name\)\s*\{(.*?)\n\}", js, re.S)
        self.assertIsNotNone(m, "找不到 usersIssue()")
        body = m.group(1)
        # 剥块注释 /* ... */ 与行注释 // ...
        code = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
        code = re.sub(r"//[^\n]*", "", code)
        self.assertIn("JSON.stringify(body)", code,
                      "签发请求必须发组装后的 body（含 scopes/expires_in_days）")
        self.assertNotIn("body: '{}'", code, "签发请求又退回硬编码空 body 了")


if __name__ == "__main__":
    unittest.main()