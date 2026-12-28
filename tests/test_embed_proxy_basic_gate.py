"""桥内登录（Basic 面板）：未登录给表单，登录后由桥代补 Authorization。

背景（2026-11-02 用户报障「3208 面板没有登录框、直接报错」）：
proxy-panel(:8083) 回 401 + `WWW-Authenticate: Basic`，而浏览器**不在跨源 iframe 里弹**
认证框 ⇒ 嵌页只剩上游那句 `auth required`。桥因此自己当门：表单 → cookie → 代补 Basic。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import embed_proxy  # noqa: E402

SECRET = "test-secret-42"


async def _fake_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """上游：带 Authorization 才 200，否则与 proxy-panel 同形地回 401。"""
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, ConnectionError):
        writer.close()
        return
    ok = b"authorization: basic " in head.lower()
    body = b"upstream-ok" if ok else b"auth required"
    code = b"200 OK" if ok else b"401 Unauthorized"
    head_out = (b"HTTP/1.1 " + code + b"\r\nContent-Type: text/html; charset=utf-8"
                b"\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n")
    writer.write(head_out + body)
    try:
        await writer.drain()
    except (ConnectionError, OSError):
        pass
    writer.close()


async def _req(port: int, raw: bytes) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(raw)
    await w.drain()
    data = await r.read()
    w.close()
    return data


class TestBasicGate(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".secret", delete=False)
        self.tmp.write(SECRET + "\n")
        self.tmp.close()
        self.up = await asyncio.start_server(_fake_upstream, "127.0.0.1", 0)
        up_port = self.up.sockets[0].getsockname()[1]
        # hub_auth=False：本类测的是**桥内表单兜底**（EMBED_HUB_AUTH=0 排障态）。
        # 默认 hub_auth=True 时门在 hub 会话上，未登录文档 302 回 hub 登录页，
        # 那条路径由 tests/test_embed_authority_rewrite.py::TestBridgeHubGate 覆盖。
        self.px = embed_proxy.EmbedProxy(
            "测试桥", "127.0.0.1", up_port, listen_host="127.0.0.1",
            listen_port=0, keys=True, auth_secret=self.tmp.name, title="Proxy Panel",
            hub_auth=False)
        self.assertTrue(await self.px.start())
        self.port = self.px.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        await self.px.stop()
        self.up.close()
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    async def test_login_page_when_anonymous(self) -> None:
        out = await _req(self.port, b"GET / HTTP/1.1\r\nHost: x\r\nAccept: text/html\r\n\r\n")
        self.assertIn(b"200 OK", out.split(b"\r\n", 1)[0])
        self.assertIn("需要登录".encode(), out)
        self.assertIn(b"__hub_login", out)

    async def test_api_blocked_when_anonymous(self) -> None:
        out = await _req(self.port, b"GET /api/status HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertIn(b"401", out.split(b"\r\n", 1)[0])
        self.assertNotIn(b"upstream-ok", out)

    async def test_wrong_password_rejected(self) -> None:
        body = b"p=nope"
        raw = (b"POST /__hub_login HTTP/1.1\r\nHost: x\r\nContent-Type: "
               b"application/x-www-form-urlencoded\r\nContent-Length: %d\r\n\r\n" % len(body)) + body
        out = await _req(self.port, raw)
        self.assertIn(b"401", out.split(b"\r\n", 1)[0])
        self.assertNotIn(b"Set-Cookie", out)

    async def test_login_then_proxy_injects_auth(self) -> None:
        body = ("p=" + SECRET).encode()
        raw = (b"POST /__hub_login HTTP/1.1\r\nHost: x\r\nContent-Type: "
               b"application/x-www-form-urlencoded\r\nContent-Length: %d\r\n\r\n" % len(body)) + body
        out = await _req(self.port, raw)
        self.assertIn(b"303", out.split(b"\r\n", 1)[0])
        self.assertIn(b"Set-Cookie:", out)
        cookie = out.split(b"Set-Cookie: ", 1)[1].split(b";", 1)[0]
        got = await _req(self.port,
                         b"GET / HTTP/1.1\r\nHost: x\r\nAccept: text/html\r\nCookie: " + cookie + b"\r\n\r\n")
        self.assertIn(b"upstream-ok", got)


class TestHelpers(unittest.TestCase):
    def test_req_line(self) -> None:
        self.assertEqual(embed_proxy._req_line(b"GET /a/b?x=1 HTTP/1.1\r\nHost: y\r\n\r\n"),
                         (b"GET", b"/a/b"))

    def test_cookie_has(self) -> None:
        hdr = b"GET / HTTP/1.1\r\nCookie: a=1; hub_bridge_3208=tok\r\n\r\n"
        self.assertTrue(embed_proxy._cookie_has(hdr, "hub_bridge_3208", "tok"))
        self.assertFalse(embed_proxy._cookie_has(hdr, "hub_bridge_3208", "other"))


if __name__ == "__main__":
    unittest.main()


class TestIframeLoginGate(unittest.TestCase):
    """未登录的 **iframe 内**文档请求不得把 hub 登录页套进框里（2026-11-28）。

    用户报「pi web 在 agenthub 里打不开，刷新一下又可以」。08:38 实况日志：
    `[桥:pi] 302 未登录 peer=172.16.3.174 GET / -> hub 登录页` —— 这个 302 发生在
    iframe 内部，登录页被塞进嵌入框，用户看到的就是"打不开"；顶栏登录完成后再刷新，
    Cookie 到位才恢复。处置：iframe 文档请求返回**顶层跳登录**的小页面（登录后 next
    回到嵌入地址），顶层导航仍走 302（原有行为不变）。
    """

    def test_detects_iframe_dest(self):
        import embed_proxy as ep
        self.assertTrue(ep._is_iframe_doc(
            b"GET / HTTP/1.1\r\nHost: x\r\nSec-Fetch-Dest: iframe\r\n\r\n"))
        self.assertFalse(ep._is_iframe_doc(
            b"GET / HTTP/1.1\r\nSec-Fetch-Dest: document\r\n\r\n"))
        self.assertFalse(ep._is_iframe_doc(b"GET / HTTP/1.1\r\n\r\n"),
                         "缺头按顶层处理（老浏览器行为不变）")

    def test_page_escapes_the_frame(self):
        import embed_proxy as ep
        loc = "http://172.16.3.227:3102/?next=http%3A//172.16.3.227%3A3201/"
        html = ep._iframe_login_page(loc).decode("utf-8")
        self.assertIn("top.location.replace", html)
        self.assertIn('target="_top"', html, "无 JS 时必须有可点链接")
        self.assertIn("172.16.3.227:3102", html)


class TestReqTargetAndFetchProbe(unittest.TestCase):
    """2026-12-25 留待两项：next= 回跳保留 query；no-cors 探活不当文档。"""

    def test_req_target_keeps_query(self):
        h = b"GET /chat?k=abc&x=1 HTTP/1.1\r\nHost: zzst:3201\r\n\r\n"
        self.assertEqual(embed_proxy._req_target(h), b"/chat?k=abc&x=1")
        # 日志/doc_like 用的 path 仍去 query
        self.assertEqual(embed_proxy._req_line(h), (b"GET", b"/chat"))

    def test_req_target_fallbacks(self):
        self.assertEqual(embed_proxy._req_target(b"garbage\r\n\r\n"), b"/")
        self.assertEqual(
            embed_proxy._req_target(b"GET http://evil.example/x HTTP/1.1\r\n\r\n"),
            b"/")

    def test_fetch_probe_detection(self):
        probe = (b"GET / HTTP/1.1\r\nHost: zzst:3201\r\n"
                 b"Sec-Fetch-Dest: empty\r\nSec-Fetch-Mode: no-cors\r\n\r\n")
        self.assertTrue(embed_proxy._is_fetch_probe(probe))
        doc = (b"GET / HTTP/1.1\r\nHost: zzst:3201\r\n"
               b"Sec-Fetch-Dest: iframe\r\nAccept: text/html\r\n\r\n")
        self.assertFalse(embed_proxy._is_fetch_probe(doc))
        self.assertFalse(embed_proxy._is_fetch_probe(b"GET / HTTP/1.1\r\n\r\n"))
