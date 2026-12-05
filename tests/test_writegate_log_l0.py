#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""写闸门干跑日志降噪的 L0 闸门（2026-12-05）。

## 为什么需要（实测依据）

hub 24h 产出 **2.52MB** 日志，其中 **99.5%** 是 `[writegate][dryrun]`：一行一请求，
连 `GET /health`（哨兵 5s + 前端 15s + 局域网探针 ⇒ 10 分钟 172 次）都打一行。
而所有会话 scopes=NULL ⇒ 每行结论都是同一个 `legacy`。真故障（Traceback / 401 /
5xx）被这些噪声淹掉（近 1h 2463 行里 2451 行是它）。

## 这条闸门守什么（三个方向都必须成立）

1. **降噪不能把证据一起降掉**：`would_deny` / `unscoped` / `error` / `would_allow`
   是切 enforce 时唯一的取证来源，**任何 mode 下都必须逐条出**，带 `[interesting]`。
   红向：把它们也归进 legacy 分支 ⇒ 切 enforce 前夜没有任何异议样本。
2. **降噪不能改成「不判定」**：判定仍照跑（准入不变），只是输出方式变了。
   红向：把 dryrun_verdict 调用一起删掉 ⇒ 门槛更省，但观测面消失。
3. **写请求仍逐条**：写端点一天只有几十条，噪声的 99.5% 是 GET。所以「只关 GET」
   就够，**不该**再引入按窗口聚合那种模块级状态（实测它会跨用例吞行、把既有闸门
   变红 —— 用复杂度换零收益）。
"""
from __future__ import annotations

import io
import os
import pathlib
import sys
import unittest
from contextlib import redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import writeauth   # noqa: E402


def _emit(*args) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        writeauth._dry_log(*args)
    return buf.getvalue()


class TestDryrunNoiseBreakdown(unittest.TestCase):
    def setUp(self):
        self._mode = writeauth.DRYRUN_LOG_MODE
        self.addCleanup(self._restore)

    def _restore(self):
        writeauth.DRYRUN_LOG_MODE = self._mode

    def test_get_legacy_is_silent_in_writes_mode(self):
        writeauth.DRYRUN_LOG_MODE = "writes"
        self.assertEqual(_emit("legacy", None, "GET", "/health", "非写方法"), "",
                         "GET 的 legacy 干跑仍逐条打 ⇒ /health 每秒一次会把它刷满")

    def test_write_legacy_still_prints(self):
        """写方法必须逐条打：它们一天只有几十条，且都是切 enforce 的直接样本。"""
        writeauth.DRYRUN_LOG_MODE = "writes"
        out = _emit("legacy", "task.write", "POST", "/api/tasks", "登录放行")
        self.assertIn("[writegate][dryrun] legacy", out)
        self.assertNotIn("[interesting]", out, "legacy 不该被标成 interesting")

    def test_interesting_tags_always_print(self):
        writeauth.DRYRUN_LOG_MODE = "writes"
        for tag in ("would_deny", "error"):
            out = _emit(tag, "task.write", "GET", "/api/x", "why")
            self.assertIn("[interesting]", out,
                          "%s 被降噪吞掉了 ⇒ 切 enforce 前没有任何证据" % tag)
            self.assertIn(tag, out)

    def test_get_unscoped_is_structural_noise_not_evidence(self):
        """GET 的 `unscoped` 是**结构事实**（scope 只登记写端点），不是信号。

        实测反证（2026-12-05 首版）：把它当 interesting ⇒ 10 分钟仍刷 169 行，
        全是 /health、/api/term/activity 这类只读端点。写方法 0 条。
        """
        writeauth.DRYRUN_LOG_MODE = "writes"
        self.assertEqual(_emit("unscoped", None, "GET", "/health", "端点无 scope 声明"), "",
                         "GET 的 unscoped 又被打成 interesting ⇒ 降噪等于没做")

    def test_write_unscoped_is_a_real_gap_and_prints(self):
        """写端点的 unscoped 是**真缺口**（写路由却没声明 scope），必须出证据。"""
        writeauth.DRYRUN_LOG_MODE = "writes"
        out = _emit("unscoped", None, "POST", "/api/new-write", "端点无 scope 声明")
        self.assertIn("[interesting]", out)

    def test_would_allow_follows_mode(self):
        """would_allow 是「已持 scope、会放行」的正常态，不属于 interesting。

        写方法仍按 writes 口径逐条（它们一天只有几条，是 enforce 的对照样本）；
        只读方法则静默。
        """
        writeauth.DRYRUN_LOG_MODE = "writes"
        out_w = _emit("would_allow", "task.write", "POST", "/api/tasks", "已持 scope")
        self.assertIn("[writegate][dryrun] would_allow", out_w)
        self.assertNotIn("[interesting]", out_w, "would_allow 被误标成 interesting")
        self.assertEqual(_emit("would_allow", "task.write", "GET", "/api/x", "已持 scope"), "",
                         "只读的 would_allow 仍在打 ⇒ 又回到逐请求刷屏")

    def test_off_mode_is_total_silence(self):
        writeauth.DRYRUN_LOG_MODE = "off"
        self.assertEqual(_emit("would_deny", "x", "POST", "/api/y", "why"), "")
        self.assertEqual(_emit("legacy", None, "GET", "/health", "why"), "")

    def test_all_mode_equals_previous_behaviour(self):
        """逃生口：mode=all 必须等值于改前（含 GET 的 legacy 也逐条）。"""
        writeauth.DRYRUN_LOG_MODE = "all"
        out = _emit("legacy", None, "GET", "/health", "非写方法")
        self.assertIn("[writegate][dryrun] legacy", out)
        self.assertNotIn("[interesting]", out)


class TestJudgementStillRuns(unittest.TestCase):
    def test_dryrun_verdict_still_called_in_gate(self):
        """降噪只动输出，判定必须还在（红向：删掉调用更省，但观测面没了）。"""
        src = (ROOT / "src" / "writeauth.py").read_text(encoding="utf-8")
        self.assertIn("authz.dryrun_verdict(", src)
        self.assertIn("_dry_log(", src)

    def test_no_aggregator_state(self):
        """不许引入按窗口聚合的模块级状态：那是用复杂度换零收益（见文件头 3）。"""
        src = (ROOT / "src" / "writeauth.py").read_text(encoding="utf-8")
        self.assertNotIn("DRYRUN_SUMMARY_SEC", src,
                         "聚合器回来了 ⇒ 写请求本就没几条，却要承担跨用例吞行的代价")


class TestDefaultIsConservative(unittest.TestCase):
    def test_default_mode_is_writes(self):
        src = (ROOT / "src" / "writeauth.py").read_text(encoding="utf-8")
        self.assertIn('os.getenv("HUB_WRITEGATE_DRYRUN_LOG", "writes")', src,
                      "默认被改成 off ⇒ 观测面静默消失，比噪声更贵")


if __name__ == "__main__":
    unittest.main()
