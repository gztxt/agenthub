"""Project Hub（T4-01..T4-05）：统一项目模型、项目上下文、链路关联、标准工作流、交付中心。

设计约束：
- import 期不碰数据库（ensure_schema 懒加载，_ensured + 锁）；
- 写路由显式走 writeauth.decide_req（403/401/503 与其它模块一致）；
- 知识库只存引用不存正文（knowledge_refs / design_docs / specs 白名单键校验）；
- 幂等迁移：与 localprojects / githubprojects 输出结构兼容，重复迁移不产生重复行。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import approvals
import db
import writeauth

router = APIRouter(tags=["projectshub"])

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    project_id      TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    objectives      TEXT NOT NULL DEFAULT '[]',
    status          TEXT NOT NULL DEFAULT 'active',
    local_path      TEXT NOT NULL DEFAULT '',
    github_repo     TEXT NOT NULL DEFAULT '',
    knowledge_refs  TEXT NOT NULL DEFAULT '[]',
    memory_scope    TEXT NOT NULL DEFAULT '',
    agent_team      TEXT NOT NULL DEFAULT '[]',
    permissions     TEXT NOT NULL DEFAULT '{}',
    source          TEXT NOT NULL DEFAULT 'manual',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_projects_local_path
    ON projects(local_path) WHERE local_path <> '';
CREATE UNIQUE INDEX IF NOT EXISTS ux_projects_github_repo
    ON projects(github_repo) WHERE github_repo <> '';
CREATE TABLE IF NOT EXISTS project_context (
    project_id    TEXT PRIMARY KEY,
    goal          TEXT NOT NULL DEFAULT '',
    requirements  TEXT NOT NULL DEFAULT '[]',
    design_docs   TEXT NOT NULL DEFAULT '[]',
    specs         TEXT NOT NULL DEFAULT '[]',
    progress      TEXT NOT NULL DEFAULT '',
    done          TEXT NOT NULL DEFAULT '[]',
    todo          TEXT NOT NULL DEFAULT '[]',
    risks         TEXT NOT NULL DEFAULT '[]',
    decisions     TEXT NOT NULL DEFAULT '[]',
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_goals (
    goal_id      TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL,
    title        TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'open',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_plans (
    plan_id      TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL,
    goal_id      TEXT NOT NULL DEFAULT '',
    title        TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'draft',
    run_id       TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_run_links (
    project_id  TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    goal_id     TEXT NOT NULL DEFAULT '',
    plan_id     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    PRIMARY KEY (project_id, run_id)
);
CREATE TABLE IF NOT EXISTS project_artifacts (
    artifact_id  TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL,
    run_id       TEXT NOT NULL DEFAULT '',
    task_id      TEXT NOT NULL DEFAULT '',
    attempt_id   TEXT NOT NULL DEFAULT '',
    ref          TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'file',
    summary      TEXT NOT NULL DEFAULT '',
    checksum_sha256 TEXT NOT NULL DEFAULT '',
    description  TEXT NOT NULL DEFAULT '',
    created_by   TEXT NOT NULL DEFAULT '',
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    verification_detail TEXT NOT NULL DEFAULT '',
    verified_at  TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_acceptances (
    acceptance_id  TEXT PRIMARY KEY,
    project_id     TEXT NOT NULL,
    run_id         TEXT NOT NULL DEFAULT '',
    task_id        TEXT NOT NULL DEFAULT '',
    attempt_id     TEXT NOT NULL DEFAULT '',
    verdict        TEXT NOT NULL,
    evidence       TEXT NOT NULL DEFAULT '[]',
    accepted_by    TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_budgets (
    project_id    TEXT PRIMARY KEY,
    budget_ms     INTEGER NOT NULL DEFAULT 0,
    budget_tokens INTEGER NOT NULL DEFAULT 0,
    budget_cost   REAL NOT NULL DEFAULT 0,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_milestones (
    milestone_id  TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL,
    title         TEXT NOT NULL,
    due_at        TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'open',
    completed_at  TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_workflows (
    workflow_id  TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL,
    goal_id      TEXT NOT NULL DEFAULT '',
    state        TEXT NOT NULL DEFAULT 'requirements',
    approval_id  TEXT NOT NULL DEFAULT '',
    approved_by  TEXT NOT NULL DEFAULT '',
    approved_at  TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_workflow_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id  TEXT NOT NULL,
    from_state   TEXT NOT NULL,
    to_state     TEXT NOT NULL,
    actor        TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    evidence     TEXT NOT NULL DEFAULT '[]',
    created_at   TEXT NOT NULL
);
"""

_ensured = False
_ensure_lock = threading.Lock()

#: T4-04 标准工作流：需求分析→计划→审查→人工确认→分配→执行→独立验收→修正→交付
WORKFLOW_STATES = (
    "requirements", "plan", "review", "confirm",
    "assign", "execute", "accept", "revise", "deliver",
)
WORKFLOW_TRANSITIONS: Dict[str, frozenset] = {
    "requirements": frozenset({"plan"}),
    "plan": frozenset({"review"}),
    "review": frozenset({"confirm", "plan"}),
    "confirm": frozenset({"assign"}),
    "assign": frozenset({"execute"}),
    "execute": frozenset({"accept"}),
    "accept": frozenset({"deliver", "revise"}),
    "revise": frozenset({"execute"}),
    "deliver": frozenset(),
}
_ACCEPT_VERDICTS = frozenset({"accepted", "rejected", "partial"})
_REF_KEYS = frozenset({"ref", "type", "kind", "title", "path", "url", "id", "note"})
_REF_CONTENT_KEYS = frozenset({
    "content", "body", "text", "markdown", "html", "raw", "data", "blob", "base64",
})
_MAX_REFS = 200
_MAX_REF_LEN = 512


def ensure_schema() -> None:
    """懒建表（幂等）。import 期不调用，避免测试导入时误连当前 db。"""
    global _ensured
    if _ensured:
        return
    with _ensure_lock:
        if _ensured:
            return
        db.execute_script(_SCHEMA_SQL)
        db.add_missing_columns("project_artifacts", (
            ("checksum_sha256", "TEXT NOT NULL DEFAULT ''"),
            ("description", "TEXT NOT NULL DEFAULT ''"),
            ("created_by", "TEXT NOT NULL DEFAULT ''"),
            ("verification_status", "TEXT NOT NULL DEFAULT 'unverified'"),
            ("verification_detail", "TEXT NOT NULL DEFAULT ''"),
            ("verified_at", "TEXT NOT NULL DEFAULT ''"),
        ))
        _ensured = True


def reset_schema_cache() -> None:
    """测试用：切换 db 连接后强制重新 ensure。"""
    global _ensured
    _ensured = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def _slug(value: str, maxlen: int = 60) -> str:
    out = re.sub(r"[^a-z0-9._-]+", "-", str(value or "").lower()).strip("-")
    return out[:maxlen] or "project"


def _json_load(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except Exception:
        return default


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _validate_refs(refs: Any, field: str) -> List[Any]:
    """知识库引用白名单校验：只收引用元数据，拒绝内联正文。"""
    if refs is None:
        return []
    if not isinstance(refs, list):
        raise HTTPException(status_code=400, detail=f"{field} 必须是数组")
    if len(refs) > _MAX_REFS:
        raise HTTPException(status_code=400, detail=f"{field} 最多 {_MAX_REFS} 条")
    out: List[Any] = []
    for item in refs:
        if isinstance(item, str):
            s = item.strip()
            if not s or len(s) > _MAX_REF_LEN or "\n" in s or "\r" in s:
                raise HTTPException(
                    status_code=400,
                    detail=f"{field} 引用必须是单行非空字符串且 ≤{_MAX_REF_LEN} 字符",
                )
            out.append(s)
            continue
        if isinstance(item, dict):
            keys = set(item.keys())
            bad = keys - _REF_KEYS
            if bad:
                hint = sorted(bad & _REF_CONTENT_KEYS) or sorted(bad)
                raise HTTPException(
                    status_code=400,
                    detail=f"{field} 只允许引用元数据，禁止内联正文或未知字段：{hint}",
                )
            if not any(str(item.get(k) or "").strip() for k in ("ref", "path", "url", "id")):
                raise HTTPException(
                    status_code=400,
                    detail=f"{field} 每条引用必须含 ref/path/url/id 之一",
                )
            clean: Dict[str, Any] = {}
            for k in sorted(keys):
                v = item.get(k)
                if v is None:
                    continue
                if isinstance(v, str):
                    if len(v) > _MAX_REF_LEN * 2:
                        raise HTTPException(status_code=400, detail=f"{field}.{k} 过长")
                    clean[k] = v.strip()
                elif isinstance(v, (int, float, bool)):
                    clean[k] = v
                else:
                    raise HTTPException(
                        status_code=400, detail=f"{field}.{k} 只允许标量引用元数据"
                    )
            out.append(clean)
            continue
        raise HTTPException(status_code=400, detail=f"{field} 元素必须是字符串或引用对象")
    return out


def _project_out(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    out["objectives"] = _json_load(out.get("objectives"), [])
    out["knowledge_refs"] = _json_load(out.get("knowledge_refs"), [])
    out["agent_team"] = _json_load(out.get("agent_team"), [])
    out["permissions"] = _json_load(out.get("permissions"), {})
    return out


def _context_out(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    for k in ("requirements", "design_docs", "specs", "done", "todo", "risks", "decisions"):
        out[k] = _json_load(out.get(k), [])
    return out


def _get_project(project_id: str) -> Dict[str, Any]:
    rows = db.query("SELECT * FROM projects WHERE project_id=?", (project_id,))
    if not rows:
        raise HTTPException(status_code=404, detail=f"项目不存在：{project_id}")
    return _project_out(rows[0])


def _require_write(request: Request, method: str = "POST") -> str:
    verdict, reason = writeauth.decide_req(request, method)
    if verdict not in ("allow", "exempt"):
        raise HTTPException(status_code=503 if verdict == "misconfig" else 401, detail=reason)
    actor = getattr(request.state, "actor", None)
    if actor:
        return str(actor)
    return str(getattr(getattr(request.state, "user", None), "username", "") or "unknown")


class ProjectCreateIn(BaseModel):
    project_id: Optional[str] = Field(default=None, max_length=120)
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)
    objectives: List[Any] = Field(default_factory=list)
    status: str = Field(default="active", max_length=32)
    local_path: str = Field(default="", max_length=1024)
    github_repo: str = Field(default="", max_length=200)
    knowledge_refs: List[Any] = Field(default_factory=list)
    memory_scope: str = Field(default="", max_length=200)
    agent_team: List[Any] = Field(default_factory=list)
    permissions: Dict[str, Any] = Field(default_factory=dict)


class ProjectUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=4000)
    objectives: Optional[List[Any]] = None
    status: Optional[str] = Field(default=None, max_length=32)
    local_path: Optional[str] = Field(default=None, max_length=1024)
    github_repo: Optional[str] = Field(default=None, max_length=200)
    knowledge_refs: Optional[List[Any]] = None
    memory_scope: Optional[str] = Field(default=None, max_length=200)
    agent_team: Optional[List[Any]] = None
    permissions: Optional[Dict[str, Any]] = None


class MigrateIn(BaseModel):
    local_projects: Optional[List[Dict[str, Any]]] = None
    github_projects: Optional[List[Dict[str, Any]]] = None
    scan_local: bool = False
    scan_github: bool = False


class ContextIn(BaseModel):
    goal: str = Field(default="", max_length=8000)
    requirements: List[Any] = Field(default_factory=list)
    design_docs: List[Any] = Field(default_factory=list)
    specs: List[Any] = Field(default_factory=list)
    progress: str = Field(default="", max_length=8000)
    done: List[Any] = Field(default_factory=list)
    todo: List[Any] = Field(default_factory=list)
    risks: List[Any] = Field(default_factory=list)
    decisions: List[Any] = Field(default_factory=list)


class GoalIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=4000)
    status: str = Field(default="open", max_length=32)


class PlanIn(BaseModel):
    goal_id: str = Field(default="", max_length=120)
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=8000)
    status: str = Field(default="draft", max_length=32)
    run_id: str = Field(default="", max_length=120)


class LinkIn(BaseModel):
    run_id: str = Field(min_length=1, max_length=120)
    goal_id: str = Field(default="", max_length=120)
    plan_id: str = Field(default="", max_length=120)


class ArtifactIn(BaseModel):
    run_id: str = Field(default="", max_length=120)
    task_id: str = Field(default="", max_length=120)
    attempt_id: str = Field(default="", max_length=120)
    ref: str = Field(min_length=1, max_length=1024)
    kind: str = Field(default="file", max_length=64)
    summary: str = Field(default="", max_length=2000)
    checksum_sha256: str = Field(default="", max_length=64)
    description: str = Field(default="", max_length=2000)
    created_by: str = Field(default="", max_length=120)


class ArtifactVerifyIn(BaseModel):
    expected_sha256: str = Field(default="", max_length=64)


class AcceptanceIn(BaseModel):
    run_id: str = Field(default="", max_length=120)
    task_id: str = Field(default="", max_length=120)
    attempt_id: str = Field(default="", max_length=120)
    verdict: str = Field(min_length=1, max_length=32)
    evidence: List[Any] = Field(default_factory=list)
    accepted_by: str = Field(default="", max_length=120)


class BudgetIn(BaseModel):
    budget_ms: int = Field(default=0, ge=0)
    budget_tokens: int = Field(default=0, ge=0)
    budget_cost: float = Field(default=0.0, ge=0.0)


class MilestoneIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    due_at: str = Field(default="", max_length=64)


class WorkflowCreateIn(BaseModel):
    goal_id: str = Field(default="", max_length=120)


class TransitionIn(BaseModel):
    to_state: str = Field(min_length=1, max_length=32)
    reason: str = Field(default="", max_length=2000)
    evidence: List[Any] = Field(default_factory=list)


def _norm_sha256(value: Any) -> str:
    s = str(value or "").strip().lower()
    if not s:
        return ""
    if len(s) != 64 or any(c not in "0123456789abcdef" for c in s):
        raise HTTPException(status_code=400, detail="checksum_sha256 必须是 64 位十六进制")
    return s


def _resolve_artifact_file(project: Dict[str, Any], ref: str) -> str:
    root = _norm_path(project.get("local_path"))
    if not root:
        return ""
    raw = str(ref or "").strip()
    if not raw or raw.startswith(("http://", "https://")):
        return ""
    candidate = raw if os.path.isabs(raw) else os.path.join(root, raw)
    real_root = os.path.realpath(root)
    real_path = os.path.realpath(candidate)
    try:
        if os.path.commonpath((real_root, real_path)) != real_root:
            return ""
    except ValueError:
        return ""
    return real_path if os.path.isfile(real_path) else ""


def _sha256_path(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _artifact_out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "artifact_id": row.get("artifact_id") or "",
        "project_id": row.get("project_id") or "",
        "run_id": row.get("run_id") or "",
        "task_id": row.get("task_id") or "",
        "attempt_id": row.get("attempt_id") or "",
        "ref": row.get("ref") or "",
        "kind": row.get("kind") or "file",
        "summary": row.get("summary") or "",
        "checksum_sha256": row.get("checksum_sha256") or "",
        "description": row.get("description") or "",
        "created_by": row.get("created_by") or "",
        "verification_status": row.get("verification_status") or "unverified",
        "verification_detail": row.get("verification_detail") or "",
        "verified_at": row.get("verified_at") or "",
        "created_at": row.get("created_at") or "",
    }


def _norm_path(path: Any) -> str:
    p = str(path or "").strip()
    if not p:
        return ""
    return os.path.normpath(p).rstrip("/") or "/"


def _map_local_project(item: Dict[str, Any]) -> Dict[str, Any]:
    name = str(item.get("name") or "").strip() or "local-project"
    path = _norm_path(item.get("path"))
    digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:10]
    return {
        "project_id": f"local:{_slug(name)}:{digest}",
        "name": name[:200],
        "description": "",
        "local_path": path,
        "github_repo": "",
        "source": "local",
    }


def _map_github_project(item: Dict[str, Any]) -> Dict[str, Any]:
    full = str(item.get("full_name") or "").strip().lower()
    if not full and item.get("owner") and item.get("name"):
        full = f"{item['owner']}/{item['name']}".lower()
    name = str(item.get("name") or full or "github-project").strip()
    local = item.get("local") or {}
    local_path = _norm_path(local.get("path") or "")
    if not local_path and isinstance(item.get("local_paths"), list) and item["local_paths"]:
        local_path = _norm_path(item["local_paths"][0])
    return {
        "project_id": "github:" + _slug(full.replace("/", "--")),
        "name": name[:200],
        "description": str(item.get("description") or "")[:4000],
        "local_path": local_path,
        "github_repo": full[:200],
        "source": "github",
    }


def _find_migratable_existing(mapped: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rows = db.query("SELECT * FROM projects WHERE project_id=?", (mapped["project_id"],))
    if rows:
        return rows[0]
    if mapped.get("local_path"):
        rows = db.query(
            "SELECT * FROM projects WHERE local_path=? AND local_path<>''",
            (mapped["local_path"],),
        )
        if rows:
            return rows[0]
    if mapped.get("github_repo"):
        rows = db.query(
            "SELECT * FROM projects WHERE github_repo=? AND github_repo<>''",
            (mapped["github_repo"],),
        )
        if rows:
            return rows[0]
    return None


def _upsert_migrated(mapped: Dict[str, Any], now: str) -> str:
    existing = _find_migratable_existing(mapped)
    if existing is None:
        db.execute(
            "INSERT INTO projects(project_id,name,description,objectives,status,local_path,"
            "github_repo,knowledge_refs,memory_scope,agent_team,permissions,source,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mapped["project_id"], mapped["name"], mapped.get("description") or "",
                "[]", "active", mapped.get("local_path") or "",
                mapped.get("github_repo") or "", "[]", "", "[]", "{}",
                mapped.get("source") or "manual", now, now,
            ),
        )
        return "inserted"
    updates: Dict[str, str] = {}
    for key in ("local_path", "github_repo", "description"):
        new_v = mapped.get(key) or ""
        if new_v and not str(existing.get(key) or "").strip():
            if key == "local_path":
                conflict = db.query(
                    "SELECT project_id FROM projects WHERE local_path=? AND project_id<>?",
                    (new_v, existing["project_id"]),
                )
                if conflict:
                    continue
            if key == "github_repo":
                conflict = db.query(
                    "SELECT project_id FROM projects WHERE github_repo=? AND project_id<>?",
                    (new_v, existing["project_id"]),
                )
                if conflict:
                    continue
            updates[key] = new_v
    if not updates:
        return "unchanged"
    sets = ", ".join(f"{k}=?" for k in updates)
    db.execute(
        f"UPDATE projects SET {sets}, updated_at=? WHERE project_id=?",
        tuple(updates.values()) + (now, existing["project_id"]),
    )
    return "updated"


def _migrate_existing(
    local_projects: Optional[List[Dict[str, Any]]] = None,
    github_projects: Optional[List[Dict[str, Any]]] = None,
    scan_local: bool = False,
    scan_github: bool = False,
) -> Dict[str, Any]:
    local_items = list(local_projects or [])
    github_items = list(github_projects or [])
    if scan_local and local_projects is None:
        try:
            import localprojects
            local_items = list((localprojects._list_projects() or {}).get("projects") or [])
        except Exception as exc:  # pragma: no cover - 兜底不打断迁移
            raise HTTPException(status_code=502, detail=f"本地项目扫描失败：{exc}")
    if scan_github and github_projects is None:
        try:
            import githubprojects
            res = githubprojects._list_repos(force=False) or {}
            github_items = list(res.get("repos") or [])
        except Exception as exc:  # pragma: no cover - 兜底不打断迁移
            raise HTTPException(status_code=502, detail=f"GitHub 项目读取失败：{exc}")

    mapped_all: List[Dict[str, Any]] = []
    for item in local_items:
        if isinstance(item, dict):
            mapped_all.append(_map_local_project(item))
    for item in github_items:
        if isinstance(item, dict):
            mapped_all.append(_map_github_project(item))

    now = _now()
    stats = {"inserted": 0, "updated": 0, "unchanged": 0}
    ids: List[str] = []
    for mapped in mapped_all:
        action = _upsert_migrated(mapped, now)
        stats[action] += 1
        row = _find_migratable_existing(mapped)
        pid = str((row or {}).get("project_id") or mapped["project_id"])
        if pid not in ids:
            ids.append(pid)
    return {
        "ok": True,
        "total": len(mapped_all),
        "inserted": stats["inserted"],
        "updated": stats["updated"],
        "unchanged": stats["unchanged"],
        "project_ids": ids,
    }


# ── 读路由 ──────────────────────────────────────────────────────────


@router.get("/api/projects")
async def list_projects(status: str = "", source: str = "", limit: int = 200):
    ensure_schema()
    limit = max(1, min(int(limit or 200), 500))
    clauses: List[str] = []
    params: List[Any] = []
    if status:
        clauses.append("status=?")
        params.append(status)
    if source:
        clauses.append("source=?")
        params.append(source)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.query(
        f"SELECT * FROM projects{where} ORDER BY updated_at DESC, project_id ASC LIMIT ?",
        tuple(params) + (limit,),
    )
    projects = [_project_out(r) for r in rows]
    total_rows = db.query(f"SELECT COUNT(*) AS n FROM projects{where}", tuple(params))
    return {
        "ok": True,
        "count": len(projects),
        "total": int(total_rows[0]["n"]) if total_rows else len(projects),
        "projects": projects,
    }


@router.get("/api/projects/{project_id}")
async def get_project(project_id: str):
    ensure_schema()
    return {"ok": True, "project": _get_project(project_id)}


@router.get("/api/projects/{project_id}/context")
async def get_project_context(project_id: str):
    ensure_schema()
    _get_project(project_id)
    rows = db.query("SELECT * FROM project_context WHERE project_id=?", (project_id,))
    if not rows:
        return {
            "ok": True,
            "project_id": project_id,
            "context": {
                "project_id": project_id, "goal": "", "requirements": [],
                "design_docs": [], "specs": [], "progress": "", "done": [],
                "todo": [], "risks": [], "decisions": [], "updated_at": None,
            },
        }
    return {"ok": True, "project_id": project_id, "context": _context_out(rows[0])}


def _table_exists(name: str) -> bool:
    rows = db.query(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    )
    return bool(rows)


def _rows_in(table: str, run_ids: List[str]) -> List[Dict[str, Any]]:
    if not run_ids or not _table_exists(table):
        return []
    marks = ",".join("?" for _ in run_ids)
    return db.query(
        f"SELECT * FROM {table} WHERE run_id IN ({marks}) ORDER BY run_id ASC",
        tuple(run_ids),
    )


def _collect_lineage(project_id: str) -> Dict[str, Any]:
    goals = db.query(
        "SELECT * FROM project_goals WHERE project_id=? ORDER BY created_at ASC",
        (project_id,),
    )
    plans = db.query(
        "SELECT * FROM project_plans WHERE project_id=? ORDER BY created_at ASC",
        (project_id,),
    )
    links = db.query(
        "SELECT * FROM project_run_links WHERE project_id=? ORDER BY created_at ASC",
        (project_id,),
    )
    artifacts_own = db.query(
        "SELECT * FROM project_artifacts WHERE project_id=? ORDER BY created_at ASC",
        (project_id,),
    )
    acceptances = db.query(
        "SELECT * FROM project_acceptances WHERE project_id=? ORDER BY created_at ASC",
        (project_id,),
    )
    for acc in acceptances:
        acc["evidence"] = _json_load(acc.get("evidence"), [])

    run_ids: List[str] = []

    def add_run(rid: Any) -> None:
        s = str(rid or "").strip()
        if s and s not in run_ids:
            run_ids.append(s)

    for lk in links:
        add_run(lk.get("run_id"))
    for pl in plans:
        add_run(pl.get("run_id"))
    for ar in artifacts_own:
        add_run(ar.get("run_id"))
    for ac in acceptances:
        add_run(ac.get("run_id"))

    runs = _rows_in("task_runs", run_ids)
    tasks = _rows_in("tasks", run_ids)
    attempts = _rows_in("task_attempts", run_ids)
    for att in attempts:
        if isinstance(att.get("artifact_refs"), str):
            att["artifact_refs"] = _json_load(att["artifact_refs"], [])
        for key in ("execution_result", "verification_result"):
            if isinstance(att.get(key), str) and att.get(key):
                parsed = _json_load(att[key], None)
                if parsed is not None:
                    att[key] = parsed

    artifacts: List[Dict[str, Any]] = []
    seen_art: set = set()
    for ar in artifacts_own:
        key = (ar.get("run_id") or "", ar.get("task_id") or "", ar.get("attempt_id") or "",
               ar.get("ref") or "")
        if key in seen_art:
            continue
        seen_art.add(key)
        artifacts.append({
            "artifact_id": ar["artifact_id"], "source": "project_artifacts",
            **_artifact_out(ar),
        })
    for att in attempts:
        refs = att.get("artifact_refs")
        if isinstance(refs, dict):
            refs = [refs]
        if not isinstance(refs, list):
            continue
        for item in refs:
            if isinstance(item, str):
                ref_obj = {"ref": item, "kind": "file", "summary": ""}
            elif isinstance(item, dict):
                ref_obj = {
                    "ref": str(item.get("ref") or item.get("path") or item.get("url") or ""),
                    "kind": str(item.get("kind") or item.get("type") or "file"),
                    "summary": str(item.get("summary") or ""),
                }
            else:
                continue
            if not ref_obj["ref"]:
                continue
            key = (att.get("run_id") or "", att.get("task_id") or "",
                   att.get("attempt_id") or "", ref_obj["ref"])
            if key in seen_art:
                continue
            seen_art.add(key)
            artifacts.append({
                "artifact_id": "", "source": "task_attempt", "project_id": project_id,
                "run_id": att.get("run_id") or "", "task_id": att.get("task_id") or "",
                "attempt_id": att.get("attempt_id") or "", "ref": ref_obj["ref"],
                "kind": ref_obj["kind"], "summary": ref_obj["summary"], "created_at": "",
            })

    budget_rows = db.query("SELECT * FROM project_budgets WHERE project_id=?", (project_id,))
    milestones = db.query(
        "SELECT * FROM project_milestones WHERE project_id=? ORDER BY created_at ASC",
        (project_id,),
    )
    return {
        "goals": goals,
        "plans": plans,
        "links": links,
        "runs": runs,
        "tasks": tasks,
        "attempts": attempts,
        "artifacts": artifacts,
        "acceptances": acceptances,
        "budget": dict(budget_rows[0]) if budget_rows else None,
        "milestones": milestones,
    }


@router.get("/api/projects/{project_id}/lineage")
async def get_project_lineage(project_id: str):
    ensure_schema()
    _get_project(project_id)
    lg = _collect_lineage(project_id)
    return {
        "ok": True,
        "project_id": project_id,
        "counts": {
            "goals": len(lg["goals"]), "plans": len(lg["plans"]),
            "links": len(lg["links"]), "runs": len(lg["runs"]),
            "tasks": len(lg["tasks"]), "attempts": len(lg["attempts"]),
            "artifacts": len(lg["artifacts"]), "acceptances": len(lg["acceptances"]),
            "milestones": len(lg["milestones"]),
        },
        **lg,
    }


def _workflow_out(wf: Dict[str, Any], events: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    out = dict(wf)
    if events is not None:
        for ev in events:
            ev["evidence"] = _json_load(ev.get("evidence"), [])
        out["events"] = events
    return out


@router.get("/api/projects/{project_id}/workflow")
async def get_project_workflow(project_id: str, workflow_id: str = ""):
    ensure_schema()
    _get_project(project_id)
    if workflow_id:
        rows = db.query(
            "SELECT * FROM project_workflows WHERE project_id=? AND workflow_id=?",
            (project_id, workflow_id),
        )
        if not rows:
            raise HTTPException(status_code=404, detail=f"工作流不存在：{workflow_id}")
    else:
        rows = db.query(
            "SELECT * FROM project_workflows WHERE project_id=? ORDER BY created_at ASC",
            (project_id,),
        )
    workflows = []
    for wf in rows:
        events = db.query(
            "SELECT * FROM project_workflow_events WHERE workflow_id=? ORDER BY id ASC",
            (wf["workflow_id"],),
        )
        workflows.append(_workflow_out(wf, events))
    return {
        "ok": True,
        "project_id": project_id,
        "states": list(WORKFLOW_STATES),
        "transitions": {k: sorted(v) for k, v in WORKFLOW_TRANSITIONS.items()},
        "count": len(workflows),
        "workflows": workflows,
    }


def _git_inspect(local_path: str) -> Dict[str, Any]:
    """交付中心 git 取证：只读、限时、失败降级为空结果并附 note。"""
    path = _norm_path(local_path)
    out: Dict[str, Any] = {"changed_files": [], "git_diff": "", "note": ""}
    if not path or not os.path.isdir(path):
        out["note"] = "项目未配置可用本地路径，跳过 git 取证"
        return out
    if not os.path.exists(os.path.join(path, ".git")):
        out["note"] = "本地路径不是 git 仓库，跳过 git 取证"
        return out
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    try:
        st = subprocess.run(
            ["git", "-C", path, "status", "--porcelain"],
            capture_output=True, text=True, timeout=3, env=env, check=False,
        )
        if st.returncode == 0:
            files: List[str] = []
            for line in st.stdout.splitlines():
                if len(line) < 4:
                    continue
                p = line[3:].strip()
                if " -> " in p:
                    p = p.split(" -> ", 1)[1].strip()
                if p.startswith('"') and p.endswith('"'):
                    p = p[1:-1]
                if p and p not in files:
                    files.append(p)
            out["changed_files"] = files
        df = subprocess.run(
            ["git", "-C", path, "diff", "--no-color", "--no-ext-diff"],
            capture_output=True, text=True, timeout=3, env=env, check=False,
        )
        if df.returncode == 0:
            out["git_diff"] = df.stdout[:200000]
        if st.returncode != 0 or df.returncode != 0:
            out["note"] = "git 命令返回非零，结果可能不完整"
    except Exception as exc:
        out["note"] = f"git 取证失败：{exc}"
    return out


@router.get("/api/projects/{project_id}/delivery")
async def get_project_delivery(project_id: str):
    ensure_schema()
    project = _get_project(project_id)
    ctx_rows = db.query("SELECT * FROM project_context WHERE project_id=?", (project_id,))
    if ctx_rows:
        context = _context_out(ctx_rows[0])
    else:
        context = {
            "project_id": project_id, "goal": "", "requirements": [], "design_docs": [],
            "specs": [], "progress": "", "done": [], "todo": [], "risks": [],
            "decisions": [], "updated_at": None,
        }
    lg = _collect_lineage(project_id)
    wf_rows = db.query(
        "SELECT * FROM project_workflows WHERE project_id=? ORDER BY created_at ASC",
        (project_id,),
    )
    git = await asyncio.to_thread(_git_inspect, project.get("local_path") or "")

    changed_files = list(git["changed_files"])
    for ar in lg["artifacts"]:
        if ar.get("kind") in ("change", "file", "patch") and ar.get("ref"):
            ref = ar["ref"]
            if ref not in changed_files and not re.match(r"^[a-z]+://", ref):
                changed_files.append(ref)

    generated_docs = []
    for ar in lg["artifacts"]:
        if ar.get("kind") in ("doc", "document", "design", "spec", "report"):
            generated_docs.append({
                "source": "artifact", "ref": ar.get("ref"),
                "kind": ar.get("kind"), "summary": ar.get("summary") or "",
            })
    for key in ("design_docs", "specs"):
        for item in context.get(key) or []:
            if isinstance(item, dict):
                ref = item.get("ref") or item.get("path") or item.get("url") or item.get("id") or ""
                entry = {"source": f"context.{key}", "ref": ref}
                if item.get("title"):
                    entry["title"] = item["title"]
            else:
                entry = {"source": f"context.{key}", "ref": str(item)}
            generated_docs.append(entry)

    test_results = []
    failures = []
    cost_tokens = 0
    cost_value = 0.0
    for att in lg["attempts"]:
        if att.get("verification_result") not in (None, ""):
            test_results.append({
                "attempt_id": att.get("attempt_id"), "task_id": att.get("task_id"),
                "run_id": att.get("run_id"), "status": att.get("status"),
                "verification_result": att.get("verification_result"),
            })
        if str(att.get("status") or "").lower() in ("failed", "error", "timeout"):
            failures.append({
                "source": "attempt", "run_id": att.get("run_id"),
                "task_id": att.get("task_id"), "attempt_id": att.get("attempt_id"),
                "status": att.get("status"), "error": att.get("error") or "",
            })
        try:
            cost_tokens += int(att.get("tokens") or 0)
        except Exception:
            pass
        try:
            cost_value += float(att.get("cost") or 0)
        except Exception:
            pass
    spent_ms = 0
    spent_tokens = 0
    for task in lg["tasks"]:
        status = str(task.get("status") or "").lower()
        verdict = str(task.get("verdict") or "").lower()
        if status in ("failed", "error", "timeout", "cancelled") or verdict in (
            "reject", "rejected", "fail", "failed",
        ):
            failures.append({
                "source": "task", "run_id": task.get("run_id"),
                "task_id": task.get("task_id"), "status": status,
                "verdict": task.get("verdict") or "",
                "verify_reason": task.get("verify_reason") or "",
                "error": task.get("error") or "",
            })
        try:
            spent_ms += int(task.get("spent_ms") or 0)
        except Exception:
            pass
        try:
            spent_tokens += int(task.get("spent_tokens") or 0)
        except Exception:
            pass

    budget = lg.get("budget") or {
        "project_id": project_id, "budget_ms": 0, "budget_tokens": 0, "budget_cost": 0.0,
    }
    done_tasks = sum(
        1 for t in lg["tasks"] if str(t.get("status") or "").lower() in ("done", "completed", "success")
    )
    failed_tasks = sum(
        1 for t in lg["tasks"] if str(t.get("status") or "").lower() in ("failed", "error", "timeout")
    )
    result = {
        "project_id": project_id,
        "project_name": project.get("name"),
        "status": project.get("status"),
        "tasks_total": len(lg["tasks"]),
        "tasks_done": done_tasks,
        "tasks_failed": failed_tasks,
        "attempts_total": len(lg["attempts"]),
        "artifacts_total": len(lg["artifacts"]),
        "acceptances_total": len(lg["acceptances"]),
        "workflow_states": {w["workflow_id"]: w["state"] for w in wf_rows},
    }

    next_steps: List[Any] = []
    for item in context.get("todo") or []:
        if isinstance(item, dict):
            entry = {"type": "todo"}
            entry.update(item)
        else:
            entry = {"type": "todo", "text": str(item)}
        next_steps.append(entry)
    for f in failures:
        if f.get("source") == "task":
            next_steps.append({
                "type": "fix_failed_task", "task_id": f.get("task_id"),
                "reason": f.get("verify_reason") or f.get("error") or f.get("status"),
            })

    return {
        "ok": True,
        "project_id": project_id,
        "result": result,
        "changed_files": changed_files,
        "git_diff": git["git_diff"],
        "git_note": git["note"],
        "generated_docs": generated_docs,
        "test_results": test_results,
        "failures": failures,
        "acceptance_evidence": lg["acceptances"],
        "cost": {
            "spent_ms": spent_ms,
            "spent_tokens": spent_tokens + cost_tokens,
            "attempt_tokens": cost_tokens,
            "cost": round(cost_value, 6),
            "budget_ms": int(budget.get("budget_ms") or 0),
            "budget_tokens": int(budget.get("budget_tokens") or 0),
            "budget_cost": float(budget.get("budget_cost") or 0.0),
        },
        "next_steps": next_steps,
        "milestones": lg["milestones"],
    }


# ── 写路由 ──────────────────────────────────────────────────────────


@router.post("/api/projects")
async def create_project(body: ProjectCreateIn, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    refs = _validate_refs(body.knowledge_refs, "knowledge_refs")
    pid = (body.project_id or "").strip() or _new_id("proj")
    if db.query("SELECT 1 FROM projects WHERE project_id=?", (pid,)):
        raise HTTPException(status_code=409, detail=f"项目已存在：{pid}")
    local_path = _norm_path(body.local_path)
    github_repo = (body.github_repo or "").strip().lower()
    if local_path and db.query(
        "SELECT 1 FROM projects WHERE local_path=? AND local_path<>''", (local_path,)
    ):
        raise HTTPException(status_code=409, detail=f"local_path 已被占用：{local_path}")
    if github_repo and db.query(
        "SELECT 1 FROM projects WHERE github_repo=? AND github_repo<>''", (github_repo,)
    ):
        raise HTTPException(status_code=409, detail=f"github_repo 已被占用：{github_repo}")
    now = _now()
    db.execute(
        "INSERT INTO projects(project_id,name,description,objectives,status,local_path,"
        "github_repo,knowledge_refs,memory_scope,agent_team,permissions,source,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            pid, body.name.strip(), body.description, _json_dump(body.objectives),
            body.status, local_path, github_repo, _json_dump(refs),
            body.memory_scope, _json_dump(body.agent_team), _json_dump(body.permissions),
            "manual", now, now,
        ),
    )
    return {"ok": True, "project": _get_project(pid)}


@router.post("/api/projects/migrate")
async def migrate_projects(body: Optional[MigrateIn] = None, request: Request = None):
    ensure_schema()
    _require_write(request, "POST")
    payload = body or MigrateIn()
    res = _migrate_existing(
        local_projects=payload.local_projects,
        github_projects=payload.github_projects,
        scan_local=payload.scan_local,
        scan_github=payload.scan_github,
    )
    return res


@router.patch("/api/projects/{project_id}")
async def update_project(project_id: str, body: ProjectUpdateIn, request: Request):
    ensure_schema()
    _require_write(request, "PATCH")
    _get_project(project_id)
    updates: Dict[str, Any] = {}
    data = body.model_dump(exclude_unset=True)
    if "knowledge_refs" in data:
        data["knowledge_refs"] = _validate_refs(data["knowledge_refs"], "knowledge_refs")
    if "local_path" in data:
        data["local_path"] = _norm_path(data["local_path"])
        if data["local_path"]:
            clash = db.query(
                "SELECT project_id FROM projects WHERE local_path=? AND project_id<>?",
                (data["local_path"], project_id),
            )
            if clash:
                raise HTTPException(status_code=409, detail="local_path 已被其它项目占用")
    if "github_repo" in data:
        data["github_repo"] = (data["github_repo"] or "").strip().lower()
        if data["github_repo"]:
            clash = db.query(
                "SELECT project_id FROM projects WHERE github_repo=? AND project_id<>?",
                (data["github_repo"], project_id),
            )
            if clash:
                raise HTTPException(status_code=409, detail="github_repo 已被其它项目占用")
    json_cols = {"objectives", "knowledge_refs", "agent_team", "permissions"}
    for key, value in data.items():
        updates[key] = _json_dump(value) if key in json_cols else value
    if not updates:
        return {"ok": True, "project": _get_project(project_id)}
    sets = ", ".join(f"{k}=?" for k in updates)
    db.execute(
        f"UPDATE projects SET {sets}, updated_at=? WHERE project_id=?",
        tuple(updates.values()) + (_now(), project_id),
    )
    return {"ok": True, "project": _get_project(project_id)}


@router.put("/api/projects/{project_id}/context")
async def put_project_context(project_id: str, body: ContextIn, request: Request):
    ensure_schema()
    _require_write(request, "PUT")
    _get_project(project_id)
    design_docs = _validate_refs(body.design_docs, "design_docs")
    specs = _validate_refs(body.specs, "specs")
    now = _now()
    db.execute(
        "INSERT INTO project_context(project_id,goal,requirements,design_docs,specs,"
        "progress,done,todo,risks,decisions,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(project_id) DO UPDATE SET goal=excluded.goal,"
        "requirements=excluded.requirements,design_docs=excluded.design_docs,"
        "specs=excluded.specs,progress=excluded.progress,done=excluded.done,"
        "todo=excluded.todo,risks=excluded.risks,decisions=excluded.decisions,"
        "updated_at=excluded.updated_at",
        (
            project_id, body.goal, _json_dump(body.requirements), _json_dump(design_docs),
            _json_dump(specs), body.progress, _json_dump(body.done), _json_dump(body.todo),
            _json_dump(body.risks), _json_dump(body.decisions), now,
        ),
    )
    db.execute("UPDATE projects SET updated_at=? WHERE project_id=?", (now, project_id))
    rows = db.query("SELECT * FROM project_context WHERE project_id=?", (project_id,))
    return {"ok": True, "project_id": project_id, "context": _context_out(rows[0])}


@router.post("/api/projects/{project_id}/goals")
async def add_project_goal(project_id: str, body: GoalIn, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    _get_project(project_id)
    gid = _new_id("goal")
    now = _now()
    db.execute(
        "INSERT INTO project_goals(goal_id,project_id,title,description,status,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        (gid, project_id, body.title.strip(), body.description, body.status, now, now),
    )
    rows = db.query("SELECT * FROM project_goals WHERE goal_id=?", (gid,))
    return {"ok": True, "goal": rows[0]}


@router.post("/api/projects/{project_id}/plans")
async def add_project_plan(project_id: str, body: PlanIn, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    _get_project(project_id)
    if body.goal_id:
        if not db.query(
            "SELECT 1 FROM project_goals WHERE goal_id=? AND project_id=?",
            (body.goal_id, project_id),
        ):
            raise HTTPException(status_code=404, detail=f"目标不存在或不属于该项目：{body.goal_id}")
    plid = _new_id("plan")
    now = _now()
    db.execute(
        "INSERT INTO project_plans(plan_id,project_id,goal_id,title,description,status,"
        "run_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (plid, project_id, body.goal_id, body.title.strip(), body.description,
         body.status, body.run_id.strip(), now, now),
    )
    rows = db.query("SELECT * FROM project_plans WHERE plan_id=?", (plid,))
    return {"ok": True, "plan": rows[0]}


@router.post("/api/projects/{project_id}/links")
async def link_project_run(project_id: str, body: LinkIn, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    _get_project(project_id)
    run_id = body.run_id.strip()
    if body.goal_id and not db.query(
        "SELECT 1 FROM project_goals WHERE goal_id=? AND project_id=?",
        (body.goal_id, project_id),
    ):
        raise HTTPException(status_code=404, detail=f"目标不存在或不属于该项目：{body.goal_id}")
    if body.plan_id and not db.query(
        "SELECT 1 FROM project_plans WHERE plan_id=? AND project_id=?",
        (body.plan_id, project_id),
    ):
        raise HTTPException(status_code=404, detail=f"计划不存在或不属于该项目：{body.plan_id}")
    existing = db.query(
        "SELECT * FROM project_run_links WHERE project_id=? AND run_id=?",
        (project_id, run_id),
    )
    now = _now()
    if existing:
        goal_id = body.goal_id or existing[0]["goal_id"]
        plan_id = body.plan_id or existing[0]["plan_id"]
        db.execute(
            "UPDATE project_run_links SET goal_id=?, plan_id=? "
            "WHERE project_id=? AND run_id=?",
            (goal_id, plan_id, project_id, run_id),
        )
    else:
        db.execute(
            "INSERT INTO project_run_links(project_id,run_id,goal_id,plan_id,created_at) "
            "VALUES(?,?,?,?,?)",
            (project_id, run_id, body.goal_id, body.plan_id, now),
        )
    rows = db.query(
        "SELECT * FROM project_run_links WHERE project_id=? AND run_id=?",
        (project_id, run_id),
    )
    return {"ok": True, "link": rows[0]}


@router.post("/api/projects/{project_id}/artifacts")
async def add_project_artifact(project_id: str, body: ArtifactIn, request: Request):
    ensure_schema()
    actor = _require_write(request, "POST")
    _get_project(project_id)
    aid = _new_id("artifact")
    now = _now()
    checksum = _norm_sha256(body.checksum_sha256)
    db.execute(
        "INSERT INTO project_artifacts(artifact_id,project_id,run_id,task_id,attempt_id,"
        "ref,kind,summary,checksum_sha256,description,created_by,verification_status,"
        "verification_detail,verified_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (aid, project_id, body.run_id.strip(), body.task_id.strip(), body.attempt_id.strip(),
         body.ref.strip(), body.kind.strip() or "file", body.summary, checksum,
         body.description, body.created_by.strip() or actor, "unverified", "", "", now),
    )
    rows = db.query("SELECT * FROM project_artifacts WHERE artifact_id=?", (aid,))
    return {"ok": True, "artifact": _artifact_out(rows[0])}


@router.post("/api/projects/{project_id}/artifacts/{artifact_id}/verify")
async def verify_project_artifact(project_id: str, artifact_id: str,
                                  body: ArtifactVerifyIn, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    project = _get_project(project_id)
    rows = db.query(
        "SELECT * FROM project_artifacts WHERE project_id=? AND artifact_id=?",
        (project_id, artifact_id),
    )
    if not rows:
        raise HTTPException(status_code=404, detail="artifact 不存在")
    row = rows[0]
    expected = _norm_sha256(body.expected_sha256) or _norm_sha256(row.get("checksum_sha256"))
    path = _resolve_artifact_file(project, row.get("ref") or "")
    now = _now()
    if not path:
        status, actual, detail = "unavailable", "", "文件不存在或不在项目 local_path 内"
    else:
        try:
            actual = _sha256_path(path)
        except OSError as exc:
            status, actual, detail = "unavailable", "", f"读取失败: {exc}"
        else:
            if expected and actual != expected:
                status, detail = "mismatch", "sha256 与期望值不一致"
            else:
                status, detail = "verified", "sha256 校验通过"
    db.execute(
        "UPDATE project_artifacts SET checksum_sha256=?, verification_status=?, "
        "verification_detail=?, verified_at=? WHERE project_id=? AND artifact_id=?",
        (actual or expected, status, detail, now if status == "verified" else "",
         project_id, artifact_id),
    )
    updated = db.query("SELECT * FROM project_artifacts WHERE artifact_id=?", (artifact_id,))
    return {"ok": True, "artifact": _artifact_out(updated[0]), "actual_sha256": actual}


@router.post("/api/projects/{project_id}/acceptances")
async def add_project_acceptance(project_id: str, body: AcceptanceIn, request: Request):
    ensure_schema()
    actor = _require_write(request, "POST")
    _get_project(project_id)
    verdict = body.verdict.strip().lower()
    if verdict not in _ACCEPT_VERDICTS:
        raise HTTPException(
            status_code=400,
            detail=f"verdict 只允许 {sorted(_ACCEPT_VERDICTS)}，收到：{body.verdict}",
        )
    ac_id = _new_id("acc")
    now = _now()
    db.execute(
        "INSERT INTO project_acceptances(acceptance_id,project_id,run_id,task_id,attempt_id,"
        "verdict,evidence,accepted_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (ac_id, project_id, body.run_id.strip(), body.task_id.strip(),
         body.attempt_id.strip(), verdict, _json_dump(body.evidence),
         body.accepted_by.strip() or actor, now),
    )
    rows = db.query("SELECT * FROM project_acceptances WHERE acceptance_id=?", (ac_id,))
    out = dict(rows[0])
    out["evidence"] = _json_load(out.get("evidence"), [])
    return {"ok": True, "acceptance": out}


@router.post("/api/projects/{project_id}/budget")
async def set_project_budget(project_id: str, body: BudgetIn, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    _get_project(project_id)
    now = _now()
    db.execute(
        "INSERT INTO project_budgets(project_id,budget_ms,budget_tokens,budget_cost,"
        "updated_at) VALUES(?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
        "budget_ms=excluded.budget_ms,budget_tokens=excluded.budget_tokens,"
        "budget_cost=excluded.budget_cost,updated_at=excluded.updated_at",
        (project_id, body.budget_ms, body.budget_tokens, body.budget_cost, now),
    )
    rows = db.query("SELECT * FROM project_budgets WHERE project_id=?", (project_id,))
    return {"ok": True, "budget": rows[0]}


@router.post("/api/projects/{project_id}/milestones")
async def add_project_milestone(project_id: str, body: MilestoneIn, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    _get_project(project_id)
    mid = _new_id("ms")
    now = _now()
    db.execute(
        "INSERT INTO project_milestones(milestone_id,project_id,title,due_at,status,"
        "completed_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (mid, project_id, body.title.strip(), body.due_at.strip(), "open", "", now, now),
    )
    rows = db.query("SELECT * FROM project_milestones WHERE milestone_id=?", (mid,))
    return {"ok": True, "milestone": rows[0]}


@router.post("/api/projects/{project_id}/milestones/{milestone_id}/complete")
async def complete_project_milestone(project_id: str, milestone_id: str, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    _get_project(project_id)
    rows = db.query(
        "SELECT * FROM project_milestones WHERE milestone_id=? AND project_id=?",
        (milestone_id, project_id),
    )
    if not rows:
        raise HTTPException(status_code=404, detail=f"里程碑不存在：{milestone_id}")
    now = _now()
    db.execute(
        "UPDATE project_milestones SET status='done', completed_at=?, updated_at=? "
        "WHERE milestone_id=?",
        (now, now, milestone_id),
    )
    rows = db.query("SELECT * FROM project_milestones WHERE milestone_id=?", (milestone_id,))
    return {"ok": True, "milestone": rows[0]}


@router.post("/api/projects/{project_id}/workflows")
async def create_project_workflow(project_id: str, body: WorkflowCreateIn, request: Request):
    ensure_schema()
    _require_write(request, "POST")
    _get_project(project_id)
    if body.goal_id and not db.query(
        "SELECT 1 FROM project_goals WHERE goal_id=? AND project_id=?",
        (body.goal_id, project_id),
    ):
        raise HTTPException(status_code=404, detail=f"目标不存在或不属于该项目：{body.goal_id}")
    wid = _new_id("wf")
    now = _now()
    db.execute(
        "INSERT INTO project_workflows(workflow_id,project_id,goal_id,state,"
        "approval_id,approved_by,approved_at,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (wid, project_id, body.goal_id, "requirements", "", "", "", now, now),
    )
    rows = db.query("SELECT * FROM project_workflows WHERE workflow_id=?", (wid,))
    return {"ok": True, "workflow": _workflow_out(rows[0], [])}


@router.post("/api/projects/{project_id}/workflows/{workflow_id}/transition")
async def transition_project_workflow(
    project_id: str, workflow_id: str, body: TransitionIn, request: Request,
):
    ensure_schema()
    actor = _require_write(request, "POST")
    _get_project(project_id)
    rows = db.query(
        "SELECT * FROM project_workflows WHERE workflow_id=? AND project_id=?",
        (workflow_id, project_id),
    )
    if not rows:
        raise HTTPException(status_code=404, detail=f"工作流不存在：{workflow_id}")
    wf = rows[0]
    current = wf["state"]
    to_state = body.to_state.strip()
    if to_state not in WORKFLOW_STATES:
        raise HTTPException(status_code=400, detail=f"未知工作流状态：{to_state}")
    if to_state not in WORKFLOW_TRANSITIONS.get(current, frozenset()):
        raise HTTPException(
            status_code=409,
            detail=f"非法状态迁移：{current} → {to_state}",
        )
    approval_id = ""
    approved_by = ""
    approved_at = ""
    if current == "confirm":
        raw = request.headers.get(approvals.APPROVAL_HEADER, "")
        if not raw:
            rec = approvals.create(
                "POST", request.url.path, actor,
                f"项目 {project_id} 工作流 {workflow_id} 人工确认（confirm→assign）",
                preview={"project_id": project_id, "workflow_id": workflow_id,
                         "to_state": to_state},
                ctx={"project_id": project_id, "workflow_id": workflow_id, "agent": actor},
            )
            return JSONResponse(
                status_code=202,
                content={
                    "detail": "该状态迁移需要人工确认：请先批准审批单并携带 "
                              f"{approvals.APPROVAL_HEADER} 票据重试",
                    "requires_approval": True,
                    "approval": rec,
                    "why": "workflow confirm→assign 人工确认闸门",
                },
            )
        aid, ticket = approvals.split_header(raw)
        if not aid or not ticket:
            raise HTTPException(
                status_code=403,
                detail="人工确认票据格式无效（应为 <approval_id>:<ticket>）",
            )
        ok, why = approvals.verify_and_consume(
            aid, ticket, "POST", request.url.path, actor,
        )
        if not ok:
            raise HTTPException(status_code=403, detail=f"人工确认票据无效：{why}")
        approval_id = aid
        approved_by = actor
        approved_at = _now()

    now = _now()
    if current == "confirm":
        db.execute(
            "UPDATE project_workflows SET state=?, approval_id=?, approved_by=?, "
            "approved_at=?, updated_at=? WHERE workflow_id=?",
            (to_state, approval_id, approved_by, approved_at, now, workflow_id),
        )
    else:
        db.execute(
            "UPDATE project_workflows SET state=?, updated_at=? WHERE workflow_id=?",
            (to_state, now, workflow_id),
        )
    db.execute(
        "INSERT INTO project_workflow_events(workflow_id,from_state,to_state,actor,"
        "reason,evidence,created_at) VALUES(?,?,?,?,?,?,?)",
        (workflow_id, current, to_state, actor, body.reason,
         _json_dump(body.evidence), now),
    )
    rows = db.query("SELECT * FROM project_workflows WHERE workflow_id=?", (workflow_id,))
    events = db.query(
        "SELECT * FROM project_workflow_events WHERE workflow_id=? ORDER BY id ASC",
        (workflow_id,),
    )
    return {"ok": True, "workflow": _workflow_out(rows[0], events)}
