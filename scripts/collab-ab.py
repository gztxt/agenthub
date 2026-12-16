#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""collab-ab.py — 同目标 A/B：单 Agent（mode=single）vs 协同拆解（mode=auto）。

背景（agent-knowledge/907）：
外部证据显示多 Agent 成本是单 Agent 的 1.8–15×，本机此前无任何单/多对照数据。
本脚本按 `--pairs N` 交替启动「单 Agent 1 任务」与「协同拆解 DAG」两臂，
等两条 run 收敛后对比：成功率、token（区分 exact/estimated/unknown）、墙钟耗时。

用法：
  python3 scripts/collab-ab.py --goal-file work/goal.txt --pairs 20 --agent claude-code
  python3 scripts/collab-ab.py --goal "..." --dry-run          # 只预览两臂计划与预估，不落库

凭据取 agenthub/.env 的 HUB_SUPERADMIN_PW，经 `/api/users/login` 换会话 Cookie
（T-24 后 Basic 默认只读，写端点需会话/令牌 scope）。不落 argv、不打印密码。
结果 JSON 写 work/collab-ab/<时间戳>.json（不落 /tmp）。
"""
import argparse
import json
import pathlib
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parents[1]
DONE_STATUSES = {"success", "failed", "blocked", "cancelled", "submitted"}


def _read_password(env_path: pathlib.Path = None) -> str:
    env_path = env_path or (ROOT / ".env")
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("HUB_SUPERADMIN_PW="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _login_header(base: str, env_path: pathlib.Path = None, timeout=30) -> str:
    """登录拿会话 Cookie，返回可用作鉴权的 `Cookie: ...` 头。"""
    pw = _read_password(env_path)
    if not pw:
        raise SystemExit("缺 HUB_SUPERADMIN_PW（读 .env 失败）")
    body = json.dumps({"username": "gztxt", "password": pw}).encode("utf-8")
    req = urllib.request.Request(
        base.rstrip("/") + "/api/users/login", data=body, method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            cookies = r.headers.get_all("Set-Cookie") or []
    except urllib.error.HTTPError as e:
        raise SystemExit("登录失败 HTTP %s：%s" % (e.code, e.read().decode("utf-8", "ignore")[:200]))
    pairs = [c.split(";", 1)[0] for c in cookies if "=" in c]
    if not pairs:
        raise SystemExit("登录成功但响应没有 Set-Cookie")
    return "Cookie: " + "; ".join(pairs)


def _req(base: str, method: str, path: str, auth: str, body=None, timeout=60):
    data = None
    headers = {"Accept": "application/json"}
    if auth:
        k, v = auth.split(": ", 1)
        headers[k] = v
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:500]
        raise RuntimeError("HTTP %s %s: %s" % (e.code, path, detail))


def _plan_body(args, mode: str, dry_run: bool):
    body = {
        "goal": args.goal, "mode": mode, "dry_run": dry_run,
        "auto_run": not dry_run, "plan_review": mode == "auto",
        "rounds": 1, "confirm_cost": True, "verify_kind": "nonempty",
    }
    if args.agent:
        body["default_agent"] = args.agent
        if mode == "auto":
            body["agents"] = [args.agent]
            body["force_agents"] = True
    if args.model:
        body["model"] = args.model
    if args.budget_tokens:
        body["budget_tokens"] = args.budget_tokens
    return body


def _wait_run(base: str, auth: str, run_id: str, timeout_s: float):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        d = _req(base, "GET", "/api/tasks/" + urllib.parse.quote(run_id), auth)
        rows = d.get("tasks") or []
        if rows and all(str(r.get("status") or "") in DONE_STATUSES for r in rows):
            return int((time.time() - t0) * 1000)
        time.sleep(5)
    raise RuntimeError("等待 run %s 超时（%ss）" % (run_id, timeout_s))


def _collect(base: str, auth: str, run_id: str, wall_ms: int) -> dict:
    s = _req(base, "GET", "/api/tasks/" + urllib.parse.quote(run_id) + "/summary", auth)
    ok = int((s.get("success") or {}).get("n") or 0)
    total = int(s.get("total") or 0)
    tk = s.get("tokens") or {}
    cost = s.get("cost") or {}
    run = s.get("run") or {}
    return {
        "run_id": run_id, "total": total, "success": ok, "failed": total - ok,
        "success_rate": round(ok / total, 3) if total else None,
        "tokens_total": int(tk.get("total") or 0),
        "tokens_exact": int(tk.get("exact") or 0),
        "tokens_estimated": int(tk.get("estimated") or 0),
        "tokens_estimated_tasks": int(tk.get("estimated_tasks") or 0),
        "tokens_unknown_tasks": int(tk.get("unknown_tasks") or 0),
        "credits": cost.get("credits"), "usd": cost.get("usd"),
        "wall_ms": wall_ms, "stop_reason": run.get("stop_reason"),
    }


def summarize(pairs):
    """两臂汇总（纯函数，可 L0 测）：成功率 / token / 耗时的均值与中位数。"""
    out = {"n_pairs": len(pairs)}
    for arm in ("single", "collab"):
        rows = [p.get(arm) or {} for p in pairs if p.get(arm)]
        if not rows:
            out[arm] = None
            continue
        out[arm] = {
            "runs": len(rows),
            "success_rate": round(sum(1 for r in rows if (r.get("success_rate") or 0) > 0)
                                  / len(rows), 3),
            "mean_tokens": round(statistics.mean(r.get("tokens_total") or 0 for r in rows)),
            "median_tokens": round(statistics.median(r.get("tokens_total") or 0 for r in rows)),
            "mean_estimated_tasks": round(statistics.mean(
                r.get("tokens_estimated_tasks") or 0 for r in rows), 2),
            "mean_wall_ms": round(statistics.mean(r.get("wall_ms") or 0 for r in rows)),
            "estimated_share": round(
                sum(r.get("tokens_estimated_tasks") or 0 for r in rows)
                / max(1, sum(r.get("total") or 0 for r in rows)), 3),
        }
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="单 Agent vs 协同拆解 A/B")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--goal", help="任务目标")
    g.add_argument("--goal-file", help="从文件读任务目标")
    ap.add_argument("--pairs", type=int, default=20, help="对照对数（默认 20）")
    ap.add_argument("--agent", default="claude-code")
    ap.add_argument("--model", default="")
    ap.add_argument("--budget-tokens", type=int, default=0)
    ap.add_argument("--base", default="http://127.0.0.1:3102")
    ap.add_argument("--wait-s", type=float, default=3600, help="单臂最长等待秒")
    ap.add_argument("--dry-run", action="store_true", help="只预览两臂计划与预估，不启动")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    if args.goal_file:
        args.goal = pathlib.Path(args.goal_file).read_text(encoding="utf-8").strip()
    if not (args.goal or "").strip():
        ap.error("目标为空")
    auth = _login_header(args.base)

    if args.dry_run:
        for mode, label in (("single", "单 Agent"), ("auto", "协同拆解")):
            try:
                d = _req(args.base, "POST", "/api/tasks/decompose", auth,
                         _plan_body(args, mode, True))
            except RuntimeError as e:
                print("%s 预览失败：%s" % (label, e))
                return 2
            est = (d.get("estimate") or {}).get("tokens")
            gate = d.get("cost_gate") or {}
            print("%s：%d 个任务，预估 ~%s tokens，成本闸门=%s"
                  % (label, len(d.get("tasks") or []), est,
                     "需确认" if gate.get("requires_confirm") else "否"))
        return 0

    pairs = []
    for i in range(1, args.pairs + 1):
        pair = {"pair": i}
        for arm, mode in (("single", "single"), ("collab", "auto")):
            d = _req(args.base, "POST", "/api/tasks/decompose", auth,
                     _plan_body(args, mode, False))
            rid = d.get("run_id")
            if not rid:
                raise RuntimeError("%s 未返回 run_id：%s" % (arm, d.get("error") or d))
            wall = _wait_run(args.base, auth, rid, args.wait_s)
            pair[arm] = _collect(args.base, auth, rid, wall)
            print("pair %d/%d %-6s run=%s ok=%s/%s tokens=%s wall=%.1fs"
                  % (i, args.pairs, arm, rid, pair[arm]["success"],
                     pair[arm]["total"], pair[arm]["tokens_total"], wall / 1000.0))
        pairs.append(pair)

    summary = summarize(pairs)
    out_path = pathlib.Path(args.out) if args.out else (
        ROOT / "work" / "collab-ab" / ("ab-%s.json" % datetime.now().strftime("%Y%m%d_%H%M%S")))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"goal": args.goal, "agent": args.agent,
                                    "model": args.model, "pairs": pairs,
                                    "summary": summary}, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("结果已写入 %s" % out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
