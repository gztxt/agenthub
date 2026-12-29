"""DESIGN.md 结构闸门：不得含未勾选 checkbox。

2026-12-29：Phase 1-4 计划表 15 个未勾选项全部已实现却长期挂着，
制造假未完成信号；改历史注记后加此闸门防复发。数字类漂移不锁死
（高频假红），只要求带日期口径，见 DESIGN 各处标注。
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestDesignNoUnchecked(unittest.TestCase):
    def test_no_unchecked_boxes(self):
        text = (ROOT / "DESIGN.md").read_text(encoding="utf-8")
        bad = [ln for ln in text.splitlines() if ln.strip().startswith("- [ ]")]
        self.assertEqual(bad, [], f"DESIGN.md 含未勾选项（假未完成信号）: {bad}")


if __name__ == "__main__":
    unittest.main()
