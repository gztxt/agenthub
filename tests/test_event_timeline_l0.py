#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T6-02 完整执行轨迹时间线（event_model.sync_trace/timeline + GET /api/events/timeline）。

验收口径（任务书 T6-02）：**给定 trace_id 返回完整事件序列**。

守的不变量：
1. 只读 `unified_events` 就能按 (timestamp, seq) 升序返回该 trace 的完整事件序列，
   源表清空后依然可还原（统一事件表才是时间线查询面）。
2. `sync_trace(trace_id)` 只定向回填该 trace 的源表行（profile_events / task_attempts /
   tasks / telemetry_events / asset_audit 五源），幂等，不碰别的 trace；
   缺表/坏 trace 按 0 计不抛。
3. 路由 `GET /api/events/timeline`：默认 sync=1 自动定向回填；sync=0 纯只读；
   缺/空 trace_id 与越界参数 422；未知 trace 如实返回 count=0/complete=true/events=[]；
   limit 截断标 complete=false；回填异常只记 sync_error，不把只读查询打成 500。
4. 读权限表声明：("event_api", "GET", "/api/events/timeline") → system.admin。

零宿主依赖：tmp 库、TestClient 仅内存 ASGI、不起服务、不 import src.main。**不允许 SKIP**。
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tests"))

os.environ.setdefault("HUB_TEST_MODE", "1")

import authfix  # noqa: E402
import db  # noqa: E402
import writeauth  # noqa: E402

authfix.install()

import authz          # noqa: E402
import event_api      # noqa: E402
import event_model    # noqa: E402
import tasks          # noqa: E402

_EXPECTED_FIELDS = (
    "event_id", "trace_id", "project_id", "run_id", "task_id", "attempt_id",
    "agent_id", "event_type", "timestamp", "duration", "status", "cost", "detail",
)

_EXPECTED_TYPES = [
    "task_exec.schedule",
    "task_attempt.started",
    "task_attempt.finished",
    "task_exec.retry",
    "telemetry.session_usage",
    "audit.memory_l1.create",
    "task_exec.success",
    "task.finished",
]


class _TimelineCase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0tl-"))
        os.environ["DATA_DIR"] = str(self.tmp)
        os.environ["TERM_TOKEN"] = "unit-token"
        os.environ.pop("HUB_ASK_PREFIXES", None)
        os.environ.pop("HUB_ASK_HIGH_RISK", None)
        self._prev_conn = db._conn
        db.init_db(self.tmp / "hub.db")
        tasks.ensure_schema()
        self.addCleanup(self._restore)

    def _restore(self):
        try:
            if db._conn is not None and db._conn is not self._prev_conn:
                db._conn.close()
        finally:
            db._conn = self._prev_conn
            os.environ.clear()
            os.environ.update(self._env)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.middleware("http")(writeauth.write_gate)
        app.include_router(event_api.router)
        return TestClient(app)

    def _seed_trace(self, tr):
        """直接写五张源表（绕开实时桥接），模拟存量库里的历史链路。"""
        chain = [
            ("task_exec", "claude", "schedule", 0, {"task": "t1"}),
            ("task_exec", "claude", "retry", 5, {"task": "t1", "attempt": 1}),
            ("task_exec", "claude", "success", 900, {"task": "t1", "cost": 0.04}),
        ]
        stamps = ("2026-12-20T01:00:00.100+00:00",
                  "2026-12-20T01:00:02.100+00:00",
                  "2026-12-20T01:00:04+00:00")
        for i, (src, subj, st, dur, detail) in enumerate(chain):
            db.execute(
                "INSERT INTO profile_events(source,subject,trace_id,status,duration_ms,"
                "detail,created_at) VALUES(?,?,?,?,?,?,?)",
                (src, subj, tr, st, dur, json.dumps(detail), stamps[i]))
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,status,"
            "started_at,finished_at,duration_ms,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (tr, "t1", tr, "g", "p", "claude", "success",
             "2026-12-20T01:00:01+00:00", "2026-12-20T01:00:04.500+00:00", 3500,
             "2026-12-20T01:00:00+00:00", "2026-12-20T01:00:04.500+00:00"))
        db.execute(
            "INSERT INTO task_attempts(attempt_id,run_id,task_id,agent_id,model,"
            "started_at,finished_at,status,tokens,cost) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (tr + ":t1:1", tr, "t1", "claude", "m",
             "2026-12-20T01:00:01+00:00", "2026-12-20T01:00:02+00:00",
             "success", 120, 0.04))
        db.execute(
            "INSERT INTO telemetry_events(source,session_id,event,cwd,payload,usage_scope,"
            "trace_id,duration_ms,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("claude", "s1-" + tr, "session_usage", "/w",
             json.dumps({"project_id": "p1"}), "local", tr, 10, "ok",
             "2026-12-20T01:00:02.500+00:00"))
        db.execute(
            "INSERT INTO asset_audit(asset_type,asset_slug,action,actor,detail,created_at,"
            "verdict,severity,confidence,trace_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("memory_l1", "m1", "create", "agent:claude", "{}",
             "2026-12-20T01:00:03+00:00", "confirmed", "info", 1.0, tr))

    # ── sync_trace / timeline ──────────────────────────────────────────

    def test_sync_trace_backfills_only_that_trace(self):
        self._seed_trace("tr-a")
        self._seed_trace("tr-b")
        self.assertEqual(event_model.timeline("tr-a")["count"], 0)
        got = event_model.sync_trace("tr-a")
        self.assertEqual(got, {"profile": 3, "attempts": 2, "tasks": 1,
                               "telemetry": 1, "audit": 1})
        tl = event_model.timeline("tr-a")
        self.assertEqual(tl["count"], 8)
        self.assertTrue(tl["complete"])
        self.assertEqual([e["event_type"] for e in tl["events"]], _EXPECTED_TYPES)
        self.assertEqual(event_model.timeline("tr-b")["count"], 0,
                         "定向回填不得碰别的 trace")
        stamps = [e["timestamp"] for e in tl["events"]]
        self.assertEqual(stamps, sorted(stamps))
        for e in tl["events"]:
            self.assertEqual(set(e.keys()), set(_EXPECTED_FIELDS))
            self.assertEqual(e["trace_id"], "tr-a")

    def test_sync_trace_idempotent(self):
        self._seed_trace("tr-a")
        first = event_model.sync_trace("tr-a")
        self.assertEqual(sum(first.values()), 8)
        total = len(event_model.query(trace_id="tr-a"))
        second = event_model.sync_trace("tr-a")
        self.assertEqual(second, {"profile": 0, "attempts": 0, "tasks": 0,
                                  "telemetry": 0, "audit": 0})
        self.assertEqual(len(event_model.query(trace_id="tr-a")), total)

    def test_sync_trace_rejects_empty_and_bad_ids(self):
        self.assertEqual(event_model.sync_trace(""), {})
        self.assertEqual(event_model.sync_trace(None), {})

    def test_sync_trace_tolerates_missing_source_tables(self):
        self._seed_trace("tr-a")
        db.execute("DROP TABLE telemetry_events")
        db.execute("DROP TABLE asset_audit")
        got = event_model.sync_trace("tr-a")
        self.assertEqual(got["telemetry"], 0)
        self.assertEqual(got["audit"], 0)
        self.assertEqual(got["profile"], 3)
        self.assertEqual(event_model.timeline("tr-a")["count"], 6)

    def test_timeline_survives_source_cleanup(self):
        self._seed_trace("tr-a")
        event_model.sync_trace("tr-a")
        for tbl in ("profile_events", "task_attempts", "tasks",
                    "telemetry_events", "asset_audit"):
            db.execute("DELETE FROM %s" % tbl)
        tl = event_model.timeline("tr-a")
        self.assertEqual([e["event_type"] for e in tl["events"]], _EXPECTED_TYPES)

    def test_timeline_summary_fields(self):
        self._seed_trace("tr-a")
        event_model.sync_trace("tr-a")
        tl = event_model.timeline("tr-a")
        self.assertEqual(tl["schema"], event_model.SCHEMA_VERSION)
        self.assertEqual(tl["started_at"], "2026-12-20T01:00:00.100+00:00")
        self.assertEqual(tl["ended_at"], "2026-12-20T01:00:04.500+00:00")
        self.assertEqual(tl["span_ms"], 4400)
        self.assertEqual(tl["by_type"], {t: 1 for t in _EXPECTED_TYPES})
        empty = event_model.timeline("no-such-trace")
        self.assertEqual(empty["count"], 0)
        self.assertIsNone(empty["started_at"])
        self.assertIsNone(empty["span_ms"])
        self.assertEqual(empty["by_type"], {})
        self.assertEqual(empty["events"], [])
        self.assertTrue(empty["complete"])

    # ── 路由 GET /api/events/timeline ──────────────────────────────────

    def test_route_returns_full_sequence(self):
        self._seed_trace("tr-a")
        c = self._client()
        r = c.get("/api/events/timeline?trace_id=tr-a")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["trace_id"], "tr-a")
        self.assertEqual(body["count"], 8)
        self.assertTrue(body["complete"])
        self.assertEqual(body["source"], "unified_events")
        self.assertEqual(body["synced"], {"profile": 3, "attempts": 2, "tasks": 1,
                                          "telemetry": 1, "audit": 1})
        self.assertIsNone(body["sync_error"])
        self.assertEqual([e["event_type"] for e in body["events"]], _EXPECTED_TYPES)
        self.assertEqual(body["span_ms"], 4400)

    def test_route_sync_zero_is_pure_read(self):
        self._seed_trace("tr-a")
        c = self._client()
        r = c.get("/api/events/timeline?trace_id=tr-a&sync=0")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["count"], 0)
        self.assertIsNone(body["synced"])
        self.assertEqual(event_model.query(trace_id="tr-a"), [],
                         "sync=0 不得回填/写 unified_events")
        r2 = c.get("/api/events/timeline?trace_id=tr-a&sync=1")
        self.assertEqual(r2.json()["count"], 8)

    def test_route_validation(self):
        c = self._client()
        self.assertEqual(c.get("/api/events/timeline").status_code, 422)
        self.assertEqual(c.get("/api/events/timeline?trace_id=").status_code, 422)
        self.assertEqual(c.get("/api/events/timeline?trace_id=x&limit=0").status_code, 422)
        self.assertEqual(c.get("/api/events/timeline?trace_id=x&sync=2").status_code, 422)

    def test_route_unknown_trace_empty(self):
        c = self._client()
        r = c.get("/api/events/timeline?trace_id=no-such-trace")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["count"], 0)
        self.assertTrue(body["complete"])
        self.assertEqual(body["events"], [])
        self.assertEqual(body["synced"], {"profile": 0, "attempts": 0, "tasks": 0,
                                          "telemetry": 0, "audit": 0})

    def test_route_limit_truncates_and_marks_incomplete(self):
        self._seed_trace("tr-a")
        c = self._client()
        r = c.get("/api/events/timeline?trace_id=tr-a&limit=3")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["count"], 3)
        self.assertFalse(body["complete"])
        self.assertEqual([e["event_type"] for e in body["events"]],
                         _EXPECTED_TYPES[:3])

    def test_route_sync_failure_does_not_break_read(self):
        self._seed_trace("tr-a")
        event_model.sync_trace("tr-a")
        orig = event_model.sync_trace
        event_model.sync_trace = lambda tid: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            c = self._client()
            r = c.get("/api/events/timeline?trace_id=tr-a")
        finally:
            event_model.sync_trace = orig
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["sync_error"], "RuntimeError")
        self.assertIsNone(body["synced"])
        self.assertEqual(body["count"], 8, "回填失败时仍返回已落表的既有事件")

    # ── 权限表与路由声明 ────────────────────────────────────────────────

    def test_route_declared_in_authz_read_table(self):
        self.assertEqual(
            authz.READ_ROUTE_SCOPES.get(("event_api", "GET", "/api/events/timeline")),
            "system.admin")
        paths = [getattr(r, "path", "") for r in event_api.router.routes]
        self.assertIn("/api/events/timeline", paths)


if __name__ == "__main__":
    unittest.main()
