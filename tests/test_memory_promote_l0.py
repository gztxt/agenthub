#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：记忆晋升流程 M1→M2→M3（T5-03，2026-12-20）。

守的不变量（每条都能确定性造红/造绿）：
1. **M1→M2 全链**：必须关联证据；先 prepare 出待确认晋升单（命中已有 M2 记 dedup_of），
   confirm 才落 M2 行（kind='promoted'，source_ref=promotion:<id>）并写版本记录。
2. **M2→M3 人工审批**：无 `x-hub-approval` 票据直接 403，不产生任何 ARCH 行；
   真实网关下无票先 202（不发下游），批准后一次性票据放行，复用即 202。
   审批单的 path / actor 不符一律 403。
3. **M2→M3 门槛**：long_term / stable_fact 必须为 true，citation_ref 必须含
   source_id（或 session_id / task_id）+ summary_hash，否则 400 且不落库。
4. **永不自动覆盖**：重复内容再晋升 → status=duplicate 指向已有 M3，原行不动；
   promoted 行不被每 agent 容量淘汰（_enforce_cap），也不被归档写入口 supersede。
5. **版本记录**：每次晋升写入都落 memory_versions（目标 v1 + 源 M2 版本 +1）。
6. **非 M1 不走 L1 删除接口**：DELETE /api/memory/l1/{id} 对 M2/M3 返回 403。

零宿主依赖：tmp 库、不起服务、不 import src.main。**不允许 SKIP**。
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tests"))

os.environ.setdefault("HUB_TEST_MODE", "1")

import approvals  # noqa: E402
import authfix  # noqa: E402
import db  # noqa: E402
import writeauth  # noqa: E402

authfix.install()

_H = {"x-hub-token": "unit-token", "Content-Type": "application/json"}
_CIT = {"source_id": "sess-1", "summary_hash": "sha256:abc"}


class _PromoteCase(unittest.TestCase):
    """每个用例一套 tmp 库 + 干净审批存储。"""

    def setUp(self):
        approvals.reset()
        self._env = dict(os.environ)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0promote-"))
        os.environ["DATA_DIR"] = str(self.tmp)
        os.environ["TERM_TOKEN"] = "unit-token"
        os.environ["APPROVALS_STORE"] = "memory"
        os.environ.pop("HUB_ASK_PREFIXES", None)
        os.environ.pop("HUB_ASK_HIGH_RISK", None)
        db.init_db(self.tmp / "hub.db")
        import memory
        import memory_promote
        self.memory = memory
        self.mp = memory_promote
        self.addCleanup(self._restore)

    def _restore(self):
        try:
            if db._conn is not None:
                db._conn.close()
        finally:
            db._conn = None
            approvals.reset()
            os.environ.clear()
            os.environ.update(self._env)

    def _client(self, high_risk=True):
        if high_risk:
            os.environ.pop("HUB_ASK_HIGH_RISK", None)
        else:
            os.environ["HUB_ASK_HIGH_RISK"] = "0"
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.middleware("http")(writeauth.write_gate)
        app.include_router(self.mp.router)
        app.include_router(self.memory.router)
        return TestClient(app)

    def _l1(self, content, category="fact"):
        return db.add_memory(content, category, source="manual", agent_id="manual")

    def _m2(self, client, m1_id, conclusion, evidence=("m1:1",), category="fact"):
        r = client.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": m1_id, "conclusion": conclusion,
            "category": category, "evidence": list(evidence)})
        self.assertEqual(r.status_code, 200, r.text)
        pid = r.json()["promotion_id"]
        r2 = client.post("/api/memory/promote/m2/confirm", headers=_H,
                         json={"promotion_id": pid})
        self.assertEqual(r2.status_code, 200, r2.text)
        d = r2.json()
        if d["status"] == "duplicate":
            return d["target_memory_id"]
        self.assertEqual(d["status"], "confirmed", r2.text)
        return d["target_memory_id"]

    def _m3_payload(self, mid, **over):
        p = {"source_memory_id": mid, "long_term": True, "stable_fact": True,
             "citation_ref": dict(_CIT)}
        p.update(over)
        return p

    def _ticket(self, actor="user:l0-test", by="tester", path=None):
        path = path or self.mp.PROMOTE_M3_PATH
        rec = approvals.create("POST", path, actor, "test", params_hash="")
        tk = approvals.approve(rec["id"], by=by)["ticket"]
        return rec["id"], f"{rec['id']}:{tk}"

    def _arch_rows(self):
        return db.query("SELECT * FROM memories WHERE layer='ARCH' ORDER BY id ASC")

    def _versions(self, mid):
        return db.query(
            "SELECT * FROM memory_versions WHERE memory_id=? ORDER BY version ASC, id ASC",
            (mid,))

    def _audit(self, step):
        rows = db.query(
            "SELECT * FROM asset_audit WHERE asset_type='memory_promote' ORDER BY id ASC")
        out = []
        for r in rows:
            try:
                d = json.loads(r.get("detail") or "{}")
            except (ValueError, TypeError):
                d = {}
            if d.get("step") == step:
                out.append((r, d))
        return out


class TestPromoteM2Route(_PromoteCase):
    def test_prepare_requires_evidence(self):
        c = self._client()
        m1 = self._l1("源记忆一条")
        r = c.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": m1, "conclusion": "结论", "evidence": []})
        self.assertEqual(r.status_code, 400)
        self.assertIn("证据", r.json()["detail"])
        self.assertEqual(
            db.query("SELECT COUNT(*) AS n FROM memory_promotions")[0]["n"], 0)

    def test_prepare_rejects_bad_category_and_agent(self):
        c = self._client()
        m1 = self._l1("源记忆一条")
        r = c.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": m1, "conclusion": "结论", "category": "nope",
            "evidence": ["m1:1"]})
        self.assertEqual(r.status_code, 400)
        r = c.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": m1, "conclusion": "结论", "agent": "nope",
            "evidence": ["m1:1"]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("未知 agent", r.json()["detail"])

    def test_prepare_source_missing_or_wrong_layer(self):
        c = self._client()
        r = c.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": 99999, "conclusion": "结论", "evidence": ["m1:1"]})
        self.assertEqual(r.status_code, 404)
        # 源是 M2 行 ⇒ 400「必须是 L1」
        m1 = self._l1("源记忆一条")
        m2 = self._m2(c, m1, "M2 结论")
        r = c.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": m2, "conclusion": "结论二", "evidence": ["m2:1"]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("L1", r.json()["detail"])
        # 源已软删 ⇒ 404
        dead = self._l1("已删源")
        db.execute("UPDATE memories SET status='deleted' WHERE id=?", (dead,))
        r = c.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": dead, "conclusion": "结论三", "evidence": ["m1:1"]})
        self.assertEqual(r.status_code, 404)

    def test_prepare_then_confirm_writes_m2_and_version(self):
        c = self._client()
        m1 = self._l1("源记忆一条")
        r = c.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": m1, "conclusion": "提炼后的结论",
            "evidence": ["m1:%d" % m1, "sess-1"]})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["status"], "pending_confirm")
        self.assertIsNone(d["dedup_of"])
        pid = d["promotion_id"]
        # prepare 阶段不落 M2 行
        self.assertEqual(
            db.query("SELECT COUNT(*) AS n FROM memories WHERE layer='M2'")[0]["n"], 0)
        prom = db.query("SELECT * FROM memory_promotions WHERE id=?", (pid,))[0]
        self.assertEqual(prom["status"], "pending_confirm")
        self.assertEqual(json.loads(prom["evidence_json"]), ["m1:%d" % m1, "sess-1"])

        r = c.post("/api/memory/promote/m2/confirm", headers=_H,
                   json={"promotion_id": pid})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["status"], "confirmed")
        self.assertEqual(d["version"], 1)
        tid = d["target_memory_id"]
        row = db.query("SELECT * FROM memories WHERE id=?", (tid,))[0]
        self.assertEqual(row["layer"], "M2")
        self.assertEqual(row["memory_layer"], "M2")
        self.assertEqual(row["kind"], "promoted")
        self.assertEqual(row["source_ref"], f"promotion:{pid}")
        self.assertEqual(row["content"], "提炼后的结论")
        self.assertEqual(row["memory_id"], f"mem-{tid}")
        self.assertEqual(row["status"], "active")
        prom = db.query("SELECT * FROM memory_promotions WHERE id=?", (pid,))[0]
        self.assertEqual(prom["status"], "confirmed")
        self.assertEqual(prom["target_memory_id"], tid)
        self.assertTrue(prom["confirmed_at"])
        vers = self._versions(tid)
        self.assertEqual(len(vers), 1)
        self.assertEqual((vers[0]["version"], vers[0]["action"], vers[0]["layer"]),
                         (1, "promote_m1_to_m2", "M2"))
        self.assertEqual(json.loads(vers[0]["evidence_json"]), ["m1:%d" % m1, "sess-1"])
        self.assertEqual(vers[0]["promotion_id"], pid)
        self.assertEqual(len(self._audit("prepare_m2")), 1)
        self.assertEqual(len(self._audit("confirm_m2")), 1)
        self.assertEqual(
            db.query("SELECT COUNT(*) AS n FROM asset_audit "
                     "WHERE asset_type='memory_promote'")[0]["n"], 2)
        # 重复确认幂等
        r = c.post("/api/memory/promote/m2/confirm", headers=_H,
                   json={"promotion_id": pid})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "already_confirmed")
        self.assertEqual(r.json()["target_memory_id"], tid)
        self.assertEqual(
            db.query("SELECT COUNT(*) AS n FROM memories WHERE layer='M2'")[0]["n"], 1)

    def test_duplicate_conclusion_points_existing_m2(self):
        c = self._client()
        m1a = self._l1("源 A")
        m1b = self._l1("源 B")
        first = self._m2(c, m1a, "同一结论")
        r = c.post("/api/memory/promote/m2", headers=_H, json={
            "source_memory_id": m1b, "conclusion": "同一结论",
            "evidence": ["m1:%d" % m1b]})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["dedup_of"], first)
        r2 = c.post("/api/memory/promote/m2/confirm", headers=_H,
                    json={"promotion_id": d["promotion_id"]})
        self.assertEqual(r2.status_code, 200)
        d2 = r2.json()
        self.assertEqual(d2["status"], "duplicate")
        self.assertEqual(d2["target_memory_id"], first)
        self.assertEqual(d2["dedup_of"], first)
        self.assertEqual(
            db.query("SELECT COUNT(*) AS n FROM memories WHERE layer='M2' "
                     "AND status='active'")[0]["n"], 1)

    def test_confirm_missing_promotion_404(self):
        c = self._client()
        r = c.post("/api/memory/promote/m2/confirm", headers=_H,
                   json={"promotion_id": 424242})
        self.assertEqual(r.status_code, 404)

    def test_list_promotions_and_versions(self):
        c = self._client()
        m1 = self._l1("源记忆")
        tid = self._m2(c, m1, "结论 X")
        r = c.get("/api/memory/promotions", headers=_H)
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["count"], 1)
        item = d["items"][0]
        self.assertEqual(item["source_memory_id"], m1)
        self.assertEqual(item["target_memory_id"], tid)
        self.assertEqual(item["status"], "confirmed")
        self.assertEqual(item["evidence"], ["m1:1"])
        r = c.get(f"/api/memory/promotions?source_memory_id={m1}", headers=_H)
        self.assertEqual(r.json()["count"], 1)
        r = c.get("/api/memory/promotions?source_memory_id=99999", headers=_H)
        self.assertEqual(r.json()["count"], 0)
        r = c.get(f"/api/memory/versions?mid={tid}", headers=_H)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["count"], 1)
        self.assertEqual(r.json()["items"][0]["action"], "promote_m1_to_m2")


class TestPromoteM3(_PromoteCase):
    def test_high_risk_classification(self):
        self.assertEqual(
            approvals.high_risk_category("/api/memory/promote/m3", "POST"), "记忆晋升")
        self.assertIsNone(approvals.high_risk_category("/api/memory/promote/m3", "GET"))

    def test_m3_without_approval_403_no_arch(self):
        # 关掉网关高危层，直接验证 handler 自身兜底（旁路中间件也不放行）
        c = self._client(high_risk=False)
        m1 = self._l1("源")
        m2 = self._m2(c, m1, "稳定结论")
        r = c.post("/api/memory/promote/m3", headers=_H,
                   json=self._m3_payload(m2))
        self.assertEqual(r.status_code, 403)
        self.assertIn("x-hub-approval", r.json()["detail"])
        self.assertEqual(self._arch_rows(), [])
        src = db.query("SELECT * FROM memories WHERE id=?", (m2,))[0]
        self.assertEqual(src["status"], "active")
        # 伪造票据
        r = c.post("/api/memory/promote/m3",
                   headers={**_H, "x-hub-approval": "bogus:xxx"},
                   json=self._m3_payload(m2))
        self.assertEqual(r.status_code, 403)
        self.assertIn("审批单不存在", r.json()["detail"])
        self.assertEqual(self._arch_rows(), [])

    def test_m3_ticket_path_and_actor_mismatch_403(self):
        c = self._client(high_risk=False)
        m1 = self._l1("源")
        m2 = self._m2(c, m1, "稳定结论")
        # 审批单指向别的路径
        _, tk = self._ticket(path="/api/settings/theme")
        r = c.post("/api/memory/promote/m3",
                   headers={**_H, "x-hub-approval": tk},
                   json=self._m3_payload(m2))
        self.assertEqual(r.status_code, 403)
        self.assertIn("与操作不匹配", r.json()["detail"])
        # 审批单属于别的操作者
        _, tk = self._ticket(actor="user:someone-else")
        r = c.post("/api/memory/promote/m3",
                   headers={**_H, "x-hub-approval": tk},
                   json=self._m3_payload(m2))
        self.assertEqual(r.status_code, 403)
        self.assertIn("与操作者不匹配", r.json()["detail"])
        self.assertEqual(self._arch_rows(), [])

    def test_m3_validation_400s_never_write_arch(self):
        c = self._client(high_risk=False)
        m1 = self._l1("源")
        m2 = self._m2(c, m1, "稳定结论")
        cases = [
            ({"long_term": False}, "长期性"),
            ({"stable_fact": False}, "稳定事实"),
            ({"citation_ref": None}, "citation_ref"),
            ({"citation_ref": {"source_id": "sess-1"}}, "citation_ref"),
            ({"citation_ref": "not-json"}, "citation_ref"),
        ]
        for over, needle in cases:
            _, tk = self._ticket()  # 每次新票：handler 无论后续成败都先消费
            r = c.post("/api/memory/promote/m3",
                       headers={**_H, "x-hub-approval": tk},
                       json=self._m3_payload(m2, **over))
            self.assertEqual(r.status_code, 400, f"{over}: {r.text}")
            self.assertIn(needle, r.json()["detail"])
            self.assertEqual(self._arch_rows(), [], f"{over} 不得落 ARCH 行")
        # 失败路径票据也被消费：同票不能再用（第二发被网关挡回 202，不产生第二行）
        _, tk = self._ticket()
        r1 = c.post("/api/memory/promote/m3", headers={**_H, "x-hub-approval": tk},
                    json=self._m3_payload(m2))
        self.assertEqual(r1.status_code, 200, r1.text)
        r = c.post("/api/memory/promote/m3", headers={**_H, "x-hub-approval": tk},
                   json=self._m3_payload(m2))
        self.assertEqual(r.status_code, 403)
        self.assertIn("票据校验失败", r.json()["detail"])
        self.assertEqual(len(self._arch_rows()), 1)

    def test_m3_full_e2e_with_gate_approval_and_one_time_ticket(self):
        c = self._client(high_risk=True)
        m1 = self._l1("源")
        m2 = self._m2(c, m1, "生产端口是 3102，重启用 hub-restart.sh")
        raw = json.dumps(self._m3_payload(m2), ensure_ascii=False)
        hdr = {"x-hub-token": _H["x-hub-token"], "Content-Type": "application/json"}
        # 无票：网关先挡，202 + 审批单，不执行下游
        r = c.post("/api/memory/promote/m3", headers=hdr, content=raw)
        self.assertEqual(r.status_code, 202, r.text)
        d = r.json()
        self.assertTrue(d["requires_approval"])
        self.assertIn("记忆晋升", d["detail"])
        aid = d["approval"]["id"]
        self.assertEqual(self._arch_rows(), [])
        self.assertEqual(d["approval"]["actor"], "user:l0-test")
        # 批准后带同 body 票据重放 ⇒ 200 晋升成功
        tk = approvals.approve(aid, by="tester")["ticket"]
        r = c.post("/api/memory/promote/m3",
                   headers={**hdr, "x-hub-approval": f"{aid}:{tk}"}, content=raw)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["status"], "promoted")
        self.assertEqual(d["layer"], "M3")
        self.assertEqual(d["version"], 1)
        self.assertEqual(d["approver"], "tester")
        self.assertEqual(d["approval_id"], aid)
        self.assertEqual(d["citation_ref"], _CIT)
        tid, pid = d["target_memory_id"], d["promotion_id"]
        rows = self._arch_rows()
        self.assertEqual(len(rows), 1)
        arch = rows[0]
        self.assertEqual(arch["id"], tid)
        self.assertEqual(arch["layer"], "ARCH")
        self.assertEqual(arch["memory_layer"], "M3")
        self.assertEqual(arch["kind"], "promoted")
        self.assertEqual(arch["source"], "promotion")
        self.assertEqual(arch["source_ref"], f"promotion:{pid}")
        self.assertEqual(json.loads(arch["citation_ref"]), _CIT)
        self.assertEqual(arch["status"], "active")
        # 源 M2 被 superseded，版本 +1
        src = db.query("SELECT * FROM memories WHERE id=?", (m2,))[0]
        self.assertEqual(src["status"], "superseded")
        self.assertEqual(src["superseded_by"], tid)
        self.assertEqual(src["version"], 2)
        # 版本记录：目标 v1 + 源 M2 v2
        tv = self._versions(tid)
        self.assertEqual(len(tv), 1)
        self.assertEqual((tv[0]["version"], tv[0]["layer"], tv[0]["action"],
                          tv[0]["promotion_id"]), (1, "M3", "promote_m2_to_m3", pid))
        self.assertEqual(json.loads(tv[0]["citation_ref"]), _CIT)
        sv = self._versions(m2)
        self.assertEqual([(v["version"], v["action"]) for v in sv],
                         [(1, "promote_m1_to_m2"), (2, "promoted_to_m3")])
        prom = db.query("SELECT * FROM memory_promotions WHERE id=?", (pid,))[0]
        self.assertEqual((prom["status"], prom["approver"], prom["approval_id"],
                          prom["target_memory_id"], prom["from_layer"],
                          prom["to_layer"]),
                         ("confirmed", "tester", aid, tid, "M2", "M3"))
        au = self._audit("promote_m3")
        self.assertEqual(len(au), 1)
        self.assertEqual(au[0][0]["action"], "create")
        self.assertEqual(au[0][1]["approval_id"], aid)
        self.assertEqual(au[0][1]["approver"], "tester")
        # 一次性票据：同票复用 ⇒ 202（被网关拒绝）且不产生第二行
        r = c.post("/api/memory/promote/m3",
                   headers={**hdr, "x-hub-approval": f"{aid}:{tk}"}, content=raw)
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(len(self._arch_rows()), 1)

    def test_m3_body_tamper_after_approval_rejected(self):
        c = self._client(high_risk=True)
        m1 = self._l1("源")
        m2 = self._m2(c, m1, "结论一")
        raw = json.dumps(self._m3_payload(m2), ensure_ascii=False)
        r = c.post("/api/memory/promote/m3", headers=_H, content=raw)
        self.assertEqual(r.status_code, 202)
        aid = r.json()["approval"]["id"]
        tk = approvals.approve(aid, by="tester")["ticket"]
        tampered = json.dumps(self._m3_payload(m2, long_term=True, note="改"),
                              ensure_ascii=False)
        r = c.post("/api/memory/promote/m3",
                   headers={**_H, "x-hub-approval": f"{aid}:{tk}"},
                   content=tampered)
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(self._arch_rows(), [])

    def test_m3_duplicate_never_overwrites_existing(self):
        c = self._client(high_risk=False)
        m1a = self._l1("源 A")
        m2a = self._m2(c, m1a, "长期稳定结论")
        _, tk = self._ticket()
        r = c.post("/api/memory/promote/m3", headers={**_H, "x-hub-approval": tk},
                   json=self._m3_payload(m2a))
        self.assertEqual(r.status_code, 200, r.text)
        first = r.json()["target_memory_id"]
        before = db.query("SELECT * FROM memories WHERE id=?", (first,))[0]
        # 新源 → 新 M2（旧 M2 已 superseded，不参与精确去重）→ 再晋升同一结论
        m1b = self._l1("源 B")
        m2b = self._m2(c, m1b, "长期稳定结论")
        self.assertNotEqual(m2b, m2a)
        _, tk = self._ticket()
        r = c.post("/api/memory/promote/m3", headers={**_H, "x-hub-approval": tk},
                   json=self._m3_payload(m2b, citation_ref={
                       "source_id": "sess-2", "summary_hash": "sha256:new"}))
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["status"], "duplicate")
        self.assertEqual(d["target_memory_id"], first)
        self.assertEqual(d["id"], first)
        # 原 M3 一字未改、未被 supersede，仍只有一条 ARCH
        rows = self._arch_rows()
        self.assertEqual(len(rows), 1)
        after = rows[0]
        self.assertEqual(after["content"], before["content"])
        self.assertEqual(after["citation_ref"], before["citation_ref"])
        self.assertEqual(after["status"], "active")
        self.assertEqual(after["version"], before["version"])
        self.assertIsNone(after["superseded_by"])
        self.assertEqual(len(self._versions(first)), 1)
        # 第二张 M2 保持 active（没被悄悄标掉）
        src_b = db.query("SELECT * FROM memories WHERE id=?", (m2b,))[0]
        self.assertEqual(src_b["status"], "active")
        prom = db.query("SELECT * FROM memory_promotions WHERE id=?",
                        (d["promotion_id"],))[0]
        self.assertEqual(prom["status"], "confirmed")
        self.assertEqual(prom["dedup_of"], first)

    def test_promoted_arch_never_auto_evicted_or_superseded(self):
        c = self._client(high_risk=False)
        m1 = self._l1("源")
        m2 = self._m2(c, m1, "永不覆盖的长期结论")
        _, tk = self._ticket()
        r = c.post("/api/memory/promote/m3", headers={**_H, "x-hub-approval": tk},
                   json=self._m3_payload(m2))
        self.assertEqual(r.status_code, 200, r.text)
        tid = r.json()["target_memory_id"]
        # 容量淘汰：CAP=0 也不得选走 promoted 行
        import memory_archive
        with mock.patch.object(memory_archive, "PER_AGENT_CAP", 0):
            evicted = memory_archive._enforce_cap("promotion", "2026-12-20T00:00:00+00:00",
                                                  "tester")
        self.assertEqual(evicted, [])
        row = db.query("SELECT * FROM memories WHERE id=?", (tid,))[0]
        self.assertEqual(row["status"], "active")
        # 归档写入口：近似重复提交不得 supersede promoted 行
        out = memory_archive.submit("永不覆盖的长期结论（改写版）", "fact", "claude",
                                    "distilled")
        row2 = db.query("SELECT * FROM memories WHERE id=?", (tid,))[0]
        self.assertEqual(row2["status"], "active")
        self.assertIsNone(row2["superseded_by"])
        self.assertEqual(row2["content"], "永不覆盖的长期结论")
        self.assertNotEqual(out.get("superseded_ids"), [tid])
        # 精确重复提交：返回 duplicate 指向已有行，原行不动
        out2 = memory_archive.submit("永不覆盖的长期结论", "fact", "claude", "distilled")
        self.assertEqual(out2["status"], "duplicate")
        self.assertEqual(out2["id"], tid)
        self.assertEqual(len(self._arch_rows()), 2)

    def test_l1_delete_rejects_m2_and_m3_but_allows_m1(self):
        c = self._client(high_risk=False)
        m1 = self._l1("源")
        m2 = self._m2(c, m1, "长期结论")
        _, tk = self._ticket()
        r = c.post("/api/memory/promote/m3", headers={**_H, "x-hub-approval": tk},
                   json=self._m3_payload(m2))
        self.assertEqual(r.status_code, 200, r.text)
        m3 = r.json()["target_memory_id"]
        r = c.delete(f"/api/memory/l1/{m3}", headers=_H)
        self.assertEqual(r.status_code, 403)
        self.assertIn("M3", r.json()["detail"])
        r = c.delete(f"/api/memory/l1/{m2}", headers=_H)
        self.assertEqual(r.status_code, 403)
        r = c.delete("/api/memory/l1/99999", headers=_H)
        self.assertEqual(r.status_code, 404)
        r = c.delete(f"/api/memory/l1/{m1}", headers=_H)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "deleted")
        self.assertEqual(
            db.query("SELECT status FROM memories WHERE id=?", (m1,))[0]["status"],
            "deleted")


if __name__ == "__main__":
    unittest.main()
