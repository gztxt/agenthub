"""T-02 L0：判官三态纯函数（healthx.judge_health）+ local_judge.stats 出口。

口径：不 import src.main、不起服务、不打网络。
- ok: calls>0 且无告警
- degraded: calls==0 且 submitted>0（静默零判定）/ consecutive>=3 / alert
- insufficient: stats=None/非dict/缺 calls、计数 bool/负数/非 int、calls==0 无样本
"""
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import healthx  # noqa: E402
import local_judge  # noqa: E402


GOOD = {"calls": 5, "ok": 4, "fail": 1, "consecutive_fail": 0, "alert": False}


class JudgeHealthOk(unittest.TestCase):
    def test_ok_when_calls_positive_no_alert(self):
        h = healthx.judge_health(dict(GOOD), 3, mode="enforce")
        self.assertEqual(h["state"], "ok")
        self.assertEqual(h["mode"], "enforce")
        self.assertEqual(h["calls"], 5)
        self.assertEqual(h["ok"], 4)
        self.assertEqual(h["fail"], 1)
        self.assertEqual(h["consecutive_fail"], 0)
        self.assertFalse(h["alert"])
        self.assertEqual(h["submitted_24h"], 3)
        self.assertIsNone(h["reason"])

    def test_mode_from_stats_when_no_param(self):
        h = healthx.judge_health({**GOOD, "mode": "shadow"}, 0)
        self.assertEqual(h["mode"], "shadow")
        self.assertEqual(h["state"], "ok")

    def test_mode_param_wins_over_stats(self):
        h = healthx.judge_health({**GOOD, "mode": "shadow"}, 0, mode="off")
        self.assertEqual(h["mode"], "off")


class JudgeHealthDegraded(unittest.TestCase):
    def test_zero_calls_with_submitted_is_degraded(self):
        h = healthx.judge_health(
            {"calls": 0, "ok": 0, "fail": 0, "consecutive_fail": 0, "alert": False}, 7)
        self.assertEqual(h["state"], "degraded")
        self.assertEqual(h["calls"], 0)
        self.assertEqual(h["submitted_24h"], 7)
        self.assertIn("零判定", h["reason"])

    def test_consecutive_fail_ge3_degraded(self):
        h = healthx.judge_health({**GOOD, "consecutive_fail": 3}, 1)
        self.assertEqual(h["state"], "degraded")
        self.assertIn("连续失败 3", h["reason"])

    def test_alert_true_degraded(self):
        h = healthx.judge_health({**GOOD, "alert": True}, 1)
        self.assertEqual(h["state"], "degraded")
        self.assertTrue(h["alert"])
        self.assertIn("alert=true", h["reason"])

    def test_consecutive_2_not_degraded_alone(self):
        h = healthx.judge_health({**GOOD, "consecutive_fail": 2}, 1)
        self.assertEqual(h["state"], "ok")


class JudgeHealthInsufficient(unittest.TestCase):
    def test_none_stats_insufficient(self):
        h = healthx.judge_health(None, 3)
        self.assertEqual(h["state"], "insufficient")
        self.assertEqual(h["calls"], 0)
        self.assertIsNotNone(h["reason"])

    def test_missing_calls_key_insufficient(self):
        for st in ({}, {"ok": 1}, ["not-a-dict"], "x"):
            h = healthx.judge_health(st, 3)
            self.assertEqual(h["state"], "insufficient", st)

    def test_zero_calls_no_submitted_insufficient(self):
        # 从未调用过判官：无样本不许报 ok（submitted 为 0 或未知时）。
        for sub in (0, None):
            h = healthx.judge_health(
                {"calls": 0, "ok": 0, "fail": 0, "consecutive_fail": 0, "alert": False}, sub)
            self.assertEqual(h["state"], "insufficient", sub)

    def test_bool_is_not_a_count(self):
        # bool 是 int 子类：calls=True 不许当 1 次调用通过 ok 分支。
        for st in ({"calls": True, "ok": 1, "fail": 0, "consecutive_fail": 0},
                   {"calls": 2, "ok": False, "fail": 0, "consecutive_fail": 0},
                   {"calls": 2, "ok": 0, "fail": True, "consecutive_fail": 0},
                   {"calls": 2, "ok": 0, "fail": 0, "consecutive_fail": False}):
            h = healthx.judge_health(st, 1)
            self.assertEqual(h["state"], "insufficient", st)

    def test_negative_and_non_int_insufficient(self):
        for st in ({"calls": -1}, {"calls": "5"}, {"calls": 1.5},
                   {"calls": 3, "ok": -1}):
            h = healthx.judge_health(st, 1)
            self.assertEqual(h["state"], "insufficient", st)

    def test_bool_submitted_not_counted_but_calls_ok_still_undetermined(self):
        # submitted=True 不许当 1 条提交：calls>0 时 submitted 占位 None，
        # 但 calls>0 本身有样本 => ok（submitted 仅用于零判定判据）。
        # 这里只钉「不放大成 degraded」；计数面 bool 的严格性见上一例。
        h = healthx.judge_health(dict(GOOD), True)
        self.assertIsNone(h["submitted_24h"])
        self.assertEqual(h["state"], "ok")


class LocalJudgeStatsExport(unittest.TestCase):
    def test_stats_has_calls_key_and_matches_status(self):
        st = local_judge.stats()
        for k in ("calls", "ok", "fail", "consecutive_fail", "alert"):
            self.assertIn(k, st)
            self.assertNotIsInstance(st[k], bool) if k != "alert" else None
        cur = local_judge.status()
        self.assertEqual(st["calls"], cur["calls"])
        self.assertEqual(st["ok"], cur["ok"])
        self.assertEqual(st["fail"], cur["fail"])
        self.assertEqual(st["consecutive_fail"], cur["consecutive_fail"])
        self.assertEqual(st["alert"], cur["alert"])
        # 出口能直接喂满 judge_health（calls 键存在即不走 insufficient 缺键分支）
        h = healthx.judge_health(st, 0, mode="enforce")
        self.assertIn(h["state"], ("ok", "insufficient", "degraded"))


if __name__ == "__main__":
    unittest.main()
