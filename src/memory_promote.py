"""记忆晋升流程 M1→M2→M3（T5-03，2026-12-20）。

- M1→M2：查重 → 提炼结论 → 关联证据 → 确认后写入 M2；
- M2→M3：长期性 + 稳定事实 + 引用（citation_ref） + **人工审批**，晋升行 kind='promoted'
  永不自动覆盖（不被近似去重 supersede、不被容量淘汰、不走 L1 删除接口）。

所有晋升写入都落 `memory_versions` 版本记录；审批走 approvals 单次票据，缺票据直接 403。
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

import approvals
import db
import memory_archive
import writeauth

router = APIRouter()

PROMOTE_M3_PATH = "/api/memory/promote/m3"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_schema() -> None:
    db.execute_script(
        "CREATE TABLE IF NOT EXISTS memory_promotions ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " source_memory_id INTEGER NOT NULL,"
        " target_memory_id INTEGER,"
        " from_layer TEXT NOT NULL,"
        " to_layer TEXT NOT NULL,"
        " status TEXT NOT NULL DEFAULT 'pending_confirm',"
        " conclusion TEXT NOT NULL DEFAULT '',"
        " evidence_json TEXT NOT NULL DEFAULT '[]',"
        " dedup_of INTEGER,"
        " approver TEXT NOT NULL DEFAULT '',"
        " approval_id TEXT NOT NULL DEFAULT '',"
        " category TEXT NOT NULL DEFAULT 'fact',"
        " agent TEXT NOT NULL DEFAULT '',"
        " citation_ref TEXT NOT NULL DEFAULT '',"
        " created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL,"
        " confirmed_at TEXT);"
        "CREATE TABLE IF NOT EXISTS memory_versions ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " memory_id INTEGER NOT NULL,"
        " version INTEGER NOT NULL,"
        " layer TEXT NOT NULL,"
        " category TEXT NOT NULL DEFAULT '',"
        " content TEXT NOT NULL DEFAULT '',"
        " citation_ref TEXT NOT NULL DEFAULT '',"
        " evidence_json TEXT NOT NULL DEFAULT '[]',"
        " actor TEXT NOT NULL DEFAULT '',"
        " action TEXT NOT NULL,"
        " promotion_id INTEGER,"
        " created_at TEXT NOT NULL);"
        "CREATE INDEX IF NOT EXISTS idx_memory_versions_mid"
        " ON memory_versions(memory_id, version);"
        "CREATE INDEX IF NOT EXISTS idx_memory_promotions_src"
        " ON memory_promotions(source_memory_id);"
    )
    with db._lock:
        cols = {r[1] for r in db._conn.execute("PRAGMA table_info(memories)")}
        if "memory_layer" not in cols:
            db._conn.execute("ALTER TABLE memories ADD COLUMN memory_layer TEXT")
        # citation_ref 正常由 memory_archive 导入时补列；这里再兜一次，
        # 保证只 import memory_promote（或晚于 init_db 导入）时列也在。
        if "citation_ref" not in cols:
            db._conn.execute("ALTER TABLE memories ADD COLUMN citation_ref TEXT")
        db._conn.commit()


def _source_row(mid: int, layer: str, label: str) -> Dict[str, Any]:
    rows = db.query("SELECT * FROM memories WHERE id=?", (mid,))
    if not rows or rows[0].get("status") != "active":
        raise HTTPException(404, f"源记忆不存在或已失效: {mid}")
    row = rows[0]
    if row.get("layer") != layer:
        raise HTTPException(400, f"{label} 晋升源必须是 {layer} 层记录")
    return row


def _clean_evidence(evidence: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    for e in evidence or []:
        s = str(e).strip()
        if s:
            out.append(s[:200])
    return out[:50]


def _insert_version(memory_id: int, version: int, layer: str, category: str,
                    content: str, citation_ref: str, evidence_json: str,
                    actor: str, action: str, promotion_id: Optional[int],
                    now: str) -> None:
    db.execute(
        "INSERT INTO memory_versions(memory_id, version, layer, category, content, "
        "citation_ref, evidence_json, actor, action, promotion_id, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (memory_id, version, layer, category, content, citation_ref, evidence_json,
         actor, action, promotion_id, now))


def _get_promotion(pid: int) -> Dict[str, Any]:
    rows = db.query("SELECT * FROM memory_promotions WHERE id=?", (pid,))
    if not rows:
        raise HTTPException(404, "promotion not found")
    return rows[0]


class PromoteM2In(BaseModel):
    source_memory_id: int
    conclusion: str = Field(min_length=1, max_length=8000)
    category: str = "fact"
    evidence: List[str] = Field(default_factory=list)
    agent: str = ""


class PromoteM2ConfirmIn(BaseModel):
    promotion_id: int


class PromoteM3In(BaseModel):
    source_memory_id: int
    long_term: bool = False
    stable_fact: bool = False
    citation_ref: Any = None
    note: str = ""


@router.post("/api/memory/promote/m2")
async def promote_m1_to_m2(body: PromoteM2In, request: Request):
    """M1→M2 第一步：提炼结论 + 关联证据 + 查重，返回待确认晋升单。"""
    _ensure_schema()
    evidence = _clean_evidence(body.evidence)
    if not evidence:
        raise HTTPException(400, "M1→M2 必须关联证据（evidence: 源记忆 id/会话 id 列表）")
    if body.category not in memory_archive._CATEGORIES:
        raise HTTPException(400, f"category 必须是 {list(memory_archive._CATEGORIES)} 之一")
    src = _source_row(body.source_memory_id, "L1", "M1→M2")
    agent = (body.agent or "").strip()
    if agent and agent not in memory_archive.known_agents():
        raise HTTPException(400, f"未知 agent: {agent}")
    if not agent:
        agent = str(src.get("agent_id") or src.get("source") or "").strip()
    conclusion = memory_archive._scrub(body.conclusion.strip())
    chash = memory_archive.content_hash(conclusion)
    dup = db.query(
        "SELECT id FROM memories WHERE layer='M2' AND content_hash=? AND status='active' "
        "ORDER BY id DESC LIMIT 1", (chash,))
    dedup_of = int(dup[0]["id"]) if dup else None
    now = _now()
    with db._lock:
        cur = db._conn.execute(
            "INSERT INTO memory_promotions(source_memory_id, from_layer, to_layer, status, "
            "conclusion, evidence_json, dedup_of, category, agent, created_at, updated_at) "
            "VALUES(?, 'M1', 'M2', 'pending_confirm', ?, ?, ?, ?, ?, ?, ?)",
            (body.source_memory_id, conclusion,
             json.dumps(evidence, ensure_ascii=False), dedup_of, body.category,
             agent, now, now))
        db._conn.commit()
        pid = int(cur.lastrowid)
    db.log_asset_event("memory_promote", str(pid), "create",
                       writeauth.actor_of(request),
                       {"step": "prepare_m2", "source": body.source_memory_id,
                        "dedup_of": dedup_of})
    return {"promotion_id": pid, "status": "pending_confirm", "from_layer": "M1",
            "to_layer": "M2", "source_memory_id": body.source_memory_id,
            "dedup_of": dedup_of, "chars": len(conclusion)}


@router.post("/api/memory/promote/m2/confirm")
async def confirm_m1_to_m2(body: PromoteM2ConfirmIn, request: Request):
    """M1→M2 第二步：确认后写入 M2 并记录版本。命中重复则指向已有 M2，不另插。"""
    _ensure_schema()
    prom = _get_promotion(body.promotion_id)
    if prom["status"] == "confirmed":
        return {"status": "already_confirmed", "promotion_id": prom["id"],
                "target_memory_id": prom["target_memory_id"]}
    if prom["status"] != "pending_confirm":
        raise HTTPException(409, f"晋升单状态不可确认: {prom['status']}")
    now = _now()
    actor = writeauth.actor_of(request)
    conclusion = prom["conclusion"]
    chash = memory_archive.content_hash(conclusion)
    dedup_id = prom.get("dedup_of")
    if dedup_id:
        row = db.query("SELECT id FROM memories WHERE id=? AND layer='M2' AND status='active'",
                       (dedup_id,))
        if not row:
            dedup_id = None
    if not dedup_id:
        dup = db.query(
            "SELECT id FROM memories WHERE layer='M2' AND content_hash=? AND status='active' "
            "ORDER BY id DESC LIMIT 1", (chash,))
        dedup_id = int(dup[0]["id"]) if dup else None
    if dedup_id:
        db.execute(
            "UPDATE memory_promotions SET status='confirmed', target_memory_id=?, "
            "dedup_of=?, confirmed_at=?, updated_at=? WHERE id=?",
            (int(dedup_id), int(dedup_id), now, now, prom["id"]))
        return {"status": "duplicate", "promotion_id": prom["id"],
                "target_memory_id": int(dedup_id), "dedup_of": int(dedup_id)}
    sh = memory_archive.simhash(conclusion)
    with db._lock:
        cur = db._conn.execute(
            "INSERT INTO memories(layer, memory_layer, category, content, source, session_id, "
            "status, created_at, updated_at, content_hash, simhash, superseded_by, kind, "
            "citation_ref, source_ref, project_id, agent_id, confidence, version) "
            "VALUES('M2', 'M2', ?, ?, ?, NULL, 'active', ?, ?, ?, ?, NULL, 'promoted', "
            "'', ?, NULL, ?, NULL, 1)",
            (prom["category"], conclusion, prom["agent"] or "promotion", now, now,
             chash, sh, f"promotion:{prom['id']}", prom["agent"] or ""))
        db._conn.commit()
        new_id = int(cur.lastrowid)
        db._conn.execute("UPDATE memories SET memory_id=? WHERE id=?",
                         (f"mem-{new_id}", new_id))
        db._conn.commit()
    _insert_version(new_id, 1, "M2", prom["category"], conclusion, "",
                    prom["evidence_json"], actor, "promote_m1_to_m2", prom["id"], now)
    db.execute(
        "UPDATE memory_promotions SET status='confirmed', target_memory_id=?, "
        "confirmed_at=?, updated_at=? WHERE id=?",
        (new_id, now, now, prom["id"]))
    db.log_asset_event("memory_promote", str(prom["id"]), "create", actor,
                       {"step": "confirm_m2", "target": new_id, "version": 1})
    return {"status": "confirmed", "promotion_id": prom["id"],
            "target_memory_id": new_id, "version": 1}


def _parse_citation(raw: Any) -> Dict[str, str]:
    if isinstance(raw, dict):
        citation = raw
    elif raw is None or isinstance(raw, str):
        s = (raw or "").strip()
        if not s:
            citation = {}
        else:
            try:
                citation = json.loads(s)
            except json.JSONDecodeError as e:
                raise HTTPException(
                    400, "citation_ref 必须是含 source_id/session_id/task_id 与 summary_hash 的 JSON"
                ) from e
    else:
        raise HTTPException(400, "citation_ref 格式非法")
    if not isinstance(citation, dict):
        raise HTTPException(
            400, "M2→M3 晋升必须带 citation_ref（source_id + summary_hash）")
    source_id = str(citation.get("source_id") or citation.get("session_id") or
                    citation.get("task_id") or "").strip()
    summary_hash = str(citation.get("summary_hash") or "").strip()
    if not source_id or not summary_hash:
        raise HTTPException(
            400, "M2→M3 晋升必须带 citation_ref（source_id + summary_hash）")
    return {"source_id": source_id, "summary_hash": summary_hash}


def _require_m3_approval(request: Request):
    """校验并（必要时）消费 M3 晋升审批票据；任何一项不符都 403。"""
    raw = request.headers.get(approvals.APPROVAL_HEADER, "")
    aid, tk = approvals.split_header(raw)
    if not aid or not tk:
        raise HTTPException(403, "M2→M3 晋升必须人工审批：缺少 x-hub-approval 票据")
    actor = writeauth.actor_of(request)
    rec = approvals.get(aid)
    if not rec:
        raise HTTPException(403, "审批单不存在")
    if rec.get("method") != "POST" or rec.get("path") != PROMOTE_M3_PATH:
        raise HTTPException(403, "审批单与操作不匹配")
    if rec.get("actor") != actor:
        raise HTTPException(403, "审批单与操作者不匹配")
    consumed = getattr(request.state, "approval_consumed", None)
    if isinstance(consumed, dict) and consumed.get("id") == aid \
            and consumed.get("path") == PROMOTE_M3_PATH \
            and consumed.get("actor") == actor:
        return rec, aid
    ok, why = approvals.verify_and_consume(
        aid, tk, "POST", PROMOTE_M3_PATH, actor)
    if not ok:
        raise HTTPException(403, f"审批票据校验失败：{why}")
    return rec, aid


@router.post("/api/memory/promote/m3")
async def promote_m2_to_m3(body: PromoteM3In, request: Request):
    """M2→M3：长期性 + 稳定事实 + 引用 + 人工审批；永不自动覆盖已有 M3。"""
    _ensure_schema()
    rec, aid = _require_m3_approval(request)
    if body.long_term is not True:
        raise HTTPException(400, "M2→M3 晋升必须确认长期性（long_term=true）")
    if body.stable_fact is not True:
        raise HTTPException(400, "M2→M3 晋升必须确认稳定事实（stable_fact=true）")
    citation = _parse_citation(body.citation_ref)
    src = _source_row(body.source_memory_id, "M2", "M2→M3")
    content = memory_archive._scrub(str(src.get("content") or "").strip())
    if not content:
        raise HTTPException(400, "源 M2 记忆正文为空")
    category = str(src.get("category") or "fact")
    agent = str(src.get("agent_id") or "")
    actor = writeauth.actor_of(request)
    approver = str(rec.get("by") or "user")
    cit_json = json.dumps(citation, ensure_ascii=False)
    now = _now()
    with db._lock:
        cur = db._conn.execute(
            "INSERT INTO memory_promotions(source_memory_id, from_layer, to_layer, status, "
            "conclusion, evidence_json, approver, approval_id, category, agent, citation_ref, "
            "created_at, updated_at) "
            "VALUES(?, 'M2', 'M3', 'pending_confirm', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (body.source_memory_id, content,
             json.dumps([str(body.source_memory_id)], ensure_ascii=False),
             approver, aid, category, agent, cit_json, now, now))
        db._conn.commit()
        pid = int(cur.lastrowid)

    chash = memory_archive.content_hash(content)
    dup = db.query(
        "SELECT id FROM memories WHERE layer='ARCH' AND content_hash=? AND status='active' "
        "ORDER BY id DESC LIMIT 1", (chash,))
    if dup:
        target = int(dup[0]["id"])
        db.execute(
            "UPDATE memory_promotions SET status='confirmed', target_memory_id=?, "
            "dedup_of=?, confirmed_at=?, updated_at=? WHERE id=?",
            (target, target, now, now, pid))
        return {"status": "duplicate", "promotion_id": pid, "target_memory_id": target,
                "id": target, "approval_id": aid, "approver": approver}

    sh = memory_archive.simhash(content)
    with db._lock:
        cur = db._conn.execute(
            "INSERT INTO memories(layer, memory_layer, category, content, source, session_id, "
            "status, created_at, updated_at, content_hash, simhash, superseded_by, kind, "
            "citation_ref, source_ref, project_id, agent_id, confidence, version) "
            "VALUES('ARCH', 'M3', ?, ?, 'promotion', NULL, 'active', ?, ?, ?, ?, NULL, "
            "'promoted', ?, ?, NULL, ?, NULL, 1)",
            (category, content, now, now, chash, sh, cit_json, f"promotion:{pid}",
             agent or "promotion"))
        db._conn.commit()
        new_id = int(cur.lastrowid)
        db._conn.execute("UPDATE memories SET memory_id=? WHERE id=?",
                         (f"mem-{new_id}", new_id))
        db._conn.commit()
    ev = json.dumps([str(body.source_memory_id)], ensure_ascii=False)
    _insert_version(new_id, 1, "M3", category, content, cit_json, ev, actor,
                    "promote_m2_to_m3", pid, now)
    src_ver = int(src.get("version") or 0) + 1
    db.execute(
        "UPDATE memories SET status='superseded', superseded_by=?, version=?, updated_at=? "
        "WHERE id=? AND status='active'", (new_id, src_ver, now, body.source_memory_id))
    _insert_version(body.source_memory_id, src_ver, "M2", category, content, cit_json,
                    ev, actor, "promoted_to_m3", pid, now)
    db.execute(
        "UPDATE memory_promotions SET status='confirmed', target_memory_id=?, "
        "confirmed_at=?, updated_at=? WHERE id=?", (new_id, now, now, pid))
    db.log_asset_event("memory_promote", str(pid), "create", actor,
                       {"step": "promote_m3", "source": body.source_memory_id,
                        "target": new_id, "approval_id": aid, "approver": approver})
    return {"status": "promoted", "promotion_id": pid, "source_memory_id":
            body.source_memory_id, "target_memory_id": new_id, "version": 1,
            "layer": "M3", "approval_id": aid, "approver": approver,
            "citation_ref": citation}


@router.get("/api/memory/promotions")
async def list_promotions(source_memory_id: Optional[int] = None,
                          target_memory_id: Optional[int] = None,
                          status: Optional[str] = None,
                          limit: int = Query(default=50, le=200)):
    _ensure_schema()
    where, params = "WHERE 1=1", []
    if source_memory_id is not None:
        where += " AND source_memory_id=?"
        params.append(source_memory_id)
    if target_memory_id is not None:
        where += " AND target_memory_id=?"
        params.append(target_memory_id)
    if status:
        where += " AND status=?"
        params.append(status)
    rows = db.query("SELECT * FROM memory_promotions " + where +
                    " ORDER BY id DESC LIMIT ?", tuple(params + [limit]))
    items = []
    for r in rows:
        d = dict(r)
        try:
            d["evidence"] = json.loads(d.pop("evidence_json") or "[]")
        except (ValueError, TypeError):
            d["evidence"] = []
        if d.get("citation_ref"):
            try:
                d["citation"] = json.loads(d["citation_ref"])
            except (ValueError, TypeError):
                pass
        items.append(d)
    return {"count": len(items), "items": items}


@router.get("/api/memory/versions")
async def list_versions(mid: Optional[int] = None,
                        limit: int = Query(default=100, le=500)):
    _ensure_schema()
    if mid is not None:
        rows = db.query(
            "SELECT * FROM memory_versions WHERE memory_id=? ORDER BY version ASC, id ASC "
            "LIMIT ?", (mid, limit))
    else:
        rows = db.query(
            "SELECT * FROM memory_versions ORDER BY id DESC LIMIT ?", (limit,))
    items = []
    for r in rows:
        d = dict(r)
        try:
            d["evidence"] = json.loads(d.pop("evidence_json") or "[]")
        except (ValueError, TypeError):
            d["evidence"] = []
        if d.get("citation_ref"):
            try:
                d["citation"] = json.loads(d["citation_ref"])
            except (ValueError, TypeError):
                pass
        items.append(d)
    return {"count": len(items), "items": items}
