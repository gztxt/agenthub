# -*- coding: utf-8 -*-
"""modelcalls 模型调用计量的 L0 测试（空 HOME、不连网、**不碰生产账本**）。

两组口径分别钉住：
  A. `record()` / `model_call_logs` —— agenthub 自身 manager LLM 调用的
     append-only 明细（成功/失败两态、token 缺失补 0 不丢行、未知场景落 other）。
  B. `overview()` / `recent()` —— 设置页「模型计量」的**全 agent 用量**报表，
     数据源是 magpie 用量账本（`magpie_client.usage_rows()` → `magpie usage --csv`），
     经 `magpie_usage` 纯聚合。B 组用 mock 提供 CSV 形态行，不启动 magpie 子进程。
     钉住：按模型/来源聚合、时间窗、fail-closed 带 note 不静默 0、按天明细。

2026-12-17 改判：CCR 已退役（账本停在 2026-11-17），全量计量改读 magpie 账本。
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import db  # noqa: E402
import magpie_client  # noqa: E402
import magpie_usage  # noqa: E402
import modelcalls  # noqa: E402


def _fresh_db():
    fd, p = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(Path(p))
    modelcalls.ensure_schema()


def _ts(age_hours):
    return datetime.now(timezone.utc) - timedelta(hours=age_hours)


def _row(model, agent, tin=0, tout=0, ms=0, age_h=0.0, status="200",
         cost=0.01, credits=0.0, cost_missing=False):
    t = _ts(age_h)
    return {
        "time": t.isoformat(),
        "_t": t.timestamp(),
        "agent": agent,
        "requested_model": model,
        "provider": model.split("/", 1)[0] if "/" in model else "",
        "model": model.split("/", 1)[-1],
        "served_model": model.split("/", 1)[-1],
        "input_tokens": float(tin),
        "output_tokens": float(tout),
        "cache_read_tokens": 0.0,
        "cache_write_tokens": 0.0,
        "cost_usd": 0.0 if cost_missing else float(cost),
        "credits": float(credits),
        "duration_ms": float(ms),
        "ttft_ms": 0.0,
        "status": str(status),
        "error": "false",
        "error_message": "",
        "_cost_missing": bool(cost_missing),
    }


class ModelCallsL0(unittest.TestCase):
    def _patch_rows(self, rows, why=""):
        return mock.patch.object(magpie_client, "usage_rows",
                                 lambda days=7, ttl=None, home=None: (rows, why))

    # ── A 组：agenthub 自身 LLM 调用明细（record / model_call_logs）──

    def test_01_record_success_with_tokens(self):
        _fresh_db()
        modelcalls.record("alibaba/qwen3.8-flash", {"input_tokens": 100, "output_tokens": 50},
                          scene="manager", duration_ms=844, request_id="r1")
        rows = db.query("SELECT model, provider, scene, status, input_tokens, output_tokens,"
                        " total_tokens, duration_ms FROM model_call_logs")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["model"], "alibaba/qwen3.8-flash")
        self.assertEqual(r["provider"], "alibaba")
        self.assertEqual(r["scene"], "manager")
        self.assertEqual(r["status"], "success")
        self.assertEqual(r["input_tokens"], 100)
        self.assertEqual(r["output_tokens"], 50)
        self.assertEqual(r["total_tokens"], 150)
        self.assertEqual(r["duration_ms"], 844)

    def test_02_record_error_keeps_row_zero_tokens(self):
        _fresh_db()
        modelcalls.record("openrouter/free", {}, scene="memory",
                          status="error", error="429 rate limit")
        rows = db.query("SELECT status, total_tokens, error FROM model_call_logs")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "error")
        self.assertEqual(rows[0]["total_tokens"], 0)
        self.assertEqual(rows[0]["error"], "429 rate limit")

    def test_03_unknown_scene_falls_to_other(self):
        _fresh_db()
        modelcalls.record("x/y", {}, scene="bogus-scene")
        rows = db.query("SELECT scene FROM model_call_logs")
        self.assertEqual(rows[0]["scene"], "other")

    def test_04_record_noop_when_db_closed(self):
        import db as _dbmod
        saved = _dbmod._conn
        _dbmod._conn = None
        try:
            modelcalls.ensure_schema()
            modelcalls.record("x/y", {})
            with self._patch_rows([]):
                modelcalls.overview(7)
        finally:
            _dbmod._conn = saved

    def test_05_provider_split(self):
        self.assertEqual(modelcalls._split_provider("alibaba/qwen3.8"), "alibaba")
        self.assertEqual(modelcalls._split_provider("nvidia/nemotron"), "nvidia")
        self.assertEqual(modelcalls._split_provider("no-slash-model"), "")
        self.assertEqual(modelcalls._split_provider(""), "")

    def test_06_build_router_returns_two_read_endpoints(self):
        r = modelcalls.build_router()
        paths = {getattr(x, "path", "") for x in r.routes}
        self.assertIn("/api/monitor/model-calls/overview", paths)
        self.assertIn("/api/monitor/model-calls", paths)

    # ── B 组：全 agent 用量报表（overview / magpie usage）──

    def test_07_overview_reads_magpie_ledger_not_local_table(self):
        _fresh_db()
        modelcalls.record("local/only", {"input_tokens": 1, "output_tokens": 1})
        rows = [
            _row("alibaba/qwen3.8-flash", "Profile: Claude Code", 100, 50, 800, 1),
            _row("alibaba/qwen3.8-flash", "pi", 200, 100, 1200, 1),
            _row("deepseek-v4.1-flash", "Local Gateway", 10, 5, 300, 1),
        ]
        with self._patch_rows(rows):
            ov = modelcalls.overview(7)
        self.assertEqual(ov["total_calls"], 3)
        self.assertEqual(ov["total_tokens"], 465)
        self.assertEqual(ov["source"], "magpie_usage")
        self.assertEqual(ov["by_scene"],
                         {"Profile: Claude Code": 1, "pi": 1, "Local Gateway": 1})
        m = next(x for x in ov["by_model"] if x["model"] == "alibaba/qwen3.8-flash")
        self.assertEqual(m["calls"], 2)
        self.assertEqual(m["total_tokens"], 450)
        self.assertEqual(m["provider"], "alibaba")
        self.assertGreater(m["avg_ms"], 0)
        self.assertNotIn("note", ov)

    def test_08_overview_window_excludes_old_rows(self):
        rows = [
            _row("m/recent", "pi", 10, 5, 100, 1),
            _row("m/old", "codex", 999, 999, 100, 40 * 24),
        ]
        with self._patch_rows(rows):
            self.assertEqual(modelcalls.overview(7)["total_calls"], 1)
            self.assertEqual(modelcalls.overview(30)["total_calls"], 1)
            self.assertEqual(modelcalls.overview(90)["total_calls"], 2)

    def test_09_overview_empty_ledger_returns_zero_without_note(self):
        with self._patch_rows([]):
            ov = modelcalls.overview(7)
        self.assertEqual(ov["total_calls"], 0)
        self.assertEqual(ov["total_tokens"], 0)
        self.assertEqual(ov["by_model"], [])
        self.assertNotIn("note", ov)
        self.assertTrue(ov["rows_ok"])

    def test_10_overview_fail_closed_when_ledger_missing(self):
        with self._patch_rows(None, "magpie 不可达"):
            ov = modelcalls.overview(7)
        self.assertEqual(ov["total_calls"], 0)
        self.assertIn("note", ov)
        self.assertIn("magpie 用量账本不可用", ov["note"])
        self.assertFalse(ov["rows_ok"])
        self.assertIsNotNone(ov["rows_note"])

    def test_11_group_summary_and_null_cost(self):
        rows = [
            _row("m/x", "pi", 10, 5, 1500, 1, cost=0.01, cost_missing=True),
            _row("m/x", "pi", 20, 5, 500, 1, cost=0.5),
        ]
        d = magpie_usage.group_summary(rows, ("client", "model"))
        self.assertTrue(d["ok"])
        self.assertEqual(d["total"]["requests"], 2)
        self.assertEqual(d["total"]["null_cost"], 1)
        self.assertEqual(d["total"]["cost_usd"], 0.5)
        self.assertEqual(d["rows"][0]["avg_ms"], 1000.0)

    def test_12_recent_maps_client_to_scene(self):
        rows = [_row("m/x", "Profile: Codex", 10, 5, 900, 1)]
        d = magpie_usage.recent(rows, limit=10)
        self.assertEqual(d["count"], 1)
        self.assertEqual(d["rows"][0]["scene"], "Profile: Codex")
        self.assertEqual(d["rows"][0]["status"], "success")
        err = _row("m/x", "pi", 0, 0, 20, 1, status="429")
        err["error"] = "true"
        d2 = magpie_usage.recent([err], limit=10)
        self.assertEqual(d2["rows"][0]["status"], "error")
        self.assertEqual(d2["rows"][0]["raw_status"], "429")

    # ── C 组：overview 增 rows（按天 × agent × 模型的可排序明细）──

    def test_13_overview_rows_are_daily_x_client_x_model(self):
        rows = [
            _row("m/x", "pi", 10, 5, 1000, 1),
            _row("m/x", "pi", 20, 5, 3000, 1),
            _row("m/x", "codex", 30, 5, 500, 1),
            _row("m/y", "pi", 40, 5, 700, 48),
        ]
        with self._patch_rows(rows):
            ov = modelcalls.overview(7)
        self.assertTrue(ov["rows_ok"])
        self.assertIsNone(ov["rows_note"])
        rows_out = ov["rows"]
        self.assertEqual(len(rows_out), 3)
        self.assertEqual(len({r["date"] for r in rows_out}), 2, "跨日必须拆成不同行")
        r = next(x for x in rows_out if x["client"] == "pi" and x["model"] == "m/x")
        self.assertEqual(r["requests"], 2)
        self.assertEqual(r["total_tokens"], 40)
        self.assertEqual(r["avg_ms"], 2000)
        self.assertEqual(r["total_ms"], 4000)
        self.assertEqual(ov["total_calls"], 4)
        self.assertEqual(ov["total_tokens"], 10 + 5 + 20 + 5 + 30 + 5 + 40 + 5)
        self.assertEqual(len(ov["by_model"]), 2)
        self.assertEqual(ov["source"], "magpie_usage")

    def test_14_overview_fail_closed_exposes_rows_state(self):
        with self._patch_rows(None, "magpie 不可达"):
            ov = modelcalls.overview(7)
        self.assertIn("note", ov)
        self.assertEqual(ov["rows"], [])
        self.assertFalse(ov["rows_ok"])
        self.assertIsNotNone(ov["rows_note"])

    # ── D 组：Agent 归因（magpie agent 列 / 历史 CCR client）──

    def test_15_agent_of_maps_known_clients_only(self):
        self.assertEqual(modelcalls.agent_of("Profile: Claude Code"), ("claude", "Claude Code"))
        self.assertEqual(modelcalls.agent_of("pi"), ("pi", "Pi Agent"))
        self.assertEqual(modelcalls.agent_of("Profile: Codex"), ("codex", "Codex CLI"))
        self.assertEqual(modelcalls.agent_of("Profile: Grok CLI"), ("grok", "Grok CLI"))
        self.assertEqual(modelcalls.agent_of("aoto"), (None, None))
        self.assertEqual(modelcalls.agent_of("Local Gateway (rotated 10-18)"), (None, None))
        self.assertEqual(modelcalls.agent_of(""), (None, None))

    def test_16_overview_rows_carry_agent_and_raw_client(self):
        _fresh_db()
        rows = [
            _row("m/x", "Profile: Claude Code", 10, 5, 100, 1),
            _row("m/x", "aoto", 20, 5, 200, 1),
        ]
        with self._patch_rows(rows):
            ov = modelcalls.overview(7)
        self.assertTrue(ov["rows_ok"])
        r_claude = next(r for r in ov["rows"] if r["client"] == "Profile: Claude Code")
        self.assertEqual(r_claude["agent_id"], "claude")
        self.assertEqual(r_claude["agent_name"], "Claude Code")
        self.assertTrue(r_claude["agent_known"])
        self.assertEqual(r_claude["client_raw"], "Profile: Claude Code")
        r_shared = next(r for r in ov["rows"] if r["client"] == "aoto")
        self.assertIsNone(r_shared["agent_id"])
        self.assertEqual(r_shared["agent_name"], "未归属")
        self.assertFalse(r_shared["agent_known"])
        self.assertEqual(r_shared["client_raw"], "aoto")
        self.assertEqual(ov["by_agent"].get("Claude Code"), 1)
        self.assertEqual(ov["by_agent"].get("未归属"), 1)


if __name__ == "__main__":
    unittest.main()
