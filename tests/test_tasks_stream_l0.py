#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-36 任务状态 SSE L0 闸门（2026-12-13）。

背景：tasks 页原先 `setInterval(pollPageBits, 6000)` 每 6s 打 3 个端点，只为看
「跑着的 run 有没有前进」。改成 SSE：服务端每 2s 读一次库，**指纹变化才推**。

判据（缺一即 T-36 未闭合）：
1. 指纹只随「用户看得见的变化」变（state/success/failed/blocked/round/stop_reason/
   child_run_id）；**时长类字段不得进入指纹** —— 进了就等于每 tick 都推，白换协议；
2. 指纹对行序敏感（列表按 created_at DESC，顺序变了用户看到的就是变了）；
3. 路由声明顺序：`/api/tasks/stream` 必须在 `/api/tasks/{run_id}` **之前**，
   否则会被单段通配吞掉（FastAPI 按声明顺序匹配）；
4. 前端两处都要有这个流：分片源 `06-manager-tasks.js` 与重建产物 `static/hub.js`；
   且轮询兜底必须受 `taskStreamOk` 约束（不能两套并行打请求）。

纪律：纯函数 + 静态接线断言，不连库、不起服务。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import tasks  # noqa: E402


def _row(**kw):
    base = {"run_id": "r1", "desired_state": "running", "round": 1,
            "stop_reason": None, "child_run_id": None,
            "total": 3, "success": 1, "failed": 0, "blocked": 0}
    base.update(kw)
    return base


class TestDigest(unittest.TestCase):
    def test_stable_for_same_rows(self):
        rows = [_row(), _row(run_id="r2", total=2)]
        self.assertEqual(tasks.runs_digest(rows), tasks.runs_digest(list(rows)))

    def test_changes_when_progress_changes(self):
        a = tasks.runs_digest([_row(success=1)])
        b = tasks.runs_digest([_row(success=2)])
        self.assertNotEqual(a, b, "成功数变了必须换指纹，否则前端不会刷新")

    def test_changes_on_state_and_round_and_child(self):
        base = tasks.runs_digest([_row()])
        for kw in ({"desired_state": "failed"}, {"round": 2},
                   {"stop_reason": "max_rounds"}, {"child_run_id": "r9"},
                   {"failed": 1}, {"blocked": 1}, {"total": 4}):
            self.assertNotEqual(base, tasks.runs_digest([_row(**kw)]), kw)

    def test_ignores_duration_like_fields(self):
        # 核心反证：时长每秒都在变，算进指纹就等于每 tick 推一次
        a = tasks.runs_digest([_row(duration_ms=1000, updated_at="t1")])
        b = tasks.runs_digest([_row(duration_ms=9999, updated_at="t2")])
        self.assertEqual(a, b, "指纹含时长字段 ⇒ SSE 退化成服务端代轮询")

    def test_order_matters(self):
        a = tasks.runs_digest([_row(run_id="r1"), _row(run_id="r2")])
        b = tasks.runs_digest([_row(run_id="r2"), _row(run_id="r1")])
        self.assertNotEqual(a, b)

    def test_empty_and_missing_fields_do_not_crash(self):
        self.assertEqual(tasks.runs_digest([]), "")
        self.assertEqual(tasks.runs_digest(None), "")
        tasks.runs_digest([{}])          # 缺键不许抛


class TestWiring(unittest.TestCase):
    def _text(self, rel):
        return (_REPO / rel).read_text(encoding="utf-8")

    def test_route_declared_before_wildcard(self):
        t = self._text("src/tasks.py")
        i_stream = t.index('@router.get("/api/tasks/stream")')
        i_wild = t.index('@router.get("/api/tasks/{run_id}")')
        self.assertLess(i_stream, i_wild,
                        "stream 声明在 {run_id} 之后 ⇒ 会被单段通配吞掉")

    def test_endpoint_is_sse(self):
        t = self._text("src/tasks.py")
        self.assertIn("text/event-stream", t)
        self.assertIn("X-Accel-Buffering", t)
        self.assertIn("runs_digest(", t)

    def test_frontend_source_and_build_use_stream(self):
        for rel in ("static/hub/06-manager-tasks.js", "static/hub.js"):
            t = self._text(rel)
            self.assertIn("new EventSource('/api/tasks/stream')", t, rel)
            self.assertIn("taskStreamOk", t, rel)
            self.assertIn("pollTasksBits()", t, rel)

    def test_polling_is_fallback_only(self):
        t = self._text("static/hub/06-manager-tasks.js")
        # 兜底必须被 taskStreamOk 关掉，否则 SSE 与 6s 轮询并行打请求（比改之前更糟）
        self.assertIn("if (!taskStreamOk) pollTasksBits();", t)


if __name__ == "__main__":
    unittest.main()