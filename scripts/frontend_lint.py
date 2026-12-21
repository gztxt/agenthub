#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T7-04 前端 lint（零依赖、L0 可跑）：对全部分片 / 产物 / 探针 JS 跑 `node --check` 语法门。

用法：python scripts/frontend_lint.py [--quiet]
退出码：0 全过；1 有语法错误或找不到 node（CI 需 actions/setup-node）；2 没有可检查文件（防空转）。
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def targets():
    files = sorted((REPO / "static" / "hub").glob("[0-9][0-9]-*.js"))
    hub = REPO / "static" / "hub.js"
    if hub.is_file():
        files.append(hub)
    files += sorted((REPO / "tests").glob("*.js"))
    return files


def check_file(node, path):
    try:
        p = subprocess.run([node, "--check", str(path)], capture_output=True,
                           text=True, timeout=60)
    except Exception as e:  # noqa: BLE001
        return False, "%s: %s" % (type(e).__name__, str(e)[:160])
    if p.returncode != 0:
        return False, (p.stderr or p.stdout or "node --check failed").strip()[:400]
    return True, ""


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    node = shutil.which("node")
    if not node:
        print("frontend_lint: 找不到 node（CI 需 actions/setup-node）", file=sys.stderr)
        return 1
    files = targets()
    if not files:
        print("frontend_lint: 没有可检查的 JS 文件", file=sys.stderr)
        return 2
    bad = []
    for f in files:
        ok, err = check_file(node, f)
        if not ok:
            bad.append({"file": str(f.relative_to(REPO)).replace("\\", "/"), "error": err})
    if not a.quiet:
        for b in bad:
            print("FAIL %s\n  %s" % (b["file"], b["error"]))
        print("[frontend_lint] checked=%d failed=%d node=%s" % (len(files), len(bad), node))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
