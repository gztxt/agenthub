#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-05 数据集入样脱敏（src/dataset.py add_item）。

【钉什么】
1. `input`/`output`/`trajectory` 三字段入库前统一过 `sessions_export.redact_text`
   （复用现成函数，不新写正则）；含 `sk-` 假 key 落库后原文不可检索、`redact_hits>0`。
2. 返回类型不变（仍 `int` insert id）；命中数落 `redact_hits` 列（存量库幂等补列）。
3. 幂等：已脱敏内容再入不变形、命中不虚高；同一样本二次入库不重复行、不累加。
4. `grain_key` 缺省 `{input, trace_id}` 必须用**脱敏后** input 计算 —— 原文形态与
   脱敏后形态两次入库必须命中同一行（否则去重失败、同一逻辑样本灌水两行）。

分层口径（tests/tiers.py）：临时 db，真调 add_item，不连网、零 SKIP。反例三条：
①已脱敏内容 ②超长单行 >64KB ③多字节中文混杂 key。
"""
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import dataset  # noqa: E402
import db  # noqa: E402
from sessions_export import MASK, redact_text  # noqa: E402

FAKE_KEY = "sk-" + "a" * 32


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0dsredact-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        dataset.ensure_schema()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved

    def _ds(self, name="d1"):
        return dataset.create_dataset(name, grain="task")


class TestRedactOnInsert(_Base):
    def test_secret_redacted_all_three_fields_and_hits_stored(self):
        ds = self._ds()
        item_id = dataset.add_item(
            ds, split="train",
            input="使用 %s 处理" % FAKE_KEY,
            output="答案是 %s" % FAKE_KEY,
            trajectory='{"detail": "%s"}' % FAKE_KEY,
            grain_key={"k": "redact1"})
        self.assertIsInstance(item_id, int, "返回类型必须仍是 int（向后兼容）")
        row = dataset.get_item(item_id)
        self.assertNotIn(FAKE_KEY, row["input"])
        self.assertNotIn(FAKE_KEY, row["output"])
        self.assertNotIn(FAKE_KEY, row["trajectory"])
        self.assertIn(MASK, row["input"])
        self.assertEqual(3, row["redact_hits"],
                         "三字段各命中 1 次 ⇒ redact_hits 应为 3")

    def test_raw_secret_not_searchable_after_insert(self):
        ds = self._ds()
        dataset.add_item(ds, split="train", input="key=%s" % FAKE_KEY,
                         grain_key={"k": "search"})
        got = db.query("SELECT COUNT(*) n FROM dataset_items WHERE input LIKE ?",
                       ("%" + FAKE_KEY + "%",))
        self.assertEqual(0, got[0]["n"], "落库后原文不可检索（B2）")
        got_mask = db.query("SELECT COUNT(*) n FROM dataset_items WHERE input LIKE ?",
                            ("%" + MASK + "%",))
        self.assertEqual(1, got_mask[0]["n"])


class TestGrainUsesRedactedInput(_Base):
    """第 4 条钉子：缺省 grain_key 必须用脱敏后 input（原文/脱敏后两次入库同一行）。"""

    def test_default_grain_key_uses_redacted_input(self):
        ds = self._ds()
        raw = "调用 %s 接口" % FAKE_KEY
        redacted, _ = redact_text(raw)
        i1 = dataset.add_item(ds, split="train", input=raw, trace_id="tr-seed")
        i2 = dataset.add_item(ds, split="train", input=redacted, trace_id="tr-seed")
        self.assertEqual(i1, i2,
                         "原文与脱敏后形态必须算出同一 grain_hash（缺省 grain_key 用脱敏后 input）")
        self.assertEqual(1, dataset.counts(ds)["total"])
        row = dataset.get_item(i1)
        self.assertEqual(redacted, row["input"])
        self.assertEqual(1, row["redact_hits"],
                         "二次入库沿用原行：redact_hits 不重复累加（B3）")

    def test_second_insert_does_not_accumulate_hits(self):
        ds = self._ds()
        raw = "key %s" % FAKE_KEY
        i1 = dataset.add_item(ds, split="train", input=raw, trace_id="tr-x")
        i2 = dataset.add_item(ds, split="train", input=raw, trace_id="tr-x")
        self.assertEqual(i1, i2)
        self.assertEqual(1, dataset.get_item(i1)["redact_hits"])


class TestCounterExamples(_Base):
    """三反例：①已脱敏 ②超长单行 >64KB ③多字节中文混杂 key —— 各贴实际结果。"""

    def test_already_redacted_content_unchanged_zero_new_hits(self):
        ds = self._ds()
        already = "历史 %s 已脱敏" % MASK
        out, h = redact_text(already)
        self.assertEqual(already, out, "已脱敏内容再过 redact_text 不变形")
        self.assertEqual(0, h, "已脱敏内容再过 redact_text 命中 0（幂等依据）")
        i = dataset.add_item(ds, split="train", input=already, grain_key={"k": "ce1"})
        row = dataset.get_item(i)
        self.assertEqual(already, row["input"])
        self.assertEqual(0, row["redact_hits"], "已脱敏内容入样不得虚增命中（反例①）")

    def test_long_single_line_over_64kb(self):
        ds = self._ds()
        secret = "sk-" + "b" * 32
        long_input = "前缀" + "x" * 70000 + " 密钥 " + secret + " 后缀"
        self.assertGreater(len(long_input.encode("utf-8")), 64 * 1024)
        i = dataset.add_item(ds, split="train", input=long_input,
                             grain_key={"k": "ce2"})
        row = dataset.get_item(i)
        self.assertNotIn(secret, row["input"],
                         "超长单行里的 key 必须被脱敏（反例②）")
        self.assertIn(MASK, row["input"])
        self.assertEqual(1, row["redact_hits"])
        self.assertGreater(len(row["input"]), 64 * 1024,
                           "脱敏不得截断超长行正文（只替换凭据子串）")

    def test_chinese_multibyte_mixed_with_key(self):
        ds = self._ds()
        secret = "sk-" + "c" * 32
        text = "中文说明％２０２６ 调用 %s 接口返回正常" % secret
        i = dataset.add_item(ds, split="train", input=text, grain_key={"k": "ce3"})
        row = dataset.get_item(i)
        self.assertNotIn(secret, row["input"],
                         "多字节中文混杂的 key 必须被脱敏（反例③）")
        self.assertIn("中文说明", row["input"])
        self.assertIn("返回正常", row["input"])
        self.assertEqual(1, row["redact_hits"])


if __name__ == "__main__":
    unittest.main()
