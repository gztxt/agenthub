"""T1-02 · 细粒度 scope 声明表与正/反向判定（L0，hermetic）。

覆盖：
  · LEGACY / FINE / SCOPES 组成、互不相交
  · 写表 146 条键与 WRITE_ROUTE_SCOPES 一一对应；读表 151 条且全为 GET
  · 每个细粒度 scope 至少被一条写路由或读路由用到，且能取到具体路径
  · 每个细粒度 scope 的正向放行 / 反向拒绝
  · 粗粒度回退仍生效
  · 带 APIRouter(prefix=...) 的模块按运行时完整路径可反查
  · read_enforce_verdict 仅预览：不接 writeauth，非 GET 不归它管
"""
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import authz  # noqa: E402

EXPECTED_FINE = {
    "project.read", "project.write",
    "task.create", "task.execute", "task.approve",
    "terminal.create", "terminal.control",
    "process.inspect", "process.kill",
    "memory.read", "memory.write", "memory.promote",
    "knowledge.read", "knowledge.write",
    "skill.read", "skill.install",
    "mcp.read", "mcp.write", "mcp.execute",
    "github.read", "github.write",
    "system.admin",
}


def _concrete(path: str) -> str:
    """把模板路径里的 {x} 换成具体值，模拟 request.url.path。"""
    out, i = path, 0
    while "{" in out:
        a = out.index("{")
        b = out.index("}", a)
        out = out[:a] + f"arg{i}" + out[b + 1:]
        i += 1
    return out


def _write_samples():
    """每个细粒度 scope → 一条写路由的 (method, 运行时完整路径)。"""
    out = {}
    for (mod, method, path), sc in sorted(authz.WRITE_ROUTE_FINE_SCOPES.items()):
        out.setdefault(sc, (method, authz.runtime_path(mod, _concrete(path))))
    return out


def _read_samples():
    """每个细粒度 scope → 一条读路由的运行时完整路径。"""
    out = {}
    for (mod, _method, path), sc in sorted(authz.READ_ROUTE_SCOPES.items()):
        out.setdefault(sc, authz.runtime_path(mod, _concrete(path)))
    return out


class FineScopeTable(unittest.TestCase):
    def test_scope_sets(self):
        self.assertEqual(len(authz.LEGACY_SCOPES), 9)
        self.assertEqual(authz.FINE_SCOPES, frozenset(EXPECTED_FINE))
        self.assertEqual(authz.SCOPES, authz.LEGACY_SCOPES | authz.FINE_SCOPES)
        self.assertFalse(authz.LEGACY_SCOPES & authz.FINE_SCOPES)

    def test_templates_use_known_scopes(self):
        for name, scopes in authz.SCOPE_TEMPLATES.items():
            bad = set(scopes) - authz.SCOPES
            self.assertEqual(bad, set(), f"模板 {name} 出现未知 scope：{bad}")
        self.assertEqual(authz.SCOPE_TEMPLATES["read-only"], frozenset())

    def test_write_fine_table_matches_coarse_keys(self):
        self.assertEqual(set(authz.WRITE_ROUTE_FINE_SCOPES),
                         set(authz.WRITE_ROUTE_SCOPES))
        bad = {k: v for k, v in authz.WRITE_ROUTE_FINE_SCOPES.items()
               if v not in authz.FINE_SCOPES}
        self.assertEqual(bad, {}, f"写表出现未知细粒度 scope：{bad}")
        self.assertEqual(len(authz.FINE_SCOPE_BY_PATH), len(authz.WRITE_ROUTE_FINE_SCOPES))

    def test_read_table_get_only_and_known(self):
        # 2026-12-21：151 → 153（Token 监控只读桥 /api/tokenmon/health + summary）
        self.assertEqual(len(authz.READ_ROUTE_SCOPES), 153)
        bad = [(k, v) for k, v in authz.READ_ROUTE_SCOPES.items()
               if k[1] != "GET" or v not in authz.FINE_SCOPES]
        self.assertEqual(bad, [], f"读表非法条目：{bad}")
        self.assertEqual(len(authz.READ_SCOPE_BY_PATH), len(authz.READ_ROUTE_SCOPES))
        self.assertEqual(len(authz._READ_PATH_PATTERNS), len(authz.READ_SCOPE_BY_PATH))
        self.assertGreaterEqual(
            sum(1 for (_, p) in authz.READ_SCOPE_BY_PATH if "{" in p), 1)

    def test_every_fine_scope_is_used(self):
        used = set(authz.WRITE_ROUTE_FINE_SCOPES.values()) | set(authz.READ_ROUTE_SCOPES.values())
        self.assertEqual(sorted(authz.FINE_SCOPES - used), [],
                         "有细粒度 scope 声明了却没有任何路由用到")


class FineScopeVerdicts(unittest.TestCase):
    def test_every_fine_scope_positive_negative(self):
        w = _write_samples()
        r = _read_samples()
        for sc in sorted(authz.FINE_SCOPES):
            if sc in w:
                method, path = w[sc]
                with self.subTest(scope=sc, route=(method, path)):
                    self.assertEqual(authz.fine_scope_for_path(method, path), sc)
                    # 正向：只持细粒度该 scope 即放行
                    ok, tag, _need, _why = authz.enforce_verdict(method, path, [sc], True)
                    self.assertTrue(ok, f"{sc} 正向未放行")
                    self.assertEqual(tag, "would_allow")
                    # 反向：空 scope 拒绝
                    ok2, tag2, _n, _w = authz.enforce_verdict(method, path, [], True)
                    self.assertFalse(ok2, f"{sc} 反向未拒绝")
                    self.assertEqual(tag2, "deny")
                    # 反向：持别的细粒度 scope 仍拒绝
                    other = next(iter(authz.FINE_SCOPES - {sc}))
                    ok3, _t, _n, _w = authz.enforce_verdict(
                        method, path, [other], True)
                    self.assertFalse(ok3, f"{sc} 持无关 scope {other} 竟放行")
            else:
                path = r[sc]
                with self.subTest(scope=sc, read_path=path):
                    self.assertEqual(authz.read_scope_for_path("GET", path), sc)
                    ok, tag, _need, _why = authz.read_enforce_verdict(
                        "GET", path, [sc], True)
                    self.assertTrue(ok, f"{sc} 读正向未放行")
                    self.assertEqual(tag, "read_allow")
                    ok2, tag2, _n, _w = authz.read_enforce_verdict(
                        "GET", path, [], True)
                    self.assertFalse(ok2, f"{sc} 读反向未拒绝")
                    self.assertEqual(tag2, "read_deny")
                    other = next(iter(authz.FINE_SCOPES - {sc}))
                    ok3, _t, _n, _w = authz.read_enforce_verdict(
                        "GET", path, [other], True)
                    self.assertFalse(ok3, f"{sc} 读持无关 scope 竟放行")

    def test_coarse_fallback_still_allows(self):
        for (mod, method, path), coarse in sorted(authz.WRITE_ROUTE_SCOPES.items()):
            concrete = authz.runtime_path(mod, _concrete(path))
            ok, tag, _need, _why = authz.enforce_verdict(
                method, concrete, [coarse], True)
            self.assertTrue(ok, f"粗粒度回退失效：{method} {concrete} {coarse}")
            self.assertEqual(tag, "would_allow")

    def test_dryrun_uses_fine_as_alternative(self):
        for sc, (method, path) in _write_samples().items():
            tag, _need, _why = authz.dryrun_verdict(method, path, [sc])
            self.assertEqual(tag, "would_allow", f"干跑未认细粒度 {sc}")
            tag2, _n, _w = authz.dryrun_verdict(method, path, [])
            self.assertEqual(tag2, "would_deny", f"干跑空 scope 未判拒绝 {sc}")

    def test_disabled_and_null_semantics(self):
        method, path = _write_samples()["memory.write"]
        self.assertEqual(authz.enforce_verdict(method, path, [], False)[:2],
                         (True, "disabled"))
        self.assertEqual(authz.enforce_verdict(method, path, None, True)[:2],
                         (False, "deny_no_token"))
        self.assertEqual(authz.enforce_verdict("GET", "/health", None, True)[:2],
                         (True, "read"))

    def test_read_enforce_is_preview_only(self):
        path = _read_samples()["project.read"]
        self.assertEqual(authz.read_enforce_verdict("GET", path, [], False)[:2],
                         (True, "read_disabled"))
        self.assertEqual(authz.read_enforce_verdict("GET", path, None, True)[:2],
                         (True, "read_legacy"))
        self.assertEqual(authz.read_enforce_verdict("POST", path, [], True)[:2],
                         (True, "not_read"))
        self.assertEqual(authz.read_enforce_verdict("GET", "/api/no-such-read", [], True)[:2],
                         (True, "read_unscoped"))
        # 读面不接 writeauth：enforce_verdict 对 GET 恒 read 放行
        self.assertEqual(authz.enforce_verdict("GET", path, [], True)[:2],
                         (True, "read"))


class PrefixedRuntimePaths(unittest.TestCase):
    def test_declared_prefixes_are_rendered(self):
        self.assertEqual(authz.runtime_path("skill", "/invoke"), "/api/skill/invoke")
        self.assertEqual(authz.runtime_path("kb", "/status"), "/api/kb/status")
        self.assertEqual(authz.runtime_path("cloudcli", "/start"), "/api/cloudcli/start")
        self.assertEqual(authz.runtime_path("memory", "/api/memory/l3"),
                         "/api/memory/l3")

    def test_prefixed_full_paths_resolve(self):
        for (mod, method, path), coarse in authz.WRITE_ROUTE_SCOPES.items():
            if mod not in authz.MODULE_ROUTE_PREFIXES:
                continue
            concrete = authz.runtime_path(mod, _concrete(path))
            self.assertEqual(authz.scope_for_path(method, concrete), coarse,
                             f"带前缀路径粗粒度反查失败：{method} {concrete}")
            self.assertEqual(authz.fine_scope_for_path(method, concrete),
                             authz.WRITE_ROUTE_FINE_SCOPES[(mod, method, path)])
        for (mod, _method, path), sc in authz.READ_ROUTE_SCOPES.items():
            if mod not in authz.MODULE_ROUTE_PREFIXES:
                continue
            concrete = authz.runtime_path(mod, _concrete(path))
            self.assertEqual(authz.read_scope_for_path("GET", concrete), sc,
                             f"带前缀读路径反查失败：GET {concrete}")

    def test_side_effect_prefixed(self):
        self.assertTrue(authz.is_side_effect_path("POST", "/api/cloudcli/start"))
        self.assertFalse(authz.is_side_effect_path("POST", "/api/cloudcli/status"))

    def test_templated_runtime_paths_resolve(self):
        templated = [(mod, m, p) for (mod, m, p) in authz.WRITE_ROUTE_SCOPES if "{" in p]
        self.assertGreater(len(templated), 0)
        for mod, m, p in templated:
            concrete = authz.runtime_path(mod, _concrete(p))
            self.assertEqual(authz.scope_for_path(m, concrete),
                             authz.WRITE_ROUTE_SCOPES[(mod, m, p)])
            self.assertEqual(authz.fine_scope_for_path(m, concrete),
                             authz.WRITE_ROUTE_FINE_SCOPES[(mod, m, p)])


if __name__ == "__main__":
    unittest.main()
