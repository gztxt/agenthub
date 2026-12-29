#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T7-03 工作流导航快捷条（static/hub/25-workflow-nav.js + index.html #wfNav）。

验收口径：六个工作流快捷方式（项目/任务/Agent/记忆知识/自动化/治理）。
**2026-12-22 用户令**：它们只是快捷方式，不许常驻占侧栏空间 ⇒ 容器必须在总览页
`#page-classroom` 内，全站唯一；本条由 test_container_moved_into_classroom 防守。

守的不变量：
1. 6 个工作流齐全且各指向既有页面/分组（不改原 4 组手风琴、不新造页面）；
2. 目标页在 templates/index.html 真实存在（#page-<id>）或 NAV_GROUPS 组存在；
3. 不写内联 onclick（createElement + addEventListener 绑定）；不裸用 localStorage（只走 lsSet）；
4. 分片已登记（test_ls_guard 分片清单、test_frontend_budget MAX_SHARDS=22）且 hub.js 产物已重建
   包含 WORKFLOW_NAV / renderWorkflowNav；index.html 有 #wfNav 容器且 ?v= 提手与产物 md5 一致；
5. 体积不超预算（读 test_frontend_budget.py 的 MAX_BUNDLE / MAX_INDEX 与实际文件对比）。

零宿主依赖：静态读文件、不启浏览器、不 import src.main。**不允许 SKIP**。
"""
import hashlib
import pathlib
import re
import sys
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
_SLICE = _REPO / "static" / "hub" / "25-workflow-nav.js"
_NAV05 = _REPO / "static" / "hub" / "05-chat-and-history.js"
_HTML = _REPO / "templates" / "index.html"
_HUBJS = _REPO / "static" / "hub.js"
_BUDGET_TEST = _REPO / "tests" / "test_frontend_budget.py"
_LS_TEST = _REPO / "tests" / "test_ls_guard.py"

_EXPECTED = {
    "projects": ("项目", "localprojects"),
    "tasks": ("任务", "tasks"),
    "agents": ("Agent", None),
    "memory": ("记忆知识", "memory"),
    "automation": ("自动化", "jobs"),
    "governance": ("治理", "settings-users"),
}


class _WorkflowNavCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.slice = _SLICE.read_text(encoding="utf-8")
        cls.html = _HTML.read_text(encoding="utf-8") + chr(10) + (_REPO / "static" / "hub.css").read_text(encoding="utf-8")  # T3 外提
        cls.hubjs = _HUBJS.read_text(encoding="utf-8")
        cls.nav05 = _NAV05.read_text(encoding="utf-8")

    def _entries(self):
        m = re.search(r"const WORKFLOW_NAV = \[(.*?)\];", self.slice, re.S)
        self.assertIsNotNone(m, "找不到 WORKFLOW_NAV")
        out = {}
        for item in re.findall(r"\{([^{}]+)\}", m.group(1)):
            d = dict(re.findall(r"(\w+):\s*'([^']*)'", item))
            out[d["id"]] = d
        return out

    def test_six_workflows_defined(self):
        got = self._entries()
        self.assertEqual(list(got.keys()), list(_EXPECTED.keys()))
        for wid, (label, page) in _EXPECTED.items():
            e = got[wid]
            self.assertEqual(e["label"], label, wid)
            self.assertTrue(e.get("icon"), "%s 缺 icon" % wid)
            if page is None:
                self.assertEqual(e.get("group"), "agents", "%s 应指向 AGENTS 分组" % wid)
            else:
                self.assertEqual(e.get("page"), page, wid)

    def test_targets_exist_in_template(self):
        for wid, (_label, page) in _EXPECTED.items():
            if page is None:
                self.assertIn("agents: 'AGENTS'", self.nav05, "NAV_GROUPS 缺 agents")
                continue
            self.assertIn('id="page-%s"' % page, self.html,
                          "%s 指向的 #page-%s 不存在（静默退回总览）" % (wid, page))

    def test_no_inline_onclick_or_bare_localstorage(self):
        code = "\n".join(ln for ln in self.slice.splitlines()
                         if not ln.strip().startswith("/*") and not ln.strip().startswith("*"))
        self.assertNotIn("onclick=", code, "新分片禁止内联 onclick")
        self.assertNotIn("localStorage.", code, "存储只走 lsSet/lsGet 包装")
        self.assertIn("addEventListener('click'", code)
        self.assertNotIn('style="', self.slice)

    def test_render_wiring_does_not_redefine_render_nav(self):
        self.assertIn("function renderWorkflowNav()", self.slice)
        self.assertIn("renderWorkflowNav();", self.slice)
        self.assertIn("_wfRenderNav", self.slice)
        self.assertNotIn("function renderNav(", self.slice,
                         "不得在 25 分片重定义 renderNav 本体")
        self.assertIn("function renderNav()", self.nav05, "renderNav 本体仍在 05 分片")

    def test_container_moved_into_classroom(self):
        """2026-12-22 用户令：快捷条迁入总览页，不许再占侧栏空间。"""
        self.assertEqual(self.html.count('id="wfNav"'), 1, "#wfNav 必须全站唯一")
        start = self.html.index('id="page-classroom"')
        end = self.html.index("</section>", start)
        self.assertTrue(start < self.html.index('id="wfNav"') < end,
                        "#wfNav 必须在 #page-classroom 内（迁到总览）")

    def test_container_and_styles_in_template(self):
        self.assertIn('id="wfNav"', self.html)
        self.assertIn('class="wf-nav"', self.html)
        self.assertIn(".wf-chip", self.html)
        self.assertIn(".sidebar.collapsed .wf-nav { display: none; }", self.html)
        # 2026-12-21 回归闸门（下拉被遮挡）：工作流条必须紧凑且不收缩，不得再渲染标题行
        self.assertIn(".wf-nav { flex: 0 0 auto;", self.html)
        self.assertIn("min-height: 24px", self.html)
        self.assertNotIn("wf-title", self.slice, "标题行会挤压手风琴可见区")
        self.assertNotIn(".wf-title", self.html)
        # 2026-12-21 修复（矮视口下 #navTree 被压扁致展开组被裁切）：必须有保底高度，收起态不保底
        self.assertIn("#navTree { flex: 1 1 auto; min-height: 380px;", self.html)
        self.assertIn(".sidebar.collapsed #navTree { min-height: 0; }", self.html)

    def test_bundle_rebuilt_and_cache_token_matches(self):
        self.assertIn("const WORKFLOW_NAV", self.hubjs)
        self.assertIn("function renderWorkflowNav()", self.hubjs)
        tok = hashlib.md5(_HUBJS.read_bytes(), usedforsecurity=False).hexdigest()[:8]
        self.assertIn("/static/hub.js?v=" + tok, self.html,
                      "?v= 提手不是 hub.js 当前内容哈希 ⇒ 请跑 scripts/build_hubjs.sh")
        self.assertLess(self.hubjs.index("function renderNav()"),
                        self.hubjs.index("const WORKFLOW_NAV"),
                        "25 分片必须排在 05 分片之后（renderNav 先定义再包装）")

    def test_shard_registered_in_gates(self):
        ls = _LS_TEST.read_text(encoding="utf-8")
        self.assertIn('"25-workflow-nav.js"', ls, "分片清单未登记到 test_ls_guard")
        self.assertEqual(ls.count('"25-workflow-nav.js"'), 2,
                         "SHARDS_AFTER_RED 与 test_shard_set_is_what_we_counted 两处都要登记")
        bt = _BUDGET_TEST.read_text(encoding="utf-8")
        self.assertRegex(bt, r"MAX_SHARDS\s*=\s*23\b")   # 2026-12-21：+26-tokenmon.js（22 → 23）

    def test_sizes_within_budget(self):
        bt = _BUDGET_TEST.read_text(encoding="utf-8")
        max_bundle = int(re.search(r"^MAX_BUNDLE\s*=\s*([0-9_]+)", bt, re.M).group(1).replace("_", ""))
        max_index = int(re.search(r"^MAX_INDEX\s*=\s*([0-9_]+)", bt, re.M).group(1).replace("_", ""))
        self.assertLessEqual(_HUBJS.stat().st_size, max_bundle)
        self.assertLessEqual(_HTML.stat().st_size, max_index)


if __name__ == "__main__":
    unittest.main()
