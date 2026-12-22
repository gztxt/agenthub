#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T6-05 自动告警（alerts.evaluate/collect + GET /api/alerts + backup_verify 状态文件）。

验收口径（任务书 T6-05）：无进展任务、agent 反复失败、记忆后端不可用、DB 锁、积压、
authz 异常、预算超支、备份失败、运行版本≠git HEAD —— **每条告警可触发、可查原因**。

守的不变量：
1. 9 条规则恒定全部返回（含未触发），每条都有 triggered/reason/details —— 没告警也说得清为什么。
2. 每条规则都有一组「触发」用例 + 一组「不触发」用例；证据缺失时写 `未评估：…`，
   不伪装成正常，也不乱报（如无备份状态文件 ⇒ 不判失败）。
3. 阈值可经 thresholds 覆盖（默认值来自 ALERT_* 环境变量）。
4. `scripts/backup_verify.py backup` 成功/失败都会写 `<src>/backup_state.json`，
   `alerts.collect()` 读取该文件驱动 backup_failed 规则（真实读写闭环）。
5. 路由 GET /api/alerts 只读返回 9 条；读权限表声明 ("alerts","GET","/api/alerts") → system.admin。

零宿主依赖：tmp 库、TestClient 仅内存 ASGI、不起服务、不 import src.main。**不允许 SKIP**。
"""
import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3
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

import alerts           # noqa: E402
import authz            # noqa: E402
import cost_backfill    # noqa: E402
import tasks            # noqa: E402

_NOW = "2026-12-21T12:00:00+00:00"
_RULE_IDS = (
    "task_stalled", "agent_repeated_failure", "memory_backend_unavailable",
    "db_locked", "task_backlog", "authz_anomaly", "budget_exceeded",
    "backup_failed", "version_drift", "model_health_degraded",
)


def _clean_health():
    return {
        "running_matches_head": True, "code_stale": False, "needs_restart": False,
        "git_sha_boot": "abc123", "git_sha_now": "abc123", "version": "0.13.255",
        "memory_backend": {"state": "ok", "stale": False, "age_s": 1.0},
        "authz": {"state": "ok", "unscoped": 0, "enforce_errors": 0, "reason": None},
        "model_health": {"verdict": "green", "problems": [],
                         "layers": {"registry": "ok", "canary": "ok", "l4": "ok"},
                         "counts": {"registry_watched": 9, "canary_failed": 0}},
    }


def _clean_backup():
    return {"status": "ok", "at": "2026-12-21T11:00:00+00:00", "dest": "/tmp/bk"}


class _AlertCase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0alert-"))
        os.environ["DATA_DIR"] = str(self.tmp)
        os.environ["TERM_TOKEN"] = "unit-token"
        for k in ("ALERT_STALL_MIN", "ALERT_AGENT_FAIL_N", "ALERT_AGENT_FAIL_WINDOW_H",
                  "ALERT_BACKLOG_MAX", "ALERT_BACKUP_MAX_H", "ALERT_BACKUP_STATE"):
            os.environ.pop(k, None)
        os.environ.pop("HUB_ASK_PREFIXES", None)
        os.environ.pop("HUB_ASK_HIGH_RISK", None)
        self._prev_conn = db._conn
        db.init_db(self.tmp / "hub.db")
        tasks.ensure_schema()
        import tasks_runner
        tasks_runner.ensure_task_columns()   # 补 lease/heartbeat_at 列（生产由 runner 启动时保证）
        cost_backfill.ensure_schema(db)
        self.addCleanup(self._restore)

    def _restore(self):
        try:
            if db._conn is not None and db._conn is not self._prev_conn:
                db._conn.close()
        finally:
            db._conn = self._prev_conn
            alerts.set_health_provider(None)
            os.environ.clear()
            os.environ.update(self._env)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.middleware("http")(writeauth.write_gate)
        app.include_router(alerts.router)
        return TestClient(app)

    def _mk_task(self, run_id, task_id, **kw):
        row = {
            "run_id": run_id, "task_id": task_id, "trace_id": run_id,
            "goal": "g", "prompt": "p", "agent_id": "claude", "status": "pending",
            "created_at": _NOW, "updated_at": _NOW,
        }
        row.update(kw)
        cols = ",".join(row.keys())
        db.execute("INSERT INTO tasks(%s) VALUES(%s)"
                   % (cols, ",".join("?" * len(row))), tuple(row.values()))

    def _run(self, health=None, **kw):
        h = _clean_health() if health is None else health
        kw.setdefault("backup", _clean_backup())
        kw.setdefault("db_lock", {"locked": False, "ms": 1.0})
        res = alerts.collect(h, now=_NOW, **kw)
        return res, {a["id"]: a for a in res["alerts"]}

    # ── 规则清单与全量结构 ──────────────────────────────────────────────

    def test_rule_inventory_all_rules_and_clean_state(self):
        res, by = self._run()
        self.assertTrue(res["ok"])
        self.assertEqual(res["schema"], "alerts/1")
        self.assertEqual(tuple(a["id"] for a in res["alerts"]), _RULE_IDS)
        for a in res["alerts"]:
            for k in ("id", "title", "severity", "triggered", "reason", "details"):
                self.assertIn(k, a)
            self.assertIsInstance(a["triggered"], bool)
            self.assertTrue(a["reason"], "未触发也必须写清原因：%s" % a["id"])
        self.assertEqual(res["active"], [])
        self.assertEqual(res["active_count"], 0)
        self.assertEqual(res["thresholds"]["stall_min"], 30.0)
        self.assertEqual(res["thresholds"]["agent_fail_n"], 3)
        self.assertEqual(res["thresholds"]["backlog_max"], 20)
        self.assertEqual(res["checked_at"], _NOW)

    # ── 10. 模型健康（watch × canary × L4 → 一条告警） ──────────────────

    def test_model_health_degrades_on_real_problems(self):
        h = _clean_health()
        h["model_health"] = {
            "verdict": "degraded",
            "layers": {"registry": "ok", "canary": "degraded", "l4": "ok"},
            "counts": {"registry_watched": 9, "canary_failed": 2, "l4_problems": 0},
            "problems": [
                {"layer": "canary", "model": "raccoon/raccoon-090dd3",
                 "detail": "http_400 商汤小浣熊: 积分余额不足"},
                {"layer": "canary", "model": "dumate/deepseek-v4-pro",
                 "detail": "http_403 model_access_denied"},
            ],
        }
        res, by = self._run(h)
        a = by["model_health_degraded"]
        self.assertTrue(a["triggered"])
        self.assertEqual(a["severity"], "warning")
        self.assertIn("调不通 2 个", a["reason"])
        self.assertIn("积分余额不足", a["details"]["canary_failed"][0]["detail"])
        self.assertEqual(a["details"]["problems_total"], 2)
        self.assertEqual(res["active"], ["model_health_degraded"])

    def test_model_health_clean_is_silent(self):
        res, by = self._run()
        a = by["model_health_degraded"]
        self.assertFalse(a["triggered"])
        self.assertIn("无异常", a["reason"])
        self.assertEqual(res["active"], [])

    def test_model_health_missing_is_unassessed(self):
        h = _clean_health()
        h.pop("model_health", None)
        _, by = self._run(h)
        a = by["model_health_degraded"]
        self.assertFalse(a["triggered"])
        self.assertTrue(a["reason"].startswith("未评估"))

    # ── 1. 无进展任务 ───────────────────────────────────────────────────

    def test_stalled_task_triggers(self):
        self._mk_task("r1", "t1", status="running", agent_id="claude",
                      heartbeat_at="2026-12-21T10:00:00+00:00",
                      updated_at="2026-12-21T10:00:00+00:00")
        self._mk_task("r1", "t2", status="verifying",
                      updated_at="2026-12-21T09:00:00+00:00")
        self._mk_task("r1", "t3", status="running",
                      updated_at="2026-12-21T11:50:00+00:00")      # 新鲜
        self._mk_task("r1", "t4", status="success",
                      updated_at="2026-12-21T08:00:00+00:00")      # 非活跃态
        res, by = self._run()
        a = by["task_stalled"]
        self.assertTrue(a["triggered"])
        self.assertIn("task_stalled", res["active"])
        self.assertEqual(a["details"]["count"], 2)
        self.assertEqual(a["details"]["threshold_min"], 30.0)
        ids = {(s["run_id"], s["task_id"]) for s in a["details"]["sample"]}
        self.assertEqual(ids, {("r1", "t1"), ("r1", "t2")})
        self.assertIn("2 个", a["reason"])

    def test_stalled_threshold_override(self):
        self._mk_task("r1", "t1", status="running",
                      updated_at="2026-12-21T09:00:00+00:00")  # 3h 前
        _, by = self._run()
        self.assertTrue(by["task_stalled"]["triggered"])
        _, by2 = self._run(thresholds={"stall_min": 240})
        self.assertFalse(by2["task_stalled"]["triggered"])
        self.assertIn("240", by2["task_stalled"]["reason"])

    # ── 2. agent 反复失败 ───────────────────────────────────────────────

    def test_agent_repeated_failure(self):
        for i in range(3):
            self._mk_task("r2", "c%d" % i, agent_id="codex", status="failed",
                          updated_at="2026-12-21T11:00:00+00:00")
        self._mk_task("r2", "k1", agent_id="claude", status="failed",
                      updated_at="2026-12-21T11:00:00+00:00")
        for i in range(3):   # 窗口外（>24h）不算
            self._mk_task("r3", "old%d" % i, agent_id="dsh", status="failed",
                          updated_at="2026-12-19T09:00:00+00:00")
        _, by = self._run()
        a = by["agent_repeated_failure"]
        self.assertTrue(a["triggered"])
        agents = {r["agent"]: int(r["n"]) for r in a["details"]["agents"]}
        self.assertEqual(agents, {"codex": 3})
        self.assertIn("codex(3)", a["reason"])
        _, by2 = self._run(thresholds={"agent_fail_n": 4})
        self.assertFalse(by2["agent_repeated_failure"]["triggered"])

    # ── 3. 记忆后端不可用 ───────────────────────────────────────────────

    def test_memory_backend_states(self):
        def health_with(mb):
            h = _clean_health()
            h["memory_backend"] = mb
            return h
        for mb, expect in (
            ({"state": "down", "error": "connection refused"}, True),
            ({"state": "degraded", "error": "401"}, True),
            ({"state": "ok", "stale": True, "age_s": 900}, True),
            ({"state": "ok", "stale": False, "age_s": 2}, False),
            ({"state": "unknown", "stale": True}, False),
        ):
            _, by = self._run(health=health_with(mb))
            a = by["memory_backend_unavailable"]
            self.assertEqual(a["triggered"], expect, msg=str(mb))
            self.assertTrue(a["reason"])
        _, by = self._run(health=health_with({"state": "down", "error": "connection refused"}))
        self.assertIn("connection refused", by["memory_backend_unavailable"]["reason"])
        h = _clean_health()
        h.pop("memory_backend")
        _, by = self._run(health=h)
        self.assertFalse(by["memory_backend_unavailable"]["triggered"])
        self.assertIn("未评估", by["memory_backend_unavailable"]["reason"])

    # ── 4. DB 锁 ────────────────────────────────────────────────────────

    def test_db_lock_rule(self):
        _, by = self._run(db_lock={"locked": True, "error": "OperationalError: database is locked"})
        a = by["db_locked"]
        self.assertTrue(a["triggered"])
        self.assertIn("locked", a["reason"])
        _, by2 = self._run(db_lock={"locked": False, "ms": 0.4})
        self.assertFalse(by2["db_locked"]["triggered"])
        _, by3 = self._run(db_lock={"locked": None, "note": "db_not_open"})
        self.assertFalse(by3["db_locked"]["triggered"])
        self.assertIn("未评估", by3["db_locked"]["reason"])

    # ── 5. 积压 ─────────────────────────────────────────────────────────

    def test_backlog_rule(self):
        for i in range(3):
            self._mk_task("r4", "p%d" % i, status="pending",
                          created_at="2026-12-21T10:00:00+00:00")
        self._mk_task("r4", "done", status="success")
        _, by = self._run(thresholds={"backlog_max": 2})
        a = by["task_backlog"]
        self.assertTrue(a["triggered"])
        self.assertEqual(a["details"]["pending"], 3)
        self.assertIn("3", a["reason"])
        _, by2 = self._run(thresholds={"backlog_max": 3})
        self.assertFalse(by2["task_backlog"]["triggered"],
                         "3 > 3 不成立，等于阈值不触发")

    # ── 6. authz 异常 ───────────────────────────────────────────────────

    def test_authz_anomaly(self):
        def h_with(az):
            h = _clean_health()
            h["authz"] = az
            return h
        _, by = self._run(health=h_with({"state": "degraded", "unscoped": 2,
                                         "enforce_errors": 0,
                                         "reason": "未声明写端点 2 条"}))
        self.assertTrue(by["authz_anomaly"]["triggered"])
        self.assertIn("未声明写端点 2 条", by["authz_anomaly"]["reason"])
        _, by2 = self._run(health=h_with({"state": "insufficient", "unscoped": 0,
                                          "enforce_errors": 0, "reason": "gaps 缺失"}))
        self.assertTrue(by2["authz_anomaly"]["triggered"])
        _, by3 = self._run(health=h_with({"state": "ok", "unscoped": 0,
                                          "enforce_errors": 0, "reason": None}))
        self.assertFalse(by3["authz_anomaly"]["triggered"])
        h = _clean_health()
        h.pop("authz")
        _, by4 = self._run(health=h)
        self.assertFalse(by4["authz_anomaly"]["triggered"])
        self.assertIn("未评估", by4["authz_anomaly"]["reason"])

    # ── 7. 预算超支 ─────────────────────────────────────────────────────

    def test_budget_exceeded(self):
        self._mk_task("r5", "token_over", status="success",
                      budget_tokens=100, spent_tokens=150)
        self._mk_task("r5", "ms_over", status="success",
                      budget_ms=1000, spent_ms=2500)
        self._mk_task("r5", "within", status="success",
                      budget_tokens=1000, spent_tokens=900,
                      budget_ms=5000, spent_ms=4000)
        _, by = self._run()
        a = by["budget_exceeded"]
        self.assertTrue(a["triggered"])
        self.assertEqual(a["details"]["count"], 2)
        ids = {(s["run_id"], s["task_id"]) for s in a["details"]["sample"]}
        self.assertEqual(ids, {("r5", "token_over"), ("r5", "ms_over")})

    def test_budget_no_overrun(self):
        self._mk_task("r5", "within", status="success",
                      budget_tokens=0, spent_tokens=999999)   # 0 = 未设预算，不算超支
        self._mk_task("r5", "within2", status="success",
                      budget_tokens=100, spent_tokens=100)    # 恰好等于不算超
        _, by = self._run()
        self.assertFalse(by["budget_exceeded"]["triggered"])
        self.assertEqual(by["budget_exceeded"]["details"]["count"], 0)

    # ── 8. 备份失败 ─────────────────────────────────────────────────────

    def test_backup_rule(self):
        _, by = self._run(backup={"status": "failed", "at": _NOW, "error": "disk full"})
        a = by["backup_failed"]
        self.assertTrue(a["triggered"])
        self.assertIn("disk full", a["reason"])
        _, by2 = self._run(backup=_clean_backup())
        self.assertFalse(by2["backup_failed"]["triggered"])
        self.assertEqual(by2["backup_failed"]["details"]["age_h"], 1.0)
        _, by3 = self._run(backup={"status": "ok", "at": "2026-12-18T00:00:00+00:00"})
        self.assertTrue(by3["backup_failed"]["triggered"])
        self.assertIn("过期", by3["backup_failed"]["reason"])
        _, by4 = self._run(backup={})
        self.assertFalse(by4["backup_failed"]["triggered"])
        self.assertIn("无备份状态证据", by4["backup_failed"]["reason"])
        _, by5 = self._run(backup={"status": "weird"})
        self.assertFalse(by5["backup_failed"]["triggered"])
        self.assertIn("无法识别", by5["backup_failed"]["reason"])

    def test_backup_verify_writes_state_file_roundtrip(self):
        spec = importlib.util.spec_from_file_location(
            "backup_verify_mod", str(_REPO / "scripts" / "backup_verify.py"))
        bv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bv)
        src = self.tmp / "srcdata"
        src.mkdir()
        c = sqlite3.connect(str(src / "agents.db"))
        c.execute("CREATE TABLE t(x)")
        c.commit()
        c.close()
        import argparse
        rc = bv.cmd_backup(argparse.Namespace(src=str(src), dest=str(self.tmp / "bk"),
                                             dbs="agents.db"))
        self.assertEqual(rc, 0)
        st = json.loads((src / "backup_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["dbs"], ["agents.db"])
        self.assertEqual(st["tables"], {"agents.db": 1})
        # alerts 从 DATA_DIR/backup_state.json 读到它 ⇒ 不告警
        os.environ["DATA_DIR"] = str(src)
        res = alerts.collect(_clean_health(), now="2026-12-21T12:00:00+00:00",
                             db_lock={"locked": False, "ms": 1.0})
        bk = {a["id"]: a for a in res["alerts"]}["backup_failed"]
        self.assertFalse(bk["triggered"])
        self.assertEqual(bk["details"]["age_h"] is not None, True)

        # 失败路径：源库不存在 ⇒ 写 failed 状态并抛出 ⇒ 告警触发
        bad = self.tmp / "badsrc"
        bad.mkdir()
        with self.assertRaises(Exception):
            bv.cmd_backup(argparse.Namespace(src=str(bad), dest=str(self.tmp / "bk2"),
                                             dbs="agents.db"))
        st2 = json.loads((bad / "backup_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st2["status"], "failed")
        self.assertIn("FileNotFoundError", st2["error"])
        os.environ["DATA_DIR"] = str(bad)
        res2 = alerts.collect(_clean_health(), now="2026-12-21T12:00:00+00:00",
                              db_lock={"locked": False, "ms": 1.0})
        bk2 = {a["id"]: a for a in res2["alerts"]}["backup_failed"]
        self.assertTrue(bk2["triggered"])
        self.assertIn("FileNotFoundError", bk2["reason"])

    # ── 9. 运行版本≠git HEAD ────────────────────────────────────────────

    def test_version_drift(self):
        def h_with(**kw):
            h = _clean_health()
            h.update(kw)
            return h
        cases = [
            (h_with(running_matches_head=False, git_sha_boot="aaa", git_sha_now="bbb"), True),
            (h_with(code_stale=True, needs_restart=True,
                    code_stale_reason="worktree != boot"), True),
            (h_with(needs_restart=True), True),
            (h_with(), False),
        ]
        for h, expect in cases:
            _, by = self._run(health=h)
            self.assertEqual(by["version_drift"]["triggered"], expect, msg=str(h)[:120])
        _, by = self._run(health=h_with(running_matches_head=False, git_sha_boot="aaa",
                                        git_sha_now="bbb"))
        det = by["version_drift"]["details"]
        self.assertEqual(det["git_sha_boot"], "aaa")
        self.assertEqual(det["git_sha_now"], "bbb")
        self.assertIn("running_matches_head=False", by["version_drift"]["reason"])
        _, by2 = self._run(health={})
        self.assertFalse(by2["version_drift"]["triggered"])
        self.assertIn("未评估", by2["version_drift"]["reason"])

    # ── 默认采集 / 路由 / 权限表 ─────────────────────────────────────────

    def test_collect_default_smoke(self):
        res = alerts.collect()
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["alerts"]), 10)
        by = {a["id"]: a for a in res["alerts"]}
        self.assertFalse(by["db_locked"]["triggered"], "临时库写锁探测应正常")
        self.assertFalse(by["backup_failed"]["triggered"])
        self.assertIn("无备份状态证据", by["backup_failed"]["reason"])
        self.assertFalse(by["task_stalled"]["triggered"])

    def test_route_alerts(self):
        self._mk_task("r9", "p1", status="pending")
        alerts.set_health_provider(lambda req: _clean_health())
        c = self._client()
        r = c.get("/api/alerts")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["schema"], "alerts/1")
        self.assertEqual(len(body["alerts"]), 10)
        self.assertEqual(tuple(a["id"] for a in body["alerts"]), _RULE_IDS)
        self.assertNotIn("memory_backend_unavailable", body["active"])
        # provider 返回记忆后端 down ⇒ 对应告警进入 active
        h = _clean_health()
        h["memory_backend"] = {"state": "down", "error": "refused"}
        alerts.set_health_provider(lambda req: h)
        r2 = c.get("/api/alerts")
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertIn("memory_backend_unavailable", r2.json()["active"])

    def test_route_declared_in_authz_read_table(self):
        self.assertEqual(
            authz.READ_ROUTE_SCOPES.get(("alerts", "GET", "/api/alerts")),
            "system.admin")
        paths = [getattr(r, "path", "") for r in alerts.router.routes]
        self.assertIn("/api/alerts", paths)


if __name__ == "__main__":
    unittest.main()
