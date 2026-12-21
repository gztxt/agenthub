#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T1-03 高危操作审批闭环。

守的判据：
1. 六类高危操作（删除数据 / 系统配置 / 安装工具 / GitHub push / 外部消息 /
   生产变更）纳入内置审批；`HUB_ASK_HIGH_RISK=0|false|off|no` 可整体关闭。
2. 读方法（GET/HEAD/OPTIONS）不触发 ASK，避免 GET /api/settings 被误拦 202。
3. 票据一次性、绑定 (method, path, actor, query+body 摘要)、带 TTL。
4. 经 write_gate 端到端覆盖五项验收：无票拒绝 / 过期票拒绝 / 参数不符拒绝 /
   二次使用拒绝 / 伪造票拒绝。
5. SQLite 落盘持久化 params_hash，旧库自动补列。
"""
import asyncio
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

os.environ.setdefault("HUB_TEST_MODE", "1")

import approvals  # noqa: E402
import authfix  # noqa: E402
import writeauth  # noqa: E402

authfix.install()

_HEADERS = {"x-hub-token": "unit-token"}


class _Base(unittest.TestCase):
    def setUp(self):
        approvals.reset()
        self._env = dict(os.environ)
        os.environ["TERM_TOKEN"] = "unit-token"
        os.environ["APPROVALS_STORE"] = "memory"
        os.environ.pop("HUB_ASK_PREFIXES", None)
        os.environ.pop("HUB_ASK_HIGH_RISK", None)
        self.addCleanup(self._restore)

    def _restore(self):
        approvals.reset()
        os.environ.clear()
        os.environ.update(self._env)


def _mk_request(method, path, query="", headers=None, body=b""):
    from starlette.requests import Request
    scope = {"type": "http", "method": method, "path": path,
             "query_string": query.encode(),
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
             "client": ("127.0.0.1", 12345)}
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": body, "more_body": False}
    return Request(scope, receive)


class TestHighRiskClassification(_Base):
    def test_six_categories(self):
        cases = (
            ("安装工具", "POST", "/api/apps/foo/install"),
            ("安装工具", "POST", "/api/skill/install"),
            ("安装工具", "POST", "/api/apps/foo/update"),
            ("GitHub push", "POST", "/api/github/push"),
            ("GitHub push", "POST", "/api/git/push/ref"),
            ("外部消息", "POST", "/api/notify/send"),
            ("外部消息", "POST", "/api/webhook/x"),
            ("外部消息", "POST", "/api/feishu/send"),
            ("生产变更", "POST", "/api/system/restart"),
            ("生产变更", "POST", "/api/deploy/prod"),
            ("生产变更", "POST", "/api/jobs/run"),
            ("系统配置", "PUT", "/api/settings/foo"),
            ("系统配置", "POST", "/api/users/add"),
            ("删除数据", "DELETE", "/api/memory/l2/item"),
        )
        for cat, method, path in cases:
            with self.subTest(cat=cat, method=method, path=path):
                self.assertEqual(approvals.high_risk_category(path, method), cat)

    def test_non_high_risk_write_is_none(self):
        self.assertIsNone(approvals.high_risk_category("/api/memory/l2", "POST"))
        self.assertIsNone(approvals.high_risk_category("/api/mcpgw/servers/x", "PUT"))

    def test_read_methods_never_classified(self):
        for m in ("GET", "HEAD", "OPTIONS"):
            with self.subTest(method=m):
                self.assertIsNone(approvals.high_risk_category("/api/settings", m))
        self.assertIsNone(approvals.ask_reason("/api/settings", "GET"))

    def test_default_on_and_ask_reason_names_category(self):
        self.assertTrue(approvals.high_risk_enabled())
        why = approvals.ask_reason("/api/settings/theme", "PUT")
        self.assertIsNotNone(why)
        self.assertIn("系统配置", why)
        self.assertIn("高危操作", why)

    def test_env_kill_switch(self):
        for val in ("0", "false", "FALSE", "off", "no", " no "):
            with self.subTest(val=val):
                os.environ["HUB_ASK_HIGH_RISK"] = val
                self.assertFalse(approvals.high_risk_enabled())
                self.assertIsNone(approvals.ask_reason("/api/settings/theme", "PUT"))
        for val in ("1", "true", "yes", "on", ""):
            with self.subTest(val=val):
                os.environ["HUB_ASK_HIGH_RISK"] = val
                self.assertTrue(approvals.high_risk_enabled())
                self.assertIsNotNone(approvals.ask_reason("/api/settings/theme", "PUT"))

    def test_custom_prefix_still_wins(self):
        os.environ["HUB_ASK_HIGH_RISK"] = "0"
        os.environ["HUB_ASK_PREFIXES"] = "/api/custom"
        why = approvals.ask_reason("/api/custom/x", "POST")
        self.assertIsNotNone(why)
        self.assertIn("/api/custom", why)


class TestParamsDigest(_Base):
    def test_deterministic_and_sensitive(self):
        a = approvals.params_digest("a=1", b"body")
        self.assertEqual(a, approvals.params_digest("a=1", "body"))
        self.assertEqual(len(a), 64)
        self.assertNotEqual(a, approvals.params_digest("a=2", b"body"))
        self.assertNotEqual(a, approvals.params_digest("a=1", b"body2"))
        self.assertEqual(approvals.params_digest(), approvals.params_digest("", b""))
        self.assertNotEqual(approvals.params_digest("", b"x"),
                            approvals.params_digest("x", b""))


class TestGateHighRisk(_Base):
    def _gate(self, method, path, headers=None, query="", body=b""):
        called = {"n": 0}

        async def call_next(_req):
            called["n"] += 1
            return "DOWNSTREAM"

        req = _mk_request(method, path, query=query,
                          headers=headers if headers is not None else _HEADERS,
                          body=body)
        out = asyncio.run(writeauth.write_gate(req, call_next))
        return out, called

    def _payload(self, out):
        return json.loads(out.body)

    # ── 验收五项 ────────────────────────────────────────────────
    def test_no_ticket_rejected(self):
        out, called = self._gate("POST", "/api/settings/theme", body=b'{"theme":"dark"}')
        self.assertEqual(out.status_code, 202)
        self.assertEqual(called["n"], 0, "无票不得执行下游")
        p = self._payload(out)
        self.assertTrue(p["requires_approval"])
        self.assertIn("系统配置", p["detail"])

    def test_expired_ticket_rejected(self):
        out, _ = self._gate("POST", "/api/skill/install", body=b'{"name":"x"}')
        aid = self._payload(out)["approval"]["id"]
        tk = approvals.approve(
            aid, now=time.time() - approvals.TTL_S - 10)["ticket"]
        out2, called = self._gate(
            "POST", "/api/skill/install",
            headers={**_HEADERS, "x-hub-approval": "%s:%s" % (aid, tk)},
            body=b'{"name":"x"}')
        self.assertEqual(out2.status_code, 202)
        self.assertEqual(called["n"], 0, "过期票不得执行下游")
        why = self._payload(out2)["why"]
        self.assertIn("TTL", why)

    def test_params_mismatch_rejected(self):
        # body 不一致
        out, _ = self._gate("POST", "/api/settings/theme", body=b'{"theme":"dark"}')
        aid = self._payload(out)["approval"]["id"]
        tk = approvals.approve(aid)["ticket"]
        out2, called = self._gate(
            "POST", "/api/settings/theme",
            headers={**_HEADERS, "x-hub-approval": "%s:%s" % (aid, tk)},
            body=b'{"theme":"evil"}')
        self.assertEqual(out2.status_code, 202)
        self.assertEqual(called["n"], 0, "参数不符不得执行下游")
        self.assertIn("参数不符", self._payload(out2)["why"])

        # query 不一致
        out3, _ = self._gate("PUT", "/api/settings/theme?x=1", body=b"{}")
        aid3 = self._payload(out3)["approval"]["id"]
        tk3 = approvals.approve(aid3)["ticket"]
        out4, called4 = self._gate(
            "PUT", "/api/settings/theme?x=2",
            headers={**_HEADERS, "x-hub-approval": "%s:%s" % (aid3, tk3)},
            body=b"{}")
        self.assertEqual(out4.status_code, 202)
        self.assertEqual(called4["n"], 0, "query 不符不得执行下游")
        self.assertIn("参数不符", self._payload(out4)["why"])

    def test_second_use_rejected(self):
        out, _ = self._gate("POST", "/api/settings/theme", body=b'{"theme":"dark"}')
        aid = self._payload(out)["approval"]["id"]
        tk = approvals.approve(aid)["ticket"]
        h = {**_HEADERS, "x-hub-approval": "%s:%s" % (aid, tk)}
        first, c1 = self._gate("POST", "/api/settings/theme", headers=h,
                               body=b'{"theme":"dark"}')
        self.assertEqual(first, "DOWNSTREAM")
        self.assertEqual(c1["n"], 1)
        out2, c2 = self._gate("POST", "/api/settings/theme", headers=h,
                              body=b'{"theme":"dark"}')
        self.assertEqual(c2["n"], 0, "二次使用不得再次执行")
        self.assertEqual(out2.status_code, 202)
        self.assertIn("一次性", self._payload(out2)["why"])

    def test_forged_ticket_rejected(self):
        out, _ = self._gate("DELETE", "/api/memory/l2/item/42")
        aid = self._payload(out)["approval"]["id"]
        tk = approvals.approve(aid)["ticket"]
        forged = tk[:-1] + ("A" if tk[-1] != "A" else "B")
        out2, called = self._gate(
            "DELETE", "/api/memory/l2/item/42",
            headers={**_HEADERS, "x-hub-approval": "%s:%s" % (aid, forged)})
        self.assertEqual(out2.status_code, 202)
        self.assertEqual(called["n"], 0, "伪造票不得执行下游")
        self.assertIn("票据不匹配", self._payload(out2)["why"])

    # ── 读方法不拦 ───────────────────────────────────────────────
    def test_get_settings_passes_through(self):
        out, called = self._gate("GET", "/api/settings", headers=_HEADERS)
        self.assertEqual(out, "DOWNSTREAM")
        self.assertEqual(called["n"], 1)

    # ── 关闭开关回退 ────────────────────────────────────────────
    def test_kill_switch_disables_gate(self):
        os.environ["HUB_ASK_HIGH_RISK"] = "0"
        out, called = self._gate("PUT", "/api/settings/theme", body=b"{}")
        self.assertEqual(out, "DOWNSTREAM")
        self.assertEqual(called["n"], 1)

    def test_valid_ticket_with_query_and_body_commits(self):
        out, _ = self._gate("PUT", "/api/settings/theme?x=1", body=b'{"a":1}')
        aid = self._payload(out)["approval"]["id"]
        tk = approvals.approve(aid)["ticket"]
        out2, called = self._gate(
            "PUT", "/api/settings/theme?x=1",
            headers={**_HEADERS, "x-hub-approval": "%s:%s" % (aid, tk)},
            body=b'{"a":1}')
        self.assertEqual(out2, "DOWNSTREAM")
        self.assertEqual(called["n"], 1)


class TestApprovalsParamsHash(_Base):
    def test_match_and_mismatch(self):
        ph = approvals.params_digest("q=1", b"body")
        aid = approvals.create("POST", "/api/x", "user:alice", "ask", {},
                               params_hash=ph)["id"]
        tk = approvals.approve(aid)["ticket"]
        ok, why = approvals.verify_and_consume(
            aid, tk, "POST", "/api/x", "user:alice", params_hash=ph)
        self.assertTrue(ok, why)

        aid2 = approvals.create("POST", "/api/x", "user:alice", "ask", {},
                                params_hash=ph)["id"]
        tk2 = approvals.approve(aid2)["ticket"]
        ok2, why2 = approvals.verify_and_consume(
            aid2, tk2, "POST", "/api/x", "user:alice",
            params_hash=approvals.params_digest("q=2", b"body"))
        self.assertFalse(ok2)
        self.assertIn("参数不符", why2)

    def test_legacy_record_without_hash_still_compatible_by_legacy_caller(self):
        aid = approvals.create("POST", "/api/x", "user:alice", "ask", {})["id"]
        tk = approvals.approve(aid)["ticket"]
        ok, why = approvals.verify_and_consume(aid, tk, "POST", "/api/x", "user:alice")
        self.assertTrue(ok, why)

    def test_legacy_record_rejected_when_gate_supplies_hash(self):
        aid = approvals.create("POST", "/api/x", "user:alice", "ask", {})["id"]
        tk = approvals.approve(aid)["ticket"]
        ok, why = approvals.verify_and_consume(
            aid, tk, "POST", "/api/x", "user:alice",
            params_hash=approvals.params_digest("", b"body"))
        self.assertFalse(ok)
        self.assertIn("参数不符", why)


class TestSqliteParamsHashPersistence(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        os.environ["APPROVALS_STORE"] = "sqlite"
        os.environ["HUB_TEST_MODE"] = "1"
        self._td = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self._td.name) / "hub.db"
        import db
        self.db = db
        db.init_db(self.db_path)
        approvals.reset()
        self.addCleanup(self._restore)

    def _restore(self):
        try:
            approvals.reset()
        finally:
            os.environ.clear()
            os.environ.update(self._env)
            self._td.cleanup()

    def test_params_hash_persists_and_mismatch_rejected(self):
        ph = approvals.params_digest("", b"body")
        aid = approvals.create("POST", "/api/settings/x", "user:alice", "ask", {},
                               params_hash=ph)["id"]
        rows = self.db.query("SELECT params_hash FROM approvals_task WHERE id=?", (aid,))
        self.assertEqual(rows[0]["params_hash"], ph)
        tk = approvals.approve(aid)["ticket"]
        ok, why = approvals.verify_and_consume(
            aid, tk, "POST", "/api/settings/x", "user:alice",
            params_hash=approvals.params_digest("", b"other"))
        self.assertFalse(ok)
        self.assertIn("参数不符", why)

    def test_old_table_gets_params_hash_column_migrated(self):
        self.db.execute_script("DROP TABLE IF EXISTS approvals_task")
        self.db.execute_script("""
            CREATE TABLE approvals_task (
                id TEXT PRIMARY KEY, method TEXT NOT NULL, path TEXT NOT NULL,
                actor TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                preview_json TEXT NOT NULL DEFAULT '{}',
                link_json TEXT NOT NULL DEFAULT '{}',
                state TEXT NOT NULL DEFAULT 'pending', ticket_hash TEXT, by TEXT,
                created_at REAL NOT NULL, decided_at REAL, consumed_at REAL
            )
        """)
        self.assertTrue(approvals.ensure_schema())
        cols = {r["name"] for r in self.db.query("PRAGMA table_info(approvals_task)")}
        self.assertIn("params_hash", cols)


if __name__ == "__main__":
    unittest.main()
