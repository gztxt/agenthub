#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：P1-1 技能分发收归 magpie（唯一分发权威）。

判据：
1. 源技能 realpath 命中 magpie library 且目标路由能映射到 magpie agent 时，
   install/remove 必须委托 `magpie library skill agents`（CLI），不由 hub 直接建/删软链；
2. 委托失败 502（fail-closed，不静默回落直写造成双写者）；
3. 委托成功但软链回读未就位 502（不许把「命令退出 0」当成功）；
4. 未托管技能/未映射路由仍走原 hub 软链路径（既有 TestInstall 覆盖）。
"""
import asyncio
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

import db                     # noqa: E402
import magpie_client as mc    # noqa: E402
import skill                  # noqa: E402
import skill_scan  # noqa: E402  断环F：扫描符号 patch 点改指地基
import writeauth              # noqa: E402

from fastapi import FastAPI   # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def _mk_skill(root: pathlib.Path, name: str) -> pathlib.Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: 测试\n---\n正文\n", encoding="utf-8")
    return d


class TestMagpieDelegate(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0skillmp-"))
        self.src_root = self.tmp / "techdocs"
        self.claude_root = self.tmp / "claude"
        self.codex_root = self.tmp / "codex"
        self.src_root.mkdir()
        self.claude_root.mkdir()
        self.codex_root.mkdir()
        self._saved_dirs = dict(skill_scan.SKILL_DIRS)
        skill_scan.SKILL_DIRS = {"techdocs": str(self.src_root),
                            "claude": str(self.claude_root),
                            "codex": str(self.codex_root)}
        db.init_db(self.tmp / "t.db")
        _app = FastAPI()
        _app.include_router(skill.router)
        _app.middleware("http")(writeauth.write_gate)
        os.environ["TERM_TOKEN"] = "l0-skill-test-token"
        self.client = TestClient(_app)
        self.skill_dir = _mk_skill(self.src_root, "demo-mp")
        self.src_rp = os.path.realpath(self.skill_dir)
        self.addCleanup(self._restore)

    def _restore(self):
        skill_scan.SKILL_DIRS = self._saved_dirs
        os.environ.pop("TERM_TOKEN", None)
        try:
            db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _hdr(self):
        return {"x-hub-token": "l0-skill-test-token"}

    def _map(self, agents):
        return {self.src_rp: {"name": "demo-mp", "agents": list(agents),
                              "from": "test", "kind": "folder"}}

    def test_install_delegates_to_magpie(self):
        calls = []

        def fake_set(name, agents):
            calls.append((name, list(agents)))
            os.symlink(self.src_rp, str(self.claude_root / "demo-mp"))
            return True, "ok"

        with mock.patch.object(mc, "library_skills_map", lambda: (self._map([]), "")), \
                mock.patch.object(mc, "library_skill_set_agents", fake_set):
            r = self.client.post("/api/skill/install", json={
                "name": "demo-mp", "from_route": "techdocs", "targets": ["claude"]},
                headers=self._hdr())
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["via"], "magpie")
        self.assertEqual(body["created"], ["claude"])
        self.assertEqual(calls, [("demo-mp", ["claude"])])
        self.assertTrue(os.path.islink(self.claude_root / "demo-mp"))

    def test_install_merges_existing_agents(self):
        calls = []

        def fake_set(name, agents):
            calls.append((name, list(agents)))
            os.symlink(self.src_rp, str(self.claude_root / "demo-mp"))
            return True, "ok"

        with mock.patch.object(mc, "library_skills_map", lambda: (self._map(["codex"]), "")), \
                mock.patch.object(mc, "library_skill_set_agents", fake_set):
            r = self.client.post("/api/skill/install", json={
                "name": "demo-mp", "from_route": "techdocs", "targets": ["claude"]},
                headers=self._hdr())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(calls[0][1], ["codex", "claude"])

    def test_install_cli_failure_502_no_symlink(self):
        with mock.patch.object(mc, "library_skills_map", lambda: (self._map([]), "")), \
                mock.patch.object(mc, "library_skill_set_agents",
                                  lambda n, a: (False, "library read-only")):
            r = self.client.post("/api/skill/install", json={
                "name": "demo-mp", "from_route": "techdocs", "targets": ["claude"]},
                headers=self._hdr())
        self.assertEqual(r.status_code, 502, r.text)
        self.assertFalse(os.path.lexists(self.claude_root / "demo-mp"))

    def test_install_cli_ok_but_link_missing_502(self):
        with mock.patch.object(mc, "library_skills_map", lambda: (self._map([]), "")), \
                mock.patch.object(mc, "library_skill_set_agents", lambda n, a: (True, "ok")):
            r = self.client.post("/api/skill/install", json={
                "name": "demo-mp", "from_route": "techdocs", "targets": ["claude"]},
                headers=self._hdr())
        self.assertEqual(r.status_code, 502, r.text)

    def test_remove_delegates_to_magpie(self):
        os.symlink(self.src_rp, str(self.claude_root / "demo-mp"))
        calls = []

        def fake_set(name, agents):
            calls.append((name, list(agents)))
            os.unlink(str(self.claude_root / "demo-mp"))
            return True, "ok"

        with mock.patch.object(mc, "library_skills_map", lambda: (self._map(["claude", "pi"]), "")), \
                mock.patch.object(mc, "library_skill_set_agents", fake_set):
            r = self.client.delete("/api/skill/remove", params={
                "name": "demo-mp", "route": "claude"}, headers=self._hdr())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["via"], "magpie")
        self.assertEqual(calls, [("demo-mp", ["pi"])])
        self.assertFalse(os.path.lexists(self.claude_root / "demo-mp"))
        self.assertTrue((self.src_root / "demo-mp" / "SKILL.md").is_file())

    def test_remove_cli_failure_502_link_intact(self):
        os.symlink(self.src_rp, str(self.claude_root / "demo-mp"))
        with mock.patch.object(mc, "library_skills_map", lambda: (self._map(["claude"]), "")), \
                mock.patch.object(mc, "library_skill_set_agents", lambda n, a: (False, "boom")):
            r = self.client.delete("/api/skill/remove", params={
                "name": "demo-mp", "route": "claude"}, headers=self._hdr())
        self.assertEqual(r.status_code, 502, r.text)
        self.assertTrue(os.path.islink(self.claude_root / "demo-mp"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
