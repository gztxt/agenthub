#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T7-04 依赖锁定检查：`requirements.txt` 每一条直接依赖都必须用 `==` 锁死精确版本。

用法：python scripts/check_deps_lock.py [requirements.txt]
退出码：0 全部锁定；1 存在未锁定/不可解析行或文件无依赖。
"""
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*(\[[A-Za-z0-9_,.\-]+\])?==[0-9][0-9A-Za-z.+!_-]*$")


def check(path=None):
    p = Path(path) if path else REPO / "requirements.txt"
    text = p.read_text(encoding="utf-8-sig")
    pins, bad = [], []
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if PIN_RE.match(line):
            pins.append(line)
        else:
            bad.append({"line": i, "text": line[:120], "why": "未用 == 锁定精确版本"})
    return {"ok": (not bad) and bool(pins), "pinned": len(pins), "bad": bad, "path": str(p)}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    res = check(argv[0] if argv else None)
    for b in res["bad"]:
        print("FAIL line %d: %s (%s)" % (b["line"], b["text"], b["why"]))
    if not res["pinned"] and not res["bad"]:
        print("FAIL requirements.txt 没有任何依赖声明")
    print("[check_deps_lock] pinned=%d bad=%d" % (res["pinned"], len(res["bad"])))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
