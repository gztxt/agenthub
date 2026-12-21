#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：202 高危审批前端闭环 + 重启真判定 + 终端销毁顺序。

背景（2026-12-20 实障）：
- 后端 T1-03 默认对所有高危写操作回 202 requires_approval，前端 api() 曾把 202 当成功，
  导致「重启没执行却提示已重启」「DELETE 会话没执行却摘掉芯片」。
- restartHub 曾只轮询 /health 有响应就判成功，旧进程立即应答造成假重启。
本文件守四类判据：
1. 后端默认开启时，POST /api/system/restart 与 DELETE /api/term/sessions/{sid}
   无票必须 202 且不执行下游；带一次性票才放行。
2. 前端 api() 抽取到 node 中跑行为测试：202→confirm 批准→approve→带 x-hub-approval 重放；
   取消→deny + cancelled 错误；approve 401→登录后重试一次。
3. restartHub 以 pid|boot_at 基线变化为成功判据，旧进程同身份不算重启完成。
4. termKillOne 先 await DELETE 成功再摘芯片，取消/失败保留芯片。
"""
import asyncio
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

os.environ.setdefault("HUB_TEST_MODE", "1")

JS = (_REPO / "static" / "hub" / "01-core-boot.js").read_text(encoding="utf-8")
TERM_JS = (_REPO / "static" / "hub" / "04-terminal-ws.js").read_text(encoding="utf-8")
HUB_JS = (_REPO / "static" / "hub.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _js_block(src, start_marker, end_marker):
    assert start_marker in src, "源码缺少起始标记: " + start_marker
    tail = src.split(start_marker, 1)[1]
    assert end_marker in tail, "源码缺少结束标记: " + end_marker
    return start_marker + tail.split(end_marker, 1)[0]


class TestBackendDefaultOnGate(unittest.TestCase):
    def setUp(self):
        import approvals
        import authfix
        import writeauth
        authfix.install()
        self.approvals = approvals
        self.writeauth = writeauth
        self._env = dict(os.environ)
        approvals.reset()
        os.environ["TERM_TOKEN"] = "unit-token"
        os.environ["APPROVALS_STORE"] = "memory"
        os.environ.pop("HUB_ASK_PREFIXES", None)
        os.environ.pop("HUB_ASK_HIGH_RISK", None)
        self.addCleanup(self._restore)

    def _restore(self):
        self.approvals.reset()
        os.environ.clear()
        os.environ.update(self._env)

    def _request(self, method, path, headers=None, body=b""):
        from starlette.requests import Request
        scope = {"type": "http", "method": method, "path": path,
                 "query_string": b"",
                 "headers": [(k.lower().encode(), v.encode())
                             for k, v in (headers or {"x-hub-token": "unit-token"}).items()],
                 "client": ("127.0.0.1", 12345)}
        sent = {"done": False}

        async def receive():
            if sent["done"]:
                return {"type": "http.disconnect"}
            sent["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        return Request(scope, receive)

    def _gate(self, method, path, headers=None, body=b""):
        called = {"n": 0}

        async def call_next(_req):
            called["n"] += 1
            return "DOWNSTREAM"

        out = asyncio.run(self.writeauth.write_gate(
            self._request(method, path, headers=headers, body=body), call_next))
        return out, called

    def test_restart_and_term_delete_blocked_without_ticket(self):
        for method, path, body in (
            ("POST", "/api/system/restart", b"{}"),
            ("DELETE", "/api/term/sessions/669cfdba1b", b""),
        ):
            with self.subTest(method=method, path=path):
                out, called = self._gate(method, path, body=body)
                self.assertEqual(out.status_code, 202)
                self.assertEqual(called["n"], 0, "无票不得执行下游")
                p = json.loads(out.body)
                self.assertTrue(p["requires_approval"])
                self.assertIn("approval", p)
                self.assertTrue(p["approval"]["preview"])

    def test_restart_and_term_delete_commit_with_ticket(self):
        for method, path, body in (
            ("POST", "/api/system/restart", b"{}"),
            ("DELETE", "/api/term/sessions/669cfdba1b", b""),
        ):
            with self.subTest(method=method, path=path):
                out, _ = self._gate(method, path, body=body)
                aid = json.loads(out.body)["approval"]["id"]
                tk = self.approvals.approve(aid)["ticket"]
                out2, called = self._gate(
                    method, path, body=body,
                    headers={"x-hub-token": "unit-token",
                             "x-hub-approval": "%s:%s" % (aid, tk)})
                self.assertEqual(out2, "DOWNSTREAM")
                self.assertEqual(called["n"], 1)


class TestFrontendApprovalSource(unittest.TestCase):
    def test_api_block_extractable_and_handles_202(self):
        block = _js_block(JS, "function _apiErr", "\n/* v0.13.185")
        for token in ("requires_approval", "/api/approvals/", "x-hub-approval",
                      "/approve", "/deny", "cancelled", "_promptLoginAsync"):
            self.assertIn(token, block, "api 审批块缺少: " + token)

    def test_restart_requires_identity_change(self):
        block = _js_block(JS, "async function restartHub", "\n/* ")
        self.assertIn("pid", block)
        self.assertIn("boot_at", block)
        self.assertIn("baseId", block)
        self.assertIn("hid(d) !== baseId", block)
        self.assertIn("e.cancelled", block)

    def test_term_kill_removes_chip_after_await(self):
        block = _js_block(TERM_JS, "async function termKillOne", "\nfunction ")
        await_pos = block.find("await api('/api/term/sessions/")
        remove_pos = block.find("chip.remove()")
        self.assertGreater(await_pos, -1, "termKillOne 必须先 await DELETE")
        self.assertGreater(remove_pos, await_pos, "芯片只能在 DELETE 成功后摘除")
        catch_pos = block.find("} catch (e)")
        self.assertGreater(catch_pos, remove_pos)
        self.assertIn("toast(e.message, e.cancelled ? 'warn' : 'err')", block)
        self.assertIn("termRefreshList()", block[catch_pos:])

    def test_built_bundle_contains_fixes(self):
        self.assertIn("function _apiApproval", HUB_JS)
        self.assertIn("hid(d) !== baseId", HUB_JS)
        self.assertIn("await api('/api/term/sessions/' + sid", HUB_JS)


@unittest.skipUnless(NODE, "node 不可用，跳过 202 前端行为测试")
class TestFrontendApprovalBehavior(unittest.TestCase):
    def _run(self, expr):
        block = _js_block(JS, "function _apiErr", "\n/* v0.13.185")
        stub = r"""
let __confirmAnswer = true;
let __prompts = 0;
let __calls = [];
let __handlers = {};
function confirm(msg) { __calls.push({k:'confirm', msg}); return __confirmAnswer; }
async function _promptLoginAsync() { __prompts++; return true; }
function isWriteMethod(m) {
  return ['POST','PUT','PATCH','DELETE'].indexOf(String(m || 'GET').toUpperCase()) >= 0;
}
function _resp(status, obj) {
  return { status, ok: status >= 200 && status < 300,
           text: async () => JSON.stringify(obj) };
}
async function fetch(url, opt) {
  const o = opt || {};
  __calls.push({k:'fetch', url, method:o.method || 'GET',
                headers: o.headers || {}, body: o.body});
  const h = __handlers[url + '|' + (o.method || 'GET')] ||
            __handlers[url] || __handlers['*'];
  if (!h) throw new Error('unhandled fetch ' + url);
  return h(o, __calls.filter(c => c.k === 'fetch').length);
}
"""
        return subprocess.run(
            ["node", "-e", stub + "\n" + block + "\n" + expr],
            capture_output=True, text=True, timeout=30)

    def _approval202(self):
        return {
            "detail": "需要审批", "requires_approval": True,
            "approval": {
                "id": "ap1", "method": "POST", "path": "/api/system/restart",
                "reason": "生产变更", "preview": {
                    "method": "POST", "path": "/api/system/restart",
                    "body_chars": 2, "body_snippet": "{}", "redactions": 0,
                    "truncated": False}
            },
            "why": "高危操作·生产变更"
        }

    def test_approve_then_replay_with_ticket(self):
        expr = r"""
(async () => {
  const p202 = %s;
  let n = 0;
  __handlers['/api/system/restart|POST'] = () => {
    n++;
    return n === 1 ? _resp(202, p202) : _resp(200, {ok:true});
  };
  __handlers['/api/approvals/ap1/approve|POST'] = () => _resp(200, {ticket:'tk1'});
  const out = await api('/api/system/restart', {method:'POST', body:'{}'});
  const replays = __calls.filter(c => c.k === 'fetch' && c.url === '/api/system/restart');
  console.log(JSON.stringify({
    ok: out.ok, replay: replays.length,
    header: replays[1].headers['x-hub-approval'],
    ctype: replays[0].headers['Content-Type'],
    prompt: __prompts
  }));
})().catch(e => { console.error(e.stack || e); process.exit(1); });
""" % json.dumps(self._approval202())
        p = self._run(expr)
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(d["ok"])
        self.assertEqual(d["replay"], 2)
        self.assertEqual(d["header"], "ap1:tk1")
        self.assertEqual(d["ctype"], "application/json")
        self.assertEqual(d["prompt"], 0)

    def test_cancel_denies_and_throws_cancelled(self):
        expr = r"""
(async () => {
  const p202 = %s;
  __confirmAnswer = false;
  __handlers['/api/system/restart|POST'] = () => _resp(202, p202);
  __handlers['/api/approvals/ap1/deny|POST'] = () => _resp(200, {ok:true});
  let got = null;
  try { await api('/api/system/restart', {method:'POST', body:'{}'}); }
  catch (e) { got = {msg:e.message, cancelled:!!e.cancelled, http:e.http}; }
  const deny = __calls.filter(c => c.k === 'fetch' &&
              c.url === '/api/approvals/ap1/deny');
  console.log(JSON.stringify({got, deny: deny.length, denyBody: deny[0] && deny[0].body}));
})().catch(e => { console.error(e.stack || e); process.exit(1); });
""" % json.dumps(self._approval202())
        p = self._run(expr)
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(d["got"]["cancelled"])
        self.assertEqual(d["deny"], 1)
        self.assertIn("用户取消", d["denyBody"])
        self.assertIn("已取消", d["got"]["msg"])

    def test_approve_401_prompts_login_and_retries_once(self):
        expr = r"""
(async () => {
  const p202 = %s;
  let approveN = 0, restartN = 0;
  __handlers['/api/approvals/ap1/approve|POST'] = () => {
    approveN++;
    return approveN === 1 ? _resp(401, {detail:'need login'})
                          : _resp(200, {ticket:'tk2'});
  };
  __handlers['/api/system/restart|POST'] = () => {
    restartN++;
    return restartN === 1 ? _resp(202, p202) : _resp(200, {ok:true});
  };
  const out = await api('/api/system/restart', {method:'POST', body:'{}'});
  const replays = __calls.filter(c => c.k === 'fetch' && c.url === '/api/system/restart');
  console.log(JSON.stringify({
    ok: out.ok, prompts: __prompts, approveN,
    replay: replays.length,
    header: replays[replays.length - 1].headers['x-hub-approval']
  }));
})().catch(e => { console.error(e.stack || e); process.exit(1); });
""" % json.dumps(self._approval202())
        p = self._run(expr)
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(d["ok"])
        self.assertEqual(d["prompts"], 1)
        self.assertEqual(d["approveN"], 2)
        self.assertEqual(d["header"], "ap1:tk2")

    def test_plain_202_without_approval_still_returns_data(self):
        expr = r"""
(async () => {
  __handlers['/api/x|POST'] = () => _resp(202, {accepted:true});
  const out = await api('/api/x', {method:'POST', body:'{}'});
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e.stack || e); process.exit(1); });
"""
        p = self._run(expr)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout.strip().splitlines()[-1]),
                         {"accepted": True})


if __name__ == "__main__":
    unittest.main()
