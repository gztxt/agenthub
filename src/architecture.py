#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T7-01 分层架构登记 + 依赖方向静态闸门（stdlib-only，只读 AST，不执行目标模块）。

四层与允许的依赖方向（外 → 内）：

    api             HTTP 边界（router / 端点 / 契约）  → 可依赖 adapters / domain / infrastructure
    adapters        外部系统适配（LLM / CLI / 网关）    → 可依赖 domain / infrastructure
    domain          纯规则与判定（无 IO / 无框架依赖）  → 只依赖 stdlib 与 domain 自身
    infrastructure  基础设施（SQLite / 文件 / 子进程）  → 可依赖 domain

尚未迁移的 `src/*.py` 顶层模块记为 `legacy`（只登记、不新增跨层禁令）；迁移按
「一次一个叶子模块 + 旧路径 re-export shim」推进（示例：`src/healthx.py` →
`src/domain/healthx.py`，旧路径只做 `from domain.healthx import *`）。

`check_layers(root)`：对 `src/api`、`src/adapters`、`src/domain`、`src/infrastructure`
下每个 `.py` 的 import 做静态检查，返回 `{ok, checked, layers, violations}`。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

LAYERS = ("api", "adapters", "domain", "infrastructure")
LEGACY = "legacy"

PACKAGE_DIRS = {
    "api": "src/api",
    "adapters": "src/adapters",
    "domain": "src/domain",
    "infrastructure": "src/infrastructure",
}

#: 每层允许依赖的层（含自身）。
ALLOWED_LAYER_DEPS = {
    "api": frozenset({"api", "adapters", "domain", "infrastructure"}),
    "adapters": frozenset({"adapters", "domain", "infrastructure"}),
    "domain": frozenset({"domain"}),
    "infrastructure": frozenset({"infrastructure", "domain"}),
}

#: 允许在 domain 里出现的「非 stdlib」根模块名：只有 domain 自身。
_DOMAIN_INTERNAL = frozenset({"domain"})
_STDLIB = frozenset(getattr(sys, "stdlib_module_names", ())) | {"__future__"}


def top_level_imports(path) -> List[str]:
    """返回模块里所有**绝对** import 的根模块名（相对 import 忽略；语法错误返回 []）。"""
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=str(path))
    except Exception:  # noqa: BLE001
        return []
    roots: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name:
                    roots.append(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue
            if node.module:
                roots.append(node.module.split(".")[0])
    return roots


def layer_of(path, root=None) -> str:
    """按路径归类：四个分层包之一 / src 顶层 legacy / external。"""
    base = Path(root) if root else Path(__file__).resolve().parent.parent
    p = Path(path).resolve()
    try:
        rel = p.relative_to((base / "src").resolve())
    except Exception:  # noqa: BLE001
        return "external"
    if len(rel.parts) >= 2 and rel.parts[0] in LAYERS:
        return rel.parts[0]
    if len(rel.parts) == 1:
        return LEGACY
    return "external"


def _violation(layer: str, imp: str) -> Optional[str]:
    if layer == "domain":
        if imp in _STDLIB or imp in _DOMAIN_INTERNAL:
            return None
        return "domain 只允许 stdlib 与 domain 自身，不得依赖 %r" % imp
    if imp in LAYERS and imp not in ALLOWED_LAYER_DEPS[layer]:
        return "%s 不得依赖 %s 层" % (layer, imp)
    return None


def check_layers(root=None) -> Dict[str, Any]:
    """静态检查四个分层包的依赖方向；返回 violations 列表（空 = 合规）。"""
    base = Path(root) if root else Path(__file__).resolve().parent.parent
    violations: List[Dict[str, str]] = []
    checked = 0
    for layer, rel in PACKAGE_DIRS.items():
        pkg = base / rel
        if not pkg.is_dir():
            continue
        for py in sorted(pkg.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            checked += 1
            for imp in top_level_imports(py):
                why = _violation(layer, imp)
                if why:
                    violations.append({
                        "file": str(py.relative_to(base)).replace("\\", "/"),
                        "layer": layer, "import": imp, "why": why,
                    })
    return {"ok": not violations, "checked": checked,
            "layers": list(LAYERS), "violations": violations}
