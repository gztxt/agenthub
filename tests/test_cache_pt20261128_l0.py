"""L0：PT-20261128-02 三处缓存的契约钉（影子画像回归的伴生闸门）。

钉三条（各对应一处画像热点修复）：
1. `skill_relevance.build_index` 单槽指纹缓存：同语料命中（docs 对象复用、内容恒等），
   语料内容变即重建。
2. `ports.list_listeners` TTL 缓存：每次调用仍返回独立新列表（旧契约），
   调用方变异不得污染缓存；清缓存后重建。
3. `profiles.which` TTL 缓存：未知名缓存 None 后，新出现的二进制在
   `_which_cache_clear()` 后立即可见（测试契约：patch 探测目录前必须清缓存）。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import ports                                           # noqa: E402
import profiles                                        # noqa: E402
import skill_relevance                                 # noqa: E402


class TestBuildIndexCache(unittest.TestCase):
    def test_same_corpus_hits_cache_and_content_matches(self):
        items = [{"name": "alpha-skill", "triggers": "测试",
                  "description": "first corpus row for cache test"}]
        d1, idf1, avg1 = skill_relevance.build_index(items)
        d2, idf2, avg2 = skill_relevance.build_index([dict(it) for it in items])
        self.assertIs(d1, d2)                          # 单槽命中：docs 对象复用
        self.assertEqual([x["item"] for x in d2], items)  # 命中时内容与本次传入恒等
        self.assertEqual((idf1, avg1), (idf2, avg2))

    def test_corpus_change_rebuilds(self):
        a = [{"name": "alpha-skill", "triggers": "", "description": "row a"}]
        skill_relevance.build_index(a)
        b = [{"name": "alpha-skill", "triggers": "", "description": "row a"},
             {"name": "beta-skill", "triggers": "", "description": "row b"}]
        d2, idf2, _ = skill_relevance.build_index(b)
        self.assertEqual(len(d2), 2)                   # 条目数变 ⇒ 指纹变 ⇒ 重建
        self.assertIn("beta-skill", idf2)


class TestListListenersCache(unittest.TestCase):
    def test_returned_list_is_caller_owned(self):
        rows1 = ports.list_listeners()
        rows2 = ports.list_listeners()
        self.assertEqual(rows1, rows2)                 # TTL 内两次调用内容一致
        rows1.clear()                                  # 调用方变异不得污染缓存（旧行为契约）
        rows3 = ports.list_listeners()
        self.assertEqual(rows2, rows3)

    def test_cache_reset_rebuilds(self):
        ports._listen_cache = None
        r1 = ports.list_listeners()
        self.assertIsNotNone(ports._listen_cache)      # 重建后回填缓存
        self.assertIsInstance(r1, list)


class TestWhichCache(unittest.TestCase):
    NAME = "definitely-not-a-real-cli-pt2"

    def tearDown(self):
        profiles._which_cache_clear()

    def test_negative_then_appears_after_clear(self):
        self.assertIsNone(profiles.which(self.NAME))
        self.assertIsNone(profiles.which(self.NAME))   # TTL 内二次调用命中缓存
        profiles._which_cache_clear()
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / ".local" / "bin"
            fake.mkdir(parents=True)
            (fake / self.NAME).write_text("#!/bin/sh\n")
            os.chmod(fake / self.NAME, 0o755)
            with mock.patch.object(Path, "home", return_value=Path(td)):
                self.assertEqual(profiles.which(self.NAME),
                                 str(fake / self.NAME))


if __name__ == "__main__":
    unittest.main()
