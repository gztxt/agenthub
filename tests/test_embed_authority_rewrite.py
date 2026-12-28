#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""嵌页桥的 Host/Origin 改写（2026-11-04「dsh 原生界面一直连接中」）。

L0 口径：这里只起**本地回环**的假上游，不打外网、不 import src.main。

验的是三件会在生产上直接变成白屏/死循环的契约：
1. `rewrite_authority` 打开时，文档与 WebSocket(B) 两条路径都必须把 Host 换成
   上游 authority —— 只改一条就是 11-01 那次的 401 自洽性缺口；
2. Origin 必须摘掉：dsh 的围栏拿 Origin 比对 Host，改写后带着客户端 authority
   过去必 403（2026-11-04 实测：Oray 的 `172.16.3.227:3202` 不在 trusted 名单，
   文档 303 正常、`/api/remote.mux` 403 ⇒ 前端无限重连）；
3. 没开的宿主（qwenpaw/pi-web/cloudcli…）行为必须一字不变 —— 它们用 Host 拼
   绝对跳转地址，跟着改写会把浏览器送到上游内网地址。
"""
import asyncio
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import embed_proxy  # noqa: E402
import profiles  # noqa: E402

CLIENT_HOST = "172.16.3.227:3202"          # Oray VPN 下 hub 的访问 authority
CLIENT_ORIGIN = "http://172.16.3.227:3202"


def _ws_upgrade(host: str, origin: str) -> bytes:
    return (
        "GET /api/remote.mux HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
        f"Origin: {origin}\r\n\r\n"
    ).encode()


def _doc_get(host: str, origin: str) -> bytes:
    return (
        "GET / HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        f"Origin: {origin}\r\n"
        "Sec-Fetch-Site: same-origin\r\n"
        "Accept: text/html\r\n\r\n"
    ).encode()


class TestRewriteHelper(unittest.TestCase):
    def test_replaces_host_and_drops_browser_markers(self):
        raw = _doc_get(CLIENT_HOST, CLIENT_ORIGIN)
        out = embed_proxy._rewrite_authority(raw, b"192.168.5.102:3080")
        self.assertIn(b"Host: 192.168.5.102:3080\r\n", out)
        self.assertNotIn(CLIENT_HOST.encode(), out)
        self.assertNotIn(b"Origin:", out)
        self.assertNotIn(b"Sec-Fetch-Site:", out)
        # 其他头必须原样保留，否则 dsh 的 cookie / 条件请求全废
        self.assertIn(b"Accept: text/html", out)
        self.assertTrue(out.endswith(b"\r\n\r\n"), "结尾空行不能被吃掉")

    def test_keeps_body_after_header_block(self):
        raw = b"POST /api/x HTTP/1.1\r\nHost: a:1\r\n\r\npayload"
        out = embed_proxy._rewrite_authority(raw, b"b:2")
        self.assertTrue(out.endswith(b"\r\n\r\npayload"))
        self.assertIn(b"Host: b:2", out)


class _Recorder:
    """假上游：记下第一份请求头，按请求形态回最小合法响应。"""

    def __init__(self):
        self.seen = []

    async def __call__(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        self.seen.append(head)
        if b"upgrade: websocket" in head.lower():
            writer.write(b"HTTP/1.1 101 Switching Protocols\r\n"
                         b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        else:
            body = b"<html><head></head><body>ok</body></html>"
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                         b"Content-Length: " + str(len(body)).encode()
                         + b"\r\nConnection: close\r\n\r\n" + body)
        try:
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        writer.close()


class _KeepAliveRecorder:
    """假上游：同一条 socket 上连续收多个请求，逐个记头并回 keep-alive 响应。

    真浏览器就是这么干活的（连接复用），旧实现只改首个请求 ⇒ 第 2 个起 403。
    """

    def __init__(self):
        self.seen = []

    async def __call__(self, reader, writer):
        while True:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError):
                break
            self.seen.append(head)
            if b"transfer-encoding: chunked" in head.lower():
                while True:                       # 吃掉正文，别让分块被当成下一个请求
                    line = await reader.readuntil(b"\r\n")
                    size = int(line.split(b";")[0], 16)
                    await reader.readexactly(size + 2)
                    if size == 0:
                        break
            else:
                m = re.search(rb"^content-length:\s*(\d+)", head, re.I | re.M)
                n = int(m.group(1)) if m else 0
                if n:
                    await reader.readexactly(n)
            try:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
            except (ConnectionError, OSError):
                break
        writer.close()


class TestBridgeEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def _boot(self, rewrite: bool, handler=None):
        self.up = handler or _Recorder()
        self.up_srv = await asyncio.start_server(self.up, "127.0.0.1", 0)
        up_port = self.up_srv.sockets[0].getsockname()[1]
        self.px = embed_proxy.EmbedProxy(
            "测试桥", "127.0.0.1", up_port, listen_host="127.0.0.1",
            listen_port=0, keys=False, rewrite_authority=rewrite,
            # 本文件验的是「出站改写」这条字节路径，不是登录门：
            # 门（hub_session 校验 → 302/401）由 TestBridgeHubGate 单独覆盖。
            hub_auth=False)
        self.assertTrue(await self.px.start())
        self.port = self.px.server.sockets[0].getsockname()[1]
        return f"127.0.0.1:{up_port}"

    async def _teardown(self):
        await self.px.stop()
        self.up_srv.close()

    async def test_document_request_rewritten(self):
        want = await self._boot(True)
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(_doc_get(CLIENT_HOST, CLIENT_ORIGIN))
        await w.drain()
        data = await asyncio.wait_for(r.read(65536), 3)
        w.close()
        await self._teardown()
        self.assertIn(b"ok", data)
        seen = self.up.seen[0]
        self.assertIn(b"Host: " + want.encode(), seen)
        self.assertNotIn(b"Origin:", seen)
        self.assertNotIn(CLIENT_HOST.encode(), seen)

    async def test_websocket_upgrade_rewritten(self):
        want = await self._boot(True)
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(_ws_upgrade(CLIENT_HOST, CLIENT_ORIGIN))
        await w.drain()
        data = await asyncio.wait_for(r.read(200), 3)
        w.close()
        await self._teardown()
        self.assertIn(b"101", data)
        seen = self.up.seen[0]
        self.assertIn(b"Host: " + want.encode(), seen)
        self.assertNotIn(b"Origin:", seen)
        self.assertIn(b"Sec-WebSocket-Key:", seen, "握手头本身必须保留")

    async def test_keepalive_second_request_rewritten(self):
        """同一条连接上的第 2 个请求也必须改写（2026-11-04 生产实测 req1=200/req2=403）。"""
        want = await self._boot(True, handler=_KeepAliveRecorder())
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        req = (b"POST /api/settings/describe HTTP/1.1\r\n"
               b"Host: " + CLIENT_HOST.encode() + b"\r\n"
               b"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
        chunked = (b"POST /api/session/list HTTP/1.1\r\n"
                   b"Host: " + CLIENT_HOST.encode() + b"\r\n"
                   b"Transfer-Encoding: chunked\r\n\r\n"
                   b"4\r\n{\"a\"\r\n0\r\n\r\n")
        w.write(req + req + chunked)
        await w.drain()
        got = b""
        while got.count(b"ok") < 3:
            try:
                got += await asyncio.wait_for(r.read(4096), 3)
            except asyncio.TimeoutError:
                break
        w.close()
        await self._teardown()
        self.assertEqual(got.count(b"ok"), 3, "三个请求都要拿到上游响应")
        self.assertEqual(len(self.up.seen), 3)
        for i, seen in enumerate(self.up.seen):
            self.assertIn(b"Host: " + want.encode(), seen, f"第 {i+1} 个请求没被改写")
            self.assertNotIn(CLIENT_HOST.encode(), seen, f"第 {i+1} 个请求仍带客户端 Host")

    async def test_other_hosts_keep_client_host(self):
        await self._boot(False)
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(_doc_get(CLIENT_HOST, CLIENT_ORIGIN))
        await w.drain()
        await asyncio.wait_for(r.read(65536), 3)
        w.close()
        await self._teardown()
        seen = self.up.seen[0]
        self.assertIn(b"Host: " + CLIENT_HOST.encode(), seen, "未开 rewrite 的宿主必须保持原样")
        self.assertIn(b"Origin:", seen)


class TestBridgeHubGate(unittest.IsolatedAsyncioTestCase):
    """2026-11-07 用户裁定：桥的门 = hub 登录态。

    判据三条（缺一条就会退化成「每家用自己一套登录」或「LAN 上免密可读」）：
      ① 无 hub_session + 文档请求 → 302 到 hub 登录页，Location 带 next=原地址；
      ② 无 hub_session + XHR/静态 → 401（不给半截页面、不放行数据面）；
      ③ 有 hub_session 但无效 → 同样 302/401（不能凭"有 Cookie"就放行）。
    """

    async def _boot(self):
        self.up = _Recorder()
        self.up_srv = await asyncio.start_server(self.up, "127.0.0.1", 0)
        up_port = self.up_srv.sockets[0].getsockname()[1]
        self.px = embed_proxy.EmbedProxy(
            "门测试", "127.0.0.1", up_port, listen_host="127.0.0.1",
            listen_port=0, keys=False, hub_auth=True, hub_port=3102)
        self.assertTrue(await self.px.start())
        self.port = self.px.server.sockets[0].getsockname()[1]

    async def _teardown(self):
        await self.px.stop()
        self.up_srv.close()

    async def _req(self, raw: bytes) -> bytes:
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(raw)
        await w.drain()
        data = await asyncio.wait_for(r.read(65536), 3)
        w.close()
        return data

    async def test_document_without_cookie_redirects_to_hub_login(self):
        await self._boot()
        data = await self._req(_doc_get("192.168.5.102:3202", "http://192.168.5.102:3202"))
        await self._teardown()
        self.assertIn(b"302", data.split(b"\r\n", 1)[0])
        self.assertIn(b"Location: http://192.168.5.102:3102/?next=", data)
        self.assertEqual(self.up.seen, [], "未登录不该碰到上游")

    async def test_xhr_without_cookie_is_401(self):
        await self._boot()
        raw = (b"GET /api/agents HTTP/1.1\r\nHost: 192.168.5.102:3202\r\n"
               b"Accept: application/json\r\n\r\n")
        data = await self._req(raw)
        await self._teardown()
        self.assertIn(b"401", data.split(b"\r\n", 1)[0])
        self.assertEqual(self.up.seen, [])

    async def test_bad_cookie_is_still_rejected(self):
        await self._boot()
        raw = (b"GET / HTTP/1.1\r\nHost: 192.168.5.102:3202\r\n"
               b"Cookie: hub_session=definitely-not-a-real-session\r\n"
               b"Accept: text/html\r\n\r\n")
        data = await self._req(raw)
        await self._teardown()
        self.assertIn(b"302", data.split(b"\r\n", 1)[0])
        self.assertEqual(self.up.seen, [], "无效会话不得穿透到上游")


class TestBridgePermissionGate(unittest.IsolatedAsyncioTestCase):
    """2026-11-08：登录门之上再加 agent 级授权（gztxt1 未授权 pi 仍能进 :3201）。

    ④ 管理员(perms=None) → 放行；
    ⑤ 普通用户含该模块 → 放行；
    ⑥ 普通用户不含该模块 → 403，且不碰上上游；
    ⑦ 未登录 → 仍 302（登录门优先，不能先泄漏「有无权限」）。
    """

    def _as(self, ok, perms):
        embed_proxy._hub_session_ok = lambda header: (ok, perms)

    async def _req(self, raw: bytes) -> bytes:
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(raw)
        await w.drain()
        data = await asyncio.wait_for(r.read(65536), 3)
        w.close()
        return data

    _DOC = (b"GET / HTTP/1.1\r\nHost: 192.168.5.102:3201\r\n"
            b"Cookie: hub_session=x\r\nAccept: text/html\r\n\r\n")
    _XHR = (b"GET /api/sessions HTTP/1.1\r\nHost: 192.168.5.102:3201\r\n"
            b"Cookie: hub_session=x\r\nAccept: application/json\r\n\r\n")

    async def asyncSetUp(self):
        self._orig = embed_proxy._hub_session_ok
        self.up = _Recorder()
        self.up_srv = await asyncio.start_server(self.up, "127.0.0.1", 0)
        up_port = self.up_srv.sockets[0].getsockname()[1]
        self.px = embed_proxy.EmbedProxy(
            "权限桥", "127.0.0.1", up_port, listen_host="127.0.0.1",
            listen_port=0, keys=False, hub_auth=True, hub_port=3102, perm="pi")
        self.assertTrue(await self.px.start())
        self.port = self.px.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        embed_proxy._hub_session_ok = self._orig
        await self.px.stop()
        self.up_srv.close()

    async def test_admin_passes(self):
        self._as(True, None)
        data = await self._req(self._DOC)
        self.assertIn(b"200", data.split(b"\r\n", 1)[0])
        self.assertEqual(len(self.up.seen), 1)

    async def test_user_with_perm_passes(self):
        self._as(True, {"pi", "codebuddy"})
        data = await self._req(self._DOC)
        self.assertIn(b"200", data.split(b"\r\n", 1)[0])
        self.assertEqual(len(self.up.seen), 1)

    async def test_user_without_perm_is_403(self):
        self._as(True, {"codebuddy"})
        data = await self._req(self._DOC)
        self.assertIn(b"403", data.split(b"\r\n", 1)[0])
        self.assertIn("没有访问权限".encode(), data)
        self.assertEqual(self.up.seen, [], "未授权的请求绝不能落到上游")

    async def test_user_without_perm_xhr_is_403_json(self):
        self._as(True, {"codebuddy"})
        data = await self._req(self._XHR)
        self.assertIn(b"403", data.split(b"\r\n", 1)[0])
        self.assertIn(b'"forbidden"', data)
        self.assertEqual(self.up.seen, [])

    async def test_anonymous_still_302(self):
        self._as(False, None)
        data = await self._req(self._DOC)
        self.assertIn(b"302", data.split(b"\r\n", 1)[0])
        self.assertEqual(self.up.seen, [])


class TestUpstreamCookie(unittest.TestCase):
    """pi-web 的文档页不认 Basic，桥必须自铸 `pi_web_session`（算法与 .next 逐字一致）。"""

    def test_pi_cookie_format_and_hmac(self):
        import hashlib
        import hmac
        import os
        import re as _re
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            secret = os.path.join(d, "s")
            with open(secret, "w", encoding="utf-8") as fh:
                fh.write("pw-123")
            px = embed_proxy.EmbedProxy(
                "t", "127.0.0.1", 1, auth_secret=secret,
                basic_user="pi", session_cookie="pi_web_session")
            got = px._upstream_cookie().decode()
        self.assertRegex(got, r"^pi_web_session=v1\.\d{10}\.[a-f0-9]{32}\.[a-f0-9]{64}$")
        val = got.split("=", 1)[1]
        base, tag = val.rsplit(".", 1)
        want = hmac.new(b"pw-123", ("pi-web-session:" + base).encode(),
                        hashlib.sha256).hexdigest()
        self.assertEqual(tag, want)


class TestTargets(unittest.TestCase):
    def test_only_host_fenced_upstreams_ask_for_rewrite(self):
        """只有「按 Host 判来源」的上游才要求改写：dsh / freehand / ccr。

        - dsh：/api 围栏只认 loopback / 绑定地址 / --trusted-host（2026-11-04）。
        - freehand web：校验 Host 必须等于上游绑定地址，否则 403 `Not this server's host.`
          （2026-12-22 实测；动态端口由桥现读后同步改写 authority）。
        - ccr：本体只认 127.0.0.1:3458，其它 Host 一律 403（2026-11-12 实测
          `Host: 192.168.5.102:3200` / `100.117.232.62:3200` → 403；原来靠
          ccr-web-lan socat → 13458 的 Host 改写反代才能打开）。面板种子地址
          改成回环后，必须由桥改写 Host 才过得去围栏。
        其它宿主用 Host 拼绝对跳转地址，跟着改写会把浏览器送到上游内网地址。
        """
        flags = {t["id"]: t.get("rewrite_host") for t in profiles.embed_proxy_targets()}
        self.assertTrue(flags.get("dsh"), "dsh 的 /api 围栏依赖 bind 地址，必须改写")
        if "freehand" in flags:
            self.assertTrue(flags["freehand"], "freehand web 校验 Host，必须改写")
        # CCR 已于 2026-11-17 下线（不进 PROFILES ⇒ 也不在 embed targets 里）。
        # 卡在册时才要求改写；不在册不造一个空断言。
        if "ccr" in flags:
            self.assertTrue(flags["ccr"], "ccr 本体只认 127.0.0.1:3458，必须改写")
        others = [k for k, v in flags.items()
                  if k not in ("dsh", "ccr", "freehand") and v]
        self.assertEqual(others, [], "别家按 Host 拼绝对地址，不能被默认改写")


if __name__ == "__main__":
    unittest.main()
