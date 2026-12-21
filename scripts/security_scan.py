#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T7-04 安全静态扫描（stdlib-only，只读）：高危凭据模式 + Python 危险调用。

扫描根（默认）：src scripts static/hub templates（跳过 .bak* / __pycache__ / 二进制 / 本文件自身）。

两类判据：
  1) 凭据模式：与 `scripts/prepush.sh` ① 同一组（GitHub PAT / GitHub fine-grained /
     Slack / AWS AKIA / sk-* / 私钥头）。模式用方括号写法，扫描器自身不会自匹配。
  2) Python AST 危险调用：`eval()` / `exec()` / `os.system()` /
     `subprocess.*(shell=True)` / `pickle.loads()`。

输出：`[security_scan] scanned=N findings=M`，发现项只列 `文件:行:规则`（**不回显凭据值**）。
退出码：0 无发现；1 有发现；2 扫描根不存在（防空转）。
"""
import argparse
import ast
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_ROOTS = ("src", "scripts", "static/hub", "templates")
TEXT_SUFFIXES = {".py", ".js", ".html", ".htm", ".css", ".sh", ".yml", ".yaml",
                 ".json", ".txt", ".md", ".toml", ".cfg", ".ini"}

SECRET_RE = re.compile(
    r"[g]hp_[0-9A-Za-z]{36}"
    r"|[g]ithub_pat_[0-9A-Za-z_]{20,}"
    r"|[x]ox[baprs]-[0-9A-Za-z-]{10,}"
    r"|[A]KIA[0-9A-Z]{16}"
    r"|(?:^|[^0-9A-Za-z_-])[s]k-[0-9A-Za-z._-]{20,}"
    r"|[P]RIVATE KEY"
    r"|BEGIN ([R]SA|[E]C|[O]PENSSH) [P]RIVATE KEY"
)
_SUBPROC = {"run", "call", "check_call", "check_output", "Popen"}


def _iter_files(root, self_path):
    base = Path(root)
    if base.is_file():
        cand = [base]
    elif base.is_dir():
        cand = sorted(p for p in base.rglob("*") if p.is_file())
    else:
        return
    for p in cand:
        if p.resolve() == self_path:
            continue
        if "__pycache__" in p.parts or ".git" in p.parts:
            continue
        if any(".bak" in part for part in p.parts) or p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        yield p


def scan_secrets(path):
    out = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for i, line in enumerate(lines, 1):
        if SECRET_RE.search(line):
            out.append({"file": str(path), "line": i, "rule": "secret_pattern"})
    return out


def scan_python(path):
    out = []
    if path.suffix.lower() != ".py":
        return out
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except Exception:  # noqa: BLE001 — 语法错误交给 lint/编译闸门
        return out
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.id if isinstance(f, ast.Name) else None
        attr = f.attr if isinstance(f, ast.Attribute) else None
        base = f.value.id if (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)) else ""
        if name in ("eval", "exec"):
            out.append({"file": str(path), "line": node.lineno, "rule": "dangerous_call:%s" % name})
        elif attr == "system" and base == "os":
            out.append({"file": str(path), "line": node.lineno, "rule": "dangerous_call:os.system"})
        elif attr == "loads" and base == "pickle":
            out.append({"file": str(path), "line": node.lineno, "rule": "dangerous_call:pickle.loads"})
        elif attr in _SUBPROC and base == "subprocess":
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    out.append({"file": str(path), "line": node.lineno,
                                "rule": "subprocess:shell=True"})
    return out


def scan(roots=None, repo=None):
    base = Path(repo or REPO)
    self_path = Path(__file__).resolve()
    findings, scanned = [], 0
    missing = []
    for r in (roots or DEFAULT_ROOTS):
        root = base / r
        if not root.exists():
            missing.append(r)
            continue
        for f in _iter_files(root, self_path):
            scanned += 1
            findings.extend(scan_secrets(f))
            findings.extend(scan_python(f))
    return {"ok": not findings, "scanned": scanned, "findings": findings, "missing": missing}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--root", action="append", default=None)
    a = ap.parse_args(argv)
    res = scan(a.root, a.repo)
    for f in res["findings"]:
        try:
            rel = Path(f["file"]).resolve().relative_to(Path(a.repo or REPO).resolve())
        except Exception:  # noqa: BLE001
            rel = Path(f["file"])
        print("FAIL %s:%d %s" % (str(rel).replace("\\", "/"), f["line"], f["rule"]))
    if res["missing"] and len(res["missing"]) == len(a.root or DEFAULT_ROOTS):
        print("security_scan: 扫描根都不存在：%r" % (res["missing"],), file=sys.stderr)
        return 2
    print("[security_scan] scanned=%d findings=%d" % (res["scanned"], len(res["findings"])))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
