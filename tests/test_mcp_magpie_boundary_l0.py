#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：P1-2 MCP 职责边界与去重可见化。

判据：GET /mcp/servers 保留 hub 注册表原字段 `servers`，同时并排暴露 magpie library
的 MCP 分发面（只读）、重名清单 `duplicates` 与边界说明；magpie library 不可读时
返回 `magpie_error` 而非 500（不把「读不到」伪装成「没有」）。
"""
import asyncio
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import db            # noqa: E402
import magpie_client as mc   # noqa: E402
import mcpgw         # noqa: E402


class TestMcpMagpieBoundary(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0mcpbound-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        mcpgw.ensure_schema()
        db.execute(
            "INSERT INTO mcp_servers(id,name,transport,command,args,env,url,description,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("s1", "shared-srv", "stdio", "/bin/true", "[]", "{}", None, "", "t", "t"))
        self.addCleanup(self._restore)

    def _restore(self):
        try:
            db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_merges_library_and_marks_duplicates(self):
        lib = [{"name": "shared-srv", "transport": "stdio", "command": "x",
                "args": [], "url": "", "agents": ["claude"], "local": False},
               {"name": "only-magpie", "transport": "http", "command": "",
                "args": [], "url": "http://x", "agents": ["pi"], "local": False}]
        with mock.patch.object(mc, "library_mcp_list", lambda: (lib, "")):
            d = asyncio.run(mcpgw.list_servers())
        self.assertEqual([s["name"] for s in d["servers"]], ["shared-srv"])
        self.assertEqual(len(d["magpie_library"]), 2)
        self.assertEqual(d["duplicates"], ["shared-srv"])
        self.assertEqual(d["magpie_error"], "")
        self.assertEqual(d["magpie_library"][0]["in_hub"], True)
        self.assertEqual(d["magpie_library"][1]["in_hub"], False)
        self.assertIn("boundary", d)

    def test_library_failure_is_visible_not_500(self):
        with mock.patch.object(mc, "library_mcp_list",
                               lambda: ([], "library.json 不存在")):
            d = asyncio.run(mcpgw.list_servers())
        self.assertEqual(d["magpie_library"], [])
        self.assertEqual(d["magpie_error"], "library.json 不存在")
        self.assertEqual(len(d["servers"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
