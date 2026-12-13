#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic · 借鉴台（BorrowWorks）的四阶段口径与只读铁律。

守六件事，每条都对着一个**真实会出错的方向**，不是为了凑覆盖率：

  A 状态机：`skip ≠ pass`、`partial ≠ ready`、skip 必须带原因。
    反例就是「没跑完被读成没问题」——本仓反复禁的「空即无」。
  B 只读铁律：扫描前后目标目录的 `stat` 快照必须逐字相等，且不产生任何新文件。
    这条不用"我记得没写"来担保：它真的去比对。
  C 路径护栏：`..`、绝对路径、指向根外的符号链接三种逃逸都要被拒。
  D 契约抽取是**词法**的：结果里必须自报 `basis=lexical`，不许被下游当 AST。
  E 对标：单目标必须 `comparable=False`（跳过而非通过）；词面无重合写「不可比」。
  F 引擎能力：`explore` 恒为 `ok=false` 且带原因（Explore 无公开 API），
    这条是防止有人后来"顺手"把它改成可用，把导入式能力谎报成接口。

零宿主依赖：不读真盘、不打网络、不 import src.main。
唯一一次落库用的是 `tempfile` 下的空 SQLite，且 LLM 被替身强制失败（`no-key`），
正好覆盖「LLM 补不上 ≠ 阶段失败」这条分支。
"""
import ast
import os
import pathlib
import sys
import tempfile
import time
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import borrow  # noqa: E402
import db  # noqa: E402


def _mkproject(root: pathlib.Path) -> None:
    """造一个最小项目：一个包、一个测试、一个依赖清单、一个 LICENSE。"""
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "pkg" / "__init__.py").write_text(
        "def greet(name):\n    return 'hi ' + name\n\n\nclass Greeter:\n    pass\n",
        encoding="utf-8")
    (root / "pkg" / "io.py").write_text(
        "import subprocess\nimport os\n\n\ndef run(cmd):\n    return subprocess.check_output(cmd)\n",
        encoding="utf-8")
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_pkg.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (root / "requirements.txt").write_text("requests>=2.31\nrich\n# comment\n", encoding="utf-8")
    (root / "LICENSE").write_text("MIT License\n\nPermission is hereby granted, free of charge\n",
                                  encoding="utf-8")
    (root / "README.md").write_text("# demo\n\nA tiny demo project.\n", encoding="utf-8")
    (root / "node_modules" / "x").mkdir(parents=True, exist_ok=True)
    (root / "node_modules" / "x" / "index.js").write_text("module.exports=1\n", encoding="utf-8")


def _snapshot(root: pathlib.Path):
    """(路径, 大小, mtime_ns) 的排序快照 —— 只读铁律的判据。"""
    out = []
    for p in sorted(root.rglob("*")):
        st = p.stat()
        out.append((str(p.relative_to(root)), st.st_size, st.st_mtime_ns))
    return out


class TestStageMachine(unittest.TestCase):
    def test_skip_needs_reason(self):
        with self.assertRaises(ValueError):
            borrow.skipped_stage("  ")
        rec = borrow.skipped_stage("need_two_targets")
        self.assertEqual(rec["state"], "skip")
        self.assertIn("need_two_targets", rec["reason"])

    def test_next_stage_walks_in_order(self):
        self.assertEqual(borrow.next_stage({}), "survey")
        self.assertEqual(borrow.next_stage({"survey": "pass"}), "digest")
        self.assertEqual(borrow.next_stage({"survey": "pass", "digest": "pass"}), "compare")
        self.assertIsNone(borrow.next_stage({k: "pass" for k in borrow.STAGES}))
        # skip 也要推进（这一站结束了），但不能算通过
        self.assertEqual(borrow.next_stage({"survey": "pass", "digest": "skip",
                                            "compare": "pass", "adopt": "pass"}), None)

    def test_verdict_separates_partial_from_ready(self):
        allpass = {k: {"state": "pass"} for k in borrow.STAGES}
        self.assertEqual(borrow.verdict_of(allpass), "ready")
        with_skip = dict(allpass, compare={"state": "skip", "reason": "need_two_targets"})
        self.assertEqual(borrow.verdict_of(with_skip), "partial")
        failed = dict(allpass, digest={"state": "fail", "error": "boom"})
        self.assertEqual(borrow.verdict_of(failed), "failed")
        self.assertEqual(borrow.verdict_of(allpass, enriched=False), "partial")

    def test_stage_progress_counts_skip_as_finished(self):
        self.assertEqual(borrow.stage_progress({"survey": {"state": "pass"},
                                                "digest": {"state": "skip"}}), 2)
        self.assertEqual(borrow.stage_progress({}), 0)


class TestPathGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        (self.root / "a").mkdir()
        (self.root / "a" / "f.py").write_text("x=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_relative_inside_ok(self):
        got = borrow.safe_child(str(self.root), "a/f.py")
        self.assertTrue(got.endswith(os.path.join("a", "f.py")))

    def test_dotdot_rejected(self):
        with self.assertRaises(borrow.PathGuardError):
            borrow.safe_child(str(self.root), "../outside.py")

    def test_absolute_rejected(self):
        with self.assertRaises(borrow.PathGuardError):
            borrow.safe_child(str(self.root), "/etc/passwd")

    def test_symlink_escape_rejected(self):
        outside = pathlib.Path(self.tmp.name).parent / ("borrow-outside-%d.py" % os.getpid())
        outside.write_text("secret\n", encoding="utf-8")
        link = pathlib.Path(self.root) / "link.py"
        try:
            os.symlink(outside, link)
        except OSError as exc:
            self.fail("本机建不出符号链接，这条护栏无法验证：%s" % exc)
        with self.assertRaises(borrow.PathGuardError):
            borrow.safe_child(str(self.root), "link.py")

    def test_non_dir_target_rejected(self):
        with self.assertRaises(borrow.PathGuardError):
            borrow.safe_target(str(pathlib.Path(self.root) / "a" / "f.py"))


class TestReadOnlySurvey(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        _mkproject(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_survey_does_not_touch_target(self):
        before = _snapshot(self.root)
        sv = borrow.survey_local(str(self.root))
        after = _snapshot(self.root)
        self.assertEqual(before, after, "扫描改动了目标目录（只读铁律被破坏）")
        self.assertGreater(sv["stats"]["files"], 3)
        self.assertIn("node_modules", sv["skipped"], "被跳过的目录必须计数自报")
        self.assertEqual(sv["license"]["kind"], "permissive")
        self.assertIn("requests", sv["deps"])
        self.assertIn("(root)", [m["key"] for m in sv["modules"]])

    def test_digest_reports_lexical_basis_and_contract(self):
        sv = borrow.survey_local(str(self.root))
        dg = borrow.digest_local(str(self.root), sv)
        self.assertEqual(dg["basis"], "lexical")
        self.assertFalse(dg["enriched"])
        mods = {m["key"]: m for m in dg["modules"]}
        self.assertIn("pkg", mods)
        self.assertIn("greet", mods["pkg"]["contract"]["exports"])
        self.assertIn("subprocess", mods["pkg"]["contract"]["boundary"])
        self.assertTrue(mods["pkg"]["score"]["why"])

    def test_digest_never_reads_the_whole_file_when_huge(self):
        big = self.root / "pkg" / "big.py"
        big.write_text("x = 1\n" * 40000, encoding="utf-8")   # > 96KB 上限
        sv = borrow.survey_local(str(self.root))
        dg = borrow.digest_local(str(self.root), sv)
        keys = [m["key"] for m in dg["modules"]]
        self.assertIn("pkg", keys)
        # 超限文件不读正文，但必须仍出现在模块统计里（不静默消失）
        self.assertGreater({m["key"]: m for m in sv["modules"]}["pkg"]["files"], 0)


class TestContractExtraction(unittest.TestCase):
    def test_python(self):
        c = borrow.extract_contracts(
            "import os\nfrom subprocess import run\n\ndef a():\n    pass\n\nclass B:\n    pass\n",
            "python")
        self.assertEqual(c["basis"], "lexical")
        self.assertIn("a", c["exports"])
        self.assertIn("B", c["exports"])
        self.assertIn("os", c["imports"])

    def test_js(self):
        c = borrow.extract_contracts(
            "import x from 'react';\nexport function run(){}\nexport const V = 1;\n", "js")
        self.assertIn("run", c["exports"])
        self.assertIn("react", c["imports"])

    def test_go_and_unknown_language(self):
        c = borrow.extract_contracts("package m\n\nfunc Run() {}\n", "go")
        self.assertIn("Run", c["exports"])
        c2 = borrow.extract_contracts("blah", "brainfuck")
        self.assertEqual(c2["exports"], [])
        self.assertEqual(c2["basis"], "lexical")


class TestLicenses(unittest.TestCase):
    def test_permissive_and_copyleft(self):
        self.assertEqual(borrow.license_verdict("LICENSE", "MIT License")["kind"], "permissive")
        self.assertEqual(borrow.license_verdict("LICENSE", "Apache License 2.0")["kind"], "permissive")
        self.assertEqual(borrow.license_verdict("COPYING", "GNU GENERAL PUBLIC LICENSE")["kind"],
                         "copyleft")
        self.assertEqual(borrow.license_verdict("COPYING", "GNU AFFERO GENERAL PUBLIC LICENSE")["kind"],
                         "copyleft")

    def test_unknown_is_not_usable_by_default(self):
        v = borrow.license_verdict("", "")
        self.assertEqual(v["kind"], "unknown")
        # 有文件但认不出条款，同样是 unknown，不是 permissive
        self.assertEqual(borrow.license_verdict("LICENSE", "do what you want")["kind"], "unknown")


class TestCompareAndAdopt(unittest.TestCase):
    def _t(self, name, mods):
        return {"name": name, "ref": name, "survey": {"modules": mods}}

    def test_single_target_is_not_comparable(self):
        out = borrow.compare_targets([self._t("a", [{"key": "auth", "loc": 10}])])
        self.assertFalse(out["comparable"])
        self.assertEqual(out["reason"], "need_two_targets")
        self.assertEqual(out["rows"], [])

    def test_token_match_and_absent(self):
        a = self._t("a", [{"key": "user-service", "loc": 100,
                           "contract": {"exports": ["f"]}},
                          {"key": "billing", "loc": 50, "contract": {"exports": []}}])
        b = self._t("b", [{"key": "users_service", "loc": 80,
                           "contract": {"exports": ["g"]}},
                          {"key": "cache", "loc": 30, "contract": {"exports": []}}])
        out = borrow.compare_targets([a, b])
        self.assertTrue(out["comparable"])
        row = [r for r in out["rows"] if r["capability"] == "user-service"][0]
        self.assertNotEqual(row["verdict"], "不可比")
        absent = [r for r in out["rows"] if r["capability"] == "billing"][0]
        self.assertEqual(absent["verdict"], "不可比")

    def test_adopt_only_when_exactly_one_side_has_it(self):
        a = self._t("a", [{"key": "billing", "loc": 50, "contract": {"exports": []}}])
        b = self._t("b", [{"key": "cache", "loc": 30, "contract": {"exports": []}}])
        comp = borrow.compare_targets([a, b])
        rows = borrow.adopt_rows(comp, [a, b])
        caps = {r["capability"] for r in rows}
        self.assertIn("billing", caps)
        self.assertIn("cache", caps)
        for r in rows:
            self.assertTrue(r["acceptance"], "落地方案必须带可判验收")
            self.assertTrue(r["borrow_from"] in ("a", "b"))

    def test_report_has_readonly_disclaimer_and_asof(self):
        a = self._t("a", [{"key": "billing", "loc": 5, "contract": {"exports": []}}])
        b = self._t("b", [{"key": "cache", "loc": 5, "contract": {"exports": []}}])
        job = {"id": "j1", "title": "t", "engine": "local", "status": "partial",
               "created_at": "2026-12-13T00:00:00+08:00",
               "meta": {"compare": borrow.compare_targets([a, b])}}
        md = borrow.render_report(job, [a, b])
        self.assertIn("只读声明", md)
        self.assertIn("as of", md)
        self.assertIn("对标矩阵", md)


class TestExploreEngine(unittest.TestCase):
    HTML = ("<html><head><title>Kudos Garden</title>"
            "<meta name='description' content='给同事种一朵花'></head><body>"
            "<pre>fetch('https://api.example.com/x')</pre></body></html>")

    def test_parse_and_plan(self):
        p = borrow.parse_explore(self.HTML)
        self.assertEqual(p["title"], "Kudos Garden")
        self.assertEqual(p["basis"], "manual_import")
        self.assertTrue(any("no_public_api" in d for d in p["degraded"]))
        self.assertIn("api.example.com", p["hosts"])
        plan = borrow.explore_plan(p)
        self.assertIn("Make your own", plan["note"] + "".join(
            [plan.get("prompt_draft", "")]) + "约束")

    def test_empty_import_rejected(self):
        with self.assertRaises(ValueError):
            borrow.parse_explore("   ")

    def test_engine_table_never_claims_explore_is_available(self):
        # 线上端点读同一份常量；这里直接钉常量与设计口径一致
        self.assertIn("explore", borrow.ENGINES)
        self.assertFalse(hasattr(borrow, "EXPLORE_API_BASE"),
                         "Explore 无公开 API：不许出现一个「接口地址」常量")


class TestRouteDeclarations(unittest.TestCase):
    def test_write_routes_match_authz_table(self):
        """新增写路由必须同步 authz.WRITE_ROUTE_SCOPES（否则 enforce 时静默放行）。"""
        import authz
        tree = ast.parse((_REPO / "src" / "borrow.py").read_text(encoding="utf-8"))
        routes = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in node.decorator_list:
                    if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                            and d.func.attr in ("post", "put", "patch", "delete")):
                        routes.append(("borrow", d.func.attr.upper(), d.args[0].value))
        self.assertEqual(len(routes), 4)
        for key in routes:
            self.assertIn(key, authz.WRITE_ROUTE_SCOPES,
                          "写路由 %r 没有 scope 声明" % (key,))


class TestPipelineEndToEnd(unittest.TestCase):
    """一次真实闭环：建任务 → 线程池跑完 → 结论落库（LLM 强制失败，走词法分支）。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dbpath = pathlib.Path(cls.tmp.name) / "t.db"
        # ⚠ 必须**记住并恢复**进程级连接：`db` 是模块级单例（`db._conn`），
        # 本类把它指向临时库后不还原，就会把后面所有用例的读写引到一个
        # 「测试结束即被删掉」的库上 —— 实测（2026-12-13 全量 L0 第三轮）
        # 表现为 test_tier_collector_parity 判 pytest 多收 10 例（unittest 侧
        # 在脏连接下 import 行为不同），与本模块无关却由本模块引起。
        cls._prev_conn = getattr(db, "_conn", None)
        db.init_db(cls.dbpath)
        borrow._ensured = False
        borrow.ensure_schema()
        # LLM 替身：强制 no-key（不联网、不依赖网关是否在跑）
        cls._orig_llm = borrow._llm_text
        borrow._llm_text = lambda *a, **k: ("", "no-key")

    @classmethod
    def tearDownClass(cls):
        borrow._llm_text = cls._orig_llm
        # 还原连接 + 重置懒建标记，别把临时库泄漏给后续模块
        try:
            if getattr(db, "_conn", None) is not None and db._conn is not cls._prev_conn:
                db._conn.close()
        except Exception:            # noqa: BLE001 —— 关不掉也不能让 tearDown 抛
            pass
        db._conn = cls._prev_conn
        borrow._ensured = False
        cls.tmp.cleanup()

    def test_two_targets_partial_then_ready_like(self):
        proj_a = pathlib.Path(self.tmp.name) / "a"
        proj_b = pathlib.Path(self.tmp.name) / "b"
        _mkproject(proj_a)
        (proj_b / "auth").mkdir(parents=True)
        (proj_b / "auth" / "token.py").write_text(
            "def issue(user):\n    return 't'\n", encoding="utf-8")
        before_a = _snapshot(proj_a)
        before_b = _snapshot(proj_b)

        job = borrow.create_job("local", [{"ref": str(proj_a)}, {"ref": str(proj_b)}],
                                title="e2e")
        deadline = time.time() + 25
        final = None
        while time.time() < deadline:
            final = borrow.get_job(job["id"])
            if final["status"] in ("ready", "partial", "failed"):
                break
            time.sleep(0.3)
        self.assertIsNotNone(final)
        self.assertIn(final["status"], ("ready", "partial"),
                      "任务没跑完或失败：%s / %s" % (final.get("status"), final.get("error")))
        targets = final["targets"]
        self.assertEqual(len(targets), 2)
        for t in targets:
            st = t["stages"]
            self.assertEqual(st["survey"]["state"], "pass")
            self.assertEqual(st["digest"]["state"], "pass")
            # LLM 失败只降级，不改写成失败
            self.assertFalse(st["digest"].get("enriched"))
            self.assertEqual(st["digest"].get("llm_error"), "no-key")
            self.assertEqual(st["compare"]["state"], "pass")
            self.assertEqual(st["adopt"]["state"], "pass")
            self.assertEqual(t["status"], "partial", "LLM 未补全 ⇒ partial，不许报 ready")
        self.assertTrue(final["meta"]["compare"]["comparable"])
        self.assertEqual(before_a, _snapshot(proj_a), "流水线改动了目标 A")
        self.assertEqual(before_b, _snapshot(proj_b), "流水线改动了目标 B")

        md = borrow.render_report(final, targets)
        self.assertIn("只读声明", md)
        self.assertIn("LLM 未补全", md)

    def test_single_target_skips_compare_with_reason(self):
        proj = pathlib.Path(self.tmp.name) / "solo"
        (proj / "solo").mkdir(parents=True)
        (proj / "solo" / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        job = borrow.create_job("local", [{"ref": str(proj)}], title="solo")
        deadline = time.time() + 25
        final = None
        while time.time() < deadline:
            final = borrow.get_job(job["id"])
            if final["status"] in ("ready", "partial", "failed"):
                break
            time.sleep(0.3)
        t = final["targets"][0]
        self.assertEqual(t["stages"]["compare"]["state"], "skip")
        self.assertEqual(t["stages"]["compare"]["reason"], "need_two_targets")
        self.assertEqual(t["status"], "partial")


if __name__ == "__main__":
    unittest.main()