#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T7-02 统一 API 契约（api_contract 纯函数 + GET /api/contract + 自动文档）。

验收口径：schema（OpenAPI 自动文档）、错误格式、分页、鉴权返回、版本、自动文档 都有单一契约门面。

守的不变量：
1. `page_window` 夹逼与非法回落；`paginate` 回包形状与 has_more / 末页 / 越界行为；
2. `error_body` / `error_response` 形状 `{ok:False, error, message, detail}` 与 HTTP 状态码；
3. `contract_document` 字段齐全（contract/protocol/version/docs/schema/error_format/pagination/auth/
   correlation/enforcement），protocol 与 meta.PROTOCOL_VERSION 同源；
4. `GET /api/contract` 经 TestClient 返回同一份文档，version 取自 app.version；
5. main.py 的 FastAPI 未关闭自动文档（无 docs_url=None / openapi_url=None）；
6. 读权限表声明 ("api_contract","GET","/api/contract") → system.admin；docs/architecture/API-CONTRACT.md 存在。

零宿主依赖：tmp 不需要库、TestClient 仅内存 ASGI、不起服务、不 import src.main。**不允许 SKIP**。
"""
import pathlib
import sys
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

import api_contract  # noqa: E402
import authz         # noqa: E402
import meta          # noqa: E402


class _ContractCase(unittest.TestCase):
    def _client(self, version="9.9.9"):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI(title="contract-test", version=version)
        app.include_router(api_contract.router)
        return TestClient(app)

    # ── 分页 ────────────────────────────────────────────────────────────

    def test_page_window_clamps_and_fallbacks(self):
        self.assertEqual(api_contract.page_window(), (50, 0))
        self.assertEqual(api_contract.page_window(10, 5), (10, 5))
        self.assertEqual(api_contract.page_window(0, -3), (50, 0))
        self.assertEqual(api_contract.page_window(9999, 10), (500, 10))
        self.assertEqual(api_contract.page_window("abc", "xyz"), (50, 0))
        self.assertEqual(api_contract.page_window(-1, 1), (50, 1))
        self.assertEqual(api_contract.page_window(10, 0, max_limit=20), (10, 0))
        self.assertEqual(api_contract.page_window(100, 0, max_limit=20), (20, 0))

    def test_paginate_shape_and_slices(self):
        items = list(range(1, 11))
        p = api_contract.paginate(items, limit=3, offset=2)
        self.assertEqual(p["items"], [3, 4, 5])
        self.assertEqual(p["total"], 10)
        self.assertEqual(p["count"], 3)
        self.assertEqual(p["limit"], 3)
        self.assertEqual(p["offset"], 2)
        self.assertTrue(p["has_more"])
        last = api_contract.paginate(items, limit=3, offset=9)
        self.assertEqual(last["items"], [10])
        self.assertFalse(last["has_more"])
        beyond = api_contract.paginate(items, limit=3, offset=100)
        self.assertEqual(beyond["items"], [])
        self.assertEqual(beyond["count"], 0)
        self.assertFalse(beyond["has_more"])
        self.assertEqual(api_contract.paginate(None)["items"], [])
        self.assertEqual(api_contract.paginate((x for x in "abc"), limit=2)["items"], ["a", "b"])
        self.assertEqual(api_contract.paginate(items, limit=50)["total"], 10)

    # ── 错误格式 ────────────────────────────────────────────────────────

    def test_error_body_and_response(self):
        b = api_contract.error_body("not_found", "项目不存在", "proj-x")
        self.assertEqual(set(b.keys()), {"ok", "error", "message", "detail"})
        self.assertIs(b["ok"], False)
        self.assertEqual(b["error"], "not_found")
        self.assertEqual(b["message"], "项目不存在")
        self.assertEqual(b["detail"], "proj-x")
        self.assertEqual(api_contract.error_body("", None)["error"], "internal")
        r = api_contract.error_response(409, "conflict", "already exists")
        self.assertEqual(r.status_code, 409)
        self.assertIn(b'"ok":false', bytes(r.body).replace(b" ", b""))
        self.assertIn(b'"error":"conflict"', bytes(r.body).replace(b" ", b""))
        for code, status in api_contract.ERROR_CODES.items():
            self.assertTrue(isinstance(code, str) and isinstance(status, int))
        self.assertEqual(api_contract.ERROR_CODES["not_found"], 404)
        self.assertEqual(api_contract.ERROR_CODES["unavailable"], 503)

    # ── 契约文档 ────────────────────────────────────────────────────────

    def test_contract_document_shape(self):
        doc = api_contract.contract_document(app_version="1.2.3")
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["contract"], api_contract.CONTRACT_VERSION)
        self.assertEqual(doc["protocol"], meta.PROTOCOL_VERSION)
        self.assertEqual(doc["version"], "1.2.3")
        self.assertEqual(doc["docs"], {"openapi": "/openapi.json", "swagger": "/docs",
                                       "redoc": "/redoc"})
        self.assertEqual(doc["schema"]["url"], "/openapi.json")
        self.assertIn("shape", doc["error_format"])
        self.assertIn("codes", doc["error_format"])
        pg = doc["pagination"]
        self.assertEqual(pg["default_limit"], 50)
        self.assertEqual(pg["max_limit"], 500)
        self.assertEqual(pg["params"], ["limit", "offset"])
        self.assertEqual(pg["shape"], ["items", "total", "count", "limit", "offset", "has_more"])
        auth = doc["auth"]
        for k in ("human", "machine", "approval", "scopes", "public_read"):
            self.assertIn(k, auth)
        self.assertIn("x-hub-approval", auth["approval"])
        self.assertIn("Cookie", auth["human"])
        self.assertIn("Basic", auth["machine"])
        self.assertIn("additive", doc["enforcement"])
        self.assertIn("trace_id", doc["correlation"]["trace"])

    def test_route_contract(self):
        c = self._client("9.9.9")
        r = c.get("/api/contract")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["version"], "9.9.9")
        self.assertEqual(body["docs"]["openapi"], "/openapi.json")
        self.assertEqual(body["pagination"]["helper"],
                         "api_contract.paginate(items, limit, offset)")
        # FastAPI 自动文档在挂载本 router 的 app 上真实可用
        self.assertEqual(c.get("/openapi.json").status_code, 200)
        self.assertEqual(c.get("/docs").status_code, 200)

    def test_main_keeps_auto_docs_enabled(self):
        src = (_REPO / "src" / "main.py").read_text(encoding="utf-8")
        self.assertIn('FastAPI(title="Agent Hub", version=VERSION)', src)
        self.assertNotIn("docs_url=None", src)
        self.assertNotIn("openapi_url=None", src)
        self.assertNotIn("redoc_url=None", src)

    def test_route_declared_in_authz_read_table(self):
        self.assertEqual(
            authz.READ_ROUTE_SCOPES.get(("api_contract", "GET", "/api/contract")),
            "system.admin")
        paths = [getattr(r, "path", "") for r in api_contract.router.routes]
        self.assertIn("/api/contract", paths)

    def test_contract_doc_file_exists(self):
        doc = (_REPO / "docs" / "architecture" / "API-CONTRACT.md").read_text(encoding="utf-8")
        for kw in ("/api/contract", "/openapi.json", "/docs", "error_body", "paginate",
                   "x-hub-approval", "Cookie", "additive", "protocol"):
            self.assertIn(kw, doc, "API-CONTRACT.md 缺关键词 %r" % kw)


if __name__ == "__main__":
    unittest.main()
