#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桥上游动态端口（freehand web --daemon 内核随机分配）的回归闸门。

L0 不 import src.main、不打外网：只在本机回环起两个假上游 + 一个真桥，
验证桥在**不重建、不重启**的前提下，随状态文件 web.json 切换上游端口和 token。
"""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import embed_proxy  # noqa: E402


def _write_state(path: Path, port: int, token: str) -> None:
    path.write_text(json.dumps({
        "url": "http://127.0.0.1:%d/?token=%s" % (port, token),
        "token": token,
    }), encoding="utf-8")


class TestDynamicUpstream(unittest.TestCase):
    def test_resolve_and_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "web.json"
            px = embed_proxy.EmbedProxy("t", "127.0.0.1", 8199,
                                        upstream_state_file=str(st))
            self.assertEqual(px._upstream(), ("127.0.0.1", 8199), "文件缺失回落静态基线")
            _write_state(st, 40005, "tk1")
            self.assertEqual(px._upstream(), ("127.0.0.1", 40005))
            _write_state(st, 45678, "tk2")
            self.assertEqual(px._upstream(), ("127.0.0.1", 45678), "端口变化立刻生效")
            st.write_text("{bad json", encoding="utf-8")
            self.assertEqual(px._upstream(), ("127.0.0.1", 8199), "坏 JSON 回落静态基线")
            st.write_text('{"token":"tk3"}', encoding="utf-8")
            self.assertEqual(px._upstream(), ("127.0.0.1", 8199), "无 url 回落静态基线")
            static = embed_proxy.EmbedProxy("t", "127.0.0.1", 8080)
            self.assertEqual(static._upstream(), ("127.0.0.1", 8080))

    def test_bridge_switches_live_upstream_without_restart(self):
        async def run():
            hits = []
            servers = []

            async def fake_upstream(tag: str, reader, writer):
                req = await reader.readuntil(b"\r\n\r\n")
                hits.append((tag, req.decode("utf-8", "replace")))
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                             b"Connection: close\r\n\r\nOK")
                await writer.drain()
                writer.close()

            for tag in ("A", "B"):
                srv = await asyncio.start_server(
                    lambda r, w, tag=tag: fake_upstream(tag, r, w),
                    "127.0.0.1", 0)
                servers.append(srv)

            try:
                port_a = servers[0].sockets[0].getsockname()[1]
                port_b = servers[1].sockets[0].getsockname()[1]
                with tempfile.TemporaryDirectory() as td:
                    st = Path(td) / "web.json"
                    _write_state(st, port_a, "tok-a")
                    px = embed_proxy.EmbedProxy(
                        "freehand", "127.0.0.1", 8199, listen_host="127.0.0.1",
                        listen_port=0, keys=False, hub_auth=False,
                        bearer_state_file=str(st), upstream_state_file=str(st))
                    self.assertTrue(await px.start())
                    try:
                        bridge_port = px.server.sockets[0].getsockname()[1]

                        async def fetch():
                            r, w = await asyncio.open_connection("127.0.0.1", bridge_port)
                            w.write(b"GET /api/ping HTTP/1.1\r\nHost: x\r\n"
                                    b"Connection: close\r\n\r\n")
                            await w.drain()
                            body = await r.read()
                            w.close()
                            return body

                        first = await fetch()
                        self.assertIn(b"200 OK", first)
                        self.assertIn(b"OK", first.rsplit(b"\r\n\r\n", 1)[-1])
                        self.assertEqual([h[0] for h in hits], ["A"])
                        self.assertIn("Authorization: Bearer tok-a", hits[0][1])

                        # 后端换端口 + 换 token：同一桥实例、同一监听端口，零重启
                        _write_state(st, port_b, "tok-b")
                        second = await fetch()
                        self.assertIn(b"200 OK", second)
                        self.assertEqual([h[0] for h in hits], ["A", "B"])
                        self.assertIn("Authorization: Bearer tok-b", hits[1][1])
                    finally:
                        await px.stop()
            finally:
                for srv in servers:
                    srv.close()
                    await srv.wait_closed()

        asyncio.run(run())


    def test_bridge_waits_for_state_file_on_daemon_restart_gap(self):
        """freehand 空闲退出删 web.json 后重写前 1~3s 空窗：桥短等而非 502 回落 8199。"""
        from unittest import mock

        async def run():
            hits = []

            async def upstream(reader, writer):
                req = await reader.readuntil(b"\r\n\r\n")
                hits.append(req.decode("utf-8", "replace"))
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                             b"Connection: close\r\n\r\nOK")
                await writer.drain()
                writer.close()

            srv = await asyncio.start_server(upstream, "127.0.0.1", 0)
            try:
                port = srv.sockets[0].getsockname()[1]
                with tempfile.TemporaryDirectory() as td:
                    st = Path(td) / "web.json"   # 初始缺失 = 空窗
                    px = embed_proxy.EmbedProxy(
                        "freehand", "127.0.0.1", 8199, listen_host="127.0.0.1",
                        listen_port=0, keys=False, hub_auth=False,
                        rewrite_authority=True, bearer_state_file=str(st),
                        upstream_state_file=str(st))
                    with mock.patch.object(embed_proxy.EmbedProxy,
                                           "DYNAMIC_UPSTREAM_WAIT_S", 1.0):
                        self.assertTrue(await px.start())
                        try:
                            async def rewrite_soon():
                                await asyncio.sleep(0.3)
                                _write_state(st, port, "tok-new")

                            task = asyncio.create_task(rewrite_soon())
                            bport = px.server.sockets[0].getsockname()[1]
                            r, w = await asyncio.open_connection("127.0.0.1", bport)
                            w.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                                    b"Connection: close\r\n\r\n")
                            await w.drain()
                            body = await r.read()
                            w.close()
                            await task
                            self.assertIn(b"200 OK", body)
                            self.assertEqual(len(hits), 1, "空窗后必须命中重写的新端口")
                            self.assertIn("Authorization: Bearer tok-new", hits[0])
                            self.assertIn("Host: 127.0.0.1:%d" % port, hits[0])
                        finally:
                            await px.stop()
            finally:
                srv.close()
                await srv.wait_closed()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
