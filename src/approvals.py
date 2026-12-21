# -*- coding: utf-8 -*-
"""审批三态（P1-2，手册 A12）：ALLOW / DENY / **ASK** + Preview–Approve–Commit–Verify。

【与 P0-5「纳管边界四维」的分工 —— 必须先界定，否则两套健康信号打架】

| | 回答的问题 | 时间性 | 状态来源 |
|---|---|---|---|
| P0-5 边界四维 | 某 agent 纳管后，写入面是**被强制挡住**还是**只观测到** | **静态**（能力边界） | `profiles` 纳管矩阵 + 负向测试 |
| 本模块（ASK） | **这一次具体**的写请求要不要先给人看一眼 | **动态**（单次准入） | 审批票据（TTL + 单次 + 绑定） |

一句话：边界四维是「门有多大」，审批三态是「这一脚进不进」。
二者**不共享状态、不互相推导** —— 把 ASK 记进边界四维会让「能力边界」随一次批准抖动。

【状态机】

```
请求 → writeauth.decide() ∈ {allow, deny, exempt, misconfig, ask}
  ask ⇒ 建 pending 审批（带 preview）+ 回 202，**不执行**
    → POST /api/approvals/{id}/approve ⇒ 签发一次性 ticket（TTL 内、绑定 route+actor）
      → 客户端带 `x-hub-approval: <id>:<ticket>` 重发 ⇒ consume ⇒ 放行（Commit）
    → POST /api/approvals/{id}/deny ⇒ 作废，原请求永不通过
```

票据**单次使用**且绑定 `(method, path, actor)`：换路径 / 换人 / 重放一律拒。

【落盘口径（T-01）】审批态默认落 SQLite 表 `approvals_task`（复用 `db` 同一连接，
与主库同生命周期，重启后 pending/已批仍可恢复；过期行由 `ensure_schema` 启动期
清理）。开关 `APPROVALS_STORE=sqlite|memory`（默认 `sqlite`）：`memory` 保留进程内
字典路径（测试隔离用）；`sqlite` 模式下 db 未初始化时回落 memory（保未连库的
L0 纯函数测试原路径），未显式设开关且 `HUB_TEST_MODE` 已开时亦回落 memory
（全量 hermetic 单进程内全局连接已被先序测试打开，同理保原路径）。
ticket **只存 sha256 哈希**（`ticket_hash`），明文只在
approve 回包出现一次，不落库、不进 `public()` 视图。

【ASK 面口径（T1-03 更新）】内置高危类别（删除数据 / 系统配置 / 安装工具 /
GitHub push / 外部消息 / 生产变更）默认纳入审批，`HUB_ASK_HIGH_RISK=0` 可关闭；
`HUB_ASK_PREFIXES`（逗号分隔前缀）继续可追加自定义面。票据绑定参数摘要
（`params_hash` = sha256(query + NUL + raw body)），批准后换参数一律拒。

本模块核心是纯函数 + 可注入时钟 ⇒ L0 可整层测（不起服务、不连网）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets as _secrets
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import db as _db
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

APPROVAL_HEADER = "x-hub-approval"
TTL_S = float(os.getenv("HUB_ASK_TTL_S", "600"))
MAX_BODY_PREVIEW = int(os.getenv("HUB_ASK_PREVIEW_CHARS", "400"))

router = APIRouter()

# ── 路由集（默认空）───────────────────────────────────────────────────
#: 需要「先批准再执行」的写路由前缀。**默认空 ⇒ 零行为变化**。
#: 例：`HUB_ASK_PREFIXES=/api/mcpgw/servers,/api/cronjobs` 开启那两个面。
_env_prefixes = tuple(p.strip() for p in
                      (os.getenv("HUB_ASK_PREFIXES", "") or "").split(",") if p.strip())


def configured_prefixes() -> Tuple[str, ...]:
    """当前生效的 ASK 前缀（读 env，便于运行时/测试控制）。"""
    return tuple(p.strip() for p in
                 (os.getenv("HUB_ASK_PREFIXES", "") or "").split(",") if p.strip())


# ── 高危操作分类（T1-03）─────────────────────────────────────────────
#: 内置高危面默认开启；HUB_ASK_HIGH_RISK=0/false/off/no 可整体关闭（回退旧的
#: 「仅 HUB_ASK_PREFIXES 生效」行为，供存量测试与紧急旁路使用）。
_HIGH_RISK_OFF = ("0", "false", "off", "no")
_HIGH_RISK_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("安装工具", re.compile(
        r"^/(?:api/apps/[^/]+/(?:install|uninstall|update)|api/skill/(?:install|remove)"
        r"|api/skill/store/(?:install|acquire)|mcp/install)$")),
    ("GitHub push", re.compile(
        r"^/api/(?:github|git)/(?:push|pr|merge|commit|release)(?:/|$)")),
    ("外部消息", re.compile(
        r"^/api/(?:notify|notifications|webhook|webhooks|broadcast)(?:/|$)"
        r"|^/api/(?:messages?|email|sms|feishu|dingtalk|wecom)/send(?:/|$)")),
    ("生产变更", re.compile(
        r"^/api/system/(?:restart|shutdown|reboot)$"
        r"|^/api/(?:deploy|release|publish|production)(?:/|$)"
        r"|^/api/jobs(?:/|$)|^/api/resources/kill$")),
    ("系统配置", re.compile(
        r"^/api/(?:settings|prefs|system|users)(?:/|$)")),
    ("记忆晋升", re.compile(r"^/api/memory/promote/m3(?:/|$)")),
)


def high_risk_enabled() -> bool:
    raw = (os.getenv("HUB_ASK_HIGH_RISK") or "").strip().lower()
    return raw not in _HIGH_RISK_OFF if raw else True


def high_risk_category(path: str, method: str = "") -> Optional[str]:
    """把写请求归入高危类别；不命中返回 None。DELETE 统一归「删除数据」。

    只认写方法（POST/PUT/PATCH/DELETE）；显式 GET/HEAD/OPTIONS 一律 None ——
    write_gate 对所有请求都会调 ask_reason，若不判方法，GET /api/settings 也会
    被误打成 202。method 为空视为纯分类探针。
    """
    m = (method or "").upper()
    if m and m not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    for cat, pat in _HIGH_RISK_PATTERNS:
        if pat.search(path or ""):
            return cat
    if m == "DELETE":
        return "删除数据"
    return None


def params_digest(query: str = "", body: Any = b"") -> str:
    """请求参数摘要：绑定 query + 原始 body，防止批准后被换参数/换载荷。"""
    if isinstance(body, str):
        raw = body.encode("utf-8")
    elif isinstance(body, (bytes, bytearray, memoryview)):
        raw = bytes(body)
    elif body is None:
        raw = b""
    else:
        raw = str(body).encode("utf-8")
    h = hashlib.sha256()
    h.update((query or "").encode("utf-8"))
    h.update(b"\x00")
    h.update(raw)
    return h.hexdigest()


def ask_reason(path: str, method: str = "") -> Optional[str]:
    """该请求是否落在 ASK 面内；是则返回理由（用于审计与回包）。"""
    for p in configured_prefixes():
        if path.startswith(p):
            return "写入面受 ASK 管控（HUB_ASK_PREFIXES 命中 %s）：需先预览并批准" % p
    if high_risk_enabled():
        cat = high_risk_category(path, method)
        if cat:
            return "高危操作（%s）受审批管控：需先预览并批准" % cat
    return None


# ── 纯函数：预览文本的打码 ────────────────────────────────────────────
def redact(text: Any) -> Tuple[str, int]:
    """复用既有脱敏器（**不另写一份正则** —— 两份正则必然漂移）。

    `sessions_export.redact_text` 返回 (结果, 命中数)；它不抛。取不到时**宁可整段丢弃**
    也不原样吐出入参：预览是给人看的，泄漏一条凭据就把这个功能变成负资产。
    """
    s = text if isinstance(text, str) else ("" if text is None else str(text))
    try:
        import sessions_export
        out, hits = sessions_export.redact_text(s)
        return out, hits
    except Exception:  # noqa: BLE001
        return "<不可脱敏，已丢弃>", -1


def build_preview(method: str, path: str, actor: str, query: str = "",
                  body: Optional[str] = None, body_chars: Optional[int] = None) -> Dict[str, Any]:
    """待批准动作的**可读预览**（纯函数）。P-A-C-V 里的那个 P。

    ⚠ 三个刻意的取舍：
      1. **query 也打码**（`?token=` 是既有合法入口，明文进预览就是泄漏）；
      2. 正文只留**截断 + 打码后的片段**，并同时报**原始字符数**——只给片段会让
         审批人以为「就这么点」，而长度本身是判断副作用大小的关键信号；
      3. **不回显上游头**（头里全是凭据）。
    """
    q_out, q_hits = redact(query) if query else ("", 0)
    snip, b_hits = redact((body or "")[:MAX_BODY_PREVIEW])
    n = len(body or "") if body_chars is None else int(body_chars)
    return {
        "method": method.upper(),
        "path": path,
        "actor": actor,
        "query": q_out,
        "body_chars": n,
        "body_snippet": snip,
        "truncated": n > len(snip),
        "redactions": q_hits + max(b_hits, 0),
    }


# ── 存储（双模式：sqlite 落盘默认 / memory 进程内，APPROVALS_STORE 开关）──
# sqlite：表 approvals_task 与主库同连接（db.execute/db.query 同款口径）；
# ticket 只存 sha256（ticket_hash），明文只回包一次。memory：保留原字典路径
# （db 未初始化时 sqlite 模式亦回落此路，保 L0 未连库测试原语义）。
_lock = threading.Lock()
_store: Dict[str, Dict[str, Any]] = {}
_MAX_PENDING = 200

_STORE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS approvals_task (
    id TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    preview_json TEXT NOT NULL DEFAULT '{}',
    link_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'pending',
    ticket_hash TEXT,
    by TEXT,
    created_at REAL NOT NULL,
    decided_at REAL,
    consumed_at REAL,
    params_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_appr_state_created ON approvals_task(state, created_at);
CREATE INDEX IF NOT EXISTS idx_appr_created ON approvals_task(created_at);
"""
_AT_COLS = ("id", "method", "path", "actor", "reason", "preview_json", "link_json",
            "state", "ticket_hash", "by", "created_at", "decided_at", "consumed_at",
            "params_hash")


def _store_mode() -> str:
    """读 env 开关（每次调用读，测试可动态切换）；未知值按默认 sqlite。

    例外：未显式设置 APPROVALS_STORE 且 HUB_TEST_MODE 已开时回落 memory。
    理由：全量 hermetic 是单进程 discover，先序测试会 init_db 打开全局连接并保持，
    存量 L0 测试若被迫走 sqlite 路径，get() 按「明文只回包一次」返回 None 会误红；
    HUB_TEST_MODE 是既有的测试态标记（test_approvals_p1_2_l0 导入时即置位）。
    显式 APPROVALS_STORE 永远优先于该回落，生产环境无 HUB_TEST_MODE ⇒ 默认 sqlite。
    """
    raw = (os.getenv("APPROVALS_STORE") or "").strip().lower()
    if raw:
        return "memory" if raw == "memory" else "sqlite"
    if (os.getenv("HUB_TEST_MODE") or "").strip().lower() in ("1", "true", "yes"):
        return "memory"
    return "sqlite"


def _use_sqlite() -> bool:
    try:
        return _store_mode() == "sqlite" and _db.is_open()
    except Exception:  # noqa: BLE001
        return False


def _ticket_hash(ticket: str) -> str:
    return hashlib.sha256(str(ticket).encode("utf-8")).hexdigest()


def prune(now: Optional[float] = None) -> None:
    """删 created_at 超过 TTL 的行（sqlite）；memory 路径沿用 _gc（此处仅 sqlite）。"""
    if not _use_sqlite():
        return
    t = _now() if now is None else now
    _db.execute("DELETE FROM approvals_task WHERE created_at < ?", (t - TTL_S,))


def _ensure_params_hash_col() -> None:
    """存量库迁移：旧 approvals_task 无 params_hash 列时补列（默认空串）。"""
    try:
        cols = {str(r.get("name")) for r in _db.query("PRAGMA table_info(approvals_task)")}
        if cols and "params_hash" not in cols:
            _db.execute(
                "ALTER TABLE approvals_task ADD COLUMN params_hash TEXT NOT NULL DEFAULT ''")
    except Exception:  # noqa: BLE001 — 并发迁移撞列等不阻断请求
        pass


def ensure_schema(now: Optional[float] = None) -> bool:
    """启动期建表 + 过期清理。db 未开/ memory 模式返回 False（不抛，保启动不挂）。"""
    if not _use_sqlite():
        return False
    _db.execute_script(_STORE_TABLE_SQL)
    _ensure_params_hash_col()
    prune(now)
    return True


def _ensure_sqlite(now: Optional[float] = None) -> None:
    _db.execute_script(_STORE_TABLE_SQL)
    _ensure_params_hash_col()
    prune(now)


def _row_to_rec(row: Dict[str, Any]) -> Dict[str, Any]:
    def _loads(v: Any) -> Any:
        try:
            d = json.loads(v or "{}")
            return d if isinstance(d, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {"id": row["id"], "method": row["method"], "path": row["path"],
            "actor": row["actor"], "reason": row["reason"],
            "preview": _loads(row.get("preview_json")), "link": _loads(row.get("link_json")),
            "state": row["state"], "ticket": None, "ticket_hash": row.get("ticket_hash"),
            "by": row.get("by"), "created_at": float(row["created_at"]),
            "decided_at": (float(row["decided_at"]) if row.get("decided_at") is not None else None),
            "consumed_at": (float(row["consumed_at"]) if row.get("consumed_at") is not None else None),
            "params_hash": str(row.get("params_hash") or "")}


def _fetch_sqlite(aid: str) -> Optional[Dict[str, Any]]:
    rows = _db.query("SELECT %s FROM approvals_task WHERE id=?" % ",".join(_AT_COLS), (aid,))
    return _row_to_rec(rows[0]) if rows else None


def _now() -> float:
    return time.time()


def reset() -> None:
    """测试用：清空存储（sqlite 模式清表，memory 模式清字典；两者都清防串扰）。"""
    with _lock:
        _store.clear()
    if _use_sqlite():
        _ensure_sqlite()
        _db.execute("DELETE FROM approvals_task")


def _gc(now: Optional[float] = None) -> None:
    """清掉超时的 pending / 已消费或过期的票据。**必须持锁调用。**"""
    t = _now() if now is None else now
    for aid in [a for a, r in _store.items() if t - r["created_at"] > TTL_S]:
        _store.pop(aid, None)


def create(method: str, path: str, actor: str, reason: str,
           preview: Optional[Dict[str, Any]] = None, now: Optional[float] = None,
           ctx: Optional[Dict[str, str]] = None, params_hash: str = "") -> Dict[str, Any]:
    """建一条 pending 审批。返回**对外可见**的记录（**绝不含 ticket**）。

    P3（2026-12-08）：新增 `ctx` —— 把「这条审批是谁发起的」带上，供面板按
    来源筛选与冒泡。涉及的键：
      task_id / run_id / session_id / agent / parent  —— 任一或全部可缺

    ❗ 为什么是**可选参数而非必填**：存量调用点（`writeauth.py:362`）拿不到
    task/run 上下文（hub 的 agent 是 pty 终端，不是任务执行器）——它发起的审批
    天然就是「无关联」。把 ctx 做成必填会让这个真实场景无法调用，只能被迫填假值，
    那就变成了「字段有了、语义是编的」，比没有更糟。

    ❗ 为什么**不**做「子任务审批冒泡到父线程」：acpgw 能冒泡是因为它一个进程管
    所有 ACP 会话、持有完整调用树。hub 这边没有这个树（`task_runs.parent_run_id`
    只用于重拆轮次，与审批无连接）。真要冒泡得先建「审批→任务」的写入链路，
    而当前**没有任何调用方会提供 task_id** —— 做了就是一段永不执行的分支。
    先把字段留好、把真实来源记下，等有调用方再谈冒泡。
    """
    t = _now() if now is None else now
    if _use_sqlite():
        _ensure_sqlite(t)
        link0 = {k: str(v) for k, v in (ctx or {}).items() if v}
        cnt = _db.query("SELECT COUNT(*) AS n FROM approvals_task")[0]["n"]
        if cnt >= _MAX_PENDING:  # 与 memory 路径同口径：丢最老的
            _db.execute("DELETE FROM approvals_task WHERE id IN "
                        "(SELECT id FROM approvals_task ORDER BY created_at ASC LIMIT ?)",
                        (int(cnt) - _MAX_PENDING + 1,))
        aid0 = _secrets.token_urlsafe(12)
        _db.execute(
            "INSERT INTO approvals_task(id,method,path,actor,reason,preview_json,link_json,"
            "state,created_at,params_hash) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid0, method.upper(), path, actor, reason,
             json.dumps(preview or {}, ensure_ascii=False, default=str),
             json.dumps(link0, ensure_ascii=False, default=str), "pending", float(t),
             str(params_hash or "")))
        return _public(_fetch_sqlite(aid0))
    aid = _secrets.token_urlsafe(12)
    link = {k: str(v) for k, v in (ctx or {}).items() if v}
    with _lock:
        _gc(t)
        if len(_store) >= _MAX_PENDING:
            # 溢出时丢**最老的 pending**（不是最新的）：审批队列不该因为刷请求而
            # 让刚提交的那条消失——那会让正常用户在忙时永远批不上。
            oldest = min(_store, key=lambda k: _store[k]["created_at"])
            _store.pop(oldest, None)
        _store[aid] = {"id": aid, "method": method.upper(), "path": path, "actor": actor,
                       "reason": reason, "preview": preview or {}, "link": link,
                       "state": "pending", "ticket": None, "by": None,
                       "created_at": t, "decided_at": None, "consumed_at": None,
                       "params_hash": str(params_hash or "")}
        return public(aid)


def _public(rec: Dict[str, Any]) -> Dict[str, Any]:
    return {k: rec[k] for k in ("id", "method", "path", "actor", "reason", "preview",
                                "link", "state", "by", "created_at") if k in rec}


def public(aid: str) -> Dict[str, Any]:
    """对外视图：**永不含 ticket**（ticket 只在 approve 的回包里出现一次）。"""
    if _use_sqlite():
        _ensure_sqlite()
        rec = _fetch_sqlite(aid)
        return _public(rec) if rec else {}
    rec = _store.get(aid)
    return _public(rec) if rec else {}


def get(aid: str) -> Optional[Dict[str, Any]]:
    if _use_sqlite():
        _ensure_sqlite()
        return _fetch_sqlite(aid)
    with _lock:
        _gc()
        rec = _store.get(aid)
        return dict(rec) if rec else None


def pending(limit: int = 50) -> List[Dict[str, Any]]:
    if _use_sqlite():
        _ensure_sqlite()
        rows = _db.query("SELECT %s FROM approvals_task WHERE state='pending' "
                         "ORDER BY created_at ASC LIMIT ?" % ",".join(_AT_COLS),
                         (int(limit),))
        return [_public(_row_to_rec(r)) for r in rows]
    with _lock:
        _gc()
        rows = [r for r in _store.values() if r["state"] == "pending"]
    rows.sort(key=lambda r: r["created_at"])
    return [_public(r) for r in rows[:limit]]


def approve(aid: str, by: str = "user", now: Optional[float] = None) -> Dict[str, Any]:
    """批准 → 签发**一次性** ticket。返回 `{approval, ticket}`（ticket 仅此一次回包）。

    幂等边界：已批准过的再批一次 → 走 `raise HTTPException(409)`（由路由层转）。
    **不换发新 ticket** —— 换发等于给「重放」开了后门。
    """
    t = _now() if now is None else now
    if _use_sqlite():
        _ensure_sqlite(t)
        rec0 = _fetch_sqlite(aid)
        if not rec0:
            raise KeyError(aid)
        if rec0["state"] != "pending":
            raise ValueError("审批已处于 %s，不可重复批准" % rec0["state"])
        tk = _secrets.token_urlsafe(24)
        n = _db.execute(
            "UPDATE approvals_task SET state='approved',ticket_hash=?,by=?,decided_at=? "
            "WHERE id=? AND state='pending'",
            (_ticket_hash(tk), by, float(t), aid))
        if n != 1:  # 并发下状态已被改走：重读给准确冲突态，不换发新票
            cur = _fetch_sqlite(aid)
            raise ValueError("审批已处于 %s，不可重复批准" % (cur["state"] if cur else "gone"))
        return {"approval": _public(_fetch_sqlite(aid)), "ticket": tk}
    with _lock:
        _gc(t)
        rec = _store.get(aid)
        if not rec:
            raise KeyError(aid)
        if rec["state"] != "pending":
            raise ValueError("审批已处于 %s，不可重复批准" % rec["state"])
        rec["state"] = "approved"
        rec["ticket"] = _secrets.token_urlsafe(24)
        rec["by"] = by
        rec["decided_at"] = t
        return {"approval": _public(rec), "ticket": rec["ticket"]}


def deny(aid: str, reason: str = "", by: str = "user", now: Optional[float] = None) -> Dict[str, Any]:
    t = _now() if now is None else now
    if _use_sqlite():
        _ensure_sqlite(t)
        rec0 = _fetch_sqlite(aid)
        if not rec0:
            raise KeyError(aid)
        if rec0["state"] != "pending":
            raise ValueError("审批已处于 %s，不可驳回" % rec0["state"])
        new_reason = ("%s｜驳回：%s" % (rec0["reason"], reason)) if reason else rec0["reason"]
        n = _db.execute(
            "UPDATE approvals_task SET state='denied',by=?,decided_at=?,reason=? "
            "WHERE id=? AND state='pending'", (by, float(t), new_reason, aid))
        if n != 1:
            cur = _fetch_sqlite(aid)
            raise ValueError("审批已处于 %s，不可驳回" % (cur["state"] if cur else "gone"))
        return _public(_fetch_sqlite(aid))
    with _lock:
        _gc(t)
        rec = _store.get(aid)
        if not rec:
            raise KeyError(aid)
        if rec["state"] != "pending":
            raise ValueError("审批已处于 %s，不可驳回" % rec["state"])
        rec["state"] = "denied"
        rec["by"] = by
        rec["decided_at"] = t
        if reason:
            rec["reason"] = "%s｜驳回：%s" % (rec["reason"], reason)
        return _public(rec)


def verify_and_consume(aid: str, ticket: str, method: str, path: str, actor: str,
                       now: Optional[float] = None,
                       params_hash: Optional[str] = None) -> Tuple[bool, str]:
    """校验并**消费**票据（单次）。返回 (是否放行, 原因)。

    六道闸缺一不可：
      1. 审批存在且 state=approved；
      2. ticket 恒定时间比较（`compare_digest`）；
      3. TTL 内；
      4. **绑定三元组** (method, path, actor) 逐一相等 —— 票据不可挪用到别的路径/他人；
      5. **绑定参数摘要**（审批创建时带 params_hash 才强制；旧记录无摘要且调用方
         未传摘要时保持兼容，传了则拒）；
      6. 未被消费过（消费即置 consumed）。
    """
    t = _now() if now is None else now
    if _use_sqlite():
        _ensure_sqlite(t)
        rec0 = _fetch_sqlite(aid)
        if not rec0:
            return False, "审批不存在或已过期"
        if rec0["consumed_at"] is not None:
            return False, "票据已被使用过（一次性）"
        if rec0["state"] != "approved":
            return False, "审批状态为 %s（需先 /approve）" % rec0["state"]
        if t - (rec0["decided_at"] or rec0["created_at"]) > TTL_S:
            return False, "票据超出 TTL（%.0fs）" % TTL_S
        if not ticket or not _secrets.compare_digest(_ticket_hash(str(ticket)),
                                                     str(rec0["ticket_hash"] or "")):
            return False, "票据不匹配"
        if rec0["method"] != method.upper() or rec0["path"] != path:
            return False, "票据绑定的动作不符（%s %s）" % (rec0["method"], rec0["path"])
        if rec0["actor"] != actor:
            return False, "票据绑定的身份不符"
        stored_ph = str(rec0.get("params_hash") or "")
        if stored_ph or params_hash is not None:
            if (not stored_ph or params_hash is None
                    or not _secrets.compare_digest(stored_ph, str(params_hash))):
                return False, "票据绑定的参数不符"
        # 单次消费靠条件 UPDATE 原子完成：并发双消费只有一个 rowcount=1。
        n = _db.execute(
            "UPDATE approvals_task SET state='consumed',consumed_at=? "
            "WHERE id=? AND state='approved' AND consumed_at IS NULL", (float(t), aid))
        if n != 1:
            return False, "票据已被使用过（一次性）"
        return True, "已批准"
    with _lock:
        _gc(t)
        rec = _store.get(aid)
        if not rec:
            return False, "审批不存在或已过期"
        if rec["consumed_at"] is not None:
            return False, "票据已被使用过（一次性）"
        if rec["state"] != "approved":
            return False, "审批状态为 %s（需先 /approve）" % rec["state"]
        if t - (rec["decided_at"] or rec["created_at"]) > TTL_S:
            return False, "票据超出 TTL（%.0fs）" % TTL_S
        if not ticket or not _secrets.compare_digest(str(ticket), str(rec["ticket"] or "")):
            return False, "票据不匹配"
        if rec["method"] != method.upper() or rec["path"] != path:
            return False, "票据绑定的动作不符（%s %s）" % (rec["method"], rec["path"])
        if rec["actor"] != actor:
            return False, "票据绑定的身份不符"
        stored_ph = str(rec.get("params_hash") or "")
        if stored_ph or params_hash is not None:
            if (not stored_ph or params_hash is None
                    or not _secrets.compare_digest(stored_ph, str(params_hash))):
                return False, "票据绑定的参数不符"
        rec["state"] = "consumed"
        rec["consumed_at"] = t
        return True, "已批准"


def split_header(value: str) -> Tuple[str, str]:
    """`x-hub-approval: <id>:<ticket>` → (id, ticket)。格式非法一律 ("", "")。"""
    v = (value or "").strip()
    if v.count(":") != 1:
        return "", ""
    aid, tk = v.split(":", 1)
    return aid.strip(), tk.strip()


# ── 读端 / 决定端（P-A-C-V 的 A）─────────────────────────────────────
class DecisionIn(BaseModel):
    reason: str = Field(default="", max_length=300)


@router.get("/api/approvals")
async def list_approvals(request: Request, limit: int = Query(default=50, le=_MAX_PENDING),
                        agent: str = "", task: str = ""):
    """待批准队列（只读）。**故意不列已决定的** —— 队列页只关心还要不要人动手。

    P3：可按 `agent` / `task` 过滤（对应 `link` 里的来源字段），方便面板做
    「只看某个 agent 的待审批」。两者都不传 ⇒ 与历史逐字相同。
    """
    rows = pending(limit)
    if agent:
        rows = [r for r in rows if (r.get("link") or {}).get("agent") == agent]
    if task:
        rows = [r for r in rows if (r.get("link") or {}).get("task_id") == task]

    # P3：可见面按身份收窄。admin 看全量；普通用户只看**自己发起的**（actor 匹配）。
    # 为什么不是「全部只读给所有人」：审批的 preview 含请求体片段（已脱敏但仍是
    # 别人的请求内容），越权可见就是横向信息泄露。
    u = getattr(request.state, "user", None)
    if not (u and u.get("is_admin")):
        me = ("user:%s" % u["username"]) if u else "anonymous"
        rows = [r for r in rows if r.get("actor") == me]
    return {"pending": rows, "count": len(rows), "ttl_s": TTL_S,
            "ask_prefixes": list(configured_prefixes())}


@router.post("/api/approvals/{aid}/approve")
async def approve_one(aid: str, request: Request):
    """批准一条审批。

    P3（2026-12-08）两个收紧：
    ① **必须已登录**（cookie/basic 解析出身份），匿名不能批。
       此前该端点只靠上游 write_gate 的 scope 声明（`HUB_AUTHZ_ENFORCE` 默认关
       = 不生效），而 ask 面默认空集 ⇒ 实际上等于无人把守。
    ② **批准人记真实身份**，不再是写死的 `user:approve-endpoint`。
       为什么重要：`by` 是审计字段，写死等于事后分不清“谁批的”——这正是
       「最贵的故障形态是静默不可用」的反面：静默错误归因。

    至于“是否必须 admin”：**不做 admin 硬门槛**。理由：审批的对象是「阻塞中的
    请求」，让发起人自己能批才是主场景（人在终端里就等这个）；强行只允许 admin
    会让普通会话卡死等一个可能不在线的人。真正防越权的是「只能看见自己的」
    （见 list 端点）与 scope 声明（`hub.ops.write`）。
    """
    u = getattr(request.state, "user", None)
    if not u:
        raise HTTPException(401, "审批需要登录身份（不接受匿名批准）")
    by = "user:%s" % u["username"]
    try:
        out = approve(aid, by=by)
    except KeyError:
        raise HTTPException(404, "审批不存在或已过期")
    except ValueError as e:
        # 409 而不是 400：状态冲突是**幂等**语义，客户端据 409 就不再重试批准。
        raise HTTPException(409, str(e))
    # ticket 只在这一次回包里出现；本仓库其余地方（日志/审计）一律只见 id。
    return {"ok": True, "approval": out["approval"], "ticket": out["ticket"],
            "use": "重发原请求时带头 %s: %s:%s" % (APPROVAL_HEADER, aid, out["ticket"])}


@router.post("/api/approvals/{aid}/deny")
async def deny_one(aid: str, request: Request, body: DecisionIn = DecisionIn()):
    """拒绝一条审批。同 approve 的身份要求（必须已登录）。"""
    u = getattr(request.state, "user", None)
    if not u:
        raise HTTPException(401, "审批需要登录身份（不接受匿名拒绝）")
    try:
        return {"ok": True, "approval": deny(aid, reason=body.reason,
                                              by="user:%s" % u["username"])}
    except KeyError:
        raise HTTPException(404, "审批不存在或已过期")
    except ValueError as e:
        raise HTTPException(409, str(e))