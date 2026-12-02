#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：Leader 拆解的 JSON 解析健壮性（2026-12-01）。

起因（生产 502，用户报「生成失败：Leader 拆解失败: Expecting ',' delimiter:
line 7 column 416 (char 2676)」）：`_extract_json_array` 是裸 `json.loads`，
模型回包只要有一处不合法就把整个计划打死；而且失败时**原文一个字都没留**，
事后只能猜。这里钉三件事：

1. 三类模型常见错能修：漏逗号 / 字符串内裸换行 / 尾随逗号；
2. 截断（max_tokens 不够）能回收完整成员，并把「丢了 N 条」写进 notes ——
   静默少几条任务比报错更危险；
3. 字符串里的 `]` 不得干扰切片（旧实现用 `rfind("]")` 会叼走尾巴）。

另：`_extract_json_object`（计划评审）与数组共用同一套降级，不得各自为政。
"""
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import tasks_dag as dag  # noqa: E402


class ExtractArrayTest(unittest.TestCase):
    def test_missing_comma(self):
        raw = '[{"id":"t1" "agent":"pi"},\n{"id":"t2","agent":"pi"}]'
        self.assertEqual(len(dag._extract_json_array(raw)), 2)

    def test_raw_newline_inside_string(self):
        raw = '[{"id":"t1","goal":"第一行\n第二行"}]'
        got = dag._extract_json_array(raw)
        self.assertEqual(got[0]["goal"], "第一行\n第二行")

    def test_trailing_comma(self):
        self.assertEqual(len(dag._extract_json_array('[{"id":"t1"},]')), 1)

    def test_fenced_block(self):
        self.assertEqual(len(dag._extract_json_array('```json\n[{"id":"t1"}]\n```')), 1)

    def test_bracket_inside_string_does_not_slice_tail(self):
        # 旧实现 text.rfind("]") 会把 "见 a[0]" 里的 ] 当成数组结尾
        raw = '说明 a[0] 如下：\n[{"id":"t1","note":"见 a[0]"}]'
        got = dag._extract_json_array(raw)
        self.assertEqual(got[0]["note"], "见 a[0]")

    def test_truncated_recovers_and_reports(self):
        raw = ('[{"id":"t1","agent":"pi"},\n{"id":"t2","agent":"pi"},\n'
               '{"id":"t3","agent":"pi","go')
        notes = []
        got = dag._extract_json_array(raw, notes)
        self.assertEqual([it["id"] for it in got], ["t1", "t2"])
        self.assertEqual(len(notes), 1)
        self.assertIn("截断", notes[0])

    def test_empty_array_is_not_an_error(self):
        # 空数组是 Leader 唯一的「完工」信号，不许被当成解析失败
        self.assertEqual(dag._extract_json_array("[]"), [])

    def test_no_bracket_raises_with_head(self):
        with self.assertRaises(ValueError) as cm:
            dag._extract_json_array("我觉得这个任务可以分三步")
        self.assertIn("未返回 JSON 数组", str(cm.exception))

    def test_unparsable_dumps_original(self):
        with tempfile.TemporaryDirectory() as td:
            old = dag._work_root
            dag._work_root = lambda: td          # 落盘改到临时目录，不污染 work/
            try:
                with self.assertRaises(ValueError):
                    dag._extract_json_array('[{"id":"t1"} 完全不是 json {{{')
                d = pathlib.Path(td) / "badjson"
                self.assertTrue(d.is_dir(), "解析失败必须留原文")
                self.assertTrue(any(d.iterdir()))
            finally:
                dag._work_root = old


class ExtractObjectTest(unittest.TestCase):
    def test_missing_comma(self):
        got = dag._extract_json_object('```json\n{"verdict":"ok" "issues":[]}\n```')
        self.assertEqual(got.get("verdict"), "ok")

    def test_truncated_returns_best_effort(self):
        got = dag._extract_json_object('{"verdict":"ok","issues":[],"suggest')
        self.assertEqual(got.get("verdict"), "ok")

    def test_garbage_returns_empty_dict(self):
        self.assertEqual(dag._extract_json_object("没有 json"), {})


if __name__ == "__main__":
    unittest.main()
