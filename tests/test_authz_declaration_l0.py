"""T-04 L0：漏声明自检（authz.declaration_gaps）+ 健康三态（healthx.authz_health）

+ enforce 判定异常可观测（writeauth.enforce_error_count / authz_enforce_error 审计）。

L0 口径：不 import src.main、不起服务、不打网络。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import authz  # noqa: E402
import healthx  # noqa: E402
import writeauth  # noqa: E402


class DeclarationGaps(unittest.TestCase):
    def test_declared_write_route_counted(self):
        g = authz.declaration_gaps([("POST", "/api/actions")])
        self.assertEqual(g, {"declared": 1, "unscoped": [], "exempt": []})

    def test_declared_templated_and_concrete_paths(self):
        g = authz.declaration_gaps([
            ("PUT", "/api/memory/l1/{mid}"),
            ("PUT", "/api/memory/l1/42"),
            ("post", "/api/actions"),  # 方法大小写不敏感
        ])
        self.assertEqual(g["declared"], 3)
        self.assertEqual(g["unscoped"], [])

    def test_unscoped_write_route_listed(self):
        g = authz.declaration_gaps([("POST", "/api/no-such-endpoint")])
        self.assertEqual(g["declared"], 0)
        self.assertEqual(g["unscoped"], ["/api/no-such-endpoint"])
        self.assertEqual(g["exempt"], [])

    def test_exempt_routes_listed_not_declared(self):
        g = authz.declaration_gaps([
            ("POST", "/api/users/login"),            # EXEMPT_WRITE_ROUTES 精确项
            ("POST", "/telemetry/events/hook1"),     # 模板项的具体值
        ])
        self.assertEqual(g["exempt"], ["/api/users/login", "/telemetry/events/hook1"])
        self.assertEqual(g["unscoped"], [])
        self.assertEqual(g["declared"], 0)

    def test_get_never_counted(self):
        g = authz.declaration_gaps([
            ("GET", "/api/no-such-endpoint"),   # 未声明但非写方法：不计入
            ("GET", "/api/actions"),            # 已声明的路径换 GET：也不计入
            ("HEAD", "/api/users/login"),
        ])
        self.assertEqual(g, {"declared": 0, "unscoped": [], "exempt": []})

    def test_mixed_and_malformed_entries(self):
        g = authz.declaration_gaps([
            ("POST", "/api/actions"),
            ("DELETE", "/api/nope"),
            ("DELETE", "/api/nope"),   # 重复路径去重（保序）
            ("POST",),                 # 畸形：跳过不抛
            "x",                       # 畸形：跳过不抛
            (None, "/api/actions"),    # 畸形：跳过不抛
        ])
        self.assertEqual(g["declared"], 1)
        self.assertEqual(g["unscoped"], ["/api/nope"])

    def test_none_routes_is_empty_not_crash(self):
        self.assertEqual(authz.declaration_gaps(None),
                         {"declared": 0, "unscoped": [], "exempt": []})


class AuthzHealth(unittest.TestCase):
    OK_GAPS = {"declared": 3, "unscoped": [], "exempt": ["/api/users/login"]}

    def test_ok_when_both_zero(self):
        h = healthx.authz_health(self.OK_GAPS, 0)
        self.assertEqual(h, {"state": "ok", "unscoped": 0,
                             "enforce_errors": 0, "reason": None})

    def test_degraded_on_unscoped(self):
        h = healthx.authz_health(
            {"declared": 0, "unscoped": ["/api/nope"], "exempt": []}, 0)
        self.assertEqual(h["state"], "degraded")
        self.assertEqual(h["unscoped"], 1)
        self.assertEqual(h["enforce_errors"], 0)
        self.assertIn("未声明", h["reason"])

    def test_degraded_on_enforce_errors(self):
        h = healthx.authz_health(self.OK_GAPS, 2)
        self.assertEqual(h["state"], "degraded")
        self.assertEqual(h["enforce_errors"], 2)
        self.assertIn("enforce", h["reason"])

    def test_insufficient_when_gaps_missing(self):
        for gaps in (None, {}, ["not-a-dict"]):
            h = healthx.authz_health(gaps, 0)
            self.assertEqual(h["state"], "insufficient", gaps)
            self.assertIsNotNone(h["reason"])

    def test_insufficient_when_err_count_unjudgeable(self):
        h = healthx.authz_health(self.OK_GAPS, None)
        self.assertEqual(h["state"], "insufficient")


class _StubLogger:
    """记录 warning 调用；真实 logging.Logger 的 extra 语义由 logjson 层负责。"""

    def __init__(self):
        self.calls = []

    def warning(self, msg, *args, **kwargs):
        self.calls.append((msg, args, kwargs))


class _Req:
    method = "POST"

    class url:
        path = "/api/system/restart"

    class headers:
        raw = []

    class client:
        host = "100.64.1.2"

    class state:
        pass

    def __init__(self, path=None):
        if path is not None:
            self.url = type("U", (), {"path": path})()


class EnforceErrorObservability(unittest.IsolatedAsyncioTestCase):
    async def test_enforce_exception_noncritical_still_allows_and_counts(self):
        sentinel = object()

        async def nxt(_r):
            return sentinel

        stub = _StubLogger()
        before = writeauth.enforce_error_count()
        with mock.patch("users.identity_of",
                        return_value=({"username": "u", "scopes": "[]"}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch("approvals.ask_reason", return_value=None), \
             mock.patch("authz.enforce_verdict",
                        side_effect=RuntimeError("boom-secret-body")), \
             mock.patch.object(writeauth, "log", stub), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1"}, clear=True):
            got = await writeauth.write_gate(_Req("/api/tasks/decompose"), nxt)

        # 非关键端点：fail-open 语义不变
        self.assertIs(got, sentinel)
        self.assertEqual(writeauth.enforce_error_count(), before + 1)
        self.assertEqual(len(stub.calls), 1)
        msg, _args, kwargs = stub.calls[0]
        self.assertEqual(msg, "authz_enforce_error")
        extra = kwargs.get("extra") or {}
        self.assertEqual(extra.get("event"), "authz_enforce_error")
        self.assertEqual(extra.get("method"), "POST")
        self.assertEqual(extra.get("path"), "/api/tasks/decompose")
        self.assertEqual(extra.get("actor"), "user:u")
        self.assertEqual(extra.get("exc_type"), "RuntimeError")
        self.assertIs(extra.get("fail_closed"), False)
        self.assertNotIn("boom-secret-body", repr(stub.calls))

    async def test_enforce_exception_critical_endpoint_fail_closed(self):
        sentinel = object()

        async def nxt(_r):
            return sentinel

        stub = _StubLogger()
        before = writeauth.enforce_error_count()
        with mock.patch("users.identity_of",
                        return_value=({"username": "u", "scopes": '["hub.ops.write"]'}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch("approvals.ask_reason", return_value=None), \
             mock.patch("authz.enforce_verdict",
                        side_effect=RuntimeError("boom-secret-body")), \
             mock.patch.object(writeauth, "log", stub), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1"}, clear=True):
            got = await writeauth.write_gate(_Req("/api/system/restart"), nxt)

        self.assertIsNot(got, sentinel)
        self.assertEqual(getattr(got, "status_code", None), 503)
        self.assertEqual(writeauth.enforce_error_count(), before + 1)
        extra = stub.calls[0][2].get("extra") or {}
        self.assertIs(extra.get("fail_closed"), True)
        self.assertEqual(extra.get("exc_type"), "RuntimeError")
        self.assertNotIn("boom-secret-body", repr(stub.calls))

    async def test_enforce_exception_critical_rollback_switch_fail_open(self):
        sentinel = object()

        async def nxt(_r):
            return sentinel

        stub = _StubLogger()
        before = writeauth.enforce_error_count()
        with mock.patch("users.identity_of",
                        return_value=({"username": "u", "scopes": "[]"}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch("approvals.ask_reason", return_value=None), \
             mock.patch("authz.enforce_verdict",
                        side_effect=RuntimeError("boom-secret-body")), \
             mock.patch.object(writeauth, "log", stub), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1",
                                          "HUB_AUTHZ_FAILCLOSED": "0"}, clear=True):
            got = await writeauth.write_gate(_Req("/api/system/restart"), nxt)

        self.assertIs(got, sentinel)
        self.assertEqual(writeauth.enforce_error_count(), before + 1)
        extra = stub.calls[0][2].get("extra") or {}
        self.assertIs(extra.get("fail_closed"), False)

    async def test_no_error_no_count_no_audit(self):
        sentinel = object()

        async def nxt(_r):
            return sentinel

        stub = _StubLogger()
        before = writeauth.enforce_error_count()
        with mock.patch("users.identity_of",
                        return_value=({"username": "u", "scopes": '["hub.ops.write"]'}, None, "cookie")), \
             mock.patch("db.is_open", return_value=True), \
             mock.patch("approvals.ask_reason", return_value=None), \
             mock.patch.object(writeauth, "log", stub), \
             mock.patch.dict(os.environ, {"HUB_AUTHZ_ENFORCE": "1"}, clear=True):
            got = await writeauth.write_gate(_Req(), nxt)
        self.assertIs(got, sentinel)
        self.assertEqual(writeauth.enforce_error_count(), before)
        self.assertEqual(stub.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
