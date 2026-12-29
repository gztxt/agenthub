#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：P1-5 magpie web 安全收口。

判据：
1. 源码不再内置 MAGPIE_WEB_KEY 默认值（api_magpie.py / profiles.py）；
2. /api/magpie/ui 在未配置 MAGPIE_WEB_KEY 时 503 fail-closed，不拼空 key 或旧默认 key；
3. profiles._panel_url 运行时从 panel_key_env 注入 ?k=，未配环境变量则不给 key；
4. /api/magpie/ui 不再把回环地址改写成请求 Host（web 已收口 127.0.0.1）。
"""
import os
import pathlib
import sys
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

import api_magpie  # noqa: E402
import profiles     # noqa: E402


def _loopback_request(host: str = "127.0.0.1") -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/api/magpie/ui",
        "headers": [], "query_string": b"",
        "client": (host, 12345),
        "server": ("127.0.0.1", 3102),
        "scheme": "http",
        "url": "http://127.0.0.1:3102/api/magpie/ui",
        "root_path": "",
    })


class TestMagpieWebSecurity(unittest.TestCase):
    def test_no_hardcoded_key_in_source(self):
        for rel in ("src/api_magpie.py", "src/profiles.py", "src/profiles_data.py"):  # 断环C 画像数据迁出同扫
            body = (_REPO / rel).read_text(encoding="utf-8")
            self.assertNotIn("magpie_hub_embed_key_20261117", body,
                             "%s 仍硬编码 MAGPIE_WEB_KEY" % rel)

    def test_ui_503_without_env_key(self):
        old = os.environ.pop("MAGPIE_WEB_KEY", None)
        self.addCleanup(lambda: old is not None and os.environ.__setitem__("MAGPIE_WEB_KEY", old))
        with self.assertRaises(HTTPException) as cm:
            api_magpie.magpie_ui(_loopback_request(), view="library", tab=None)
        self.assertEqual(cm.exception.status_code, 503)

    def test_ui_builds_url_with_env_key_and_keeps_loopback(self):
        with mock.patch.dict(os.environ, {"MAGPIE_WEB_KEY": "k-test-only"}, clear=False):
            out = api_magpie.magpie_ui(_loopback_request(), view="library", tab=None)
        self.assertEqual(out["url"],
                         "http://127.0.0.1:3430/?k=k-test-only&view=library")
        self.assertEqual(out["view"], "library")

    def test_ipv4_mapped_loopback_is_loopback(self):
        """dual-stack 监听下 IPv4 客户端是 ::ffff:127.0.0.1，不得被判非本机（403）。"""
        self.assertTrue(api_magpie._loopback("127.0.0.1"))
        self.assertTrue(api_magpie._loopback("::1"))
        self.assertTrue(api_magpie._loopback("::ffff:127.0.0.1"))
        self.assertTrue(api_magpie._loopback("localhost"))
        self.assertFalse(api_magpie._loopback("192.0.2.10"))
        with mock.patch.dict(os.environ, {"MAGPIE_WEB_KEY": "k-test-only"}, clear=False):
            out = api_magpie.magpie_ui(_loopback_request("::ffff:127.0.0.1"),
                                       view="library", tab=None)
        self.assertEqual(out["view"], "library")

    def test_panel_url_injects_key_at_runtime_only(self):
        p = [x for x in profiles.PROFILES if x["id"] == "magpie"][0]
        self.assertEqual(p.get("panel"), "http://127.0.0.1:3430/")
        self.assertEqual(p.get("panel_key_env"), "MAGPIE_WEB_KEY")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MAGPIE_WEB_KEY", None)
            self.assertEqual(profiles._panel_url(p), "http://127.0.0.1:3430/")
        with mock.patch.dict(os.environ, {"MAGPIE_WEB_KEY": "k-test-only"}, clear=False):
            self.assertEqual(profiles._panel_url(p),
                             "http://127.0.0.1:3430/?k=k-test-only")


if __name__ == "__main__":
    unittest.main(verbosity=2)
