#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T6-03 成本管理（cost_report.cost_summary 汇总 SQL + GET /api/costs/summary）。

验收口径（任务书 T6-03）：
  · 维度：agent / model / project / task / 失败（status） / 重试（retry）
  · 估算 vs 实际：est_cost_usd（tokens × 同模型已回填任务的混合单价） vs cost_usd（账本回填）
  · 精确 vs 估算 token 区分：tokens_exact / tokens_estimated / tokens_unknown_tasks
  · 成本置信度：cost_exact_usd / cost_approx_usd / cost_unmatched_tasks（不写成 0 成本）
  · 汇总 SQL 有 L0 测试：各维度逐组断言 + 分组求和 = totals 对账。

零宿主依赖：tmp 库、TestClient 仅内存 ASGI、不起服务、不 import src.main。**不允许 SKIP**。
"""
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
import cost_report      # noqa: E402
import projectshub      # noqa: E402
import tasks            # noqa: E402

_SUM_KEYS = (
    "tasks", "success", "failed", "blocked", "cancelled", "retried_tasks",
    "retry_count", "duration_ms", "tokens_total", "tokens_exact",
    "tokens_estimated", "tokens_unknown_tasks", "cost_exact_usd",
    "cost_approx_usd", "cost_usd", "credits", "cost_exact_tasks",
    "cost_approx_tasks", "cost_unmatched_tasks", "cost_covered_tasks",
    "est_priced_tasks", "est_unpriced_tasks", "attempts", "attempt_success",
    "attempt_failed", "attempt_retried", "attempt_tokens", "attempt_cost",
    "attempt_cost_reported",
)


class _CostCase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0cost-"))
        os.environ["DATA_DIR"] = str(self.tmp)
        os.environ["TERM_TOKEN"] = "unit-token"
        os.environ.pop("HUB_ASK_PREFIXES", None)
        os.environ.pop("HUB_ASK_HIGH_RISK", None)
        self._prev_conn = db._conn
        db.init_db(self.tmp / "hub.db")
        tasks.ensure_schema()
        cost_backfill.ensure_schema(db)
        projectshub.reset_schema_cache()   # 每个用例一个全新 tmp 库：清模块级 _ensured 缓存
        projectshub.ensure_schema()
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
        app.include_router(cost_report.router)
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

    def _mk_attempt(self, run_id, task_id, attempt_id, **kw):
        row = {"attempt_id": attempt_id, "run_id": run_id, "task_id": task_id,
               "agent_id": "claude", "model": "m-a", "status": "success"}
        row.update(kw)
        cols = ",".join(row.keys())
        db.execute("INSERT INTO task_attempts(%s) VALUES(%s)"
                   % (cols, ",".join("?" * len(row))), tuple(row.values()))

    def _seed(self):
        """5 个任务 × 3 agent/model × 2 项目 + 1 未关联项目；含失败/重试/未匹配成本/未知 token。"""
        self._mk_task("r1", "t1", agent_id="claude", model="m-a", status="success",
                      attempts=0, spent_tokens=1000, tokens_source="exact",
                      cost_usd=0.10, credits=10.0, cost_confidence="exact",
                      duration_ms=1000, created_at="2026-12-20T10:00:00+00:00")
        self._mk_task("r1", "t2", agent_id="claude", model="m-a", status="failed",
                      attempts=2, spent_tokens=500, tokens_source="estimated",
                      tokens_estimated=1, cost_usd=0.04, credits=4.0,
                      cost_confidence="approx", duration_ms=500,
                      created_at="2026-12-20T11:00:00+00:00")
        self._mk_task("r2", "t1", agent_id="codex", model="m-b", status="success",
                      attempts=1, spent_tokens=2000, tokens_source="exact",
                      cost_usd=0.50, credits=50.0, cost_confidence="exact",
                      duration_ms=2000, created_at="2026-12-20T12:00:00+00:00")
        # 未匹配账本成本（cost_* 全 NULL）：仍有 token，可被同模型单价估算
        self._mk_task("r2", "t2", agent_id="codex", model="m-b", status="failed",
                      attempts=1, spent_tokens=1000, tokens_source="exact",
                      duration_ms=700, created_at="2026-12-20T13:00:00+00:00")
        # 无回包 token 未知 + 模型无任何已定价样本
        self._mk_task("r3", "t1", agent_id="claude", model="m-c", status="blocked",
                      attempts=0, spent_tokens=0, tokens_source="unknown",
                      duration_ms=100, created_at="2026-12-20T14:00:00+00:00")
        db.execute("INSERT INTO project_run_links(project_id,run_id,created_at)"
                   " VALUES(?,?,?)", ("proj-alpha", "r1", "2026-12-20T10:00:00+00:00"))
        db.execute("INSERT INTO project_run_links(project_id,run_id,created_at)"
                   " VALUES(?,?,?)", ("proj-beta", "r2", "2026-12-20T10:00:00+00:00"))

    def _by_key(self, res):
        return {r["k"]: r for r in res["rows"]}

    # ── 维度汇总 ────────────────────────────────────────────────────────

    def test_dim_agent(self):
        self._seed()
        res = cost_report.cost_summary("agent")
        self.assertTrue(res["ok"])
        rows = self._by_key(res)
        self.assertEqual(set(rows.keys()), {"claude", "codex"})
        c = rows["claude"]
        self.assertEqual(c["tasks"], 3)
        self.assertEqual((c["success"], c["failed"], c["blocked"], c["cancelled"]),
                         (1, 1, 1, 0))
        self.assertEqual(c["retried_tasks"], 1)
        self.assertEqual(c["retry_count"], 2)
        self.assertEqual(c["tokens_total"], 1500)
        self.assertEqual(c["tokens_exact"], 1000)
        self.assertEqual(c["tokens_estimated"], 500)
        self.assertEqual(c["tokens_unknown_tasks"], 1)
        self.assertAlmostEqual(c["cost_usd"], 0.14, places=6)
        self.assertAlmostEqual(c["cost_exact_usd"], 0.10, places=6)
        self.assertAlmostEqual(c["cost_approx_usd"], 0.04, places=6)
        self.assertAlmostEqual(c["credits"], 14.0, places=6)
        self.assertEqual((c["cost_exact_tasks"], c["cost_approx_tasks"],
                          c["cost_unmatched_tasks"], c["cost_covered_tasks"]),
                         (1, 1, 1, 2))
        self.assertEqual(c["cost_coverage"], 0.6667)
        self.assertAlmostEqual(c["cost_per_success_usd"], 0.14, places=6)
        self.assertEqual(c["est_priced_tasks"], 2)
        self.assertEqual(c["est_unpriced_tasks"], 1)
        self.assertAlmostEqual(c["est_cost_usd"], 0.14, places=6)
        self.assertAlmostEqual(c["cost_gap_usd"], 0.0, places=6)

        x = rows["codex"]
        self.assertEqual(x["tasks"], 2)
        self.assertEqual((x["success"], x["failed"]), (1, 1))
        self.assertEqual(x["retried_tasks"], 2)
        self.assertEqual(x["retry_count"], 2)
        self.assertEqual(x["tokens_total"], 3000)
        self.assertEqual(x["tokens_exact"], 3000)
        self.assertEqual(x["tokens_estimated"], 0)
        self.assertAlmostEqual(x["cost_usd"], 0.50, places=6)
        self.assertEqual(x["cost_unmatched_tasks"], 1)
        self.assertEqual(x["cost_coverage"], 0.5)
        self.assertAlmostEqual(x["cost_per_success_usd"], 0.50, places=6)
        # m-b 单价 = 0.50 / 2000 = 0.00025；3000 tokens ⇒ 0.75 估算 vs 0.50 实际
        self.assertAlmostEqual(x["est_cost_usd"], 0.75, places=6)
        self.assertAlmostEqual(x["cost_gap_usd"], 0.25, places=6)
        self.assertEqual(x["cost_gap_pct"], 50.0)

    def test_dim_model(self):
        self._seed()
        rows = self._by_key(cost_report.cost_summary("model"))
        self.assertEqual(set(rows.keys()), {"m-a", "m-b", "m-c"})
        self.assertEqual(rows["m-a"]["tasks"], 2)
        self.assertEqual(rows["m-b"]["tasks"], 2)
        self.assertAlmostEqual(rows["m-b"]["est_cost_usd"], 0.75, places=6)
        mc = rows["m-c"]
        self.assertEqual(mc["tasks"], 1)
        self.assertEqual(mc["cost_unmatched_tasks"], 1)
        self.assertAlmostEqual(mc["cost_usd"], 0.0, places=6)
        self.assertIsNone(mc["est_cost_usd"], "无定价样本的模型估算必须为 null，不是 0")
        self.assertIsNone(mc["cost_gap_usd"])
        self.assertEqual(mc["est_unpriced_tasks"], 1)

    def test_dim_project(self):
        self._seed()
        rows = self._by_key(cost_report.cost_summary("project"))
        self.assertEqual(set(rows.keys()), {"proj-alpha", "proj-beta", "(未关联项目)"})
        a = rows["proj-alpha"]
        self.assertEqual(a["tasks"], 2)
        self.assertAlmostEqual(a["cost_usd"], 0.14, places=6)
        self.assertEqual(a["tokens_estimated"], 500)
        b = rows["proj-beta"]
        self.assertEqual(b["tasks"], 2)
        self.assertAlmostEqual(b["cost_usd"], 0.50, places=6)
        self.assertAlmostEqual(b["est_cost_usd"], 0.75, places=6)
        none = rows["(未关联项目)"]
        self.assertEqual(none["tasks"], 1)
        self.assertEqual(none["cost_unmatched_tasks"], 1)
        self.assertIsNone(none["est_cost_usd"])

    def test_dim_task(self):
        self._seed()
        res = cost_report.cost_summary("task")
        rows = self._by_key(res)
        self.assertEqual(set(rows.keys()),
                         {"r1/t1", "r1/t2", "r2/t1", "r2/t2", "r3/t1"})
        for k in rows:
            self.assertEqual(rows[k]["tasks"], 1, k)
        t2 = rows["r1/t2"]
        self.assertEqual(t2["failed"], 1)
        self.assertEqual(t2["retried_tasks"], 1)
        self.assertEqual(t2["retry_count"], 2)
        self.assertEqual(t2["tokens_estimated"], 500)
        self.assertEqual(t2["tokens_exact"], 0)
        self.assertAlmostEqual(t2["cost_approx_usd"], 0.04, places=6)
        self.assertAlmostEqual(t2["est_cost_usd"], 0.046667, places=5)
        self.assertAlmostEqual(t2["cost_gap_usd"], 0.006667, places=5)
        unmatched = rows["r2/t2"]
        self.assertEqual(unmatched["cost_unmatched_tasks"], 1)
        self.assertAlmostEqual(unmatched["cost_usd"], 0.0, places=6)
        self.assertAlmostEqual(unmatched["est_cost_usd"], 0.25, places=6)
        self.assertIsNone(unmatched["cost_gap_pct"], "实际成本为 0 时百分比无定义（null）")

    def test_dim_status(self):
        self._seed()
        rows = self._by_key(cost_report.cost_summary("status"))
        self.assertEqual(set(rows.keys()), {"success", "failed", "blocked"})
        ok = rows["success"]
        self.assertEqual(ok["tasks"], 2)
        self.assertAlmostEqual(ok["cost_usd"], 0.60, places=6)
        self.assertAlmostEqual(ok["cost_exact_usd"], 0.60, places=6)
        self.assertEqual(ok["tokens_exact"], 3000)
        fail = rows["failed"]
        self.assertEqual(fail["tasks"], 2)
        self.assertEqual(fail["cost_unmatched_tasks"], 1)
        self.assertEqual(fail["cost_approx_tasks"], 1)
        self.assertAlmostEqual(fail["cost_usd"], 0.04, places=5)
        self.assertAlmostEqual(fail["est_cost_usd"], 0.296667, places=5)
        blk = rows["blocked"]
        self.assertEqual(blk["tasks"], 1)
        self.assertEqual(blk["tokens_unknown_tasks"], 1)
        self.assertIsNone(blk["est_cost_usd"])

    def test_dim_retry_buckets(self):
        self._seed()
        rows = self._by_key(cost_report.cost_summary("retry"))
        self.assertEqual(set(rows.keys()), {"0", "1", "2+"})
        self.assertEqual(rows["0"]["tasks"], 2)     # r1/t1, r3/t1
        self.assertAlmostEqual(rows["0"]["cost_usd"], 0.10, places=6)
        self.assertEqual(rows["1"]["tasks"], 2)     # r2/t1, r2/t2
        self.assertAlmostEqual(rows["1"]["cost_usd"], 0.50, places=6)
        self.assertEqual(rows["2+"]["tasks"], 1)    # r1/t2
        self.assertEqual(rows["2+"]["retry_count"], 2)
        self.assertEqual(rows["2+"]["retried_tasks"], 1)
        self.assertAlmostEqual(rows["2+"]["cost_usd"], 0.04, places=6)

    # ── 估算 vs 实际 / token 三态 / totals 对账 ─────────────────────────

    def test_totals_equal_sum_of_rows_for_every_dim(self):
        self._seed()
        for dim in cost_report.DIMS:
            res = cost_report.cost_summary(dim, limit=1000)
            tot = res["totals"]
            for k in _SUM_KEYS:
                got = sum(float(r.get(k) or 0) for r in res["rows"])
                self.assertAlmostEqual(got, float(tot.get(k) or 0), places=5,
                                       msg="dim=%s key=%s 分组合计 != totals" % (dim, k))
            est_sum = sum(float(r["est_cost_usd"]) for r in res["rows"]
                          if r.get("est_cost_usd") is not None)
            self.assertAlmostEqual(est_sum, float(tot["est_cost_usd"]), places=5,
                                   msg="dim=%s est 估算合计 != totals" % dim)
        tot = cost_report.cost_summary("agent")["totals"]
        self.assertEqual(tot["tasks"], 5)
        self.assertEqual(tot["tokens_total"], 4500)
        self.assertEqual((tot["tokens_exact"], tot["tokens_estimated"]), (4000, 500))
        self.assertAlmostEqual(tot["cost_usd"], 0.64, places=6)
        self.assertEqual(tot["cost_coverage"], 0.6)
        self.assertEqual(tot["est_unpriced_tasks"], 1)
        self.assertAlmostEqual(tot["est_cost_usd"], 0.89, places=5)
        self.assertAlmostEqual(tot["cost_gap_usd"], 0.25, places=5)
        self.assertEqual(tot["cost_gap_pct"], 39.06)

    def test_legacy_token_source_fallback(self):
        # 旧行 tokens_source=''：按 tokens_estimated 列回落归类（与 tasks.task_stats 同口径）
        self._mk_task("r9", "t1", agent_id="legacy", model="m-x", status="success",
                      attempts=0, spent_tokens=300, tokens_source="",
                      tokens_estimated=1, duration_ms=10)
        self._mk_task("r9", "t2", agent_id="legacy", model="m-x", status="success",
                      attempts=0, spent_tokens=700, tokens_source="",
                      tokens_estimated=0, duration_ms=10)
        rows = self._by_key(cost_report.cost_summary("agent"))
        lg = rows["legacy"]
        self.assertEqual(lg["tokens_estimated"], 300)
        self.assertEqual(lg["tokens_exact"], 700)
        self.assertEqual(lg["tokens_total"], 1000)
        self.assertIsNone(lg["est_cost_usd"], "没有已回填成本的任务 ⇒ 无单价 ⇒ null")

    def test_attempt_level_aggregates(self):
        self._seed()
        self._mk_attempt("r1", "t1", "r1:t1:1", status="retry",
                         retry_reason="verify_fail", tokens=300, cost=0.01)
        self._mk_attempt("r1", "t1", "r1:t1:2", status="success",
                         retry_reason="", tokens=700, cost=0.09)
        self._mk_attempt("r1", "t2", "r1:t2:1", status="failed",
                         retry_reason="timeout", tokens=500)
        self._mk_attempt("r2", "t1", "r2:t1:1", agent_id="codex", model="m-b",
                         status="success", tokens=2000, cost=0.50)
        rows = self._by_key(cost_report.cost_summary("agent"))
        c = rows["claude"]
        self.assertEqual(c["attempts"], 3)
        self.assertEqual(c["attempt_success"], 1)
        self.assertEqual(c["attempt_failed"], 2)
        self.assertEqual(c["attempt_retried"], 2)
        self.assertEqual(c["attempt_tokens"], 1500)
        self.assertAlmostEqual(c["attempt_cost"], 0.10, places=6)
        self.assertEqual(c["attempt_cost_reported"], 2)
        x = rows["codex"]
        self.assertEqual(x["attempts"], 1)
        self.assertEqual(x["attempt_success"], 1)
        self.assertEqual(x["attempt_cost_reported"], 1)
        self.assertAlmostEqual(x["attempt_cost"], 0.50, places=6)
        tot = cost_report.cost_summary("agent")["totals"]
        self.assertEqual(tot["attempts"], 4)
        self.assertAlmostEqual(tot["attempt_cost"], 0.60, places=6)

    def test_filters_run_id_since_until(self):
        self._seed()
        res = cost_report.cost_summary("agent", run_id="r1")
        self.assertEqual(res["totals"]["tasks"], 2)
        self.assertEqual(set(self._by_key(res).keys()), {"claude"})
        since = cost_report.cost_summary("agent", since="2026-12-20T12:00:00+00:00")
        self.assertEqual(since["totals"]["tasks"], 3)
        until = cost_report.cost_summary("agent", until="2026-12-20T12:00:00+00:00")
        self.assertEqual(until["totals"]["tasks"], 2)
        self.assertEqual(until["filters"]["until"], "2026-12-20T12:00:00+00:00")

    def test_limit_truncates_and_flags(self):
        self._seed()
        res = cost_report.cost_summary("task", limit=2)
        self.assertEqual(len(res["rows"]), 2)
        self.assertTrue(res["truncated"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["totals"]["tasks"], 5, "totals 始终是全量口径，不随 limit 截断")
        full = cost_report.cost_summary("task", limit=50)
        self.assertFalse(full["truncated"])

    def test_empty_db_totals_are_honest(self):
        res = cost_report.cost_summary("agent")
        self.assertEqual(res["rows"], [])
        self.assertFalse(res["truncated"])
        tot = res["totals"]
        self.assertEqual(tot["tasks"], 0)
        self.assertIsNone(tot["cost_per_success_usd"])
        self.assertIsNone(tot["cost_coverage"])
        self.assertIsNone(tot["est_cost_usd"])

    def test_unknown_dim_raises(self):
        with self.assertRaises(ValueError):
            cost_report.cost_summary("nope")

    # ── 路由与权限表 ────────────────────────────────────────────────────

    def test_route_summary(self):
        self._seed()
        c = self._client()
        r = c.get("/api/costs/summary?dim=model")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["dim"], "model")
        self.assertEqual(body["count"], 3)
        self.assertEqual(body["totals"]["tasks"], 5)
        for k in ("cost_usd", "est_cost_usd", "tokens_exact", "tokens_estimated",
                  "cost_unmatched_tasks", "cost_coverage"):
            self.assertIn(k, body["totals"])
            self.assertIn(k, body["rows"][0])
        self.assertIn("definitions", body)
        self.assertNotIn("est_sum", body["rows"][0], "内部中间列不对外泄漏")
        r2 = c.get("/api/costs/summary?dim=agent&run_id=r2")
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["totals"]["tasks"], 2)
        self.assertEqual(r2.json()["count"], 1)

    def test_route_validation(self):
        c = self._client()
        self.assertEqual(c.get("/api/costs/summary?dim=bogus").status_code, 400)
        self.assertEqual(c.get("/api/costs/summary?limit=0").status_code, 422)
        self.assertEqual(c.get("/api/costs/summary?limit=1001").status_code, 422)

    def test_route_declared_in_authz_read_table(self):
        self.assertEqual(
            authz.READ_ROUTE_SCOPES.get(("cost_report", "GET", "/api/costs/summary")),
            "project.read")
        paths = [getattr(r, "path", "") for r in cost_report.router.routes]
        self.assertIn("/api/costs/summary", paths)


if __name__ == "__main__":
    unittest.main()
