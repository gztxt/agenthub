#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-01 审批态落盘（APPROVALS_STORE=sqlite）。

覆盖任务硬要求：重启恢复（新连接读到 pending 且可 approve+consume）、
ticket 明文不落库（查表断言只见 sha256）、并发双消费只成一次、
绑定不符拒、过期拒；另钉 memory 模式回落与 ensure_schema 过期清理。
"""
import hashlib
import os
import pathlib
import sys
import tempfile
import threading
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import approvals  # noqa: E402
import db  # noqa: E402


class SqliteBase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        os.environ["APPROVALS_STORE"] = "sqlite"
        self._td = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self._td.name) / "hub.db"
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

    def _mk(self, **kw):
        return approvals.create("POST", "/api/x", "user:alice", "ask",
                                {"body_snippet": "hi"}, **kw)["id"]


class TestRestartRecovery(SqliteBase):
    def test_pending_survives_restart_and_can_approve_consume(self):
        aid = self._mk(ctx={"agent": "claude", "task_id": "t1"})
        # 模拟重启：同文件新连接（init_db 重指全局连接并重跑建表）
        db.init_db(self.db_path)
        self.assertTrue(approvals.ensure_schema())
        pend = approvals.pending(50)
        self.assertEqual([r["id"] for r in pend], [aid])
        self.assertEqual(pend[0]["link"]["agent"], "claude")
        out = approvals.approve(aid, by="user:alice")
        ok, why = approvals.verify_and_consume(aid, out["ticket"], "POST", "/api/x", "user:alice")
        self.assertTrue(ok, why)
        # 重启后已消费态也在：重放拒
        db.init_db(self.db_path)
        ok2, why2 = approvals.verify_and_consume(aid, out["ticket"], "POST", "/api/x", "user:alice")
        self.assertFalse(ok2)
        self.assertIn("一次性", why2)

    def test_ticket_plaintext_never_stored_only_sha256(self):
        aid = self._mk()
        tk = approvals.approve(aid)["ticket"]
        rows = db.query("SELECT * FROM approvals_task WHERE id=?", (aid,))
        self.assertEqual(len(rows), 1)
        blob = " ".join(str(v) for v in rows[0].values())
        self.assertNotIn(tk, blob, "ticket 明文不得落库")
        self.assertEqual(rows[0]["ticket_hash"],
                         hashlib.sha256(tk.encode()).hexdigest())
        self.assertNotIn("ticket", approvals.public(aid))
        self.assertNotIn(tk, str(approvals.public(aid)))
        self.assertIsNone(approvals.get(aid)["ticket"],
                          "sqlite 模式 get() 不回明文（只回包一次）")
        self.assertEqual(approvals.get(aid)["ticket_hash"], rows[0]["ticket_hash"])


class TestGates(SqliteBase):
    def test_concurrent_double_consume_only_once(self):
        aid = self._mk()
        tk = approvals.approve(aid)["ticket"]
        barrier = threading.Barrier(8)
        results = []

        def _try():
            barrier.wait(timeout=10)
            results.append(approvals.verify_and_consume(
                aid, tk, "POST", "/api/x", "user:alice")[0])

        threads = [threading.Thread(target=_try) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
        self.assertEqual(results.count(True), 1, results)
        self.assertEqual(results.count(False), 7, results)

    def test_binding_mismatch_rejected_and_not_consumed(self):
        aid = self._mk()
        tk = approvals.approve(aid)["ticket"]
        for m, p, a in (("PUT", "/api/x", "user:alice"),
                        ("POST", "/api/other", "user:alice"),
                        ("POST", "/api/x", "user:bob")):
            ok, _ = approvals.verify_and_consume(aid, tk, m, p, a)
            self.assertFalse(ok, (m, p, a))
        # 绑定拒后票据未被消费：正确三元组仍可成功一次
        ok, why = approvals.verify_and_consume(aid, tk, "POST", "/api/x", "user:alice")
        self.assertTrue(ok, why)

    def test_expired_ticket_rejected(self):
        aid = self._mk()
        out = approvals.approve(aid, now=1000.0)
        ok, why = approvals.verify_and_consume(
            aid, out["ticket"], "POST", "/api/x", "user:alice",
            now=1000.0 + approvals.TTL_S + 1)
        self.assertFalse(ok, why)  # TTL 闸（或已过期清理）皆拒

    def test_wrong_ticket_and_double_approve(self):
        aid = self._mk()
        tk = approvals.approve(aid)["ticket"]
        with self.assertRaises(ValueError):
            approvals.approve(aid)
        ok, why = approvals.verify_and_consume(aid, "wrong", "POST", "/api/x", "user:alice")
        self.assertFalse(ok)
        self.assertIn("票据不匹配", why)
        ok, _ = approvals.verify_and_consume(aid, tk, "POST", "/api/x", "user:alice")
        self.assertTrue(ok)

    def test_deny_persists(self):
        aid = self._mk()
        approvals.deny(aid, reason="no", by="user:alice")
        db.init_db(self.db_path)
        with self.assertRaises(ValueError):
            approvals.approve(aid)
        ok, why = approvals.verify_and_consume(aid, "x", "POST", "/api/x", "user:alice")
        self.assertFalse(ok)
        self.assertIn("denied", why)

    def test_ensure_schema_prunes_expired_rows(self):
        old = approvals.create("POST", "/api/old", "user:alice", "ask", now=1000.0)["id"]
        fresh = self._mk()
        approvals.ensure_schema(now=1000.0 + approvals.TTL_S + 100)
        self.assertIsNone(approvals.get(old))
        self.assertIsNotNone(approvals.get(fresh))

    def test_reset_clears_table(self):
        self._mk()
        approvals.reset()
        self.assertEqual(db.query("SELECT COUNT(*) n FROM approvals_task")[0]["n"], 0)


class TestMemoryMode(unittest.TestCase):
    def test_memory_mode_keeps_dict_path(self):
        os.environ["APPROVALS_STORE"] = "memory"
        self.addCleanup(lambda: os.environ.pop("APPROVALS_STORE", None))
        approvals.reset()
        self.addCleanup(approvals.reset)
        aid = approvals.create("POST", "/api/x", "user:alice", "ask")["id"]
        tk = approvals.approve(aid)["ticket"]
        self.assertEqual(approvals.get(aid)["ticket"], tk)  # memory 旧语义不变
        ok, why = approvals.verify_and_consume(aid, tk, "POST", "/api/x", "user:alice")
        self.assertTrue(ok, why)

    def test_testmode_default_falls_back_to_memory_even_if_db_open(self):
        # hermetic 单进程：先序测试已 init_db 打开全局连接，未显式设开关时
        # HUB_TEST_MODE 应回落 memory（保 get() 明文旧语义）；显式开关优先另见上例。
        env = dict(os.environ)
        os.environ.pop("APPROVALS_STORE", None)
        os.environ["HUB_TEST_MODE"] = "1"

        def _restore2():
            approvals.reset()
            os.environ.clear()
            os.environ.update(env)

        self.addCleanup(_restore2)
        with tempfile.TemporaryDirectory() as td:
            db.init_db(pathlib.Path(td) / "hub.db")
            approvals.reset()
            aid = approvals.create("POST", "/api/x", "user:alice", "ask")["id"]
            tk = approvals.approve(aid)["ticket"]
            self.assertEqual(approvals.get(aid)["ticket"], tk)
            ok, why = approvals.verify_and_consume(aid, tk, "POST", "/api/x", "user:alice")
            self.assertTrue(ok, why)


if __name__ == "__main__":
    unittest.main()
