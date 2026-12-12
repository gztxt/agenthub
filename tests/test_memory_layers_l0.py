#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-20 L0：M1/M2/M3 层标签契约。"""
import datetime as dt
import importlib
import json
import os
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

import db


class MemoryLayerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="t20-layers-"))
        self.old_data_dir = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = str(self.tmp)
        db.init_db(self.tmp / "hub.db")

    def tearDown(self):
        db._conn.close()
        db._conn = None
        if self.old_data_dir is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self.old_data_dir


class TestMemoryLayers(MemoryLayerCase):
    def test_injection_context_has_three_layer_labels(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from unittest import mock
        import memory
        import tdai_client
        db.execute(
            "INSERT INTO memory_docs(layer,content,manual,updated_at) VALUES(?,?,?,?)",
            ("L3", "画像内容", "", "2026-12-12T00:00:00+00:00"))
        db.execute(
            "INSERT INTO memory_docs(layer,content,manual,updated_at) VALUES(?,?,?,?)",
            ("L2", "最近内容", "", "2026-12-12T00:00:00+00:00"))
        db.execute(
            "INSERT INTO memories(layer,category,content,source,status,created_at,updated_at) "
            "VALUES('L1','fact','相关记忆内容','test','active','2026-12-12T00:00:00+00:00','2026-12-12T00:00:00+00:00')")
        async def fake_search(q, limit=10, mem_type=None, timeout_s=None):
            return {"ok": True, "count": 1, "items": [{
                "id": "tdai-1", "content": "相关记忆内容", "category": "fact",
                "created_at": "2026-12-12T00:00:00+00:00"}]}
        async def fake_scenarios(path_prefix="", timeout_s=None):
            return {"ok": True, "count": 1, "entries": [{"path": "library://one"}]}
        app = FastAPI()
        app.include_router(memory.router)
        with mock.patch.object(tdai_client, "search_memories", fake_search), \
             mock.patch.object(tdai_client, "scenario_ls", fake_scenarios):
            client = TestClient(app)
            response = client.get(
                "/api/memory/context?sources=local,tdai&q=相关记忆&scenes=1")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        context = data["context"]
        manifest = data["manifest"]
        for label in ("[M1/最近]", "[M2/库]", "[M3/画像]"):
            self.assertIn(label, context)
        layers = [p.get("memory_layer") for p in manifest["parts"]]
        self.assertIn("M1", layers)
        self.assertIn("M2", layers)
        self.assertIn("M3", layers)

    def test_m3_without_citation_rejected(self):
        memory_archive = importlib.import_module("memory_archive")
        with self.assertRaises(ValueError) as ctx:
            memory_archive.submit("稳定偏好", "preference", "claude", "distilled",
                                  citation_ref=json.dumps({"source_id": "task-1"}))
        self.assertIn("citation_ref", str(ctx.exception))
        self.assertIn("摘要 hash", str(ctx.exception))

    def test_m3_with_citation_saved_and_readable(self):
        memory_archive = importlib.import_module("memory_archive")
        citation = {"source_id": "session-123", "summary_hash": "a" * 64}
        result = memory_archive.submit(
            "稳定偏好", "preference", "claude", "distilled", citation_ref=citation)
        self.assertEqual(result["status"], "created")
        row = memory_archive.list_rows()["memories"][0]
        self.assertEqual(row["memory_layer_code"], "M3")
        self.assertEqual(row["memory_layer"], "画像")
        saved = json.loads(row["citation_ref"])
        self.assertEqual(saved["source_id"], "session-123")
        self.assertEqual(saved["summary_hash"], "a" * 64)

    def test_m1_retention_cleanup_counts_and_audits(self):
        now = dt.datetime.now(dt.timezone.utc)
        old = (now - dt.timedelta(days=31)).isoformat()
        fresh = now.isoformat()
        for i, stamp in enumerate((old, fresh)):
            db.execute(
                "INSERT INTO memories(layer,category,content,source,status,created_at,updated_at) "
                "VALUES('L1','fact',?, 'test','active',?,?)",
                (f"记忆 {i}", stamp, stamp))
        deleted = importlib.import_module("memory").sweep_expired_m1()
        self.assertEqual(deleted, 1)
        rows = db.query("SELECT status FROM memories ORDER BY id")
        self.assertEqual([r["status"] for r in rows], ["deleted", "active"])
        audit = db.query(
            "SELECT detail FROM asset_audit WHERE asset_type='memory_l1' "
            "AND asset_slug='expired' ORDER BY id DESC LIMIT 1")
        self.assertEqual(len(audit), 1)
        detail = json.loads(audit[0]["detail"])
        self.assertEqual(detail["count"], 1)
        self.assertEqual(detail["reason"], "m1_retention_expired")

    def test_unlabelled_legacy_rows_do_not_crash(self):
        db.execute(
            "INSERT INTO memories(layer,category,content,source,status,created_at,updated_at) "
            "VALUES('L1','fact','legacy','test','active','2026-12-12T00:00:00+00:00','2026-12-12T00:00:00+00:00')")
        memory = importlib.import_module("memory")
        row = memory._local_l1("legacy", 10)[0]
        self.assertEqual(row["memory_layer"], "M1")
        self.assertEqual(memory.layer_label({}), "unknown")


if __name__ == "__main__":
    unittest.main()
