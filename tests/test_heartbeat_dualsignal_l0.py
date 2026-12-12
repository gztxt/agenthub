#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：T-10 心跳双信号（CPU ticks + IO 字节）+ 分档 wall-clock 上限。

判据（与工单逐条对应）：
  T10-1 长 IO 样例不误杀 —— ticks 长期不动但 IO 字节在涨 ⇒ 不算挂住；
  T10-2 忙循环样例按 wall-clock 提前终止 —— 分档超时表生效（不放统一 1800）；
  T10-3 双信号判定表 —— 只有「时间超阈 AND 两信号都静默」才判挂住；
         采不到信号（None）时不据此判死（不知道 ≠ 有问题）。

**假时钟**：本文件不 sleep 真等。时间由显式传参模拟，信号由假值对模拟。
测试只碰纯函数（`heartbeat_is_stalled` / `_exec_timeout_s` / `_proc_*`），
不启 runner、不连库、不打网络。

⚠ 本文件不写任何 `os.environ`（Wave-5 的教训：模块顶层 env 副作用导致过
   全量真回归）。若将来需要，必须放 setUp 并在 tearDown 还原。
"""
import os
import pathlib
import sys
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
_SRC = _REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import tasks_runner as r  # noqa: E402


class TestDualSignalDecision(unittest.TestCase):
    """T10-3 判定表：纯函数，与真实进程无关。"""

    def test_both_signals_silent_and_over_threshold_is_stalled(self):
        self.assertTrue(r.heartbeat_is_stalled(
            silent_s=200, stall_s=120, ticks_grew=False, io_grew=False))

    def test_ticks_grew_is_not_stalled(self):
        """忙循环：ticks 涨 ⇒ 有动静，不杀。"""
        self.assertFalse(r.heartbeat_is_stalled(
            silent_s=999, stall_s=120, ticks_grew=True, io_grew=False))

    def test_io_grew_is_not_stalled(self):
        """长 IO：ticks 静默但 IO 涨 ⇒ 不误杀（本单核心）。"""
        self.assertFalse(r.heartbeat_is_stalled(
            silent_s=999, stall_s=120, ticks_grew=False, io_grew=True))

    def test_under_threshold_is_not_stalled_even_if_silent(self):
        self.assertFalse(r.heartbeat_is_stalled(
            silent_s=10, stall_s=120, ticks_grew=False, io_grew=False))

    def test_unknown_signal_does_not_kill(self):
        """采不到信号（None）⇒ **不据此判死**：不知道不等于有问题。

        口径与旧实现一致：旧代码 `if ticks is None: continue` —— 采不到就不判 stall。
        所以 `heartbeat_is_stalled(..., None, None)` 必须返回 False。
        """
        self.assertFalse(r.heartbeat_is_stalled(200, 120, None, None),
                         "两信号均未知 ⇒ 不杀（与旧 ticks=None → continue 同口径）")
        self.assertFalse(r.heartbeat_is_stalled(200, 120, None, False),
                         "IO 明确未涨、ticks 未知 ⇒ 保守不杀")
        self.assertFalse(r.heartbeat_is_stalled(200, 120, False, None))

    def test_boundary_equals_threshold(self):
        """恰好等于阈值 ⇒ 判挂住（silent_s < stall_s 才放过）。"""
        self.assertTrue(r.heartbeat_is_stalled(120, 120, False, False))
        self.assertFalse(r.heartbeat_is_stalled(119.9, 120, False, False))


class TestProcSamplers(unittest.TestCase):
    """采样器对「进程消失/字段异常」必须返回 None，绝不抛。"""

    def test_cpu_ticks_missing_pid_is_none(self):
        self.assertIsNone(r._proc_cpu_ticks(999999999))

    def test_io_bytes_missing_pid_is_none(self):
        self.assertIsNone(r._proc_io_bytes(999999999))

    def test_io_bytes_reads_own_process(self):
        """自身进程必然有 /proc/self/io；读不到（内核限制）则 skip 而非假绿。"""
        v = r._proc_io_bytes(os.getpid())
        if v is None:
            self.skipTest("本机 /proc/<pid>/io 不可读（内核未开 taskstats）")
        self.assertGreaterEqual(v, 0)


class TestTieredWallClock(unittest.TestCase):
    """T10-2 分档 wall-clock：档位超时表生效，不再统一 1800。"""

    def test_tier_floor_applies_without_budget(self):
        """无 max_minutes ⇒ max(档位超时, HARD)；HARD 是下限兜底不是唯一值。"""
        with mock.patch.object(r, "_timeout_s_for", return_value=300):
            got = r._exec_timeout_s("t1", None)
        self.assertEqual(got, max(300, r._tiers.TASK_HARD_TIMEOUT_S))

    def test_explicit_budget_tightens(self):
        """显式 max_minutes ⇒ 收紧到它（尊重计划预算），与档位取 min。"""
        with mock.patch.object(r, "_timeout_s_for", return_value=900):
            self.assertEqual(r._exec_timeout_s("t3", 2), 120)

    def test_budget_larger_than_tier_stays_at_tier(self):
        with mock.patch.object(r, "_timeout_s_for", return_value=300):
            self.assertEqual(r._exec_timeout_s("t1", 60), 300)

    def test_tier_order_comes_from_tiercfg(self):
        """分档取值以 tiercfg 为准：不同档位给出不同时长（t1<t2<t3）。"""
        import tiercfg
        t1 = tiercfg.timeout_for_tier("t1")
        t3 = tiercfg.timeout_for_tier("t3")
        self.assertGreater(t1, 0)
        self.assertGreater(t3, 0)
        self.assertLess(t1, t3, "档位表必须按难度递增，否则分档等于没分")


class TestNoRealSleep(unittest.TestCase):
    """本文件是 L0 纯函数测试：断言不含 sleep（防将来有人用真等待充数）。"""

    def test_source_has_no_real_sleep(self):
        """防将来有人拿真等待凑。用 AST 查实际调用（不是字符串匹配，避免自匹配）。"""
        import ast
        tree = ast.parse(pathlib.Path(__file__).read_text(encoding="utf-8"))
        bad = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = ""
            if isinstance(fn, ast.Attribute):
                name = fn.attr
                base = fn.value
                if isinstance(base, ast.Name) and base.id in ("time", "asyncio"):
                    name = "%s.%s" % (base.id, name)
            elif isinstance(fn, ast.Name):
                name = fn.id
            if name in ("time.sleep", "asyncio.sleep", "sleep"):
                bad.append(name)
        self.assertEqual(bad, [], "L0 心跳测试不许真 sleep：%s" % bad)


if __name__ == "__main__":
    unittest.main()
