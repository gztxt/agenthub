"""T-22 技能正文内联收紧的 L0 闸门（纯函数 + 假 HTTP，不联网、不碰生产）。

钉五件事：
1. 默认路径**不发 /api/skill/read**、块内无正文，且有名字/用途/路径（核心验收）；
2. 只有 frontmatter `inline_ok` 才内联（哪怕分数低）；
3. 只有「任务型 且 bm25 ≥ 高阈值」才内联；高分非任务型、任务型低分都不内联；
4. 内联块去掉「直接照做」，改为「参考，须与任务契约核对」；
5. 默认块与内联块都带来源标记，便于事后归因误召回。

兼容：`src/skill.py` 只加新字段（inline_ok / task_type / path），既有用例不红。
"""

import importlib.util
import json
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "inj_t22", ROOT / "scripts" / "hub_skill_inject.py")
inj = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(inj)

sys.path.insert(0, str(ROOT / "src"))
import skill  # noqa: E402  —— 只为 additive 元数据的纯函数断言
import skill_scan  # noqa: E402  断环F：扫描符号 patch 点改指地基

BODY_TITLE = "demo 技能说明书正文"
BODY_RULE = "必须按任务契约逐条核对后再执行"
BODY = "# %s\n%s\n" % (BODY_TITLE, BODY_RULE)
PATH = "/tmp/skills/demo/SKILL.md"


class FakeResp:
    """最小 urllib 响应替身：支持 with、status、read()。"""

    status = 200

    def __init__(self, data):
        self._data = json.dumps(data, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def read(self):
        return self._data


def _payload(extra):
    row = {"name": "demo", "description": "用途一句话。后续句不得出现",
           "route": "claude", "path": PATH, "bm25": 55.0, "matched": ["任务"]}
    row.update(extra)
    return {"bm25": {"items": [row]}}


class InjectGate(unittest.TestCase):
    def setUp(self):
        self._body = inj.INLINE_BODY
        self._high = inj.INLINE_HIGH_MIN
        self._seen = inj.already_inlined
        self._mark = inj.mark_inlined
        inj.already_inlined = lambda *a, **k: False
        inj.mark_inlined = lambda *a, **k: None

    def tearDown(self):
        inj.INLINE_BODY = self._body
        inj.INLINE_HIGH_MIN = self._high
        inj.already_inlined = self._seen
        inj.mark_inlined = self._mark

    def _fetch(self, extra, inline_switch):
        """跑一次 fetch，返回 (注入块, 请求 URL 列表)。"""
        inj.INLINE_BODY = inline_switch
        urls = []

        def fake_urlopen(req, timeout=None):
            url = getattr(req, "full_url", None) or str(req)
            urls.append(url)
            if "/api/skill/read" in url:
                return FakeResp({"ok": True, "content": BODY, "path": PATH})
            return FakeResp(_payload(extra))

        with mock.patch.object(inj.urllib.request, "urlopen", fake_urlopen):
            block = inj.fetch("帮我派发并行子代理任务", sess="s1")
        return block, urls

    # ── T22-1 默认路径：名字 + 用途 + 路径，绝无正文 ──
    def test_default_has_no_body_and_has_path(self):
        block, urls = self._fetch({}, inline_switch=False)
        self.assertIn("demo", block)
        self.assertIn("用途一句话", block)
        self.assertIn(PATH, block, "默认块必须给路径，agent 才能自己 Read")
        self.assertNotIn(BODY_TITLE, block)
        self.assertNotIn(BODY_RULE, block)
        self.assertFalse(any("/api/skill/read" in u for u in urls),
                         "默认不得发 /api/skill/read（连取正文的请求都不该有）")

    def test_default_block_has_source_marker(self):
        block, _ = self._fetch({}, inline_switch=False)
        self.assertIn("来源：hub", block)

    # ── T22-2 inline_ok 才内联（低分也行）──
    def test_inline_ok_allows_body_even_low_score(self):
        block, urls = self._fetch({"inline_ok": True, "bm25": 1.0}, inline_switch=True)
        self.assertIn(BODY_RULE, block)
        self.assertIn("frontmatter inline_ok", block)
        self.assertTrue(any("/api/skill/read" in u for u in urls))

    # ── T22-3 高分任务型才内联 ──
    def test_high_score_task_type_allows_body(self):
        block, _ = self._fetch({"task_type": True, "bm25": 55.0}, inline_switch=True)
        self.assertIn(BODY_RULE, block)
        self.assertIn("高分任务型 BM25=55.0", block)

    def test_high_score_alone_does_not_allow_body(self):
        block, urls = self._fetch({"bm25": 99.0}, inline_switch=True)
        self.assertNotIn(BODY_RULE, block)
        self.assertFalse(any("/api/skill/read" in u for u in urls))

    def test_task_type_low_score_does_not_allow_body(self):
        block, urls = self._fetch({"task_type": True, "bm25": 10.0}, inline_switch=True)
        self.assertNotIn(BODY_RULE, block)
        self.assertFalse(any("/api/skill/read" in u for u in urls))

    def test_custom_high_threshold_is_honored(self):
        old = inj.INLINE_HIGH_MIN
        inj.INLINE_HIGH_MIN = 60.0
        try:
            block, urls = self._fetch({"task_type": True, "bm25": 55.0}, inline_switch=True)
            self.assertNotIn(BODY_RULE, block)
            self.assertFalse(any("/api/skill/read" in u for u in urls))
        finally:
            inj.INLINE_HIGH_MIN = old

    # ── 文案与来源 ──
    def test_wording_no_direct_do(self):
        block, _ = self._fetch({"inline_ok": True}, inline_switch=True)
        self.assertIn("参考，须与任务契约核对", block)
        self.assertNotIn("直接照做", block)
        src = (ROOT / "scripts" / "hub_skill_inject.py").read_text(encoding="utf-8")
        self.assertNotIn("直接照做", src, "脚本里也不许再留旧文案")

    def test_inlined_block_has_source_marker(self):
        block, _ = self._fetch({"inline_ok": True}, inline_switch=True)
        self.assertIn("来源：hub BM25", block)
        self.assertIn("route=claude", block)

    def test_truncation_still_marks_source(self):
        old = inj.INLINE_MAX
        inj.INLINE_MAX = 10
        try:
            block, _ = self._fetch({"inline_ok": True}, inline_switch=True)
            self.assertIn("来源：hub BM25", block)
            self.assertIn("前 10 / 共", block)
            self.assertIn("参考，须与任务契约核对", block)
        finally:
            inj.INLINE_MAX = old


class SkillMetaAdditive(unittest.TestCase):
    """src/skill.py 的元数据读取与相关行都是 additive，不改既有返回键语义。"""

    def test_inline_meta_frontmatter(self):
        self.assertEqual(skill_scan.inline_meta({"inline_ok": "true", "type": "task"}),
                         {"inline_ok": True, "task_type": True})
        self.assertEqual(skill_scan.inline_meta({"inline_ok": "false", "kind": "reference"}),
                         {"inline_ok": False, "task_type": False})
        self.assertEqual(skill_scan.inline_meta(None),
                         {"inline_ok": False, "task_type": False})

    def test_parse_frontmatter_keeps_new_keys(self):
        fm, body = skill_scan.parse_frontmatter(
            "---\nname: demo\ninline_ok: true\ntype: task\n---\n正文首句")
        self.assertEqual(fm.get("inline_ok"), "true")
        self.assertEqual(fm.get("type"), "task")
        self.assertEqual(body.strip(), "正文首句")
        self.assertTrue(skill_scan.inline_meta(fm)["inline_ok"])

    def test_rel_row_is_additive(self):
        row = skill._rel_row({
            "item": {"name": "demo", "description": "d", "path": PATH,
                     "inline_ok": True, "task_type": True},
            "score": 12.5, "matched": ["x"], "matched_in": ["name"]})
        self.assertEqual(row["bm25"], 12.5)
        self.assertEqual(row["name"], "demo")
        self.assertEqual(row["path"], PATH)
        self.assertTrue(row["inline_ok"])
        self.assertTrue(row["task_type"])


if __name__ == "__main__":
    unittest.main()
