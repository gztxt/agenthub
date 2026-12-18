"""回归测：资源页「采集」与「结束」必须共用唯一进程匹配真源（P0-4 + v0.13.253）。

真问题（实弹复核，不是代理臆测）：`src/resources.py` 里同一段 /proc 匹配逻辑出现了**两份**：
  · 采集侧 `_collect_agent_resources()` 有 MainThread 的 cmdline 佐证
    （comm=MainThread 太通用 ⇒ 要求 cmdline 里确实有 .ccr / claude-code-router 才算命中）；
  · kill 侧 `kill_resource()` **没有**这层佐证，直接 `pat.search(comm)` 就收进 target_pids。
两份口径不一致 ⇒ 同一个进程在「列资源」时被正确排除，用户在「点结束」时却把它杀了。
本机实测受害面含 WorkBuddy 桌面端等 comm=MainThread 的 Electron 应用 ——
**误杀真实应用**，这是本仓所有写端点里后果最重的一条。

v0.13.253：两边收口到 `_proc_matches()` / `_match_procs()` 单一真源；本测锁死：
  ① MainThread 必须有 cmdline 佐证；
  ② 采集侧与 kill 侧都调用同一个 `_match_procs()`；
  ③ `_parse_proc_stat` 正确解析 ppid/threads/starttime/rss（PID 复用防护与进程树的地基）。
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("TERM_TOKEN", "unit-test-token-not-production")

import resources  # noqa: E402


class TestKillAndCollectAgreeOnMainThread(unittest.TestCase):

    def test_workbuddy_is_not_matched_by_mainthread(self):
        """误杀防线：WorkBuddy 不得因为 comm=MainThread 被收进 kill 目标。"""
        self.assertFalse(
            resources._proc_matches("MainThread", "MainThread",
                                    "/opt/apps/WorkBuddy/codebuddy --no-sandbox"),
            "WorkBuddy 被 MainThread 模式命中 ⇒ 资源页会误杀真实应用")

    def test_ccr_mainthread_is_matched(self):
        """正例：真有 ccr 的 MainThread 仍必须命中（别把修复做成「一律不杀」）。"""
        self.assertTrue(
            resources._proc_matches("MainThread", "MainThread",
                                    "/home/gztxt/.ccr/desktop/ccr --no-sandbox"))

    def test_normal_pattern_still_matches(self):
        """普通模式不受 MainThread 特判影响。"""
        self.assertTrue(
            resources._proc_matches("node", "node",
                                    "/usr/bin/node /home/gztxt/.npm-global/bin/claude"))

    def test_match_procs_uses_single_predicate(self):
        procs = [
            {"pid": 1, "comm": "MainThread",
             "cmdline": "/home/gztxt/.ccr/desktop/ccr --no-sandbox"},
            {"pid": 2, "comm": "MainThread",
             "cmdline": "/opt/apps/WorkBuddy/codebuddy --no-sandbox"},
            {"pid": 3, "comm": "node", "cmdline": "/usr/bin/node /bin/claude"},
        ]
        got = [p["pid"] for p in resources._match_procs(procs, ["MainThread", "node"])]
        self.assertEqual(got, [1, 3])

    def test_collect_and_kill_share_one_matcher(self):
        """单一真源：MainThread 分支只许有一处；两侧都走 _match_procs。"""
        src = Path(resources.__file__).read_text(encoding="utf-8")
        self.assertEqual(src.count('rx == "MainThread"'), 1,
                         "MainThread 佐证只能有一份（出现两份就说明口径会再次分叉）")
        self.assertEqual(src.count("def _proc_matches("), 1)
        collect = src.split("async def _collect_agent_resources(", 1)[1].split(
            "\n@router.get(\"/api/resources\")", 1)[0]
        kill = src.split("async def kill_resource(", 1)[1]
        self.assertIn("_match_procs(", collect, "采集侧未调用单一匹配入口")
        self.assertIn("_match_procs(", kill, "kill 侧未调用单一匹配入口")


class TestProcStatParsing(unittest.TestCase):
    def test_parse_ppid_threads_starttime(self):
        # 字段顺序按 proc(5)：3=state 4=ppid 14=utime 15=stime 20=num_threads 22=starttime 24=rss
        line = ("1234 (MainThread) S 1000 1234 1234 0 -1 4194304 1 2 3 4 10 20 "
                "0 0 20 0 7 0 555555 123456789 5000")
        d = resources._parse_proc_stat(1234, line)
        self.assertIsNotNone(d)
        self.assertEqual(d["state"], "S")
        self.assertEqual(d["ppid"], 1000)
        self.assertEqual(d["utime"], 10)
        self.assertEqual(d["stime"], 20)
        self.assertEqual(d["threads"], 7)
        self.assertEqual(d["starttime"], 555555)
        self.assertEqual(d["rss_pages"], 5000)

    def test_comm_with_spaces_and_parens(self):
        line = ("4321 (my (weird) proc) R 1 2 3 0 -1 4194304 0 0 0 0 1 2 "
                "0 0 20 0 1 0 99 0 10")
        d = resources._parse_proc_stat(4321, line)
        self.assertIsNotNone(d)
        self.assertEqual(d["ppid"], 1)
        self.assertEqual(d["starttime"], 99)
        self.assertEqual(d["rss_pages"], 10)

    def test_missing_proc_returns_none_safely(self):
        self.assertIsNone(resources._parse_proc_stat(1, ""))
        self.assertIsNone(resources._parse_proc_stat(1, "garbage"))
        self.assertIsNone(resources._pid_start_ticks(2 ** 31 - 1))


if __name__ == "__main__":
    unittest.main()
