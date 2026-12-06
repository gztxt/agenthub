#!/usr/bin/env python3
"""agent 进度上报（2026-12-06）。

给谁用：任何跑在 hub 终端里的 agent 的 hook。hub 创建 pty 时会把
`HUB_TERM_TOKEN` / `HUB_TERM_SID` / `HUB_API_URL` 注进该会话的环境，
hook 作为它的子进程天然继承 —— 不需要新凭据，也不碰用户名密码。

为什么不用 Rex 的 OSC 7501 转义序列：hook 的 stdout 不是 pty，写不进终端；
而 hub 的 agent 全都在同一个 env 继承链上，回调本机端点才是零摩擦路径。
（状态枚举与语义照抄那份协议：idle / working / blocked / finished / failed）

用法（hook 里一行）：
    python3 scripts/term_status_report.py working
    python3 scripts/term_status_report.py blocked --kind permission --msg "等你批准"
    python3 scripts/term_status_report.py finished --msg "收工"

退出码恒为 0：上报是旁路观测，**绝不允许**把 agent 的 hook 弄失败。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

TIMEOUT_S = 1.5


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("state", choices=["idle", "working", "blocked", "finished", "failed"])
    ap.add_argument("--kind", default="", help="blocked 的原因：permission|input|question")
    ap.add_argument("--msg", default="", help="一句话说明（最长 200）")
    ap.add_argument("--title", default="", help="当前在做什么（最长 80）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    tok = (os.environ.get("HUB_TERM_TOKEN") or "").strip()
    if not tok:
        # 不在 hub 终端里（cron / 手工 shell / 别的机器）⇒ 静默无事可做
        return 0
    base = (os.environ.get("HUB_API_URL") or "http://127.0.0.1:3102").rstrip("/")
    body = json.dumps({
        "state": args.state,
        "kind": (args.kind or "")[:32],
        "msg": (args.msg or "")[:200],
        "title": (args.title or "")[:80],
    }).encode()
    req = urllib.request.Request(
        base + "/api/term/status", data=body, method="POST",
        headers={"Content-Type": "application/json", "X-Hub-Term-Token": tok})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            if not args.quiet:
                sys.stderr.write("[term-status] %s %s\n" % (args.state, r.status))
    except (urllib.error.URLError, OSError, ValueError) as e:
        # 旁路观测失败不得影响 agent 主流程
        if not args.quiet:
            sys.stderr.write("[term-status] 上报失败（忽略）：%s\n" % (e,))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
