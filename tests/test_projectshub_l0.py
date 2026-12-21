#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic · B4 Project Hub（T4-01..T4-05）。

守住五件事：
  T4-01 统一项目模型 + 幂等迁移（local/github 映射稳定，重复迁移零重复行）
  T4-02 项目上下文 + 知识只存引用（带正文/未知键 400），细/粗 scope 可反查
  T4-03 链路关联（goal → plan → run → task → attempt → artifact/acceptance 反向可查）
  T4-04 标准工作流（状态机合法/非法迁移；confirm→assign 必须人工审批票据）
  T4-05 交付中心（result/changed_files/git_diff/generated_docs/test_results/
        failures/acceptance_evidence/cost/next_steps/milestones 全字段）

零宿主依赖：不 read 真库、不打网络、不 import src.main；
FastAPI 只挂 projectshub.router，writeauth 用替身控制 allow/deny/misconfig。
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import authz  # noqa: E402
import db  # noqa: E402
import approvals  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import projectshub  # noqa: E402
import tasks as tasks_mod  # noqa: E402


def _allow(req, method):
    req.state.actor = "tester"
    return ("allow", "test allow")


class ProjectHubTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbpath = pathlib.Path(self.tmp.name) / "hub-test.db"
        self._prev_conn = getattr(db, "_conn", None)
        db.init_db(self.dbpath)
        projectshub.reset_schema_cache()
        projectshub.ensure_schema()
        tasks_mod.ensure_schema()
        approvals.reset()
        self._prev_store = os.environ.get("APPROVALS_STORE")
        os.environ["APPROVALS_STORE"] = "memory"
        app = FastAPI()
        app.include_router(projectshub.router)
        self.client = TestClient(app)
        self._patch = mock.patch.object(
            projectshub.writeauth, "decide_req", side_effect=_allow)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        if self._prev_store is None:
            os.environ.pop("APPROVALS_STORE", None)
        else:
            os.environ["APPROVALS_STORE"] = self._prev_store
        approvals.reset()
        try:
            db._conn.close()  # type: ignore[union-attr]
        except Exception:
            pass
        db._conn = self._prev_conn
        projectshub.reset_schema_cache()
        self.tmp.cleanup()

    def _create(self, **kw):
        body = {"name": "demo"}
        body.update(kw)
        r = self.client.post("/api/projects", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["project"]


class TestT401Migration(ProjectHubTestBase):
    def test_migrate_is_idempotent_and_maps_local_and_github(self):
        payload = {
            "local_projects": [
                {"name": "Alpha Local", "path": "/tmp/alpha", "git": True,
                 "sessions": 3, "tier": "A"},
            ],
            "github_projects": [
                {"full_name": "acme/Beta", "name": "Beta", "owner": "acme",
                 "description": "remote", "local": {"found": True,
                                                    "path": "/tmp/beta"}},
            ],
        }
        r1 = self.client.post("/api/projects/migrate", json=payload)
        self.assertEqual(r1.status_code, 200, r1.text)
        d1 = r1.json()
        self.assertEqual((d1["total"], d1["inserted"], d1["updated"],
                          d1["unchanged"]), (2, 2, 0, 0))
        self.assertEqual(len(d1["project_ids"]), 2)
        local_id = [p for p in d1["project_ids"] if p.startswith("local:")][0]
        gh_id = [p for p in d1["project_ids"] if p.startswith("github:")][0]

        r2 = self.client.post("/api/projects/migrate", json=payload)
        self.assertEqual(r2.status_code, 200, r2.text)
        d2 = r2.json()
        self.assertEqual((d2["total"], d2["inserted"], d2["updated"],
                          d2["unchanged"]), (2, 0, 0, 2))
        self.assertEqual(set(d2["project_ids"]), set(d1["project_ids"]))

        listed = self.client.get("/api/projects").json()
        self.assertEqual(listed["count"], 2)
        by_id = {p["project_id"]: p for p in listed["projects"]}
        self.assertEqual(by_id[local_id]["source"], "local")
        self.assertEqual(by_id[local_id]["local_path"], "/tmp/alpha")
        self.assertEqual(by_id[gh_id]["source"], "github")
        self.assertEqual(by_id[gh_id]["github_repo"], "acme/beta")
        self.assertEqual(by_id[gh_id]["local_path"], "/tmp/beta")

    def test_duplicate_local_path_or_repo_conflicts(self):
        self._create(project_id="p1", local_path="/tmp/same",
                     github_repo="acme/One")
        r = self.client.post("/api/projects", json={
            "project_id": "p2", "name": "dup", "local_path": "/tmp/same"})
        self.assertEqual(r.status_code, 409, r.text)
        r = self.client.post("/api/projects", json={
            "project_id": "p3", "name": "dup", "github_repo": "ACME/one"})
        self.assertEqual(r.status_code, 409, r.text)


class TestT402ContextAndScopes(ProjectHubTestBase):
    def test_context_roundtrip_and_refs_only(self):
        self._create(project_id="p1")
        r = self.client.put("/api/projects/p1/context", json={
            "goal": "ship v1",
            "requirements": ["req-1"],
            "design_docs": [{"ref": "wiki/design.md", "title": "设计"}],
            "specs": ["specs/api.md"],
            "progress": "half",
            "done": ["a"], "todo": ["b"], "risks": ["c"], "decisions": ["d"],
        })
        self.assertEqual(r.status_code, 200, r.text)
        got = self.client.get("/api/projects/p1/context").json()["context"]
        self.assertEqual(got["goal"], "ship v1")
        self.assertEqual(got["design_docs"][0]["ref"], "wiki/design.md")
        self.assertEqual(got["specs"], ["specs/api.md"])
        self.assertEqual(got["todo"], ["b"])

    def test_refs_reject_inline_body_and_unknown_keys(self):
        self._create(project_id="p1")
        bad_payloads = [
            [{"ref": "wiki/a.md", "content": "inline body"}],
            [{"text": "no ref key"}],
            [{"ref": "wiki/a.md", "bogus": 1}],
            ["line1\nline2"],
        ]
        for bad in bad_payloads:
            r = self.client.put("/api/projects/p1/context", json={
                "design_docs": bad})
            self.assertEqual(r.status_code, 400, f"{bad!r} => {r.text}")
        r = self.client.post("/api/projects", json={
            "name": "x", "knowledge_refs": [{"ref": "k.md", "body": "no"}]})
        self.assertEqual(r.status_code, 400, r.text)

    def test_scope_tables_cover_project_routes(self):
        self.assertEqual(
            authz.scope_for_path("POST", "/api/projects"), "hub.catalog.write")
        self.assertEqual(
            authz.fine_scope_for_path("PUT", "/api/projects/p1/context"),
            "project.write")
        self.assertEqual(
            authz.fine_scope_for_path("POST", "/api/projects/p1/acceptances"),
            "task.approve")
        self.assertEqual(
            authz.fine_scope_for_path(
                "POST", "/api/projects/p1/workflows/w1/transition"),
            "task.approve")
        self.assertEqual(
            authz.read_scope_for_path("GET", "/api/projects/p1/lineage"),
            "project.read")
        for path in ("/api/projects", "/api/projects/p1",
                     "/api/projects/p1/context", "/api/projects/p1/lineage",
                     "/api/projects/p1/workflow", "/api/projects/p1/delivery"):
            self.assertEqual(authz.read_scope_for_path("GET", path),
                             "project.read", path)
        self.assertEqual(
            authz.fine_scope_for_path(
                "POST", "/api/projects/p1/artifacts/a1/verify"),
            "project.write")

    def test_writeauth_deny_and_misconfig_block_writes(self):
        for verdict, code in (("deny", 401), ("misconfig", 503)):
            with mock.patch.object(projectshub.writeauth, "decide_req",
                                   return_value=(verdict, "blocked")):
                r = self.client.post("/api/projects", json={"name": "nope"})
            self.assertEqual(r.status_code, code, r.text)
        self.assertEqual(self.client.get("/api/projects").json()["count"], 0)


class TestT403Lineage(ProjectHubTestBase):
    def test_lineage_reverse_lookup_all_entities(self):
        self._create(project_id="p1", name="lineage")
        goal = self.client.post(
            "/api/projects/p1/goals", json={"title": "g1"}).json()["goal"]
        plan = self.client.post(
            "/api/projects/p1/plans",
            json={"goal_id": goal["goal_id"], "title": "pl1"}).json()["plan"]
        r = self.client.post("/api/projects/p1/links", json={
            "run_id": "run-1", "goal_id": goal["goal_id"],
            "plan_id": plan["plan_id"]})
        self.assertEqual(r.status_code, 200, r.text)
        now = "2026-12-20T00:00:00+00:00"
        db.execute(
            "INSERT INTO tasks(run_id,task_id,goal,prompt,status,verdict,verify_reason,"
            "spent_ms,spent_tokens,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("run-1", "t1", "goal", "do it", "failed", "fail", "bad output",
             120, 300, now, now),
        )
        db.execute(
            "INSERT INTO task_attempts(attempt_id,run_id,task_id,agent_id,model,"
            "status,verification_result,tokens,cost,artifact_refs,error) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("att-1", "run-1", "t1", "claude", "m", "failed", "fail", 300,
             0.01, '["out/a.txt"]', "boom"),
        )
        self.client.post("/api/projects/p1/artifacts", json={
            "run_id": "run-1", "task_id": "t1", "attempt_id": "att-1",
            "ref": "out/report.md", "kind": "doc", "summary": "report"})
        self.client.post("/api/projects/p1/acceptances", json={
            "run_id": "run-1", "task_id": "t1", "verdict": "rejected",
            "evidence": ["e1"]})

        lg = self.client.get("/api/projects/p1/lineage").json()
        self.assertEqual(lg["ok"], True)
        self.assertEqual(len(lg["goals"]), 1)
        self.assertEqual(len(lg["plans"]), 1)
        self.assertEqual([x["run_id"] for x in lg["links"]], ["run-1"])
        self.assertEqual(len(lg["tasks"]), 1)
        self.assertEqual(lg["tasks"][0]["task_id"], "t1")
        self.assertEqual(len(lg["attempts"]), 1)
        self.assertEqual(lg["attempts"][0]["attempt_id"], "att-1")
        refs = {a["ref"] for a in lg["artifacts"]}
        self.assertIn("out/report.md", refs)
        self.assertIn("out/a.txt", refs)
        self.assertEqual(lg["acceptances"][0]["verdict"], "rejected")
        self.assertEqual(lg["counts"]["tasks"], 1)

    def test_link_rejects_goal_from_another_project(self):
        self._create(project_id="p1")
        self._create(project_id="p2")
        g = self.client.post(
            "/api/projects/p2/goals", json={"title": "other"}).json()["goal"]
        r = self.client.post("/api/projects/p1/links", json={
            "run_id": "r", "goal_id": g["goal_id"]})
        self.assertEqual(r.status_code, 404, r.text)


class TestT404Workflow(ProjectHubTestBase):
    def _wf(self, pid="p1"):
        self._create(project_id=pid)
        return self.client.post(
            f"/api/projects/{pid}/workflows", json={}).json()["workflow"]

    def _tr(self, wid, to, pid="p1", headers=None, **kw):
        body = {"to_state": to}
        body.update(kw)
        return self.client.post(
            f"/api/projects/{pid}/workflows/{wid}/transition",
            json=body, headers=headers or {})

    def test_state_machine_and_illegal_transitions(self):
        wf = self._wf()
        wid = wf["workflow_id"]
        self.assertEqual(wf["state"], "requirements")
        self.assertEqual(self._tr(wid, "execute").status_code, 409)
        self.assertEqual(self._tr(wid, "bogus").status_code, 400)
        self.assertEqual(self._tr(wid, "plan").status_code, 200)
        self.assertEqual(self._tr(wid, "review").status_code, 200)
        self.assertEqual(self._tr(wid, "plan").status_code, 200)

    def test_confirm_to_assign_requires_approval_ticket(self):
        wf = self._wf()
        wid = wf["workflow_id"]
        for state in ("plan", "review", "confirm"):
            r = self._tr(wid, state)
            self.assertEqual(r.status_code, 200, r.text)
        r = self._tr(wid, "assign")
        self.assertEqual(r.status_code, 202, r.text)
        ask = r.json()
        self.assertTrue(ask["requires_approval"])
        aid = ask["approval"]["id"]
        self.assertEqual(ask["approval"]["state"], "pending")

        # 非法/缺失票据：403
        bad = self._tr(wid, "assign", headers={"x-hub-approval": "bogus"})
        self.assertEqual(bad.status_code, 403, bad.text)

        tk = approvals.approve(aid, by="tester")["ticket"]
        ok = self._tr(wid, "assign",
                      headers={"x-hub-approval": f"{aid}:{tk}"})
        self.assertEqual(ok.status_code, 200, ok.text)
        wf2 = ok.json()["workflow"]
        self.assertEqual(wf2["state"], "assign")
        self.assertEqual(wf2["approval_id"], aid)
        self.assertEqual(wf2["approved_by"], "tester")
        self.assertEqual(len(wf2["events"]), 4)

        # 重放旧票据不可用（已消费）
        ok2, why = approvals.verify_and_consume(
            aid, tk, "POST", "/api/projects/p1/workflows/%s/transition" % wid,
            "tester")
        self.assertFalse(ok2)
        self.assertIn("使用过", why)


class TestT405Delivery(ProjectHubTestBase):
    def test_delivery_center_full_fields_with_git_repo(self):
        repo = pathlib.Path(self.tmp.name) / "repo"
        repo.mkdir()
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"],
                       check=True, env=env)
        (repo / "a.txt").write_text("two\n", encoding="utf-8")
        (repo / "new.txt").write_text("new\n", encoding="utf-8")

        self._create(project_id="p1", name="delivery", local_path=str(repo))
        self.client.put("/api/projects/p1/context", json={
            "goal": "g", "design_docs": [{"ref": "docs/design.md"}],
            "todo": ["follow-up"], "progress": "80%"})
        now = "2026-12-20T00:00:00+00:00"
        self.client.post("/api/projects/p1/links", json={"run_id": "run-1"})
        db.execute(
            "INSERT INTO tasks(run_id,task_id,goal,prompt,status,verdict,"
            "verify_reason,spent_ms,spent_tokens,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("run-1", "t1", "g", "p", "failed", "fail", "tests failed",
             500, 200, now, now))
        db.execute(
            "INSERT INTO task_attempts(attempt_id,run_id,task_id,status,"
            "verification_result,tokens,cost,artifact_refs,error) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("att-1", "run-1", "t1", "failed", "fail", 200, 0.25,
             '["out/code.patch"]', "boom"))
        self.client.post("/api/projects/p1/artifacts", json={
            "run_id": "run-1", "ref": "out/design.md", "kind": "doc",
            "summary": "design doc"})
        self.client.post("/api/projects/p1/artifacts", json={
            "run_id": "run-1", "ref": "out/impl.py", "kind": "file"})
        self.client.post("/api/projects/p1/acceptances", json={
            "run_id": "run-1", "task_id": "t1", "verdict": "partial",
            "evidence": ["pytest: 0 passed"]})
        self.client.post("/api/projects/p1/budget", json={
            "budget_ms": 5000, "budget_tokens": 1000, "budget_cost": 1.5})
        ms = self.client.post("/api/projects/p1/milestones", json={
            "title": "M1"}).json()["milestone"]
        self.client.post(
            f"/api/projects/p1/milestones/{ms['milestone_id']}/complete")

        r = self.client.get("/api/projects/p1/delivery")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        for key in ("result", "changed_files", "git_diff", "git_note",
                    "generated_docs", "test_results", "failures",
                    "acceptance_evidence", "cost", "next_steps",
                    "milestones"):
            self.assertIn(key, d)
        self.assertEqual(d["result"]["tasks_total"], 1)
        self.assertEqual(d["result"]["tasks_failed"], 1)
        self.assertEqual(d["result"]["attempts_total"], 1)
        self.assertEqual(d["result"]["acceptances_total"], 1)
        self.assertIn("a.txt", d["changed_files"])
        self.assertIn("new.txt", d["changed_files"])
        self.assertIn("out/impl.py", d["changed_files"])
        self.assertIn("out/code.patch", d["changed_files"])
        self.assertIn("two", d["git_diff"])
        self.assertEqual(d["git_note"], "")
        doc_refs = [g["ref"] for g in d["generated_docs"]]
        self.assertIn("out/design.md", doc_refs)
        self.assertIn("docs/design.md", doc_refs)
        self.assertEqual(len(d["test_results"]), 1)
        self.assertTrue(any(f.get("source") == "task" for f in d["failures"]))
        self.assertTrue(any(f.get("source") == "attempt" for f in d["failures"]))
        self.assertEqual(d["acceptance_evidence"][0]["verdict"], "partial")
        self.assertEqual(d["cost"]["spent_ms"], 500)
        self.assertEqual(d["cost"]["spent_tokens"], 400)
        self.assertEqual(d["cost"]["cost"], 0.25)
        self.assertEqual(d["cost"]["budget_ms"], 5000)
        self.assertIn("follow-up", [x.get("text") for x in d["next_steps"]])
        self.assertTrue(any(x.get("type") == "fix_failed_task"
                            for x in d["next_steps"]))
        self.assertEqual(d["milestones"][0]["status"], "done")


class TestT502ArtifactVerify(ProjectHubTestBase):
    def test_legacy_artifact_table_migrates_idempotently(self):
        db.execute("DROP TABLE project_artifacts")
        db.execute(
            "CREATE TABLE project_artifacts (artifact_id TEXT PRIMARY KEY,"
            "project_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '',"
            "task_id TEXT NOT NULL DEFAULT '', attempt_id TEXT NOT NULL DEFAULT '',"
            "ref TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'file',"
            "summary TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
        db.execute(
            "INSERT INTO project_artifacts VALUES(?,?,?,?,?,?,?,?,?)",
            ("a-old", "p1", "", "", "", "legacy.txt", "file", "old", "2026-01-01"))
        projectshub.reset_schema_cache()
        projectshub.ensure_schema()
        projectshub.ensure_schema()
        cols = {r["name"] for r in db.query("PRAGMA table_info(project_artifacts)")}
        for col in ("checksum_sha256", "description", "created_by",
                    "verification_status", "verification_detail", "verified_at"):
            self.assertIn(col, cols)
        rows = db.query("SELECT * FROM project_artifacts WHERE artifact_id='a-old'")
        self.assertEqual(rows[0]["summary"], "old")
        self.assertEqual(rows[0]["verification_status"], "unverified")
        self.assertEqual(rows[0]["checksum_sha256"], "")

    def test_verify_artifact_checksum_and_rejects_path_escape(self):
        import hashlib
        root = pathlib.Path(self.tmp.name) / "project"
        root.mkdir()
        target = root / "out.txt"
        target.write_bytes(b"hello artifact")
        digest = hashlib.sha256(b"hello artifact").hexdigest()
        self._create(project_id="p1", local_path=str(root))

        r = self.client.post("/api/projects/p1/artifacts", json={
            "ref": "out.txt", "kind": "file", "description": "d",
            "checksum_sha256": digest.upper()})
        self.assertEqual(r.status_code, 200, r.text)
        art = r.json()["artifact"]
        self.assertEqual(art["checksum_sha256"], digest)
        self.assertEqual(art["description"], "d")
        self.assertEqual(art["created_by"], "tester")
        self.assertEqual(art["verification_status"], "unverified")

        v = self.client.post(
            f"/api/projects/p1/artifacts/{art['artifact_id']}/verify", json={})
        self.assertEqual(v.status_code, 200, v.text)
        self.assertEqual(v.json()["artifact"]["verification_status"], "verified")
        self.assertEqual(v.json()["actual_sha256"], digest)
        self.assertTrue(v.json()["artifact"]["verified_at"])

        bad = self.client.post(
            f"/api/projects/p1/artifacts/{art['artifact_id']}/verify",
            json={"expected_sha256": "0" * 64})
        self.assertEqual(bad.json()["artifact"]["verification_status"], "mismatch")

        outside = pathlib.Path(self.tmp.name) / "outside.txt"
        outside.write_text("secret")
        r2 = self.client.post("/api/projects/p1/artifacts", json={
            "ref": "../outside.txt", "kind": "file"})
        escaped = r2.json()["artifact"]
        ev = self.client.post(
            f"/api/projects/p1/artifacts/{escaped['artifact_id']}/verify", json={})
        self.assertEqual(ev.json()["artifact"]["verification_status"], "unavailable")
        self.assertNotIn("hello", ev.json()["artifact"]["verification_detail"])

        lg = self.client.get("/api/projects/p1/lineage").json()
        listed = [a for a in lg["artifacts"] if a["artifact_id"] == art["artifact_id"]]
        self.assertEqual(listed[0]["checksum_sha256"], digest)
        self.assertIn("verification_status", listed[0])


if __name__ == "__main__":
    unittest.main()
