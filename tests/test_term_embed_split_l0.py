#!/usr/bin/env python3
"""T-31 L0：term/embed 纯函数抽取（term_rules / embed_rules）回归闸门。

钉三件事：
1. re-export 导入面不变：`term.X is term_rules.X`、`embed_proxy.X is
   embed_rules.X`（listen_host_for 例外——embed_proxy 保留同名包装传探测，
   行为与打桩口径见 TestListenHostWrapper）；
2. 抽出的纯函数行为与原实现等价：同输入同输出对照表（期望值取自抽取前
   既有用例口径：test_term_touch_authurl / test_term_exit_reason /
   test_embed_css_layers / test_embed_keys_bridge）；
3. 端点数不变（246 口径：src 内路由装饰器计数；245→246 是 T-36 新增
   `/api/tasks/stream` SSE —— 加路由必须同步这一行，否则就是「加了端点没人记账」）。

本文件不在模块顶层改 env；打桩一律 setUp/tearDown 还原。
"""
import re
import signal
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import embed_proxy  # noqa: E402
import embed_rules  # noqa: E402
import term  # noqa: E402
import term_rules  # noqa: E402


class TestReexportIdentity(unittest.TestCase):
    def test_term_reexport_is_same_object(self):
        for name in ("strip_ansi", "_normalize_url", "_url_lines",
                     "_join_wrapped_urls", "url_has_auth_cue", "auth_cue_for",
                     "_scan_login_urls", "_scan_page_urls", "_scan_urls",
                     "describe_exit", "AUTH_CUES_PRE", "AUTH_CUES_POST",
                     "DEFAULT_AUTH_CUES", "URL_SCAN_MAX", "URL_MIN_LEN",
                     "AUTH_CUE_BACK_LINES", "AUTH_CUE_FWD_LINES",
                     "AUTH_CHUNK_MAX"):
            self.assertIs(getattr(term, name), getattr(term_rules, name), name)

    def test_embed_reexport_is_same_object(self):
        for name in ("_needs_layer_flatten", "_bust_css_urls",
                     "_css_skip_string", "_css_skip_comment",
                     "_css_match_brace", "_flatten_layers", "_is_upgrade",
                     "_is_compat_stylesheet", "_lan_ip", "_listen_addrs",
                     "_start_binds_wide", "_host_is_wide",
                     "_upstream_binds_wide", "_upstream_lan_reachable",
                     "_LOOPBACK_HOSTS", "_BIND_FLAGS",
                     "_LAYER_TOKEN", "_CSS_HREF", "_CHROME_UA"):
            self.assertIs(getattr(embed_proxy, name),
                          getattr(embed_rules, name), name)

    def test_link_bypass_stays_off_and_unset_anywhere(self):
        # T-31 只留证不删：开关仍在 term.py 且默认 False，全仓无置 True 点。
        self.assertIs(term.LINK_BYPASS_ENABLED, False)
        for p in (REPO / "src").rglob("*.py"):
            if ".bak-" in p.name:
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            self.assertNotRegex(text, r"LINK_BYPASS_ENABLED\s*=\s*True", str(p))


class TestTermPureEquivalence(unittest.TestCase):
    def test_strip_ansi_cases(self):
        cases = [
            ("\x1b]8;;https://evil.example.com\x07click me\x1b]8;;\x07", "click me"),
            ("\x1b[2J\x1b[Hhello", "hello"),
            ("\x1b[?25l", ""),
            ("plain text", "plain text"),
        ]
        for src, want in cases:
            self.assertEqual(term.strip_ansi(src), want, repr(src))

    def test_normalize_url_cases(self):
        cases = [
            ("https://a.example.com/x.", "https://a.example.com/x"),
            ("https://a.example.com/x)", "https://a.example.com/x"),
            ("(https://a.example.com/y)", "https://a.example.com/y"),
            ("file:///etc/passwd", None),
            ("javascript:alert(1)", None),
            ("ftp://h.example.com/x", None),
            ("https://x.io", None),  # 短于 URL_MIN_LEN
        ]
        for src, want in cases:
            self.assertEqual(term._normalize_url(src), want, src)

    def test_scan_urls_wraps_and_dedupes(self):
        buf = "Please open:\nhttps://auth.example.com/verify?code=abc\n123def"
        self.assertIn("https://auth.example.com/verify?code=abc123def",
                      term._scan_urls(buf))
        raw = "go https://login.example.com/device?code=XYZ123 and https://login.example.com/device?code=XYZ123"
        self.assertEqual(term._scan_urls(raw),
                         ["https://login.example.com/device?code=XYZ123"])

    def test_prompt_line_not_glued(self):
        buf = ("https://cli.example.com/oauth/authorize?code=true&client_id=abc123\n"
               "gztxt@zzst:/tmp$ \n")
        self.assertEqual(term._join_wrapped_urls(buf), [])

    def test_login_vs_page_channels(self):
        self.assertEqual(term._scan_login_urls(
            "See https://github.com/openai/codex for details"), [])
        buf = ("Browser didn't open? Use the url below to sign in (c to copy)\n"
               "https://claude.com/cai/oauth/authorize?code=true&client_id=9d1c250a\n")
        self.assertTrue(any("claude.com/cai/oauth/authorize" in u
                            for u in term._scan_login_urls(buf)))
        line = "参考 https://code.claude.com/docs/en/model-config 已确认"
        self.assertEqual(term._scan_page_urls(line),
                         ["https://code.claude.com/docs/en/model-config"])
        self.assertEqual(term._scan_login_urls(line), [])
        self.assertEqual(term._scan_page_urls("https://github.com/openai/codex"), [])

    def test_cue_direction_and_window(self):
        # POST 方向仍命中
        buf = ("https://cli.example.com/device?code=ABCD-1234\n"
               "Press Enter to open the browser and continue\n")
        self.assertTrue(term._scan_login_urls(buf))
        # 上行 URL 不被下行 PRE 话术追认
        buf2 = ("gateway http://127.0.0.1:3456/v1 is up\n"
                "Use the url below to sign in\n"
                "https://claude.com/cai/oauth/authorize?code=true&client_id=abc123\n")
        got = term._scan_login_urls(buf2)
        self.assertFalse(any("127.0.0.1:3456" in u for u in got))
        self.assertTrue(any("oauth/authorize" in u for u in got))
        # auth_cue_for 直查
        lines = ["use the url below to sign in", "https://x.example.com/authorize?code=1"]
        self.assertEqual(term.auth_cue_for(lines, 1), "use the url below")
        self.assertEqual(term.auth_cue_for(lines, 0), "")

    def test_url_has_auth_cue_cases(self):
        self.assertTrue(term.url_has_auth_cue("the auth module lives here",
                                              cues=["auth"]))
        self.assertFalse(term.url_has_auth_cue("the auth module lives here"))
        self.assertFalse(term.url_has_auth_cue("sign in to continue") is False)

    def test_describe_exit_cases(self):
        def sig_status(sig):
            return sig

        def exit_status(code):
            return code << 8

        self.assertEqual(term.describe_exit(None), "")
        self.assertEqual(term.describe_exit(exit_status(0)), "正常退出")
        self.assertIn("127", term.describe_exit(exit_status(127)))
        self.assertIn("疑似内存不足", term.describe_exit(sig_status(signal.SIGILL)))
        self.assertIn("hub 主动终止",
                      term.describe_exit(sig_status(signal.SIGKILL), hub_killed=True))
        self.assertIn("疑似内存不足",
                      term.describe_exit(sig_status(signal.SIGKILL), hub_killed=False))


class TestEmbedCssEquivalence(unittest.TestCase):
    def test_flatten_cases(self):
        self.assertEqual(embed_proxy._flatten_layers(b"@layer a{x{y:z}}"), b"x{y:z}")
        self.assertEqual(embed_proxy._flatten_layers(b"@layer base;body{margin:0}"),
                         b"body{margin:0}")
        self.assertEqual(embed_proxy._flatten_layers(b"@layer a{@layer b{x{y:z}}}"),
                         b"x{y:z}")
        css = b"body{margin:0}"
        self.assertIs(embed_proxy._flatten_layers(css), css)  # 无 @layer 原样同一对象

    def test_flatten_keeps_strings_and_comments(self):
        css = b'@layer a{/* } */ x{content:"}"}}y{z:1}'
        self.assertEqual(embed_proxy._flatten_layers(css), b'/* } */ x{content:"}"}y{z:1}')

    def test_needs_layer_flatten_ua_cases(self):
        old = b"Mozilla/5.0 Chrome/96.0.4664.104 Mobile Safari/537.36"
        new = b"Mozilla/5.0 Chrome/126.0.0.0 Safari/537.36"
        edge = b"Mozilla/5.0 Chrome/99.0.0.0 Safari/537.36"
        self.assertTrue(embed_proxy._needs_layer_flatten(old))
        self.assertFalse(embed_proxy._needs_layer_flatten(new))
        self.assertFalse(embed_proxy._needs_layer_flatten(edge))
        self.assertFalse(embed_proxy._needs_layer_flatten(b"Mozilla/5.0 Gecko/20100101"))

    def test_bust_css_urls_cases(self):
        body = b'<link href="/_next/static/css/app.css"><link href="/other.css">'
        self.assertEqual(
            embed_proxy._bust_css_urls(body),
            b'<link href="/_next/static/css/app.css?hubcss=1"><link href="/other.css">')

    def test_is_compat_stylesheet_cases(self):
        head = b'GET /_next/static/css/app.css?hubcss=1 HTTP/1.1\r\nHost: h\r\n\r\n'
        plain = b'GET /_next/static/css/app.css HTTP/1.1\r\nHost: h\r\n\r\n'
        upg = b'GET /x.css?hubcss=1 HTTP/1.1\r\nUpgrade: websocket\r\n\r\n'
        self.assertTrue(embed_proxy._is_compat_stylesheet(head.split(b"\r\n")[0], head))
        self.assertFalse(embed_proxy._is_compat_stylesheet(plain.split(b"\r\n")[0], plain))
        self.assertFalse(embed_proxy._is_compat_stylesheet(upg.split(b"\r\n")[0], upg))
        post = b'POST /x.css?hubcss=1 HTTP/1.1\r\n\r\n'
        self.assertFalse(embed_proxy._is_compat_stylesheet(post.split(b"\r\n")[0], post))

    def test_css_skip_helpers(self):
        b = b'"a\\"}"x'
        self.assertEqual(embed_proxy._css_skip_string(b, 0, len(b)), 6)
        c = b"/* } */x"
        self.assertEqual(embed_proxy._css_skip_comment(c, 0, len(c)), 7)
        d = b"{/*}*/}"
        self.assertEqual(embed_proxy._css_match_brace(d, 0, len(d)), 6)


class TestListenHostPure(unittest.TestCase):
    def test_host_is_wide_table(self):
        wide = ["0.0.0.0", "::", "*", "[::]", "[::]:8080", "192.168.1.5",
                "192.168.1.5:8080", "10.0.0.5"]
        narrow = ["", "127.0.0.1", "localhost", "::1", "[::1]:8080", "127.0.0.1:8080"]
        for v in wide:
            self.assertTrue(embed_proxy._host_is_wide(v), v)
        for v in narrow:
            self.assertFalse(embed_proxy._host_is_wide(v), v)

    def test_start_binds_wide_cases(self):
        self.assertTrue(embed_proxy._start_binds_wide(
            {"cmd": ["x", "--host", "0.0.0.0"]}))
        self.assertTrue(embed_proxy._start_binds_wide(
            {"cmd": ["x", "--host=10.0.0.5"]}))
        self.assertTrue(embed_proxy._start_binds_wide(
            {"cmd": ["reasonix", "--addr", "0.0.0.0:8787"]}))
        self.assertTrue(embed_proxy._start_binds_wide(
            {"unit": "pi-web", "bind": "0.0.0.0"}))
        self.assertFalse(embed_proxy._start_binds_wide(
            {"cmd": ["x", "--host", "127.0.0.1"]}))
        self.assertFalse(embed_proxy._start_binds_wide({"unit": "dsh"}))
        self.assertFalse(embed_proxy._start_binds_wide(None))
        self.assertFalse(embed_proxy._start_binds_wide({"cmd": ["x", "--host"]}))

    def test_rules_listen_host_for_with_probes(self):
        calls = {"wide": 0, "lan": 0}

        def wide_false(port):
            calls["wide"] += 1
            return False

        def lan(alive):
            def f(port):
                calls["lan"] += 1
                return alive
            return f

        # 声明具体网卡：不探测
        self.assertEqual(embed_rules.listen_host_for(
            3080, "0.0.0.0", upstream_host="192.168.5.102",
            binds_wide_probe=wide_false, lan_reachable_probe=lan(False)), "0.0.0.0")
        self.assertEqual(calls, {"wide": 0, "lan": 0})
        # 回环声明 + 探测活 => 宽；探测死 => 回环
        self.assertEqual(embed_rules.listen_host_for(
            8083, "0.0.0.0", upstream_host="127.0.0.1",
            binds_wide_probe=wide_false, lan_reachable_probe=lan(True)), "0.0.0.0")
        self.assertEqual(embed_rules.listen_host_for(
            8083, "0.0.0.0", upstream_host="127.0.0.1",
            binds_wide_probe=wide_false, lan_reachable_probe=lan(False)), "127.0.0.1")
        # 通配监听探针 True：不再连 LAN
        before = calls["lan"]
        self.assertEqual(embed_rules.listen_host_for(
            8083, "0.0.0.0", upstream_host="127.0.0.1",
            binds_wide_probe=lambda p: True,
            lan_reachable_probe=lan(False)), "0.0.0.0")
        self.assertEqual(calls["lan"], before)


class TestListenHostWrapperPatching(unittest.TestCase):
    """embed_proxy.listen_host_for 包装必须 honor 模块全局打桩（既有口径）。"""

    def setUp(self):
        self._orig_wide = embed_proxy._upstream_binds_wide
        self._orig_lan = embed_proxy._upstream_lan_reachable
        embed_proxy._upstream_binds_wide = lambda port: False
        self._lan_calls = 0

    def tearDown(self):
        embed_proxy._upstream_binds_wide = self._orig_wide
        embed_proxy._upstream_lan_reachable = self._orig_lan

    def test_patch_via_embed_proxy_globals(self):
        def lan(port):
            self._lan_calls += 1
            return True

        embed_proxy._upstream_lan_reachable = lan
        self.assertEqual(embed_proxy.listen_host_for(
            8083, "0.0.0.0", upstream_host="127.0.0.1"), "0.0.0.0")
        self.assertEqual(self._lan_calls, 1)
        # embed_rules 直调（同一探针以参数注入）结果一致
        self.assertEqual(embed_rules.listen_host_for(
            8083, "0.0.0.0", upstream_host="127.0.0.1",
            binds_wide_probe=lambda p: False, lan_reachable_probe=lan), "0.0.0.0")

    def test_browser_entry_stays_in_embed_proxy(self):
        t = {"port": 9999, "host": "127.0.0.1", "browser_entry": True}
        self.assertEqual(embed_proxy.listen_host_for_browser(t, "0.0.0.0", True),
                         "0.0.0.0")
        embed_proxy._upstream_lan_reachable = lambda port: False
        self.assertEqual(embed_proxy.listen_host_for_browser(t, "0.0.0.0", False),
                         "127.0.0.1")


class TestEndpointCount(unittest.TestCase):
    def test_endpoint_count_unchanged_255(self):
        """端点数 245 → 255：T-36 新增 `GET /api/tasks/stream`（SSE）；borrow 批 +9 条 /api/borrow/*。

        2026-12-17（v0.13.251）：删除无调用方的 `GET /api/magpie/summary` ⇒ 255-1=254。
        这个数字是**契约**：加/删路由必须同步这一行，否则就是「路由变动没人记账」。
        """
        pat = re.compile(r"@(router|app)\.(get|post|put|patch|delete|websocket)\(")
        total = 0
        for p in (REPO / "src").rglob("*.py"):
            if ".bak-" in p.name:
                continue
            total += len(pat.findall(p.read_text(encoding="utf-8", errors="replace")))
        # 2026-12-14 合并裁定：T-36 +1（/api/tasks/stream）+ borrow 批 +9
        # （engines/jobs×4/report/retry/import/health）⇒ 245+10=255。
        # 2026-12-17（v0.13.251）：删 /api/magpie/summary（无调用方死 API）⇒ 254。
        # 2026-12-20（T2-04）：+GET /api/tasks/{run_id}/receipts、+POST .../receipts/manual-check ⇒ 256。
        # 2026-12-20（T2-06）：+3 条单任务控制路由 cancel/pause/resume ⇒ 259。
        # 2026-12-20（B4/T4）：+20 条 Project Hub 路由（14 写 + 6 读）⇒ 279。
        # 2026-12-20（T5-02）：+1 条产物校验路由 ⇒ 280。
        # 2026-12-20（T5-03）：+5 条记忆晋升/版本路由（promote/m2、m2/confirm、m3、
        # GET promotions、GET versions）⇒ 285。
        # 2026-12-20（T5-05）：+8 条外部知识同步账本路由（5 写 + 3 读）⇒ 293。
        # 2026-12-21（T6-02）：+1 条 GET /api/events/timeline（统一事件时间线）⇒ 294。
        # 2026-12-21（T6-03）：+1 条 GET /api/costs/summary（成本管理汇总）⇒ 295。
        # 2026-12-21（T6-04）：+1 条 GET /api/quality/metrics（质量指标）⇒ 296。
        # 2026-12-21（T6-05）：+1 条 GET /api/alerts（自动告警）⇒ 297。
        # 2026-12-21（T7-02）：+1 条 GET /api/contract（统一 API 契约）⇒ 298。
        # 2026-12-21（v0.13.256）：+2 条 Token 监控只读桥（/api/tokenmon/health、/api/tokenmon/summary）⇒ 300。
        self.assertEqual(total, 300)


if __name__ == "__main__":
    unittest.main()
