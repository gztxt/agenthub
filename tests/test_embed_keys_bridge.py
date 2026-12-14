#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨源嵌页 ⌘/Ctrl+K 桥（PT-20261101-09）的 L0 闸门。

L0 口径：不 import src.main、不起服务、不打网络。这里只验三件可静态判定的事：
1. 注入侧：代理往嵌页 HTML 里塞的那段 script 真的会插进 `</head>`，且带捕获阶段；
2. 地址侧：桥地址必须**保留 path/query/fragment** —— dsh 的 token 在 query、
   reasonix 的在 fragment，丢哪一段都是 401/白屏（判过一次，别再踩）；
3. 父页侧：message 收端必须校验 `e.source === embedFrame.contentWindow`，
   否则任意窗口都能替你开面板。

真键盘链路的验收在 `work/probe-bridge/probe_bridge.py`（红/绿各一次真鼠标+真按键），
这一层只保证「改坏契约时立刻红」，不替代那个。
"""
import socket
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import embed_proxy  # noqa: E402
import profiles  # noqa: E402

HUB = ROOT / "static" / "hub"
JS05 = (HUB / "05-chat-and-history.js").read_text(encoding="utf-8")
JS06 = (HUB / "06-manager-tasks.js").read_text(encoding="utf-8")
TM = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")


class TestInjection(unittest.TestCase):
    def test_keys_script_shape(self):
        js = embed_proxy.KEYS_JS
        self.assertIn("postMessage", js)
        self.assertIn("'cmd-k'", js)
        self.assertIn("preventDefault", js)
        self.assertIn("stopPropagation", js)
        self.assertIn("isComposing", js, "中文输入法组字时必须放行，否则 k 被吃掉")
        self.assertIn("}, true)", js, "必须捕获阶段：冒泡阶段 xterm 已经把键送进 pty")

    def test_inject_into_head(self):
        body = b"<html><head><title>t</title></head><body>x</body></html>"
        out = embed_proxy._inject(body, b"<script>M</script>")
        self.assertIn(b"<script>M</script></head>", out)

    def test_inject_falls_back_to_body(self):
        body = b"<html><body>x</body></html>"
        out = embed_proxy._inject(body, b"<script>M</script>")
        self.assertIn(b"<script>M</script></body>", out)

    def test_inject_no_anchor_is_untouched(self):
        body = b"plain"
        self.assertEqual(embed_proxy._inject(body, b"<script>M</script>"), body)

    def test_empty_extra_is_noop(self):
        body = b"<html><head></head><body></body></html>"
        self.assertEqual(embed_proxy._inject(body, b""), body)

    def test_proxy_builds_extra(self):
        px = embed_proxy.EmbedProxy("t", "127.0.0.1", 1, listen_port=3299)
        self.assertIn(b"agent-hub-keys", px.extra)
        px2 = embed_proxy.EmbedProxy("t", "127.0.0.1", 1, listen_port=3299, keys=False)
        self.assertNotIn(b"agent-hub-keys", px2.extra)
        px3 = embed_proxy.EmbedProxy("t", "127.0.0.1", 1, listen_port=3299, css="<style>X</style>")
        self.assertIn(b"<style>X</style>", px3.extra)
        self.assertIn(b"agent-hub-keys", px3.extra, "CSS 与 JS 必须能同时注入")

    def test_compat_shim_always_injected(self):
        """垫片不挂在 keys 上：keys=False 的桥同样要为老浏览器补 API。

        顺序也有契约：垫片必须排在 ⌘K 脚本之前（先补 API，再装功能脚本），
        而 _inject 把它们整段放在 `</head>` 前，早于页面自己的 defer 模块脚本。
        """
        for kw in ({}, {"keys": False}, {"css": "<style>X</style>"}):
            px = embed_proxy.EmbedProxy("t", "127.0.0.1", 1, listen_port=3299, **kw)
            self.assertIn(b'id="agent-hub-compat"', px.extra, kw)
            if b'id="agent-hub-keys"' in px.extra:
                self.assertLess(px.extra.index(b'id="agent-hub-compat"'),
                                px.extra.index(b'id="agent-hub-keys"'))

    def test_compat_shim_covers_reported_apis(self):
        """用户 2026-11-20 报障的名字必须逐个在垫片里出现，且带「缺失才补」的守卫。"""
        js = embed_proxy.COMPAT_JS
        for name in ("throwIfAborted", "AbortSignal.timeout", "structuredClone", "randomUUID"):
            self.assertIn(name, js)
        for guard in ("!sig.throwIfAborted", "!AbortSignal.timeout",
                      "!crypto.randomUUID", "typeof structuredClone === 'undefined'"):
            self.assertIn(guard, js, "必须只补缺失的实现，绝不覆盖原生")
        for es6 in ("=>", "const ", "let "):
            self.assertNotIn(es6, js, "垫片要先被老浏览器解析，只能写 ES5")


class _FakeWriter:
    """最小 StreamWriter 桩：只收字节，够 _document 用。"""

    def __init__(self):
        self.buf = bytearray()
        self.closed = False

    def write(self, b):
        self.buf += b

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class TestChunked(unittest.TestCase):
    """PT-20261101-10：上游 chunked 必须先解帧再注入。

    反例（2026-11-01 用户报障）：dsh 的 index.html 是 `929b\r\n<html>…\r\n0\r\n\r\n`，
    代理剥掉 transfer-encoding 后按原字节重算 Content-Length，浏览器就把块长当正文
    ⇒ 页面左上角 `929b`、左下角 `0`；直连 :3080 正常（只有注入路径改了响应头）。
    """

    def test_plain(self):
        self.assertEqual(embed_proxy._dechunk(b"3\r\nAAA\r\n0\r\n\r\n"), b"AAA")

    def test_ext_and_trailer(self):
        body = b"3;ext=1\r\nABC\r\n0\r\nX-Trailer: v\r\n\r\n"
        self.assertEqual(embed_proxy._dechunk(body), b"ABC")

    def test_dsh_real_shape(self):
        # 0x929b = 37531 ＝ dsh 实测 index.html 原始字节数
        html = b"<html>" + b"A" * (37531 - 6)
        framed = b"929b\r\n" + html + b"\r\n0\r\n\r\n"
        self.assertEqual(embed_proxy._dechunk(framed), html)

    def test_garbage_returns_none(self):
        self.assertIsNone(embed_proxy._dechunk(b"zz\r\n"))
        self.assertIsNone(embed_proxy._dechunk(b"5\r\nAB"))

    def test_document_strips_frames(self):
        import asyncio

        async def run():
            html = b"<html><head></head><body>x</body></html>"
            up_r = asyncio.StreamReader()
            up_r.feed_data(b"HTTP/1.1 200 OK\r\ncontent-type: text/html\r\n"
                           b"transfer-encoding: chunked\r\n\r\n"
                           + ("%x" % len(html)).encode() + b"\r\n" + html + b"\r\n"
                           b"0\r\n\r\n")
            up_r.feed_eof()
            w = _FakeWriter()
            await embed_proxy._document(
                w, b"GET / HTTP/1.1", b"\r\nAccept: text/html", _FakeWriter(), up_r,
                b"", b"127.0.0.1:3080", b"<script>K</script>")
            return bytes(w.buf)

        raw = asyncio.run(run())
        head, body = raw.split(b"\r\n\r\n", 1)
        self.assertNotIn(b"transfer-encoding", head.lower())
        self.assertIn(b"<script>K</script></head>", body)
        cl = int([l for l in head.split(b"\r\n") if l.lower().startswith(b"content-length:")][0].split(b":")[1])
        self.assertEqual(cl, len(body), "Content-Length 必须等于解码后正文字节数")
        self.assertTrue(body.endswith(b"</html>"), "末尾不得残留终止块 `0`")


    # ── PT-20261113-01 回归：只有 HTML 文档才注入，二进制响应一律字节零改动 ──
    # 反例：filebrowser 打包下载 /api/raw/?files=…&algo=zip 是 window.open 顶层导航，
    # _is_document 误判为 SPA 文档，42MB 的 application/zip 被插 528 字节 <style>
    # ⇒ zip CRC 全错、解压失败。修复：按上游真实 Content-Type，非 HTML 原样透传。

    @staticmethod
    def _run_document(resp_head: bytes, body: bytes, extra: bytes = b"<script>K</script>") -> bytes:
        import asyncio

        async def run():
            up_r = asyncio.StreamReader()
            # 模拟 chunked 流式响应：body 按一块发，末尾终止块
            up_r.feed_data(resp_head + b"\r\n\r\n"
                           + ("%x" % len(body)).encode() + b"\r\n" + body + b"\r\n"
                           b"0\r\n\r\n")
            up_r.feed_eof()
            w = _FakeWriter()
            await embed_proxy._document(
                w, b"GET /api/raw/?files=x&algo=zip HTTP/1.1",
                b"\r\nAccept: text/html", _FakeWriter(), up_r,
                b"", b"127.0.0.1:8082", extra)
            return bytes(w.buf)

        return asyncio.run(run())

    def test_zip_binary_untouched(self):
        # 构造一个真的含 </head> 字面量的合法 zip（小 zip 恰好不含锚点就测不出这个 bug）
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("index.html", "<html><head></head><body>" + "A" * 200 + "</body></html>")
        zip_bytes = buf.getvalue()
        extra = b"<script>INJECT</script>"
        raw = self._run_document(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\n"
            b"Content-Disposition: attachment; filename=x.zip\r\n"
            b"Transfer-Encoding: chunked", zip_bytes, extra)
        # 原样透传：不含注入字节、不含被重算的 Content-Length、chunked 帧还在
        self.assertNotIn(extra, raw, "二进制响应绝不能被注入 bridge 脚本")
        self.assertIn(b"transfer-encoding: chunked", raw.lower(),
                      "原样透传必须保留上游 chunked 帧，交给浏览器自己解")
        self.assertIn(b"content-disposition", raw.lower(), "下载响应头不能丢")
        # 解帧后的正文必须逐字节等于原始 zip
        _, framed = raw.split(b"\r\n\r\n", 1)
        decoded = embed_proxy._dechunk(framed)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded, zip_bytes, "zip 字节必须零改动，否则解压 CRC 失败")
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(decoded)))

    def test_pdf_and_octet_stream_untouched(self):
        for ct in (b"application/pdf", b"application/octet-stream", b"image/png"):
            raw = self._run_document(
                b"HTTP/1.1 200 OK\r\nContent-Type: " + ct, b"PK\x03\x04BINARYDATA")
            self.assertNotIn(b"<script>K</script>", raw,
                             "非 HTML(%s) 不应注入" % ct.decode())

    def test_missing_content_type_untouched(self):
        raw = self._run_document(b"HTTP/1.1 200 OK", b"SOME BYTES </head> more")
        self.assertNotIn(b"<script>K</script>", raw,
                         "缺 Content-Type 时保守起见不注入")

    def test_html_still_injects(self):
        # 护栏不能误伤真正的 SPA 文档
        html = b"<html><head></head><body>ok</body></html>"
        raw = self._run_document(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
            b"Transfer-Encoding: chunked", html)
        self.assertIn(b"<script>K</script></head>", raw, "HTML 文档仍须注入")


    def test_host_must_stay_client_value(self):
        """两侧 Host 必须一致：dsh 用 Host 签发/校验 cookie 的 authority。

        反例（2026-11-01）：_document 把 Host 改成上游 192.168.5.102:3080，
        _tunnel（WS/API 走这条）原样透传 Host=127.0.0.1:3202 ⇒ authority 不符
        ⇒ 全部 /api/* 与 /api/remote.mux 401，前端无限重连，页面永远"加载中"。
        """
        import asyncio

        async def run():
            html = b"<html><head></head></html>"
            up_r = asyncio.StreamReader()
            up_r.feed_data(b"HTTP/1.1 200 OK\r\ncontent-type: text/html\r\n"
                           b"transfer-encoding: chunked\r\n\r\n"
                           + ("%x" % len(html)).encode() + b"\r\n" + html + b"\r\n0\r\n\r\n")
            up_r.feed_eof()
            up_w, w = _FakeWriter(), _FakeWriter()
            await embed_proxy._document(
                w, b"GET / HTTP/1.1", b"\r\nHost: 127.0.0.1:3202\r\nAccept: text/html",
                up_w, up_r, b"", b"192.168.5.102:3080", b"")
            return bytes(up_w.buf)

        seen = asyncio.run(run())
        self.assertIn(b"\r\nHost: 127.0.0.1:3202\r\n", seen,
                      "上游看到的 Host 必须等于客户端 Host，否则 cookie authority 与隧道侧不一致")


class TestUrlRewrite(unittest.TestCase):
    def setUp(self):
        self._old = dict(profiles.EMBED_PROXY_MAP)
        profiles.EMBED_PROXY_MAP["dsh"] = "http://127.0.0.1:3201"

    def tearDown(self):
        profiles.EMBED_PROXY_MAP.clear()
        profiles.EMBED_PROXY_MAP.update(self._old)

    def test_keeps_query(self):
        u = profiles._embed_proxy_url("dsh", "http://192.168.5.102:3080/?token=abc")
        self.assertEqual(u, "http://127.0.0.1:3201/?token=abc")

    def test_keeps_fragment(self):
        profiles.EMBED_PROXY_MAP["reasonix"] = "http://127.0.0.1:3209"
        u = profiles._embed_proxy_url("reasonix", "http://127.0.0.1:8787#token=xyz")
        self.assertEqual(u, "http://127.0.0.1:3209/#token=xyz")

    def test_keeps_path(self):
        u = profiles._embed_proxy_url("dsh", "http://127.0.0.1:3080/app/x?y=1")
        self.assertEqual(u, "http://127.0.0.1:3201/app/x?y=1")

    def test_unmapped_passthrough(self):
        u = "http://127.0.0.1:3010"
        self.assertEqual(profiles._embed_proxy_url("cloudcli", u), u)


class TestParentSide(unittest.TestCase):
    def test_message_listener_checks_source(self):
        self.assertIn("window.addEventListener('message'", JS05)
        seg = JS05.split("window.addEventListener('message'")[1]
        self.assertIn("e.source !== f.contentWindow", seg, "必须校验来源窗口")
        self.assertIn("d.hub !== 'cmd-k'", seg, "必须校验消息形状")

    def test_search_box_removed(self):
        self.assertNotIn('id="navSearch"', TM)
        self.assertNotIn("搜索名称 / id / 端口", TM)
        self.assertIn("Ctrl+k唤起搜索框支持所有功能检索", TM)

    def test_slash_opens_palette(self):
        seg = JS06.split("if (e.key === '/')")[1][:160]
        self.assertIn("openCmd()", seg, "搜索框已删，`/` 必须落到命令面板")
        self.assertNotIn("navSearch", seg)

    def test_palette_no_stale_action(self):
        self.assertNotIn("nav-search", JS05, "左栏搜索框已删，面板里不该再留这条动作")


class TestListenHost(unittest.TestCase):
    """桥的监听面（2026-11-02 报障「点 dsh 局域网恒拒绝连接」的 L0 闸门）。

    判据：桥绑多宽，必须由**上游会怎么绑**决定，而不是由「hub 启动那一刻上游活没活」
    决定 —— 按需拉起的 agent 常态是停着的，用运行时探测决定静态属性就会把它永久锁回环。
    """

    def setUp(self):
        self._orig_probe = embed_proxy._upstream_lan_reachable
        self._orig_wide = embed_proxy._upstream_binds_wide
        # 默认「上游没绑通配」：让下面的探测分支用例保持可预期；
        # 只有专门测通配的用例才把判据打开。
        embed_proxy._upstream_binds_wide = lambda port: False
        self._probe_calls = 0

    def tearDown(self):
        embed_proxy._upstream_lan_reachable = self._orig_probe
        embed_proxy._upstream_binds_wide = self._orig_wide

    def _probe(self, alive):
        def f(port):
            self._probe_calls += 1
            return alive
        embed_proxy._upstream_lan_reachable = f

    def test_declared_lan_host_binds_wide_even_if_down(self):
        # dsh 画像写死 192.168.5.102；服务停着也必须是 0.0.0.0
        self._probe(False)
        self.assertEqual(
            embed_proxy.listen_host_for(3080, "0.0.0.0", upstream_host="192.168.5.102"),
            "0.0.0.0")
        self.assertEqual(self._probe_calls, 0, "声明了具体网卡就不该再探测（探测会给出假死）")

    def test_declared_wildcard_binds_wide(self):
        self._probe(False)
        self.assertEqual(
            embed_proxy.listen_host_for(8083, "0.0.0.0", upstream_host="0.0.0.0"),
            "0.0.0.0")

    def test_start_cmd_wide_host_binds_wide(self):
        # opencode / zcode / reasonix：画像声明 127.0.0.1，起法却 --host 0.0.0.0
        # 2026-12-14：opencode 的起法改成 bash 脚本（v2 serve 需要一个跨重启稳定的
        # 服务端口令，否则桥代发不了、嵌页 401），cmd 里不再出现 `--hostname 0.0.0.0`
        # ⇒ 由 `bind` 静态声明承担同一职责（不声明会让桥退回运行时探测，
        # 按需 agent 停着时永久锁回环）。两形态在这里都钉住。
        self._probe(False)
        for cmd, bind in ((["/bin/bash", "/x/opencode-ui-start.sh"], "0.0.0.0"),
                          (["node", "z.mjs", "--web", "--host", "0.0.0.0"], ""),
                          (["reasonix", "web", "--addr", "0.0.0.0:8787"], "")):
            self.assertEqual(
                embed_proxy.listen_host_for(4096, "0.0.0.0", upstream_host="127.0.0.1",
                                            start={"cmd": cmd, "bind": bind}),
                "0.0.0.0", cmd)

    def test_unit_declared_bind_binds_wide_even_if_down(self):
        """pi-web 是 unit 式起法（读不到命令行），必须靠 `bind` 静态声明。

        反例（2026-11-02 用户报障「pi 原生界面打不开」）：hub 06:50:41 启动、pi-web
        06:55:01 才起 ⇒ 探测假死 ⇒ 桥 :3201 绑 127.0.0.1，而前端把回环换成了当前主机
        （`01-core-boot.js:613`）⇒ 局域网/Tailscale 一律 ERR_CONNECTION_REFUSED。
        """
        self._probe(False)
        self.assertEqual(
            embed_proxy.listen_host_for(30141, "0.0.0.0", upstream_host="127.0.0.1",
                                        start={"unit": "pi-web", "bind": "0.0.0.0"}),
            "0.0.0.0")
        self.assertEqual(self._probe_calls, 0, "声明了绑定面就不该再探测（探测会给出假死）")

    def test_unit_declared_bind_loopback_stays_private(self):
        self._probe(True)
        self.assertEqual(
            embed_proxy.listen_host_for(30141, "0.0.0.0", upstream_host="127.0.0.1",
                                        start={"unit": "x", "bind": "127.0.0.1"}),
            "0.0.0.0", "bind 写回环时仍走运行时探测（活着才对 LAN 开放）")

    def test_loopback_only_panel_stays_private(self):
        # claude-mem / qoder：声明回环、unit 式起法读不到绑定地址、此刻连不上 ⇒ 保持回环
        self._probe(False)
        self.assertEqual(
            embed_proxy.listen_host_for(37700, "0.0.0.0", upstream_host="127.0.0.1",
                                        start={"unit": "claude-mem"}),
            "127.0.0.1")

    def test_loopback_declared_but_alive_on_lan_binds_wide(self):
        self._probe(True)
        self.assertEqual(
            embed_proxy.listen_host_for(8083, "0.0.0.0", upstream_host="127.0.0.1"),
            "0.0.0.0")
        self.assertEqual(self._probe_calls, 1)

    def test_wildcard_listener_binds_wide_without_probe(self):
        """2026-11-06 事故闸门：上游 socket 实绑 `*:8083` ⇒ 必须出宽口，不依赖探测。"""
        self._probe(False)
        embed_proxy._upstream_binds_wide = lambda port: True
        self.assertEqual(
            embed_proxy.listen_host_for(8083, "0.0.0.0", upstream_host="127.0.0.1"),
            "0.0.0.0")
        self.assertEqual(self._probe_calls, 0, "静态监听面已足以下判，不该再连一次")

    def test_listen_addrs_read_proc(self):
        """判据本身看真实 /proc：通配绑判 True，只绑回环判 False，没人在听也判 False。"""
        embed_proxy._upstream_binds_wide = self._orig_wide
        wide = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        wide.bind(("0.0.0.0", 0))
        wide.listen(1)
        loop = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        loop.bind(("127.0.0.1", 0))
        loop.listen(1)
        try:
            self.assertTrue(embed_proxy._upstream_binds_wide(wide.getsockname()[1]))
            self.assertFalse(embed_proxy._upstream_binds_wide(loop.getsockname()[1]))
            self.assertFalse(embed_proxy._upstream_binds_wide(1))
        finally:
            wide.close()
            loop.close()

    def test_start_binds_wide_negative(self):
        self.assertFalse(embed_proxy._start_binds_wide({"cmd": ["x", "--host", "127.0.0.1"]}))
        self.assertFalse(embed_proxy._start_binds_wide({"unit": "dsh"}))
        self.assertFalse(embed_proxy._start_binds_wide(None))
        self.assertTrue(embed_proxy._start_binds_wide({"cmd": ["x", "--host=10.0.0.5"]}))
        self.assertFalse(embed_proxy._start_binds_wide({"cmd": ["x", "--host"]}),
                         "旗标后面没值不能当成绑定声明")
        # bind 声明（unit 式起法唯一能静态判的面）
        self.assertTrue(embed_proxy._start_binds_wide({"unit": "pi-web", "bind": "0.0.0.0"}))
        self.assertTrue(embed_proxy._start_binds_wide({"unit": "x", "bind": "192.168.5.102"}))
        self.assertTrue(embed_proxy._start_binds_wide({"unit": "x", "bind": "[::]:8080"}))
        self.assertFalse(embed_proxy._start_binds_wide({"unit": "x", "bind": "127.0.0.1"}))
        self.assertFalse(embed_proxy._start_binds_wide({"unit": "x", "bind": "[::1]:8080"}))

    def test_targets_carry_start(self):
        """桥的判据依赖 `embed_proxy_targets()` 带上起法；漏带等于退回旧判据。"""
        for t in profiles.embed_proxy_targets():
            self.assertIn("start", t, t["id"])


if __name__ == "__main__":
    unittest.main()
