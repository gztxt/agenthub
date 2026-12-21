#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T6-01 统一事件模型（unified_events + event_model）。

验收口径（任务书 T6-01）：
  · 13 个规范字段：event_id, trace_id, project_id, run_id, task_id,
    attempt_id, agent_id, event_type, timestamp, duration, status, cost, detail
  · 各来源（profile_events / task_attempts / tasks / telemetry_events /
    asset_audit / 流式 events.py）都能归一成规范事件
  · 只追加 + event_id 唯一 ⇒ 回填/重放幂等
  · 验收：**任务执行链路能从事件表（unified_events）还原时间线**
    —— 源表清空后，timeline(trace_id) 仍能按时间返回完整链路。
"""
import json
import pathlib
import shutil
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import db              # noqa: E402
import event_model     # noqa: E402
import tasks           # noqa: E402
import tasks_runner    # noqa: E402

_EXPECTED_FIELDS = (
    "event_id", "trace_id", "project_id", "run_id", "task_id", "attempt_id",
    "agent_id", "event_type", "timestamp", "duration", "status", "cost", "detail",
)


class _PureCase(unittest.TestCase):
    def test_event_fields_contract(self):
        self.assertEqual(event_model.EVENT_FIELDS, _EXPECTED_FIELDS)
        self.assertEqual(len(event_model.EVENT_FIELDS), 13)

    def test_make_event_defaults_and_normalization(self):
        ev = event_model.make_event(
            "task.custom", duration="12", cost="0.5", detail={"k": 1},
            trace_id="tr-1", project_id="p1")
        self.assertTrue(ev["event_id"].startswith("ev-"))
        self.assertTrue(ev["timestamp"])
        self.assertEqual(ev["duration"], 12)
        self.assertEqual(ev["cost"], 0.5)
        self.assertEqual(ev["detail"], {"k": 1})
        self.assertEqual(set(ev.keys()), set(_EXPECTED_FIELDS))
        self.assertIsNone(ev["attempt_id"])
        self.assertIsNone(ev["status"])
        ev2 = event_model.make_event("task.other", detail="not-json")
        self.assertEqual(ev2["detail"], {"value": "not-json"})
        ev3 = event_model.make_event("task.other", detail=None)
        self.assertIsNone(ev3["detail"])

    def test_make_event_requires_event_type(self):
        with self.assertRaises(ValueError):
            event_model.make_event("")
        with self.assertRaises(ValueError):
            event_model.make_event(None)

    def test_from_profile_event_mapping(self):
        ev = event_model.from_profile_event(
            7, "task_exec", "claude", "success", 1200, trace_id="run-1",
            detail={"task": "t1", "attempt_id": "run-1:t1:1", "project_id": "proj-a",
                    "cost": 0.03, "model": "m"},
            created_at="2026-12-20T01:00:00+00:00")
        self.assertEqual(ev["event_type"], "task_exec.success")
        self.assertEqual(ev["event_id"], "profile:7")
        self.assertEqual(ev["trace_id"], "run-1")
        self.assertEqual(ev["run_id"], "run-1")  # detail 无 run_id 时回落 trace_id
        self.assertEqual(ev["task_id"], "t1")
        self.assertEqual(ev["attempt_id"], "run-1:t1:1")
        self.assertEqual(ev["agent_id"], "claude")
        self.assertEqual(ev["project_id"], "proj-a")
        self.assertEqual(ev["duration"], 1200)
        self.assertEqual(ev["status"], "success")
        self.assertEqual(ev["cost"], 0.03)
        self.assertEqual(ev["detail"]["source"], "task_exec")
        self.assertEqual(ev["detail"]["subject"], "claude")
        self.assertEqual(ev["detail"]["model"], "m")

    def test_from_profile_event_non_task_source(self):
        ev = event_model.from_profile_event(
            9, "rest", "/api/mem/search", "ok", 30,
            detail={"run_id": "run-x", "task_id": "t9"})
        self.assertEqual(ev["agent_id"], None)
        self.assertEqual(ev["run_id"], "run-x")
        self.assertEqual(ev["task_id"], "t9")
        self.assertEqual(ev["event_type"], "rest.ok")

    def test_from_attempt_row_started_and_finished(self):
        row = {"attempt_id": "run-1:t1:1", "run_id": "run-1", "task_id": "t1",
               "agent_id": "claude", "model": "m", "prompt_hash": "h",
               "started_at": "2026-12-20T01:00:00+00:00",
               "finished_at": "2026-12-20T01:00:01.500000+00:00",
               "status": "success", "tokens": 100, "cost": 0.02,
               "execution_result": "{}", "verification_result": "ok"}
        evs = event_model.from_attempt_row(row, trace_id="run-1")
        self.assertEqual([e["event_type"] for e in evs],
                         ["task_attempt.started", "task_attempt.finished"])
        self.assertEqual(evs[0]["event_id"], "attempt:run-1:t1:1:started")
        self.assertEqual(evs[1]["event_id"], "attempt:run-1:t1:1:finished")
        self.assertEqual(evs[0]["status"], "running")
        self.assertEqual(evs[1]["duration"], 1500)
        self.assertEqual(evs[1]["cost"], 0.02)
        self.assertEqual(evs[1]["detail"]["tokens"], 100)
        for e in evs:
            self.assertEqual(e["trace_id"], "run-1")
            self.assertEqual(e["run_id"], "run-1")
            self.assertEqual(e["task_id"], "t1")
            self.assertEqual(e["attempt_id"], "run-1:t1:1")
            self.assertEqual(e["agent_id"], "claude")
            self.assertEqual(set(e.keys()), set(_EXPECTED_FIELDS))

    def test_from_attempt_row_running_only_started(self):
        row = {"attempt_id": "r:t:1", "run_id": "r", "task_id": "t",
               "started_at": "2026-12-20T01:00:00+00:00", "status": "running"}
        evs = event_model.from_attempt_row(row)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["event_type"], "task_attempt.started")

    def test_from_task_row_phases(self):
        base = {"run_id": "r1", "task_id": "t1", "trace_id": "r1",
                "agent_id": "claude", "goal": "g", "status": "success",
                "created_at": "2026-12-20T01:00:00+00:00",
                "started_at": "2026-12-20T01:00:01+00:00",
                "finished_at": "2026-12-20T01:00:03+00:00",
                "duration_ms": 2000, "verdict": "pass"}
        evs = event_model.from_task_row(base)
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual(ev["event_type"], "task.finished")
        self.assertEqual(ev["event_id"], "task:r1:t1")
        self.assertEqual(ev["duration"], 2000)
        self.assertEqual(ev["timestamp"], base["finished_at"])
        self.assertEqual(ev["detail"]["goal"], "g")
        created = event_model.from_task_row(
            {"run_id": "r1", "task_id": "t2", "created_at": "2026-12-20T00:00:00+00:00",
             "status": "pending"})[0]
        self.assertEqual(created["event_type"], "task.created")
        self.assertEqual(created["timestamp"], "2026-12-20T00:00:00+00:00")

    def test_from_telemetry_row(self):
        row = {"id": 3, "source": "claude", "session_id": "s1", "event": "session_usage",
               "cwd": "/x", "usage_scope": "local",
               "payload": json.dumps({"project_id": "p9", "cost": 0.1}),
               "created_at": "2026-12-20T02:00:00+00:00", "trace_id": "tr",
               "duration_ms": 50, "status": "ok"}
        ev = event_model.from_telemetry_row(row)[0]
        self.assertEqual(ev["event_type"], "telemetry.session_usage")
        self.assertEqual(ev["event_id"], "telemetry:3")
        self.assertEqual(ev["project_id"], "p9")
        self.assertEqual(ev["cost"], 0.1)
        self.assertEqual(ev["detail"]["source"], "claude")
        self.assertEqual(ev["duration"], 50)

    def test_from_audit_row(self):
        row = {"id": 11, "asset_type": "memory_l1", "asset_slug": "m1",
               "action": "create", "actor": "agent:claude",
               "detail": '{"note":"x"}', "verdict": "confirmed",
               "severity": "info", "confidence": 1.0, "trace_id": "tr",
               "created_at": "2026-12-20T03:00:00+00:00"}
        ev = event_model.from_audit_row(row)[0]
        self.assertEqual(ev["event_type"], "audit.memory_l1.create")
        self.assertEqual(ev["event_id"], "audit:11")
        self.assertEqual(ev["status"], "confirmed")
        self.assertEqual(ev["trace_id"], "tr")
        self.assertEqual(ev["detail"]["actor"], "agent:claude")
        self.assertEqual(ev["detail"]["detail"], {"note": "x"})

    def test_from_stream_event(self):
        env = {"v": 1, "seq": 4, "ts": "2026-12-20T04:00:00+00:00", "sid": "s9",
               "turn_id": "turn-1", "agent_id": "claude", "type": "tool_call",
               "tool": "search"}
        ev = event_model.from_stream_event(env, trace_id="tr-1", run_id="r1",
                                           task_id="t1", project_id="p1")
        self.assertEqual(ev["event_type"], "stream.tool_call")
        self.assertEqual(ev["event_id"], "stream:s9:turn-1:4")
        self.assertEqual(ev["agent_id"], "claude")
        self.assertEqual(ev["trace_id"], "tr-1")
        self.assertEqual(ev["timestamp"], env["ts"])
        self.assertEqual(ev["detail"]["tool"], "search")
        self.assertEqual(ev["detail"]["sid"], "s9")
        self.assertEqual(ev["detail"]["turn_id"], "turn-1")
        self.assertIsNone(event_model.from_stream_event({"seq": 1}))


class _DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0evm-"))
        self._saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()

    def tearDown(self):
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = self._saved_conn
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ── 写入面 ──────────────────────────────────────────────────────────

    def test_record_and_idempotent(self):
        ev = event_model.make_event("custom.ping", trace_id="tr-1", status="ok")
        self.assertTrue(event_model.record(ev))
        self.assertFalse(event_model.record(ev))
        rows = event_model.query(trace_id="tr-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0].keys()), set(_EXPECTED_FIELDS))
        self.assertEqual(rows[0]["event_id"], ev["event_id"])

    def test_record_many_dedup(self):
        a = event_model.make_event("a.one", event_id="e1", timestamp="2026-12-20T00:00:00+00:00")
        b = event_model.make_event("a.two", event_id="e2", timestamp="2026-12-20T00:00:01+00:00")
        self.assertEqual(event_model.record_many([a, b, a]), 2)
        self.assertEqual(event_model.record_many([a, b]), 0)
        self.assertEqual(len(event_model.query()), 2)

    def test_live_profile_bridge(self):
        db.log_profile_event(
            "task_exec", "claude", "success", 1200, trace_id="run-live",
            detail={"task": "t1", "attempt_id": "run-live:t1:1",
                    "project_id": "proj-a", "cost": 0.02})
        rows = event_model.query(trace_id="run-live")
        self.assertEqual(len(rows), 1)
        ev = rows[0]
        self.assertEqual(ev["event_type"], "task_exec.success")
        self.assertEqual(ev["run_id"], "run-live")
        self.assertEqual(ev["task_id"], "t1")
        self.assertEqual(ev["attempt_id"], "run-live:t1:1")
        self.assertEqual(ev["agent_id"], "claude")
        self.assertEqual(ev["project_id"], "proj-a")
        self.assertEqual(ev["duration"], 1200)
        self.assertEqual(ev["status"], "success")
        self.assertEqual(ev["cost"], 0.02)
        # 行号与 profile_events 对得上（backfill 用同一 event_id，不重复）
        pid = db.query("SELECT id FROM profile_events")[0]["id"]
        self.assertEqual(ev["event_id"], "profile:%s" % pid)
        got = event_model.ingest(["profile"])
        self.assertEqual(got["profile"], 0)

    def test_live_attempt_hook(self):
        now = "2026-12-20T01:00:00+00:00"
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,status,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("run-h", "t1", "trace-h", "g", "p", "claude", "running", now, now))
        aid = tasks_runner._attempt_start(
            "run-h", {"task_id": "t1"}, "claude", "m", "hello")
        self.assertEqual(aid, "run-h:t1:1")
        tasks_runner._attempt_finish(aid, "success", tokens=42, execution_result="{}")
        events = event_model.query(attempt_id="run-h:t1:1")
        self.assertEqual([e["event_type"] for e in events],
                         ["task_attempt.started", "task_attempt.finished"])
        for e in events:
            self.assertEqual(e["trace_id"], "trace-h")
            self.assertEqual(e["run_id"], "run-h")
            self.assertEqual(e["task_id"], "t1")
            self.assertEqual(e["agent_id"], "claude")
        self.assertEqual(events[1]["status"], "success")
        self.assertEqual(events[1]["detail"]["tokens"], 42)
        self.assertIsNotNone(events[1]["duration"])

    # ── 回填 + 时间线（验收） ─────────────────────────────────────────────

    def _seed_legacy_chain(self):
        """直接写源表（绕开实时桥接），模拟存量库。"""
        chain = [
            ("task_exec", "claude", "schedule", 0, "run-a", {"task": "t1"}),
            ("task_exec", "claude", "retry", 5, "run-a", {"task": "t1", "attempt": 1}),
            ("task_exec", "claude", "success", 900, "run-a", {"task": "t1", "cost": 0.04}),
        ]
        stamps = ("2026-12-20T01:00:00.100+00:00",
                  "2026-12-20T01:00:02.100+00:00",
                  "2026-12-20T01:00:04+00:00")
        for i, (src, subj, st, dur, tr, detail) in enumerate(chain):
            db.execute(
                "INSERT INTO profile_events(source,subject,trace_id,status,duration_ms,"
                "detail,created_at) VALUES(?,?,?,?,?,?,?)",
                (src, subj, tr, st, dur, json.dumps(detail), stamps[i]))
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,status,"
            "started_at,finished_at,duration_ms,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("run-a", "t1", "run-a", "g", "p", "claude", "success",
             "2026-12-20T01:00:01+00:00", "2026-12-20T01:00:04.500+00:00", 3500,
             "2026-12-20T01:00:00+00:00", "2026-12-20T01:00:04.500+00:00"))
        db.execute(
            "INSERT INTO task_attempts(attempt_id,run_id,task_id,agent_id,model,"
            "started_at,finished_at,status,tokens,cost) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("run-a:t1:1", "run-a", "t1", "claude", "m",
             "2026-12-20T01:00:01+00:00", "2026-12-20T01:00:02+00:00",
             "success", 120, 0.04))
        db.execute(
            "INSERT INTO telemetry_events(source,session_id,event,cwd,payload,usage_scope,"
            "trace_id,duration_ms,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("claude", "s1", "session_usage", "/w", json.dumps({"project_id": "p1"}),
             "local", "run-a", 10, "ok", "2026-12-20T01:00:02.500+00:00"))
        db.execute(
            "INSERT INTO asset_audit(asset_type,asset_slug,action,actor,detail,created_at,"
            "verdict,severity,confidence,trace_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("memory_l1", "m1", "create", "agent:claude", "{}",
             "2026-12-20T01:00:03+00:00", "confirmed", "info", 1.0, "run-a"))

    def test_timeline_reconstructs_task_chain_from_event_table(self):
        self._seed_legacy_chain()
        got = event_model.ingest()
        self.assertEqual(got["profile"], 3)
        self.assertEqual(got["attempts"], 2)
        self.assertEqual(got["tasks"], 1)
        self.assertEqual(got["telemetry"], 1)
        self.assertEqual(got["audit"], 1)
        # 清空全部源表：只剩 unified_events 仍能还原时间线
        for tbl in ("profile_events", "task_attempts", "tasks",
                    "telemetry_events", "asset_audit"):
            db.execute("DELETE FROM %s" % tbl)
        tl = event_model.timeline("run-a")
        self.assertEqual(tl["schema"], event_model.SCHEMA_VERSION)
        self.assertTrue(tl["complete"])
        self.assertEqual(tl["trace_id"], "run-a")
        types = [e["event_type"] for e in tl["events"]]
        self.assertEqual(types, [
            "task_exec.schedule",
            "task_attempt.started",
            "task_attempt.finished",
            "task_exec.retry",
            "telemetry.session_usage",
            "audit.memory_l1.create",
            "task_exec.success",
            "task.finished",
        ])
        self.assertEqual(tl["count"], 8)
        stamps = [e["timestamp"] for e in tl["events"]]
        self.assertEqual(stamps, sorted(stamps))
        for e in tl["events"]:
            self.assertEqual(set(e.keys()), set(_EXPECTED_FIELDS))
            self.assertEqual(e["trace_id"], "run-a")
        finished = [e for e in tl["events"]
                    if e["event_type"] == "task_attempt.finished"][0]
        self.assertEqual(finished["attempt_id"], "run-a:t1:1")
        self.assertEqual(finished["run_id"], "run-a")
        self.assertEqual(finished["task_id"], "t1")
        self.assertEqual(finished["agent_id"], "claude")
        self.assertEqual(finished["duration"], 1000)
        self.assertEqual(finished["cost"], 0.04)
        self.assertEqual(finished["status"], "success")

    def test_ingest_idempotent(self):
        self._seed_legacy_chain()
        first = event_model.ingest()
        total = len(event_model.query(limit=5000))
        self.assertEqual(sum(first.values()), total)
        second = event_model.ingest()
        self.assertEqual(sum(second.values()), 0)
        self.assertEqual(len(event_model.query(limit=5000)), total)

    def test_ingest_source_subset(self):
        self._seed_legacy_chain()
        got = event_model.ingest(["audit"])
        self.assertEqual(got, {"audit": 1})
        self.assertEqual(len(event_model.query()), 1)
        self.assertEqual(event_model.query()[0]["event_type"], "audit.memory_l1.create")

    def test_query_filters_and_order(self):
        for i, typ in enumerate(("a.one", "b.two", "a.one")):
            event_model.record(event_model.make_event(
                typ, event_id="e%d" % i, trace_id="tr-q", task_id="t%d" % (i % 2),
                timestamp="2026-12-20T01:00:0%d+00:00" % i))
        self.assertEqual(len(event_model.query(trace_id="tr-q")), 3)
        self.assertEqual([e["event_id"] for e in event_model.query(task_id="t0")],
                         ["e0", "e2"])
        self.assertEqual([e["event_id"] for e in event_model.query(event_type="a.one")],
                         ["e0", "e2"])
        self.assertEqual([e["event_id"] for e in event_model.query(
            trace_id="tr-q", since="2026-12-20T01:00:01+00:00")], ["e1", "e2"])
        self.assertEqual([e["event_id"] for e in event_model.query(
            trace_id="tr-q", until="2026-12-20T01:00:01+00:00")], ["e0"])
        self.assertEqual(len(event_model.query(limit=2)), 2)

    def test_timeline_limit_sets_complete_false(self):
        for i in range(4):
            event_model.record(event_model.make_event(
                "x.y", event_id="l%d" % i, trace_id="tr-l",
                timestamp="2026-12-20T01:00:0%d+00:00" % i))
        tl = event_model.timeline("tr-l", limit=3)
        self.assertEqual(tl["count"], 3)
        self.assertFalse(tl["complete"])
        self.assertTrue(event_model.timeline("tr-l", limit=4)["complete"])

    def test_timeline_unknown_trace_empty(self):
        tl = event_model.timeline("no-such-trace")
        self.assertEqual(tl["count"], 0)
        self.assertTrue(tl["complete"])
        self.assertEqual(tl["events"], [])

    def test_missing_unified_table_does_not_break_profile_log(self):
        db.execute("DROP TABLE unified_events")
        db.log_profile_event("rest", "mem.search", "ok", 5, trace_id="tr-old")
        self.assertEqual(db.query("SELECT COUNT(*) AS n FROM profile_events")[0]["n"], 1)
        event_model.ensure_schema()
        self.assertEqual(event_model.ingest(["profile"])["profile"], 1)
        self.assertEqual(len(event_model.query(trace_id="tr-old")), 1)

    def test_schema_declared_in_db_schema(self):
        self.assertIn("unified_events", db.SCHEMA)
        self.assertEqual(db.SCHEMA.count("idx_ue_"), 6)
        self.assertIn("idx_prof_trace", db.SCHEMA)
        self.assertIn("UNIFIED_EVENTS_DDL", dir(db))
        self.assertTrue(event_model.SCHEMA_VERSION.startswith("unified-event/"))

    def test_trace_lookup_indexes_exist(self):
        """T6-02 定向回填按 trace_id 过滤三张源表，必须有索引且查询计划命中。"""
        idx = {r["name"] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        for name in ("idx_prof_trace", "idx_tasks_trace", "idx_tel_trace"):
            self.assertIn(name, idx)
        plan = " ".join(
            (r.get("detail") or "") for r in db.query(
                "EXPLAIN QUERY PLAN SELECT * FROM profile_events WHERE trace_id=?", ("t",)))
        self.assertIn("idx_prof_trace", plan)


if __name__ == "__main__":
    unittest.main()
