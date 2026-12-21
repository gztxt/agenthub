"""T1-04 L0：鉴权失败策略分阶段收紧 + CSRF / WS Origin / 握手测试（hermetic）。

覆盖验收：
  · 影子模式：缺 scope 的写请求零拦截，干跑日志可查（would_deny）
  · 强制模式：匿名写 401、越权写 403、持 scope 放行
  · 关键端点判定异常 fail-closed（503）+ 计数 + healthx degraded；可回滚
  · 日志脱敏：异常正文/凭据不落入日志与响应
  · CSRF：会话 Cookie HttpOnly + SameSite=Lax；无机票写请求被拒
  · WS：未登录 4401 握手前关闭、跨源 4403、归属/不存在逻辑保持
  · T1-05 安全回归补齐：过期凭据判匿名、用户库不可用 503（读写同口径）、
    普通用户写管理端点 403、低权 scope 调高权端点 403、终端会话归属隔离 4403
  · 伪造审批由 tests/test_approvals_highrisk_l0.py::TestGateHighRisk 覆盖
    （无票/过期/参数不符/二次使用/伪造票）；当前代码无项目级 ACL，跨项目访问
    以终端会话 owner 隔离 + scope 拒绝为现有 enforced 边界验证。
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import authz  # noqa: E402
import db  # noqa: E402
import healthx  # noqa: E402
import term  # noqa: E402
import users  # noqa: E402
import writeauth  # noqa: E402


class _StubLogger:
    def __init__(self):
        self.calls = []

    def warning(self, msg, *args, **kwargs):
        self.calls.append((msg, args, kwargs))


class _Req:
    method = "POST"

    class headers:
        raw = []

    class client:
        host = "100.64.1.2"

    class state:
        pass

    def __init__(self, path, method="POST"):
        self.method = method
        self.url = type("U", (), {"path": path, "query": ""})()


class _Ws:
    def __init__(self, headers=None):
        self.headers = headers or {}
        self.accepted = False
        self.closed_code = None
        self.sent = []

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000):
        self.closed_code = code

    async def send_text(self, data):
        self.sent.append(data)


async def _noop_next(_request):
    return "SENTINEL"


class ShadowAndEnforce(unittest.IsolatedAsyncioTestCase):
    async def test_shadow_mode_zero_block_and_log_findable(self):
        path = "/api/tasks/decompose"
        buf = io.StringIO()
        with mock.patch("users.identity_of",
                        return_value=({"username": "u", "scopes": "[]"}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch("approvals.ask_reason", return_value=None), \
             mock.patch.object(writeauth, "DRYRUN_LOG_MODE", "writes"), \
             mock.patch.dict(os.environ, {}, clear=True), \
             contextlib.redirect_stdout(buf):
            got = await writeauth.write_gate(_Req(path), _noop_next)
        self.assertEqual(got, "SENTINEL")          # 影子模式：零拦截
        out = buf.getvalue()
        self.assertIn("[writegate][dryrun][interesting] would_deny", out)
        self.assertIn(path, out)

    async def test_enforce_rejects_anonymous_write(self):
        with mock.patch("users.identity_of", return_value=(None, None, "")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1"}, clear=True):
            got = await writeauth.write_gate(_Req("/api/tasks/decompose"), _noop_next)
        self.assertEqual(getattr(got, "status_code", None), 401)

    async def test_enforce_rejects_missing_scope(self):
        with mock.patch("users.identity_of",
                        return_value=({"username": "u", "scopes": "[]"}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch("approvals.ask_reason", return_value=None), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1"}, clear=True):
            got = await writeauth.write_gate(_Req("/api/tasks/decompose"), _noop_next)
        self.assertEqual(getattr(got, "status_code", None), 403)
        body = json.loads(bytes(got.body))
        self.assertIn("required_scope", body)

    async def test_enforce_allows_holder_of_scope(self):
        path = "/api/tasks/decompose"
        needed = authz.scope_for_path("POST", path)
        self.assertIsNotNone(needed)
        with mock.patch("users.identity_of",
                        return_value=({"username": "u",
                                       "scopes": json.dumps([needed])}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch("approvals.ask_reason", return_value=None), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1"}, clear=True):
            got = await writeauth.write_gate(_Req(path), _noop_next)
        self.assertEqual(got, "SENTINEL")


class FailClosedObservability(unittest.IsolatedAsyncioTestCase):
    async def test_critical_error_fail_closed_count_and_health_degraded(self):
        before = writeauth.enforce_error_count()
        stub = _StubLogger()
        secret = "sk-SECRET-LEAK-9f2c"
        with mock.patch("users.identity_of",
                        return_value=({"username": "u",
                                       "scopes": '["hub.ops.write"]'}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch("approvals.ask_reason", return_value=None), \
             mock.patch("authz.enforce_verdict",
                        side_effect=RuntimeError(secret)), \
             mock.patch.object(writeauth, "log", stub), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1"}, clear=True):
            got = await writeauth.write_gate(_Req("/api/system/restart"), _noop_next)
        self.assertEqual(getattr(got, "status_code", None), 503)
        self.assertEqual(writeauth.enforce_error_count(), before + 1)
        # 响应与日志都不含异常正文
        self.assertNotIn(secret, bytes(got.body).decode("utf-8", "replace"))
        self.assertNotIn(secret, repr(stub.calls))
        # 异常计数已暴露到 healthx degraded
        h = healthx.authz_health(
            {"declared": 1, "unscoped": [], "exempt": []},
            writeauth.enforce_error_count())
        self.assertEqual(h["state"], "degraded")
        self.assertIn("enforce", h["reason"])


class CsrfBaseline(unittest.TestCase):
    def test_cookie_attrs_httponly_samesite_lax(self):
        class _U:
            scheme = "https"

        class _R:
            url = _U()

        kw = users.session_cookie_kwargs(_R())
        self.assertTrue(kw["httponly"])
        self.assertEqual(kw["samesite"], "lax")
        self.assertEqual(kw["path"], "/")
        self.assertTrue(kw["secure"])

        _U.scheme = "http"
        self.assertFalse(users.session_cookie_kwargs(_R())["secure"])

    def test_cross_site_write_without_cookie_rejected(self):
        async def run():
            with mock.patch("users.identity_of", return_value=(None, None, "")), \
                 mock.patch("db.is_open", return_value=True), \
                 mock.patch.dict(os.environ, {}, clear=True):
                return await writeauth.write_gate(_Req("/api/tasks/decompose"), _noop_next)
        got = asyncio.run(run())
        self.assertEqual(getattr(got, "status_code", None), 401)


class WsOriginAndHandshake(unittest.TestCase):
    def test_origin_match_rules(self):
        self.assertTrue(term.ws_origin_ok("http://127.0.0.1:3102", "127.0.0.1:3102"))
        self.assertTrue(term.ws_origin_ok("https://fnos.gztxt.asia", "FNOS.gztxt.asia"))
        self.assertTrue(term.ws_origin_ok("", "127.0.0.1:3102"))
        self.assertFalse(term.ws_origin_ok("http://evil.example", "127.0.0.1:3102"))
        self.assertFalse(term.ws_origin_ok("null", "127.0.0.1:3102"))

    def test_handshake_no_session_closes_4401_before_accept(self):
        ws = _Ws({"host": "127.0.0.1:3102"})
        with mock.patch("users.cookie_session_token", return_value=None):
            asyncio.run(term.term_ws(ws, "sid-x"))
        self.assertFalse(ws.accepted)
        self.assertEqual(ws.closed_code, 4401)

    def test_handshake_cross_origin_closes_4403_before_accept(self):
        ws = _Ws({"host": "127.0.0.1:3102", "origin": "http://evil.example"})
        with mock.patch("users.cookie_session_token", return_value="tok"), \
             mock.patch("users.resolve_token",
                        return_value=({"username": "alice"}, None, None)):
            asyncio.run(term.term_ws(ws, "sid-x"))
        self.assertFalse(ws.accepted)
        self.assertEqual(ws.closed_code, 4403)

    def test_handshake_same_origin_missing_session_closes_4404_after_accept(self):
        ws = _Ws({"host": "127.0.0.1:3102", "origin": "http://127.0.0.1:3102"})
        with mock.patch("users.cookie_session_token", return_value="tok"), \
             mock.patch("users.resolve_token",
                        return_value=({"username": "alice"}, None, None)):
            asyncio.run(term.term_ws(ws, "sid-no-such-session-t104"))
        self.assertTrue(ws.accepted)
        self.assertEqual(ws.closed_code, 4404)


class ExpiredCredentialAndDbUnavailable(unittest.TestCase):
    def _with_temp_db(self):
        fd, p = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        old_conn = db._conn
        db.init_db(Path(p))
        return p, old_conn

    def _drop_temp_db(self, p, old_conn):
        try:
            if db._conn is not None:
                db._conn.close()
        finally:
            db._conn = old_conn
            try:
                os.unlink(p)
            except OSError:
                pass

    def test_expired_credential_is_anonymous_but_live_credential_resolves(self):
        p, old_conn = self._with_temp_db()
        try:
            uid = db.execute_insert(
                "INSERT INTO users(username, display, is_admin, created_at, updated_at)"
                " VALUES(?,?,?,?,?)",
                ("u_exp", "u", 0, db._now(), db._now()))
            expired_tok = "expired-tok-t105"
            live_tok = "live-tok-t105"
            db.execute(
                "INSERT INTO user_credentials(user_id, token_hash, name, created_at, expires_at)"
                " VALUES(?,?,?,?,?)",
                (uid, hashlib.sha256(expired_tok.encode()).hexdigest(), "t-exp",
                 db._now(), "2000-01-01T00:00:00+00:00"))
            db.execute(
                "INSERT INTO user_credentials(user_id, token_hash, name, created_at, expires_at)"
                " VALUES(?,?,?,?,?)",
                (uid, hashlib.sha256(live_tok.encode()).hexdigest(), "t-live",
                 db._now(), "2999-01-01T00:00:00+00:00"))
            self.assertEqual(users.resolve_token(expired_tok), (None, None, True))
            row, perms, compat = users.resolve_token(live_tok)
            self.assertFalse(compat)
            self.assertEqual(row["username"], "u_exp")
            self.assertEqual(perms, set())

            # 过期 Cookie 走真实 identity_of → 匿名，写门 401（未开启 enforce 也拒）
            req = _Req("/api/tasks/decompose")
            req.headers = {"cookie": "%s=%s" % (users.SESSION_COOKIE, expired_tok)}
            self.assertEqual(users.identity_of(req), (None, None, "anonymous"))
            with mock.patch.dict(os.environ, {}, clear=True):
                got = asyncio.run(writeauth.write_gate(req, _noop_next))
            self.assertEqual(getattr(got, "status_code", None), 401)
        finally:
            self._drop_temp_db(p, old_conn)

    def test_db_unavailable_pure_decisions_and_gate_503(self):
        self.assertEqual(
            writeauth.decide("POST", "/api/tasks/decompose", False, False)[0], "misconfig")
        self.assertEqual(
            writeauth.decide("GET", "/api/tasks/decompose", False, False)[0], "allow")
        self.assertEqual(
            writeauth.read_verdict("100.64.1.2", "/api/tasks/decompose", False, False)[0],
            "misconfig")
        self.assertEqual(
            writeauth.read_verdict("127.0.0.1", "/api/tasks/decompose", False, False)[0],
            "allow")

        async def run():
            with mock.patch("users.identity_of", return_value=(None, None, "")), \
                 mock.patch("db.is_open", return_value=False), \
                 mock.patch.dict(os.environ, {}, clear=True):
                return await writeauth.write_gate(_Req("/api/tasks/decompose"), _noop_next)
        got = asyncio.run(run())
        self.assertEqual(getattr(got, "status_code", None), 503)
        self.assertIn("用户库不可用", json.loads(bytes(got.body))["detail"])


class PrivilegeEscalationAndAdminGuard(unittest.IsolatedAsyncioTestCase):
    async def test_low_scope_holder_cannot_call_admin_endpoint(self):
        with mock.patch("users.identity_of",
                        return_value=({"username": "u",
                                       "scopes": '["task.create"]'}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1"}, clear=True):
            got = await writeauth.write_gate(_Req("/api/system/restart"), _noop_next)
        self.assertEqual(getattr(got, "status_code", None), 403)
        body = json.loads(bytes(got.body))
        self.assertIn(body.get("required_scope"), ("hub.ops.write", "system.admin"))

    def test_require_admin_rejects_non_admin_and_anonymous(self):
        class _State:
            pass

        req = type("R", (), {})()
        req.state = _State()
        req.state.actor = "user:u"
        req.state.user = {"username": "u", "is_admin": 0}
        with self.assertRaises(users.HTTPException) as cm:
            users._require_admin(req)
        self.assertEqual(cm.exception.status_code, 403)

        req.state.user = None
        with self.assertRaises(users.HTTPException) as cm:
            users._require_admin(req)
        self.assertEqual(cm.exception.status_code, 403)

        admin = {"username": "root", "is_admin": 1}
        req.state.user = admin
        self.assertIs(users._require_admin(req), admin)


class SessionOwnershipBoundary(unittest.TestCase):
    def test_terminal_session_owner_mismatch_closes_4403(self):
        """跨用户/跨会话：别人的终端会话即使已登录也不给连（当前无项目 ACL）。"""
        ws = _Ws({"host": "127.0.0.1:3102", "origin": "http://127.0.0.1:3102"})
        fake_sess = types.SimpleNamespace(alive=True, owner="bob")
        with mock.patch.object(term, "_sessions", {"sid-bob": fake_sess}), \
             mock.patch("users.cookie_session_token", return_value="tok"), \
             mock.patch("users.resolve_token",
                        return_value=({"username": "alice"}, None, None)):
            asyncio.run(term.term_ws(ws, "sid-bob"))
        self.assertTrue(ws.accepted)
        self.assertEqual(ws.closed_code, 4403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
