#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：外部知识同步账本（T5-05，2026-12-20）。

守的不变量：
1. **同步幂等**：同一条 pull/push 重复调用命中原账本行，不重复写记录、不重复调 pusher；
   idem_key = direction:source:remote_id:content_hash，账本一行一条动作。
2. **失败重试不重复写入**：pusher 抛错落 failed 行（attempts=1）；再次 push 不自动重试；
   retry_failed 复用同一行（id 不变、attempts+1），成功后不再重复写；pull 重试时
   本地已有同 hash 记录只改账本状态不重插。
3. **双向不互相覆盖**：
   - pull 遇到本地已改（local_dirty=1）且内容不同 ⇒ 记 conflict，本地内容不动；
   - push 遇到远端已改（remote_hash_fn 与 base_hash 不同且不等于本地）⇒ 记 conflict，
     不调用 pusher，本地/远端都不写；
   - 未解决冲突前 push 拒绝执行。
4. **显式解冲突**：resolve local ⇒ 保留本地、base_hash 对齐远端 hash、本地标 dirty；
   resolve remote ⇒ 采用远端内容并清 dirty/conflict；账本冲突行同步改为 resolved_*。
5. **路由与鉴权**：5 写 3 读共 8 条路由；无 token 401；缺记录 404；无冲突解冲突 409。

零宿主依赖：tmp 库、不起服务、不 import src.main。**不允许 SKIP**。
"""
import os
import pathlib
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

_H = {"x-hub-token": "unit-token", "Content-Type": "application/json"}


class _SyncCase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0ksync-"))
        os.environ["DATA_DIR"] = str(self.tmp)
        os.environ["TERM_TOKEN"] = "unit-token"
        os.environ.pop("HUB_ASK_PREFIXES", None)
        os.environ.pop("HUB_ASK_HIGH_RISK", None)
        self._prev_conn = db._conn
        db.init_db(self.tmp / "hub.db")
        import knowledge_sync
        self.ks = knowledge_sync
        self.ks._ensure_schema()
        self.ks._PUSHERS.clear()
        self.ks._REMOTE_HASHERS.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        try:
            self.ks._PUSHERS.clear()
            self.ks._REMOTE_HASHERS.clear()
        finally:
            try:
                if db._conn is not None and db._conn is not self._prev_conn:
                    db._conn.close()
            finally:
                db._conn = self._prev_conn
                os.environ.clear()
                os.environ.update(self._env)

    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.middleware("http")(writeauth.write_gate)
        app.include_router(self.ks.router)
        return TestClient(app)

    def _count(self, table, where="1=1", params=()):
        return db.query(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", params)[0]["n"]

    def _ledger(self, idem_key):
        return self.ks._get_ledger(idem_key)


class PullIdempotency(_SyncCase):
    def test_pull_creates_record_and_ledger(self):
        r = self.ks.pull_item("kb", "doc-1", "hello", remote_rev="r1")
        self.assertEqual(r["status"], "applied")
        self.assertEqual(r["action"], "created")
        rec = r["record"]
        self.assertEqual(rec["content"], "hello")
        self.assertEqual(rec["base_hash"], self.ks._sha256("hello"))
        self.assertEqual(rec["remote_rev"], "r1")
        self.assertEqual(rec["local_dirty"], 0)
        self.assertEqual(self._count("external_knowledge_records"), 1)
        self.assertEqual(self._count("knowledge_sync_ledger"), 1)

    def test_pull_repeat_is_noop(self):
        a = self.ks.pull_item("kb", "doc-1", "hello")
        b = self.ks.pull_item("kb", "doc-1", "hello")
        self.assertEqual(a["status"], "applied")
        self.assertEqual(b["status"], "applied")
        self.assertEqual(b["action"], "skipped")
        self.assertEqual(b["ledger_id"], a["ledger_id"])
        self.assertEqual(self._count("external_knowledge_records"), 1)
        self.assertEqual(self._count("knowledge_sync_ledger"), 1)
        self.assertEqual(self._ledger(a["idem_key"])["attempts"], 1)

    def test_pull_updates_clean_record(self):
        self.ks.pull_item("kb", "doc-1", "v1")
        r = self.ks.pull_item("kb", "doc-1", "v2", remote_rev="r2")
        self.assertEqual((r["status"], r["action"]), ("applied", "updated"))
        rec = r["record"]
        self.assertEqual(rec["content"], "v2")
        self.assertEqual(rec["base_hash"], self.ks._sha256("v2"))
        self.assertEqual(rec["remote_rev"], "r2")
        self.assertEqual(self._count("external_knowledge_records"), 1)
        self.assertEqual(self._count("knowledge_sync_ledger"), 2)

    def test_pull_does_not_overwrite_dirty_local(self):
        self.ks.pull_item("kb", "doc-1", "remote-v1")
        self.ks.edit_local("kb", "doc-1", "local-edit")
        r = self.ks.pull_item("kb", "doc-1", "remote-v2", remote_rev="r2")
        self.assertEqual(r["status"], "conflict")
        self.assertTrue(r["conflict"])
        rec = self.ks._get_record("kb", "doc-1")
        self.assertEqual(rec["content"], "local-edit")
        self.assertEqual(rec["conflict"], 1)
        detail = self.ks._parse_detail(rec["conflict_detail"])
        self.assertEqual(detail["local_content"], "local-edit")
        self.assertEqual(detail["remote_content"], "remote-v2")
        self.assertEqual(detail["remote_rev"], "r2")
        self.assertEqual(self._count("knowledge_sync_ledger", "state='conflict'"), 1)

    def test_pull_same_content_on_dirty_clears_dirty(self):
        self.ks.edit_local("kb", "doc-1", "same")
        r = self.ks.pull_item("kb", "doc-1", "same")
        self.assertEqual(r["status"], "skipped")
        self.assertFalse(r["conflict"])
        rec = self.ks._get_record("kb", "doc-1")
        self.assertEqual(rec["local_dirty"], 0)
        self.assertEqual(rec["base_hash"], self.ks._sha256("same"))
        self.assertEqual(self._count("external_knowledge_records"), 1)

    def test_pull_twice_same_hash_after_conflict_stays_conflict(self):
        self.ks.pull_item("kb", "doc-1", "v1")
        self.ks.edit_local("kb", "doc-1", "local")
        first = self.ks.pull_item("kb", "doc-1", "v2")
        second = self.ks.pull_item("kb", "doc-1", "v2")
        self.assertEqual(first["status"], "conflict")
        self.assertEqual(second["status"], "conflict")
        self.assertEqual(second["action"], "skipped")
        self.assertEqual(self._count("knowledge_sync_ledger"), 2)
        self.assertEqual(self.ks._get_record("kb", "doc-1")["content"], "local")


class PushAndRetry(_SyncCase):
    def test_push_success_then_idempotent(self):
        calls = []

        def pusher(source, remote_id, content, idem):
            calls.append((source, remote_id, content, idem))
            return {"rev": "r1"}

        self.ks.edit_local("kb", "doc-1", "hello")
        a = self.ks.push_item("kb", "doc-1", pusher=pusher)
        self.assertEqual(a["status"], "applied")
        self.assertEqual(len(calls), 1)
        rec = a["record"]
        self.assertEqual(rec["base_hash"], self.ks._sha256("hello"))
        self.assertEqual(rec["local_dirty"], 0)
        self.assertEqual(rec["remote_rev"], "r1")

        b = self.ks.push_item("kb", "doc-1", pusher=pusher)
        self.assertEqual(b["status"], "applied")
        self.assertEqual(b["action"], "skipped")
        self.assertEqual(len(calls), 1, "重复 push 不得再调 pusher")
        self.assertEqual(self._count("knowledge_sync_ledger"), 1)

    def test_push_failure_then_retry_reuses_ledger_row(self):
        calls = []
        fail = {"on": True}

        def pusher(source, remote_id, content, idem):
            calls.append(idem)
            if fail["on"]:
                raise RuntimeError("remote 503")
            return "r1"

        self.ks.edit_local("kb", "doc-1", "hello")
        r1 = self.ks.push_item("kb", "doc-1", pusher=pusher)
        self.assertEqual(r1["status"], "failed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._count("knowledge_sync_ledger", "state='failed'"), 1)
        self.assertEqual(self._count("external_knowledge_records"), 1)
        rec_id = r1["ledger_id"]

        # 再次 push：不自动重试，不新增账本行
        r2 = self.ks.push_item("kb", "doc-1", pusher=pusher)
        self.assertEqual(r2["status"], "failed")
        self.assertEqual(r2["action"], "skipped")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._count("knowledge_sync_ledger"), 1)

        fail["on"] = False
        out = self.ks.retry_failed(source="kb", pusher=pusher)
        self.assertEqual(out["retried"], 1)
        self.assertEqual(out["counts"], {"applied": 1})
        self.assertEqual(len(calls), 2)
        self.assertEqual(self._count("knowledge_sync_ledger"), 1,
                         "重试必须复用同一账本行，不得新插行")
        row = self._ledger(r1["idem_key"])
        self.assertEqual(row["id"], rec_id)
        self.assertEqual(row["state"], "applied")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["last_error"], "")
        rec = self.ks._get_record("kb", "doc-1")
        self.assertEqual(rec["base_hash"], self.ks._sha256("hello"))
        self.assertEqual(rec["local_dirty"], 0)
        self.assertEqual(rec["remote_rev"], "r1")
        self.assertEqual(self._count("external_knowledge_records"), 1)

        again = self.ks.retry_failed(source="kb", pusher=pusher)
        self.assertEqual(again["retried"], 0)
        self.assertEqual(len(calls), 2)

    def test_push_without_pusher_fails_then_retry_with_registered(self):
        self.ks.edit_local("kb", "doc-1", "hello")
        r = self.ks.push_item("kb", "doc-1")
        self.assertEqual(r["status"], "failed")
        self.assertIn("no pusher", r["error"])
        self.assertEqual(self.ks._get_record("kb", "doc-1")["local_dirty"], 1)

        calls = []
        self.ks.register_pusher("kb", lambda s, rid, c, i: (calls.append(c), "r9")[1])
        out = self.ks.retry_failed(source="kb")
        self.assertEqual(out["counts"], {"applied": 1})
        self.assertEqual(calls, ["hello"])
        self.assertEqual(self.ks._get_record("kb", "doc-1")["remote_rev"], "r9")

    def test_retry_skips_when_local_changed_to_other_content(self):
        calls = []
        fail = {"on": True}

        def pusher(source, remote_id, content, idem):
            calls.append(content)
            if fail["on"]:
                raise RuntimeError("boom")
            return "r1"

        self.ks.edit_local("kb", "doc-1", "v1")
        r = self.ks.push_item("kb", "doc-1", pusher=pusher)
        self.assertEqual(r["status"], "failed")
        self.ks.edit_local("kb", "doc-1", "v2")
        fail["on"] = False
        out = self.ks.retry_failed(source="kb", pusher=pusher)
        self.assertEqual(out["counts"], {"skipped": 1})
        self.assertEqual(calls, ["v1"], "旧内容失败行在本地已改后不得再推")
        row = self._ledger(r["idem_key"])
        self.assertEqual(row["state"], "skipped")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(self.ks._get_record("kb", "doc-1")["local_dirty"], 1)

    def test_retry_pull_failed_row_does_not_duplicate_record(self):
        """pull 失败行对应的内容已由另一次成功 pull 落库：重试只转账本状态，不重插/不改记录。"""
        payload = "hello"
        chash = self.ks._sha256(payload)
        now = self.ks._now()
        idem = self.ks._idem("pull", "kb", "doc-2", chash)
        db.execute(
            "INSERT INTO knowledge_sync_ledger(idem_key, source, direction, remote_id,"
            " content_hash, payload, state, attempts, last_error, detail_json,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (idem, "kb", "pull", "doc-2", chash, payload, "failed", 1, "io err",
             '{"remote_rev": "r1"}', now, now))
        rec0 = db.query("SELECT * FROM external_knowledge_records WHERE source='kb' AND remote_id='doc-2'")
        self.assertEqual(rec0, [])
        out = self.ks.retry_failed(source="kb")
        self.assertEqual(out["counts"], {"applied": 1})
        self.assertEqual(self._count("external_knowledge_records"), 1)
        row = self._ledger(idem)
        self.assertEqual(row["state"], "applied")
        self.assertEqual(row["attempts"], 2)
        rec1 = self.ks._get_record("kb", "doc-2")
        self.assertEqual(rec1["content"], "hello")
        # 再造一条同内容 failed 行（已被上一步落库）：重试不重复插记录
        idem2 = idem + "-dup"
        db.execute(
            "INSERT INTO knowledge_sync_ledger(idem_key, source, direction, remote_id,"
            " content_hash, payload, state, attempts, last_error, detail_json,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (idem2, "kb", "pull", "doc-2", chash, payload, "failed", 1, "io err",
             "{}", now, now))
        out2 = self.ks.retry_failed(source="kb")
        self.assertEqual(out2["counts"], {"applied": 1})
        self.assertEqual(self._count("external_knowledge_records"), 1)
        self.assertEqual(self._ledger(idem2)["state"], "applied")

    def test_retry_failed_with_explicit_pull_ledger_insert(self):
        """新内容 failed pull 行重试后落库一次，再重试不重复写。"""
        payload = "fresh"
        chash = self.ks._sha256(payload)
        idem = self.ks._idem("pull", "kb", "doc-new", chash)
        now = self.ks._now()
        db.execute(
            "INSERT INTO knowledge_sync_ledger(idem_key, source, direction, remote_id,"
            " content_hash, payload, state, attempts, last_error, detail_json,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (idem, "kb", "pull", "doc-new", chash, payload, "failed", 1, "io err",
             '{"remote_rev": "r7"}', now, now))
        out = self.ks.retry_failed(source="kb")
        self.assertEqual(out["counts"], {"applied": 1})
        rec = self.ks._get_record("kb", "doc-new")
        self.assertEqual(rec["content"], "fresh")
        self.assertEqual(rec["remote_rev"], "r7")
        self.assertEqual(self._count("external_knowledge_records"), 1)
        row = self._ledger(idem)
        self.assertEqual(row["state"], "applied")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(self.ks.retry_failed(source="kb")["retried"], 0)
        self.assertEqual(self._count("external_knowledge_records"), 1)


class BidirectionalConflict(_SyncCase):
    def _synced(self, content="v1"):
        calls = []
        self.ks.edit_local("kb", "doc-1", content)
        r = self.ks.push_item(
            "kb", "doc-1",
            pusher=lambda s, rid, c, i: (calls.append(c), "r1")[1])
        self.assertEqual(r["status"], "applied")
        return calls

    def test_push_conflict_when_remote_changed(self):
        self._synced("v1")
        self.ks.edit_local("kb", "doc-1", "local-v2")
        calls = []
        r = self.ks.push_item(
            "kb", "doc-1",
            pusher=lambda s, rid, c, i: (calls.append(c), "r2")[1],
            remote_hash_fn=lambda s, rid: self.ks._sha256("remote-v2"))
        self.assertEqual(r["status"], "conflict")
        self.assertTrue(r["conflict"])
        self.assertEqual(calls, [], "冲突时不得调用 pusher 覆盖远端")
        rec = self.ks._get_record("kb", "doc-1")
        self.assertEqual(rec["content"], "local-v2")
        self.assertEqual(rec["conflict"], 1)
        detail = self.ks._parse_detail(rec["conflict_detail"])
        self.assertEqual(detail["local_content"], "local-v2")
        self.assertEqual(detail["remote_hash"], self.ks._sha256("remote-v2"))
        self.assertEqual(self._count("knowledge_sync_ledger", "state='conflict'"), 1)

    def test_push_already_remote_skips_pusher(self):
        self.ks.edit_local("kb", "doc-1", "v1")
        calls = []
        r = self.ks.push_item(
            "kb", "doc-1",
            pusher=lambda s, rid, c, i: calls.append(c),
            remote_hash_fn=lambda s, rid: self.ks._sha256("v1"))
        self.assertEqual(r["status"], "applied")
        self.assertEqual(r["detail"], {"op": "already_remote"})
        self.assertEqual(calls, [])
        rec = self.ks._get_record("kb", "doc-1")
        self.assertEqual(rec["local_dirty"], 0)
        self.assertEqual(rec["base_hash"], self.ks._sha256("v1"))

    def test_push_refuses_while_conflict_unresolved(self):
        self._synced("v1")
        self.ks.edit_local("kb", "doc-1", "local-v2")
        c = self.ks.push_item(
            "kb", "doc-1",
            pusher=lambda *a: "r2",
            remote_hash_fn=lambda s, rid: self.ks._sha256("remote-v2"))
        self.assertEqual(c["status"], "conflict")
        calls = []
        r = self.ks.push_item(
            "kb", "doc-1",
            pusher=lambda s, rid, ct, i: calls.append(ct),
            remote_hash_fn=lambda s, rid: "")
        self.assertEqual(r["status"], "conflict")
        self.assertEqual(calls, [])
        self.assertEqual(self.ks._get_record("kb", "doc-1")["content"], "local-v2")

    def test_resolve_remote_takes_remote_content(self):
        self.ks.pull_item("kb", "doc-1", "remote-v1")
        self.ks.edit_local("kb", "doc-1", "local-edit")
        c = self.ks.pull_item("kb", "doc-1", "remote-v2", remote_rev="r2")
        self.assertEqual(c["status"], "conflict")
        out = self.ks.resolve_conflict("kb", "doc-1", "remote")
        self.assertEqual(out["status"], "resolved_remote")
        rec = out["record"]
        self.assertEqual(rec["content"], "remote-v2")
        self.assertEqual(rec["content_hash"], self.ks._sha256("remote-v2"))
        self.assertEqual(rec["base_hash"], self.ks._sha256("remote-v2"))
        self.assertEqual(rec["remote_rev"], "r2")
        self.assertEqual(rec["local_dirty"], 0)
        self.assertEqual(rec["conflict"], 0)
        self.assertEqual(rec["conflict_detail"], "")
        self.assertEqual(self._count("knowledge_sync_ledger", "state='resolved_remote'"), 1)
        self.assertEqual(self._count("knowledge_sync_ledger", "state='conflict'"), 0)

    def test_resolve_local_keeps_local_and_marks_dirty(self):
        self.ks.pull_item("kb", "doc-1", "remote-v1")
        self.ks.edit_local("kb", "doc-1", "local-edit")
        c = self.ks.pull_item("kb", "doc-1", "remote-v2", remote_rev="r2")
        self.assertEqual(c["status"], "conflict")
        out = self.ks.resolve_conflict("kb", "doc-1", "local")
        self.assertEqual(out["status"], "resolved_local")
        rec = out["record"]
        self.assertEqual(rec["content"], "local-edit")
        self.assertEqual(rec["local_dirty"], 1)
        self.assertEqual(rec["conflict"], 0)
        self.assertEqual(rec["conflict_detail"], "")
        self.assertEqual(rec["base_hash"], self.ks._sha256("remote-v2"))
        self.assertEqual(self._count("knowledge_sync_ledger", "state='resolved_local'"), 1)
        # 解冲突后 push 可以把本地改动推出去
        calls = []
        r = self.ks.push_item(
            "kb", "doc-1",
            pusher=lambda s, rid, ct, i: (calls.append(ct), "r3")[1],
            remote_hash_fn=lambda s, rid: self.ks._sha256("remote-v2"))
        self.assertEqual(r["status"], "applied")
        self.assertEqual(calls, ["local-edit"])
        self.assertEqual(self.ks._get_record("kb", "doc-1")["local_dirty"], 0)

    def test_resolve_without_conflict_raises(self):
        self.ks.pull_item("kb", "doc-1", "v1")
        with self.assertRaises(RuntimeError):
            self.ks.resolve_conflict("kb", "doc-1", "local")
        with self.assertRaises(ValueError):
            self.ks.resolve_conflict("kb", "doc-1", "bogus")
        with self.assertRaises(LookupError):
            self.ks.resolve_conflict("kb", "nope", "local")

    def test_edit_local_same_content_is_noop(self):
        self.ks.pull_item("kb", "doc-1", "v1")
        rec = self.ks.edit_local("kb", "doc-1", "v1")
        self.assertEqual(rec["local_dirty"], 0)
        self.assertEqual(self._count("external_knowledge_records"), 1)


class RoutesAndAuthz(_SyncCase):
    def test_routes_happy_path_and_authz(self):
        c = self._client()
        # 无 token 被写闸门拦
        r = c.post("/api/knowledge/sync/pull", json={
            "source": "kb", "remote_id": "doc-1", "content": "x"})
        self.assertEqual(r.status_code, 401)

        r = c.post("/api/knowledge/sync/pull", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "content": "remote"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "applied")

        r = c.post("/api/knowledge/sync/local", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "content": "local"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["record"]["local_dirty"], 1)

        r = c.post("/api/knowledge/sync/push", headers=_H, json={
            "source": "kb", "remote_id": "doc-1"})
        self.assertEqual(r.status_code, 200, r.text)
        # 没注册 pusher ⇒ 200 + state failed，不是 500
        self.assertEqual(r.json()["status"], "failed")

        pushed = []
        self.ks.register_pusher(
            "kb", lambda s, rid, ct, i: (pushed.append(ct), "r2")[1])
        r = c.post("/api/knowledge/sync/retry", headers=_H, json={"source": "kb"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["counts"], {"applied": 1})
        self.assertEqual(pushed, ["local"])

        r = c.get("/api/knowledge/sync/ledger?source=kb", headers=_H)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["ledger"]), 2)

        r = c.get("/api/knowledge/sync/records?source=kb", headers=_H)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["records"][0]["remote_rev"], "r2")

        r = c.get("/api/knowledge/sync/status?source=kb", headers=_H)
        self.assertEqual(r.status_code, 200)
        st = r.json()
        self.assertEqual(st["records"], 1)
        self.assertEqual(st["conflicts"], 0)
        self.assertEqual(st["failed"], 0)
        self.assertEqual(st["ledger"], {"applied": 2})

    def test_route_error_codes(self):
        c = self._client()
        r = c.post("/api/knowledge/sync/push", headers=_H, json={
            "source": "kb", "remote_id": "missing"})
        self.assertEqual(r.status_code, 404)

        r = c.post("/api/knowledge/sync/resolve", headers=_H, json={
            "source": "kb", "remote_id": "missing", "choice": "local"})
        self.assertEqual(r.status_code, 404)

        c.post("/api/knowledge/sync/pull", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "content": "a"})
        r = c.post("/api/knowledge/sync/resolve", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "choice": "local"})
        self.assertEqual(r.status_code, 409)

        r = c.post("/api/knowledge/sync/resolve", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "choice": "bogus"})
        self.assertEqual(r.status_code, 400)

        r = c.post("/api/knowledge/sync/pull", headers=_H, json={
            "source": "  ", "remote_id": "doc-1", "content": "a"})
        self.assertEqual(r.status_code, 400)

    def test_route_resolve_conflict_flow(self):
        c = self._client()
        c.post("/api/knowledge/sync/pull", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "content": "v1"})
        c.post("/api/knowledge/sync/local", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "content": "local"})
        r = c.post("/api/knowledge/sync/pull", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "content": "v2",
            "remote_rev": "r2"})
        self.assertEqual(r.json()["status"], "conflict")
        r = c.post("/api/knowledge/sync/resolve", headers=_H, json={
            "source": "kb", "remote_id": "doc-1", "choice": "remote"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["record"]["content"], "v2")
        st = c.get("/api/knowledge/sync/status", headers=_H).json()
        self.assertEqual(st["conflicts"], 0)
        self.assertEqual(st["ledger"], {"applied": 1, "resolved_remote": 1})

    def test_route_body_validation_422(self):
        c = self._client()
        r = c.post("/api/knowledge/sync/pull", headers=_H, json={"source": "kb"})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
