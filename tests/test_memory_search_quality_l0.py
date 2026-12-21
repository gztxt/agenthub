#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T5-04 L0：检索质量（过滤 / 去重 / 降级可见 / RRF 来源）。

验收点（任务书 T5-04）：
  · 过滤：项目 / agent / 时间 / 层 / 来源，非法值 400（不静默忽略）
  · 跨源内容去重：合并来源证明、可关、去重腾出的槽位回填
  · RRF：本地关键词 + TDAI 语义两路融合，条目带 source/memory_layer
  · 降级可见：失败源进 degraded / degraded_detail，semantic_state 降级
"""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

import db


class SearchQualityCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="t504-search-"))
        self.old_data_dir = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = str(self.tmp)
        self.old_conn = getattr(db, "_conn", None)
        db.init_db(self.tmp / "hub.db")
        import memory
        memory._ensure_memory_layer_column()
        self.memory = memory
        self.app = FastAPI()
        self.app.include_router(memory.router)
        self.client = TestClient(self.app)

    def tearDown(self):
        db._conn.close()
        db._conn = self.old_conn
        if self.old_data_dir is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self.old_data_dir

    def _insert(self, content, *, project_id=None, agent_id=None,
                created_at="2026-12-01T00:00:00+00:00", memory_layer=None,
                updated_at=None):
        db.execute(
            "INSERT INTO memories(layer,category,content,source,status,"
            "created_at,updated_at,project_id,agent_id,memory_layer) "
            "VALUES('L1','fact',?,'manual','active',?,?,?,?,?)",
            (content, created_at, updated_at or created_at,
             project_id, agent_id, memory_layer))

    def _fake_tdai(self, items, ok=True, error=None):
        async def fake_search(q, limit=10, mem_type=None, timeout_s=None):
            if not ok:
                return {"ok": False, "count": 0, "items": [], "error": error}
            return {"ok": True, "count": len(items), "items": list(items),
                    "ms": 1.2}
        return fake_search


class TestFilterParamValidation(SearchQualityCase):
    def test_layer_filter_parse_valid_and_invalid(self):
        self.assertEqual(self.memory._parse_layer_filter("m1, M3"),
                         {"M1", "M3"})
        self.assertEqual(self.memory._parse_layer_filter(None), set())
        with self.assertRaises(HTTPException) as ctx:
            self.memory._parse_layer_filter("M1,M9")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("M9", ctx.exception.detail)

    def test_ts_bound_parse_iso_epoch_and_date_end(self):
        m = self.memory
        self.assertIsNone(m._parse_ts_bound(None, "since"))
        self.assertIsNone(m._parse_ts_bound("  ", "since"))
        self.assertEqual(m._parse_ts_bound("1735689600", "since"), 1735689600.0)
        self.assertAlmostEqual(
            m._parse_ts_bound("2026-06-01T00:00:00Z", "since"),
            m._parse_ts_bound("2026-05-31T22:00:00-02:00", "since"))
        start = m._parse_ts_bound("2026-06-01", "since")
        end = m._parse_ts_bound("2026-06-01", "until", end=True)
        self.assertAlmostEqual(end - start, 86399.999999, places=4)
        with self.assertRaises(HTTPException) as ctx:
            m._parse_ts_bound("not-a-date", "since")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_endpoint_rejects_bad_layer_and_bad_time(self):
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai([])):
            self.assertEqual(
                self.client.get("/api/memory/search?q=x&layer=M9"
                                "&sources=local,tdai").status_code, 400)
            self.assertEqual(
                self.client.get("/api/memory/search?q=x&since=oops"
                                "&sources=local,tdai").status_code, 400)
            r = self.client.get(
                "/api/memory/search?q=x&since=2026-12-01&until=2026-01-01"
                "&sources=local,tdai")
            self.assertEqual(r.status_code, 400)


class TestFilters(SearchQualityCase):
    def test_filter_by_project_id(self):
        self._insert("项目甲 部署 端口 8123", project_id="p-alpha")
        self._insert("项目乙 部署 端口 8124", project_id="p-beta")
        tdai_items = [
            {"id": "t1", "content": "项目甲 语义命中", "source": "tdai_l1",
             "project_id": "p-alpha",
             "created_at": "2026-12-01T00:00:00+00:00"},
            {"id": "t2", "content": "项目乙 语义命中", "source": "tdai_l1",
             "project_id": "p-beta",
             "created_at": "2026-12-01T00:00:00+00:00"},
            {"id": "t3", "content": "无项目 语义命中", "source": "tdai_l1",
             "created_at": "2026-12-01T00:00:00+00:00"},
        ]
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai(tdai_items)):
            r = self.client.get(
                "/api/memory/search?q=部署&sources=local,tdai&project_id=p-alpha")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        contents = [m["content"] for m in data["memories"]]
        self.assertEqual(contents, ["项目甲 语义命中", "项目甲 部署 端口 8123"])
        self.assertEqual(data["filters"]["project_id"], "p-alpha")
        self.assertTrue(data["filters"]["applied"])
        backends = {b["name"]: b for b in data["backends"]}
        self.assertEqual(backends["local"]["count"], 1)
        self.assertEqual(backends["tdai_l1"]["count"], 1)

    def test_filter_by_agent_id(self):
        self._insert("agent 甲 的结论", agent_id="claude")
        self._insert("agent 乙 的结论", agent_id="codex")
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai([])):
            r = self.client.get(
                "/api/memory/search?q=结论&sources=local,tdai&agent_id=claude")
        data = r.json()
        self.assertEqual([m["content"] for m in data["memories"]],
                         ["agent 甲 的结论"])
        self.assertEqual(data["filters"]["agent_id"], "claude")

    def test_filter_by_time_since_and_until(self):
        self._insert("一月 端口 记录", created_at="2026-01-01T00:00:00+00:00")
        self._insert("六月 端口 记录", created_at="2026-06-01T12:00:00+00:00")
        self._insert("十二月 端口 记录", created_at="2026-12-01T00:00:00+00:00")
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai([])):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local&since=2026-05-01")
            self.assertEqual([m["content"] for m in r.json()["memories"]],
                             ["十二月 端口 记录", "六月 端口 记录"])
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local&until=2026-06-01")
            # 纯日期 until 含当天整天：06-01T12:00 也要算进来
            self.assertEqual([m["content"] for m in r.json()["memories"]],
                             ["六月 端口 记录", "一月 端口 记录"])
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local"
                "&since=1735689600&until=2026-02-01")
            self.assertEqual([m["content"] for m in r.json()["memories"]],
                             ["一月 端口 记录"])

    def test_filter_by_layer(self):
        self._insert("默认 标签 端口 记录")                       # local -> M1
        self._insert("显式 M2 端口 记录", memory_layer="M2")
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai([])):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local&layer=M2")
            data = r.json()
            self.assertEqual([m["content"] for m in data["memories"]],
                             ["显式 M2 端口 记录"])
            self.assertEqual(data["layers"], {"0": "M2"})
            self.assertEqual(data["filters"]["layer"], ["M2"])
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local&layer=M1")
            self.assertEqual([m["content"] for m in r.json()["memories"]],
                             ["默认 标签 端口 记录"])

    def test_filter_by_source_skips_other_backends(self):
        self._insert("端口 本地 记录")
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai([{"id": "t1", "source": "tdai_l1", "content": "端口 TDAI"}])):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local")
        data = r.json()
        self.assertEqual([m["source"] for m in data["memories"]], ["local"])
        self.assertFalse(data["tdai"])
        self.assertEqual(data["semantic_state"], "none_degraded")
        self.assertEqual([b["name"] for b in data["backends"]], ["local"])

    def test_filters_apply_to_federated_source(self):
        class EmptyRes:
            ok = True
        items = [
            {"id": "f1", "content": "联邦 端口 命中", "source": "claude_mem",
             "project_id": "p-alpha",
             "created_at": "2026-12-01T00:00:00+00:00"},
            {"id": "f2", "content": "联邦 其他项目", "source": "claude_mem",
             "project_id": "p-beta",
             "created_at": "2026-12-01T00:00:00+00:00"},
        ]
        async def fake_fed(q, limit, want, wall_s=None):
            return {"claude_mem": {"ok": True, "count": len(items),
                                   "items": [dict(x) for x in items], "ms": 2}}
        with mock.patch.object(self.memory.memfed, "search_fed", fake_fed):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=claude_mem&project_id=p-alpha")
        data = r.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["memories"][0]["content"], "联邦 端口 命中")
        self.assertEqual(data["memories"][0]["memory_layer"], "M2")
        self.assertEqual(data["memories"][0]["sources"], ["claude_mem"])


class TestDedupAndProvenance(SearchQualityCase):
    def test_cross_source_dedup_merges_provenance_and_can_toggle_off(self):
        self._insert("统一使用 端口 8123")
        tdai_items = [{"id": "m_1", "content": "统一使用  端口   8123",
                       "source": "tdai_l1",
                       "created_at": "2026-12-01T00:00:00+00:00"}]
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai(tdai_items)):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local,tdai")
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            self.assertEqual(data["count"], 1)
            self.assertEqual(data["dedup"], {"enabled": True, "dropped": 1})
            merged = data["memories"][0]
            self.assertEqual(merged["dedup_count"], 2)
            self.assertEqual(sorted(merged["sources"]), ["local", "tdai_l1"])
            self.assertEqual(sorted(merged["from"]), ["local", "tdai_l1"])

            r2 = self.client.get(
                "/api/memory/search?q=端口&sources=local,tdai&dedup=false")
            data2 = r2.json()
            self.assertEqual(data2["count"], 2)
            self.assertEqual(data2["dedup"], {"enabled": False, "dropped": 0})
            self.assertEqual(sorted(m["source"] for m in data2["memories"]),
                             ["local", "tdai_l1"])

    def test_dedup_backfills_dropped_slot_from_candidate_pool(self):
        self._insert("重复 端口 结论")
        tdai_items = [
            {"id": "m_1", "content": "重复 端口 结论", "source": "tdai_l1",
             "created_at": "2026-12-01T00:00:00+00:00"},
            {"id": "m_2", "content": "唯一 端口 结论", "source": "tdai_l1",
             "created_at": "2026-12-01T00:00:00+00:00"},
        ]
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai(tdai_items)):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local,tdai&limit=2")
        data = r.json()
        self.assertEqual(data["dedup"]["dropped"], 1)
        self.assertEqual(data["count"], 2)
        self.assertEqual({m["content"] for m in data["memories"]},
                         {"重复 端口 结论", "唯一 端口 结论"})

    def test_rrf_fuses_keyword_and_semantic_with_sources(self):
        self._insert("端口 本地 关键词 命中")
        tdai_items = [{"id": "m_9", "content": "端口 语义 命中",
                       "source": "tdai_l1",
                       "created_at": "2026-12-01T00:00:00+00:00"}]
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai(tdai_items)):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local,tdai")
        data = r.json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["engine"], "local+tdai_l1|rrf")
        self.assertEqual(data["semantic_state"], "remote_tdai")
        for m in data["memories"]:
            self.assertIn(m["source"], ("local", "tdai_l1"))
            self.assertIn(m["memory_layer"], ("M1", "M2", "M3"))
            self.assertTrue(m["sources"])
            self.assertGreater(m["rrf"], 0)
        # TDAI 权重 1.0 > 本地 0.2 ⇒ 语义命中排第一
        self.assertEqual(data["memories"][0]["source"], "tdai_l1")


class TestDegradedVisibility(SearchQualityCase):
    def test_failed_backend_reports_degraded_detail_and_semantic_state(self):
        self._insert("端口 本地 仍可用")
        with mock.patch.object(self.memory.tdai_client, "search_memories",
                               self._fake_tdai([], ok=False, error="tdai 连接超时")):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=local,tdai")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["degraded"], ["tdai_l1"])
        self.assertEqual(data["degraded_detail"], {"tdai_l1": "tdai 连接超时"})
        self.assertEqual(data["semantic_state"], "none_degraded")
        self.assertIn("未启用语义", data["semantic_note"])
        tdai_backend = [b for b in data["backends"] if b["name"] == "tdai_l1"][0]
        self.assertFalse(tdai_backend["ok"])
        self.assertEqual(tdai_backend["error"], "tdai 连接超时")

    def test_exception_in_backend_is_caught_and_visible(self):
        async def boom(q, limit=10, mem_type=None, timeout_s=None):
            raise RuntimeError("tdai down")
        with mock.patch.object(self.memory.tdai_client, "search_memories", boom):
            r = self.client.get(
                "/api/memory/search?q=端口&sources=tdai")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["degraded"], ["tdai_l1"])
        self.assertIn("RuntimeError", data["degraded_detail"]["tdai_l1"])
        self.assertEqual(data["semantic_state"], "none_degraded")


if __name__ == "__main__":
    unittest.main()
