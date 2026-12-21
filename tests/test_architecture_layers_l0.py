#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T7-01 分层架构（api / adapters / domain / infrastructure）与依赖方向闸门。

验收口径：领域模块结构落地 + 增量迁移保留兼容入口 + 依赖方向可静态检查。

守的不变量：
1. 四个分层包存在（adapters 既有；api / domain / infrastructure 新建带纪律 docstring 的 __init__）；
2. 示例迁移 `src/healthx.py → src/domain/healthx.py`：旧路径是 re-export shim，
   `healthx.authz_health is domain.healthx.authz_health`（同一对象，不是复制实现）；
3. `architecture.check_layers()` 对真实仓库返回 ok=True / violations=[]；
4. 自造样本先验工具：domain 引 fastapi/db、adapters 引 api、infrastructure 引 adapters 都被判违规；
   stdlib / 相对 import 不误报；`layer_of` 分类正确；
5. 文档 docs/architecture/LAYERS.md 写明四层、依赖方向与增量迁移规则。

零宿主依赖：纯 AST / 内存对象、tmp 目录、不起服务、不 import src.main。**不允许 SKIP**。
"""
import pathlib
import shutil
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

import architecture     # noqa: E402
import domain.healthx as dhealthx  # noqa: E402
import healthx          # noqa: E402


class _LayersCase(unittest.TestCase):
    def test_layer_packages_exist(self):
        for rel in ("src/domain/__init__.py", "src/api/__init__.py",
                    "src/infrastructure/__init__.py"):
            self.assertTrue((_REPO / rel).is_file(), "缺 %s" % rel)
        self.assertTrue((_REPO / "src/adapters").is_dir())
        self.assertEqual(tuple(architecture.LAYERS),
                         ("api", "adapters", "domain", "infrastructure"))

    def test_healthx_moved_and_shim_keeps_identity(self):
        impl = _REPO / "src" / "domain" / "healthx.py"
        shim = (_REPO / "src" / "healthx.py").read_text(encoding="utf-8")
        self.assertTrue(impl.is_file())
        self.assertIn("def authz_health", impl.read_text(encoding="utf-8"))
        self.assertIn("from domain.healthx import *", shim)
        self.assertNotIn("def authz_health", shim, "旧路径不得再留实现（只做 re-export shim）")
        for name in ("authz_health", "profiles_last_check", "judge_health"):
            self.assertIs(getattr(healthx, name), getattr(dhealthx, name),
                          "%s 经旧路径与新路径必须是同一对象" % name)
        self.assertEqual(healthx.STALE_ROUNDS, dhealthx.STALE_ROUNDS)
        self.assertEqual(healthx.STALE_ROUNDS, 3)

    def test_real_repo_passes_layer_gate(self):
        res = architecture.check_layers()
        self.assertTrue(res["ok"], "分层依赖违规：%r" % (res["violations"],))
        self.assertEqual(res["violations"], [])
        self.assertGreaterEqual(res["checked"], 2, "至少检查到 domain/healthx.py 与 architecture 之外的包文件")

    def test_domain_layer_is_stdlib_only(self):
        domain_dir = _REPO / "src" / "domain"
        files = sorted(p for p in domain_dir.rglob("*.py") if "__pycache__" not in p.parts)
        self.assertGreaterEqual(len(files), 2)
        stdlib = set(sys.stdlib_module_names) | {"__future__"}
        for p in files:
            for imp in architecture.top_level_imports(p):
                self.assertIn(imp, stdlib | {"domain"},
                              "%s 在 domain 包内引入了非 stdlib 依赖 %r" % (p.name, imp))

    def test_check_layers_detects_violations_on_samples(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0lay-"))
        try:
            (tmp / "src" / "domain").mkdir(parents=True)
            (tmp / "src" / "api").mkdir(parents=True)
            (tmp / "src" / "adapters").mkdir(parents=True)
            (tmp / "src" / "infrastructure").mkdir(parents=True)
            (tmp / "src" / "domain" / "good.py").write_text(
                "import json\nfrom pathlib import Path\nfrom . import helper\n", encoding="utf-8")
            (tmp / "src" / "domain" / "bad.py").write_text(
                "import fastapi\nimport db\n", encoding="utf-8")
            (tmp / "src" / "api" / "r.py").write_text(
                "import fastapi\nfrom adapters import base\nfrom domain import good\n", encoding="utf-8")
            (tmp / "src" / "adapters" / "a.py").write_text(
                "from api import r\nimport domain.good\n", encoding="utf-8")
            (tmp / "src" / "infrastructure" / "i.py").write_text(
                "import adapters\nimport domain.good\nimport sqlite3\n", encoding="utf-8")
            (tmp / "src" / "legacy_mod.py").write_text("import anything_goes\n", encoding="utf-8")
            res = architecture.check_layers(tmp)
            self.assertFalse(res["ok"])
            got = sorted((v["file"], v["import"]) for v in res["violations"])
            self.assertEqual(got, [
                ("src/adapters/a.py", "api"),
                ("src/domain/bad.py", "db"),
                ("src/domain/bad.py", "fastapi"),
                ("src/infrastructure/i.py", "adapters"),
            ])
            self.assertTrue(all(v["why"] for v in res["violations"]))
            self.assertEqual(res["checked"], 5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_layer_of_classification(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0lay2-"))
        try:
            self.assertEqual(architecture.layer_of(tmp / "src" / "domain" / "x.py", tmp), "domain")
            self.assertEqual(architecture.layer_of(tmp / "src" / "adapters" / "x.py", tmp), "adapters")
            self.assertEqual(architecture.layer_of(tmp / "src" / "api" / "x.py", tmp), "api")
            self.assertEqual(architecture.layer_of(tmp / "src" / "infrastructure" / "x.py", tmp),
                             "infrastructure")
            self.assertEqual(architecture.layer_of(tmp / "src" / "db.py", tmp), "legacy")
            self.assertEqual(architecture.layer_of(tmp / "elsewhere" / "x.py", tmp), "external")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_architecture_module_is_stdlib_only(self):
        stdlib = set(sys.stdlib_module_names) | {"__future__"}
        for imp in architecture.top_level_imports(architecture.__file__):
            self.assertIn(imp, stdlib, "architecture.py 自身必须是 stdlib-only，发现 %r" % imp)

    def test_layers_doc_exists_and_describes_contract(self):
        doc = (_REPO / "docs" / "architecture" / "LAYERS.md").read_text(encoding="utf-8")
        for kw in ("api", "adapters", "domain", "infrastructure", "legacy",
                   "增量迁移", "shim", "src/healthx.py", "src/domain/healthx.py"):
            self.assertIn(kw, doc, "LAYERS.md 缺关键词 %r" % kw)


if __name__ == "__main__":
    unittest.main()
