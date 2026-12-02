#!/usr/bin/env python3
"""协同页「总结摘要可见性」渲染探针（CDP，v0.13.238 入库）。

  venv/bin/python tests/probe_run_summary_visible.py [port] [base-url]

【为什么需要它】
v0.13.232 把总结归档进了 `task_runs`，v0.13.238 又补了「历史行预览」与「运行卡正文」，
但 pytest 只能断言**静态文本**（模板里有 div、分片里有函数）。2026-11-03 的教训是：
`.stat-pill` 全套 CSS 在、JS 从没渲染，静态闸门全绿而页面空白。所以这里断言渲染后的 DOM。

【两条走不通的路，写下来免得下次重踩】
① 真会话：浏览器鉴权是 HttpOnly Cookie（`01-core-boot.js:369`），全新 chrome 配置目录
   没有会话 ⇒ 接口全 401、历史行恒 0，看着像「渲染没做」的假红；
② `window.api = stub` / `window.loadRuns()`：hub.js 是 **ESM**（`<script type=module>`），
   顶层声明是模块作用域，页面 eval 拿不到（实测 `typeof loadRuns === 'undefined'`）。
   ⇒ 唯一可行的是**在 fetch 层拦截**（CDP `Fetch` 域），页面以为在跟真后端说话。

【怎么跑】
先 `localStorage.setItem('hub.page','tasks')` 再 reload：boot 会自己进协同页并发请求，
探针把它们换成固定 payload。断言的是**渲染代码**，不是后端。真会话下那一眼仍归用户
（`本机恢复=中间态，端侧确认=结项`）。

【判据】
  A 历史行渲染 `r.summary`（收起态就有预览）。
  B 点「查看」后「运行」卡出现归档正文（同一份 `summary_text`）。
  C 切到没有结论的 run ⇒ 明确占位，不残留上一条。
"""
import base64
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _cdp_min import CDP, launch_chrome, page_target  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 3211
BASE = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:3102"

RUNS = {
    "total": 2,
    "runs": [
        {"run_id": "r1", "state": "success", "total": 7, "success": 7, "failed": 0,
         "blocked": 0, "goal": "探针目标 A", "round": 1, "max_rounds": 1,
         "agents": "claude-code", "models": "m/x", "created_at": "2026-12-02T00:00:00",
         "duration_ms": 1000, "summary": "结论预览 A：产物已就位"},
        {"run_id": "r2", "state": "awaiting_accept", "total": 3, "success": 0, "failed": 1,
         "blocked": 2, "goal": "探针目标 B", "round": 1, "max_rounds": 1,
         "agents": "codex", "models": "m/y", "created_at": "2026-12-02T01:00:00",
         "duration_ms": 2000, "summary": ""},
    ],
}


def payload_for(url):
    """按路径给固定应答；返回 None 表示与协同页无关（给个空对象，别让页面等）。"""
    path = url.split("://", 1)[-1]
    path = "/" + path.split("/", 1)[1] if "/" in path else "/"
    path = path.split("?")[0]
    if path == "/api/users/whoami":
        # 登录闸门只看「whoami 有没有 username」（templates/index.html:3784-3789）；
        # user_perms=None 表示全模块可见（与回环匿名面同口径），不隐藏任何菜单。
        return {"username": "probe", "is_admin": True, "user_perms": None}
    if path.startswith("/api/tasks/runs"):
        return RUNS
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 3 and parts[0] == "api" and parts[1] == "tasks":
        rid = parts[2]
        tail = "/" + parts[3] if len(parts) > 3 else ""
        if tail == "/summary":
            return {"run_id": rid, "synthesize_task_id": "t7" if rid == "r1" else "",
                    "summary_text": "结论正文 A 第一行\n第二行正文" if rid == "r1" else "",
                    "success": {"n": 7 if rid == "r1" else 0}, "cost": {}, "flash": {},
                    "failures": [] if rid == "r1" else [{"task_id": "t1", "status": "failed", "error": "超时"}],
                    "evidence": []}
        if tail == "/chain":
            return {"chain": []}
        if tail == "/events":
            return {"events": []}
        return {"goal": "探针目标 " + rid, "max_rounds": 1, "run": {"round": 1},
                "tasks": [{"task_id": "t1", "status": "success", "agent_id": "claude-code",
                           "prompt": "执行 A", "output": "产物 A 已生成"},
                          {"task_id": "t7", "status": "failed", "agent_id": "codex",
                           "prompt": "执行 B", "error": "超时熔断 600s"}]}
    return {}


def main():
    prof = tempfile.mkdtemp(prefix="cdp-sum-")
    proc = launch_chrome(BASE + "/", PORT, prof, width=1440, height=900)
    cdp, fails = None, []
    try:
        cdp = CDP(page_target(PORT))
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")

        def on_paused(params):
            req = params.get("request", {})
            url = req.get("url", "")
            body = base64.b64encode(json.dumps(payload_for(url)).encode()).decode()
            try:
                cdp.send("Fetch.fulfillRequest", timeout=10,
                         requestId=params["requestId"], responseCode=200,
                         responseHeaders=[{"name": "Content-Type", "value": "application/json"}],
                         body=body)
            except Exception:  # noqa: BLE001 — 页面已切走，requestId 失效属正常
                pass

        cdp.on_paused = on_paused
        cdp.send("Fetch.enable", urlPattern=None, patterns=[{"urlPattern": "*/api/*"}])
        cdp.send("Page.reload")
        # 等登录闸门放行 + hub.js 注入（闸门只看 whoami 的 username），再点侧栏「协同」。
        for _ in range(60):
            if cdp.eval("!!document.querySelector('.sidebar [data-sys=\"tasks\"]')"):
                break
            time.sleep(0.25)
        cdp.eval("(document.querySelector('.sidebar [data-sys=\"tasks\"]')||{}).click"
                 " && document.querySelector('.sidebar [data-sys=\"tasks\"]').click()")
        time.sleep(1.0)

        rows = 0
        for _ in range(60):
            rows = cdp.eval("document.querySelectorAll('#runsBody .run-item').length")
            if rows:
                break
            time.sleep(0.25)
        print("[A] 历史行 =", rows)
        if rows < 2:
            fails.append("A 历史列表没渲染出 2 行（拿到 %s）" % rows)

        prev = cdp.eval(
            "Array.prototype.map.call(document.querySelectorAll('#runsBody .run-sum1'),"
            "function(e){return e.textContent.trim()}).join(' | ')")
        print("[A] 摘要预览 =", prev or "(空)")
        if "结论预览 A" not in prev:
            fails.append("A 历史行没渲染 r.summary（后端摘要被丢掉）")

        cdp.eval("document.querySelectorAll('#runsBody [data-run-act=\"open\"]')[0].click()")
        body = ""
        for _ in range(40):
            body = cdp.eval(
                "((document.querySelector('#runDetailSum .run-detail-sum-body')||{}).textContent||'').trim()")
            if len(body) > 10:
                break
            time.sleep(0.25)
        print("[B] 运行卡正文 =", repr(body[:40]))
        if "结论正文 A" not in body:
            fails.append("B 运行卡没显示归档正文（%s 字）" % len(body))

        # E/F/G（2026-12-02 用户令）：最上级只显示主任务结果；子任务过程与结果全部折叠；
        # 失败的子任务没有「结果」，只有原因。
        hd_txt = cdp.eval("((document.querySelector('#runsBody .run-hd')||{}).textContent||'')")
        print("[E] 最上级行头 =", repr(hd_txt[:60]))
        for bad in ("子任务", "轮", "r1"):
            if bad in hd_txt:
                fails.append("E 最上级仍显示执行过程字段 %r（应折叠）" % bad)
        if "成功" not in hd_txt:
            fails.append("E 最上级没有显示主任务执行结果")

        cdp.eval("document.querySelector('#runsBody .run-hd').click()")
        time.sleep(1.5)
        q = "#runsBody .run-item.open [data-run-subs] details.run-sub"
        n_sub = cdp.eval("document.querySelectorAll('%s').length" % q)
        n_open = cdp.eval("document.querySelectorAll('%s[open]').length" % q)
        print("[F] 子任务 =", n_sub, "默认展开 =", n_open)
        if n_sub < 2:
            fails.append("F 展开后子任务条数 = %s（期望 2）" % n_sub)
        if n_open:
            fails.append("F 子任务默认未折叠（%s 条开着）" % n_open)

        cdp.eval("(function(){var d=document.querySelectorAll('%s');if(d[0])d[0].open=true;})()" % q)
        cdp.eval("(function(){var d=document.querySelectorAll('%s');if(d[1])d[1].open=true;})()" % q)
        time.sleep(0.6)
        ok_has_out = cdp.eval("!!document.querySelectorAll('%s')[0].querySelector('.run-sub-out')" % q)
        ok_txt = cdp.eval("document.querySelectorAll('%s')[0].textContent" % q)
        bad_has_out = cdp.eval("!!(document.querySelectorAll('%s')[1]||{querySelector:function(){return null}}).querySelector('.run-sub-out')" % q)
        bad_txt = cdp.eval("(document.querySelectorAll('%s')[1]||{}).textContent||''" % q)
        print("[G] 成功项有结果 =", ok_has_out, "含文案 =", "产物 A 已生成" in ok_txt,
              "/ 失败项有结果 =", bad_has_out, "含原因 =", "超时熔断" in bad_txt)
        if not (ok_has_out and "产物 A 已生成" in ok_txt):
            fails.append("G 成功子任务没有显示结果正文")
        if bad_has_out:
            fails.append("G 失败子任务显示了「结果」（失败就是没有结果）")
        if "超时熔断" not in bad_txt:
            fails.append("G 失败子任务没有显示失败原因")

        cdp.eval("document.querySelectorAll('#runsBody [data-run-act=\"open\"]')[1].click()")
        time.sleep(1.2)
        body2 = cdp.eval(
            "((document.querySelector('#runDetailSum .run-detail-sum-body')||{}).textContent||'').trim()")
        hint = cdp.eval(
            "((document.querySelector('#runDetailSum .hint')||{}).textContent||'').trim()")
        print("[C] 第二条正文 =", repr(body2[:30]), "占位 =", hint[:34] or "(无)")
        if "结论正文 A" in body2:
            fails.append("C 切换 run 后仍显示上一条正文（串台）")
        if not hint:
            fails.append("C/D 无结论的 run 既无正文也无占位说明")

        if fails:
            print("\nFAIL:")
            for f in fails:
                print("  -", f)
            return 1
        print("\nPASS: 历史行预览 + 运行卡正文 + 切换不串台")
        return 0
    finally:
        try:
            if cdp:
                cdp.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
