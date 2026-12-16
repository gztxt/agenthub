"""run 级「总结摘要」的唯一口径 + **持久化**（2026-11-30，用户令「存档到历史任务的总结」）。

【为什么需要这一层】
汇总是**现算**的：`/api/tasks/{id}/summary` 每次从 tasks 表聚合，而结论正文是汇总任务
（`t_sum` 或结构上的唯一叶子）的 output。问题有三个，都不是"加点日志"能解决的：

  ① 汇总任务的行被清理/重拆后，结论就没地方取了；
  ② 历史列表（`/api/tasks/runs`）要显示「这条会话到底得出了什么」得逐条回算，
     一次列表 20 条 = 20 次全表聚合；
  ③ 口径分叉：前端曾自己猜结论出口（只认 `t_sum*`/`role=synthesize`），而 Leader 自己
     写的聚合节点实测是 `t7`（role=implement）⇒ run 全绿，结果页仍写「还没有汇总产物」。

所以：**挑出口、算摘要、落库**只在这一处定义；runner 在 run 收敛时写一次，
`/summary` 读时若还没有（存量 run）就补写一次（lazy backfill），历史列表直接读列。

【落位】
`task_runs.summary_text / summary_task_id / summary_at`（幂等 ALTER，见
`tasks_runner.ensure_run_columns`）。不另建表：一条 run 一份摘要，天然 1:1。
"""
import json
from typing import Any, Dict, List, Optional, Tuple

import db

#: 摘要正文的落库上限（字符）。汇总任务正文实测 1.5k~3k；超过这个量级
#: 多半是把整份文档塞回来了 —— 截断并留显式标记，不静默丢内容。
MAX_CHARS = 20000


def _text(r: Dict[str, Any]) -> str:
    return str((r.get("output") or r.get("error") or "") or "")


def _deps(r: Dict[str, Any]) -> List[str]:
    d = r.get("deps") or "[]"
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except (ValueError, TypeError):
            d = []
    return [str(x) for x in (d or [])]


def _digest_successes(rows: List[Dict[str, Any]], max_chars: int = 12000) -> str:
    """汇总节点失败时的**确定性摘录**（零 LLM 调用）：不返回空，也不拿某个 worker 冒充结论。"""
    ok = [r for r in rows
          if str(r.get("status") or "") in ("success", "submitted")
          and not str(r.get("role") or "") == "synthesize"
          and not str(r.get("task_id") or "").startswith("t_sum")]
    if not ok:
        return ""
    parts = ["（汇总节点未完成；以下是已完成子任务的结论摘录，未经二次综合）"]
    for r in ok:
        tid = str(r.get("task_id") or "")
        title = str(r.get("title") or "").strip()
        body = _text(r).strip()
        if not body:
            continue
        head = "## %s%s%s" % (tid, (" · " + title) if title else "",
                              ("（产物：%s）" % r.get("deliverable"))
                              if r.get("deliverable") else "")
        parts.append(head + "\n" + body[:1500])
    if len(parts) <= 1:
        return ""
    text = "\n\n".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…（摘录过长，已截断）"
    return text


def pick_synthesis(rows: List[Dict[str, Any]]) -> Tuple[str, str]:
    """挑「结论出口」并返回 `(task_id, text)`。

    优先顺序（只在**这一处**定义，前后端都读它的结果）：
      ① `role='synthesize'` 或 id 以 `t_sum` 开头（`ensure_synthesis` 落的汇总节点）
         —— 只有 success/submitted 且正文非空才算结论；
      ② **唯一叶子且 deps 非空**（Leader 自己写的聚合节点，实测 run f5ab16d2f5 的 t7）；
      ③ 若汇总/聚合节点存在但失败 ⇒ 返回所有已完成 leaf 的确定性摘录（带「未经二次综合」
         标记），不把某个 worker 的输出冒充最终结论；
      ④ 最后一个 success 的任务（至少不让历史里出现空白）。
    无可用 ⇒ `("", "")`。
    """
    if not rows:
        return "", ""
    synthish: List[Dict[str, Any]] = []
    for r in rows:
        tid = str(r.get("task_id") or "")
        if str(r.get("role") or "") == "synthesize" or tid.startswith("t_sum"):
            synthish.append(r)
    depended = set()
    for r in rows:
        depended.update(_deps(r))
    leaves = [r for r in rows if r.get("task_id") not in depended]
    if len(leaves) == 1 and _deps(leaves[0]):
        if leaves[0] not in synthish:
            synthish.append(leaves[0])
    for r in synthish:
        if str(r.get("status") or "") in ("success", "submitted") and _text(r).strip():
            return str(r.get("task_id") or ""), _text(r)
    if synthish:
        digest = _digest_successes(rows)
        if digest:
            return str(synthish[0].get("task_id") or ""), digest
    ok = [r for r in rows if str(r.get("status") or "") == "success"]
    if ok:
        last = sorted(ok, key=lambda r: str(r.get("finished_at") or r.get("updated_at") or ""))[-1]
        return str(last["task_id"]), _text(last)
    return "", ""


def _now() -> str:
    import tasks_tiers as _tiers
    return _tiers._now()


def stored(run_id: str) -> Optional[Dict[str, Any]]:
    """读已归档的摘要；没有（存量 run / 未收敛）⇒ None。"""
    try:
        rows = db.query("SELECT summary_text,summary_task_id,summary_at FROM task_runs"
                        " WHERE run_id=?", (run_id,))
    except Exception:  # noqa: BLE001 — 列未补（老库）：当没有，由调用方现算
        return None
    if not rows:
        return None
    r = dict(rows[0] or {})
    # 2026-12-02：**空正文不算归档**。旧实现只要写了 summary_at 就算「已归档」，于是
    # stored() 把「有时间戳、没内容」的行交给 ensure()，run 之后真跑出结论也永不补写
    # （实测 run acfcc06995：summary_text 长度 0、summary_at=2026-11-30T16:16:42 已设）。
    # 判据只认正文：没有正文 ⇒ 当作未归档，由调用方重算。
    if not str(r.get("summary_text") or "").strip():
        return None
    return r


def persist(run_id: str, rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """算一次摘要并落库（幂等：重复调用只是覆盖成同样的值）。

    失败**不抛**：归档是增强层，不许带倒 run 收尾或接口响应。返回
    `{"summary_task_id","summary_text","summary_at","persisted":bool}`。
    """
    try:
        if rows is None:
            rows = db.query("SELECT * FROM tasks WHERE run_id=? ORDER BY created_at, task_id",
                            (run_id,))
        tid, text = pick_synthesis(rows or [])
        full_len = len(text)
        if full_len > MAX_CHARS:
            text = text[:MAX_CHARS] + "\n…（已截断，原文 %d 字符）" % full_len
        if not text.strip():
            # 没有结论 ⇒ 不盖 summary_at（空归档会把这条 run 永久锁在空摘要上，见 stored()）。
            # 顺带把旧实现留下的「有时间戳、正文为空」的行清成未归档，交给下次收敛/访问重算。
            db.execute("UPDATE task_runs SET summary_text='',summary_task_id=?,summary_at=NULL"
                       " WHERE run_id=?", (tid, run_id))
            return {"summary_task_id": tid, "summary_text": "", "summary_at": "",
                    "persisted": False, "reason": "empty"}
        at = _now()
        db.execute("UPDATE task_runs SET summary_text=?,summary_task_id=?,summary_at=?"
                   " WHERE run_id=?", (text, tid, at, run_id))
        return {"summary_task_id": tid, "summary_text": text, "summary_at": at,
                "persisted": True}
    except Exception as e:  # noqa: BLE001
        return {"summary_task_id": "", "summary_text": "", "summary_at": "",
                "persisted": False, "error": "%s: %s" % (type(e).__name__, e)}


def ensure(run_id: str, rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """读：有归档就用归档，没有就现算并补写（存量 run 的第一次访问会落库）。"""
    got = stored(run_id)
    if got:
        return {"summary_task_id": got.get("summary_task_id") or "",
                "summary_text": got.get("summary_text") or "",
                "summary_at": got.get("summary_at") or "", "persisted": True}
    return persist(run_id, rows)
