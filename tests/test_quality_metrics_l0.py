#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T6-04 质量指标（quality_metrics.collect + GET /api/quality/metrics）。

验收口径（任务书 T6-04）：首次通过率、最终通过率、平均耗时、自动重试率、
人工干预率、agent 成功率、任务成本、记忆命中质量、计划审查问题率 —— 指标 SQL 有 L0 测试。

守的不变量：
1. 任务侧全部由 `tasks` 表 SQL 聚合（GROUP BY agent 为 agent 成功率），
   分母为 0 的率一律 None（不是 0%）。
2. 记忆命中质量来自 `profile_events`（source='rest' subject∈mem.search/mem.context）：
   hit_rate 只按成功检索算；degraded_rate 看 detail.degraded 非空；坏 detail 行进
   bad_detail 并跳过，不影响其它行。
3. 计划审查问题率来自 `task_plan` 源的 status=plan_review 事件（tasks_dag._log_plan_review 落库，subject=agent）：
   skipped 不算评审；issue_rate = 有问题计划 / 有效评审数；incomplete 单列。
4. 路由只读 + 读权限表声明 ("quality_metrics","GET","/api/quality/metrics") → project.read。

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

import authz            # noqa: E402
import cost_backfill    # noqa: E402
import quality_metrics  # noqa: E402
import tasks            # noqa: E402
import tasks_dag        # noqa: E402


class _QualityCase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0qm-"))
        os.environ["DATA_DIR"] = str(self.tmp)
        os.environ["TERM_TOKEN"] = "unit-token"
        os.environ.pop("HUB_ASK_PREFIXES", None)
        os.environ.pop("HUB_ASK_HIGH_RISK", None)
        self._prev_conn = db._conn
        db.init_db(self.tmp / "hub.db")
        tasks.ensure_schema()
        cost_backfill.ensure_schema(db)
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
        app.include_router(quality_metrics.router)
        return TestClient(app)

    def _mk_task(self, run_id, task_id, **kw):
        row = {
            "run_id": run_id, "task_id": task_id, "trace_id": run_id,
            "goal": "g", "prompt": "p", "agent_id": "claude", "status": "success",
            "created_at": "2026-12-20T10:00:00+00:00",
            "updated_at": "2026-12-20T10:00:00+00:00",
        }
        row.update(kw)
        cols = ",".join(row.keys())
        db.execute("INSERT INTO tasks(%s) VALUES(%s)"
                   % (cols, ",".join("?" * len(row))), tuple(row.values()))

    def _mk_event(self, source, subject, status, duration_ms, detail,
                  created_at="2026-12-20T10:00:00+00:00", trace_id=None):
        raw = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        db.execute(
            "INSERT INTO profile_events(source,subject,trace_id,status,duration_ms,"
            "detail,created_at) VALUES(?,?,?,?,?,?,?)",
            (source, subject, trace_id, status, duration_ms, raw, created_at))

    def _seed_tasks(self):
        # t1: claude 一次通过，auto 接受；t2: claude 重试 2 次后成功；t3: claude 失败(重试1次)；
        # t4: codex 一次通过、人工接受；t5: codex 阻塞、人工接受
        self._mk_task("r1", "t1", agent_id="claude", status="success", attempts=0,
                      accepted_by="auto", duration_ms=1000, cost_usd=0.10,
                      cost_confidence="exact", created_at="2026-12-20T10:00:00+00:00")
        self._mk_task("r1", "t2", agent_id="claude", status="success", attempts=2,
                      accepted_by="auto", duration_ms=3000, cost_usd=0.04,
                      cost_confidence="approx", created_at="2026-12-20T11:00:00+00:00")
        self._mk_task("r2", "t3", agent_id="claude", status="failed", attempts=1,
                      duration_ms=None, created_at="2026-12-20T12:00:00+00:00")
        self._mk_task("r2", "t4", agent_id="codex", status="success", attempts=0,
                      accepted_by="alice", duration_ms=500, cost_usd=0.50,
                      cost_confidence="exact", created_at="2026-12-20T13:00:00+00:00")
        self._mk_task("r3", "t5", agent_id="codex", status="blocked", attempts=0,
                      accepted_by="bob", duration_ms=500, created_at="2026-12-20T14:00:00+00:00")

    def _seed_memory(self):
        self._mk_event("rest", "mem.search", "success", 100, {"q": "a", "count": 3, "degraded": []})
        self._mk_event("rest", "mem.search", "success", 300, {"q": "b", "count": 0, "degraded": ["tdai"]})
        self._mk_event("rest", "mem.search", "fail", 50, {"q": "c", "http": 500})
        self._mk_event("rest", "mem.context", "success", 200, {"count": 2, "degraded": []})
        self._mk_event("rest", "mem.context", "success", 10, "{bad-json")

    # ── 任务侧 ──────────────────────────────────────────────────────────

    def test_task_overall_rates(self):
        self._seed_tasks()
        t = quality_metrics.collect()["tasks"]
        self.assertEqual(t["total"], 5)
        self.assertEqual(t["success"], 3)
        self.assertEqual(t["first_pass_tasks"], 2)     # t1, t4
        self.assertEqual((t["failed"], t["blocked"], t["cancelled"]), (1, 1, 0))
        self.assertEqual(t["final_pass_rate"], 0.6)
        self.assertEqual(t["first_pass_rate"], 0.4)
        self.assertEqual(t["auto_retry_rate"], 0.4)
        self.assertEqual(t["manual_intervention_rate"], 0.4)
        self.assertEqual(t["retried_tasks"], 2)
        self.assertEqual(t["retry_count"], 3)
        self.assertEqual(t["manual_interventions"], 2)
        rates = (t["final_pass_rate"], t["first_pass_rate"])
        self.assertLessEqual(rates[1], rates[0], "首次通过率不可能高于最终通过率")

    def test_avg_duration_ignores_null(self):
        self._seed_tasks()
        t = quality_metrics.collect()["tasks"]
        self.assertEqual(t["avg_duration_ms"], 1250.0)   # (1000+3000+500+500)/4，t3 的 NULL 不计

    def test_task_cost_metrics(self):
        self._seed_tasks()
        t = quality_metrics.collect()["tasks"]
        self.assertAlmostEqual(t["cost_usd"], 0.64, places=6)   # exact+approx 才计入
        self.assertEqual(t["cost_unmatched_tasks"], 2)          # t3, t5 未匹配
        self.assertAlmostEqual(t["avg_cost_per_task_usd"], 0.128, places=6)
        self.assertAlmostEqual(t["cost_per_success_usd"], 0.213333, places=6)

    def test_agent_success_rate_breakdown(self):
        self._seed_tasks()
        rows = {r["agent"]: r for r in quality_metrics.collect()["by_agent"]}
        self.assertEqual(set(rows.keys()), {"claude", "codex"})
        c = rows["claude"]
        self.assertEqual(c["total"], 3)
        self.assertEqual(c["success"], 2)
        self.assertEqual(c["final_pass_rate"], 0.6667)
        self.assertEqual(c["first_pass_rate"], 0.3333)
        self.assertEqual(c["auto_retry_rate"], 0.6667)
        self.assertEqual(c["manual_intervention_rate"], 0.0)
        self.assertEqual(c["avg_duration_ms"], 2000.0)
        self.assertAlmostEqual(c["cost_usd"], 0.14, places=6)
        self.assertAlmostEqual(c["cost_per_success_usd"], 0.07, places=6)
        x = rows["codex"]
        self.assertEqual(x["total"], 2)
        self.assertEqual(x["success"], 1)
        self.assertEqual(x["final_pass_rate"], 0.5)
        self.assertEqual(x["manual_interventions"], 2)
        self.assertEqual(x["manual_intervention_rate"], 1.0)
        self.assertEqual(x["avg_duration_ms"], 500.0)
        self.assertAlmostEqual(x["cost_usd"], 0.50, places=6)
        self.assertAlmostEqual(x["avg_cost_per_task_usd"], 0.25, places=6)

    # ── 记忆命中质量 ────────────────────────────────────────────────────

    def test_memory_hit_quality(self):
        self._seed_memory()
        m = quality_metrics.collect()["memory"]
        self.assertTrue(m["available"])
        # 合法 detail 4 行（m5 坏 JSON 单列 bad_detail）：3 success + 1 fail
        self.assertEqual(m["calls"], 4)
        self.assertEqual(m["success"], 3)
        self.assertEqual(m["fail"], 1)
        self.assertEqual(m["bad_detail"], 1)
        self.assertEqual(m["success_rate"], 0.75)
        self.assertEqual(m["hit_calls"], 2)        # mem.search count=3 + mem.context count=2
        self.assertEqual(m["zero_hit_calls"], 1)   # mem.search count=0
        self.assertEqual(m["hit_rate"], 0.6667)
        self.assertEqual(m["zero_hit_rate"], 0.3333)
        self.assertEqual(m["avg_hits"], 1.67)
        self.assertEqual(m["degraded_calls"], 1)
        self.assertEqual(m["degraded_rate"], 0.25)
        self.assertEqual(m["avg_duration_ms"], 162.5)

        ms = m["by_subject"]["mem.search"]
        self.assertEqual(ms["calls"], 3)
        self.assertEqual(ms["hit_rate"], 0.5)
        self.assertEqual(ms["zero_hit_rate"], 0.5)
        self.assertEqual(ms["avg_hits"], 1.5)
        self.assertEqual(ms["degraded_rate"], 0.3333)
        self.assertEqual(ms["avg_duration_ms"], 150.0)
        mc = m["by_subject"]["mem.context"]
        self.assertEqual(mc["calls"], 1)
        self.assertEqual(mc["hit_rate"], 1.0)
        self.assertEqual(mc["bad_detail"], 1)

    def test_memory_empty_is_null_not_zero_percent(self):
        m = quality_metrics.collect()["memory"]
        self.assertEqual(m["calls"], 0)
        self.assertIsNone(m["hit_rate"])
        self.assertIsNone(m["degraded_rate"])
        self.assertIsNone(m["success_rate"])
        self.assertIsNone(m["avg_hits"])

    # ── 计划审查问题率 ──────────────────────────────────────────────────

    def test_log_plan_review_helper_writes_event(self):
        ok = tasks_dag._log_plan_review(
            "run-p1", {"ok": True, "verdict": "issues",
                       "issues": [{"id": "parallel"}, {"id": "verify"}], "model": "mm"},
            ["adv1"], ["warn1"], "leader")
        self.assertTrue(ok)
        row = db.query("SELECT * FROM profile_events WHERE source='task_plan'"
                       " AND status='plan_review'")[0]
        self.assertEqual(row["trace_id"], "run-p1")
        self.assertEqual(row["subject"], "leader")
        detail = json.loads(row["detail"])
        self.assertEqual(detail["issues_count"], 2)
        self.assertEqual(detail["issues"], ["parallel", "verify"])
        self.assertEqual(detail["verdict"], "issues")
        self.assertEqual(detail["advisory_count"], 1)
        self.assertEqual(detail["warning_count"], 1)
        self.assertIs(detail["ok"], True)
        self.assertIs(detail["skipped"], False)

    def test_plan_review_issue_rate(self):
        self._seed_memory()  # 无关事件不应混入计划审查
        self.assertTrue(tasks_dag._log_plan_review(
            "run-p1", {"ok": True, "verdict": "issues",
                       "issues": [{"id": "i1"}, {"id": "i2"}]}, ["a"], ["w"], "leader"))
        self.assertTrue(tasks_dag._log_plan_review(
            "run-p2", {"ok": True, "verdict": "ok", "issues": []}, [], [], "leader"))
        self.assertTrue(tasks_dag._log_plan_review(
            "run-p3", {"ok": True, "skipped": True, "issues": []}, [], [], "leader"))
        self.assertTrue(tasks_dag._log_plan_review(
            "run-p4", {"ok": False, "error": "TimeoutError", "issues": []},
            [], ["评审未完成"], "leader"))
        self._mk_event("task_plan", "leader", "plan_review", 0, "{bad")
        p = quality_metrics.collect()["plan_review"]
        self.assertTrue(p["available"])
        self.assertEqual(p["total_events"], 4)      # 坏 detail 不计
        self.assertEqual(p["bad_detail"], 1)
        self.assertEqual(p["skipped"], 1)
        self.assertEqual(p["reviewed"], 3)          # p1, p2, p4
        self.assertEqual(p["with_issues"], 1)       # p1
        self.assertEqual(p["issues_total"], 2)
        self.assertEqual(p["issue_rate"], 0.3333)
        self.assertEqual(p["avg_issues"], 0.67)
        self.assertEqual(p["incomplete"], 1)        # p4
        self.assertEqual(p["incomplete_rate"], 0.3333)

    def test_plan_review_empty_is_null(self):
        p = quality_metrics.collect()["plan_review"]
        self.assertEqual(p["reviewed"], 0)
        self.assertIsNone(p["issue_rate"])
        self.assertIsNone(p["avg_issues"])
        self.assertIsNone(p["incomplete_rate"])

    # ── 过滤 / 空库 ─────────────────────────────────────────────────────

    def test_filters_since_until_and_run_id(self):
        self._seed_tasks()
        self._seed_memory()
        qm = quality_metrics
        since = qm.collect(since="2026-12-20T12:00:00+00:00")
        self.assertEqual(since["tasks"]["total"], 3)        # t3, t4, t5
        self.assertEqual(since["tasks"]["success"], 1)
        self.assertEqual(since["tasks"]["manual_interventions"], 2)
        self.assertEqual(since["memory"]["calls"], 0, "since 也作用于事件窗口")
        until = qm.collect(until="2026-12-20T12:00:00+00:00")
        self.assertEqual(until["tasks"]["total"], 2)        # t1, t2
        self.assertEqual(until["memory"]["calls"], 4)
        rid = qm.collect(run_id="r1")
        self.assertEqual(rid["tasks"]["total"], 2)
        self.assertEqual(rid["tasks"]["final_pass_rate"], 1.0)
        self.assertEqual(rid["tasks"]["retried_tasks"], 1)
        self.assertAlmostEqual(rid["tasks"]["cost_usd"], 0.14, places=6)
        self.assertEqual(len(rid["by_agent"]), 1)
        self.assertEqual(rid["by_agent"][0]["agent"], "claude")

    def test_empty_db_honest_nulls(self):
        res = quality_metrics.collect()
        self.assertTrue(res["ok"])
        self.assertEqual(res["schema"], quality_metrics.SCHEMA)
        t = res["tasks"]
        self.assertEqual(t["total"], 0)
        self.assertIsNone(t["final_pass_rate"])
        self.assertIsNone(t["first_pass_rate"])
        self.assertIsNone(t["auto_retry_rate"])
        self.assertIsNone(t["manual_intervention_rate"])
        self.assertIsNone(t["avg_duration_ms"])
        self.assertIsNone(t["avg_cost_per_task_usd"])
        self.assertIsNone(t["cost_per_success_usd"])
        self.assertEqual(res["by_agent"], [])

    # ── 路由与权限表 ────────────────────────────────────────────────────

    def test_route_metrics(self):
        self._seed_tasks()
        self._seed_memory()
        c = self._client()
        r = c.get("/api/quality/metrics")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["schema"], "quality-metrics/1")
        for k in ("tasks", "by_agent", "memory", "plan_review", "definitions", "filters"):
            self.assertIn(k, body)
        self.assertEqual(body["tasks"]["total"], 5)
        r2 = c.get("/api/quality/metrics?run_id=r1&since=2026-12-20T00:00:00%2B00:00")
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["tasks"]["total"], 2)
        self.assertEqual(r2.json()["filters"]["run_id"], "r1")

    def test_route_declared_in_authz_read_table(self):
        self.assertEqual(
            authz.READ_ROUTE_SCOPES.get(("quality_metrics", "GET", "/api/quality/metrics")),
            "project.read")
        paths = [getattr(r, "path", "") for r in quality_metrics.router.routes]
        self.assertIn("/api/quality/metrics", paths)


if __name__ == "__main__":
    unittest.main()
