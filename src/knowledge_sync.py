"""外部知识同步账本（T5-05，2026-12-20）。

守三件事：
1. **幂等**：每条同步动作有唯一 `idem_key = direction:source:remote_id:content_hash`，
   同一动作重复调用返回账本里的终态结果，不重复写本地记录、不重复调 pusher。
2. **失败可重试且不重复写**：失败落 `knowledge_sync_ledger(state='failed')`，
   `retry_failed()` 复用同一行（只增 attempts），不会新插账本行；
   pull 重试若本地内容已等于目标 hash 则直接标 applied，不再写记录。
3. **双向不互相覆盖**：
   - pull 遇到本地已改（`local_dirty=1`）且内容不同 ⇒ 记 conflict，本地不动；
   - push 遇到远端已改（`remote_hash_fn` 返回的 hash 与 `base_hash` 不符且不等于本地）
     ⇒ 记 conflict，远端/本地都不写，pusher 不调用；
   - 冲突记录在 `resolve_conflict()` 显式选边前拒绝后续 pull/push。

表：
- `external_knowledge_records`：本地保存的外部知识副本（UNIQUE(source, remote_id)），
  `base_hash` 是双方最后一次一致时的内容 hash，`local_dirty` 标记本地已改。
- `knowledge_sync_ledger`：每次同步动作一行（UNIQUE(idem_key)），状态
  applied / failed / conflict / skipped / resolved_local / resolved_remote。
"""
import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import db

router = APIRouter()

_TERMINAL_STATES = ("applied", "skipped", "conflict", "resolved_local", "resolved_remote")
_PUSHERS: Dict[str, Callable[..., Any]] = {}
_REMOTE_HASHERS: Dict[str, Callable[[str, str], Optional[str]]] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _req(value: Any, name: str) -> str:
    s = str(value or "").strip()
    if not s:
        raise ValueError(f"{name} 不能为空")
    return s


def _idem(direction: str, source: str, remote_id: str, content_hash: str) -> str:
    return f"{direction}:{source}:{remote_id}:{content_hash}"


def _ensure_schema() -> None:
    db.execute_script(
        "CREATE TABLE IF NOT EXISTS external_knowledge_records ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " source TEXT NOT NULL,"
        " remote_id TEXT NOT NULL,"
        " content TEXT NOT NULL DEFAULT '',"
        " content_hash TEXT NOT NULL DEFAULT '',"
        " remote_rev TEXT NOT NULL DEFAULT '',"
        " base_hash TEXT NOT NULL DEFAULT '',"
        " local_dirty INTEGER NOT NULL DEFAULT 0,"
        " conflict INTEGER NOT NULL DEFAULT 0,"
        " conflict_detail TEXT NOT NULL DEFAULT '',"
        " created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL,"
        " UNIQUE(source, remote_id));"
        "CREATE TABLE IF NOT EXISTS knowledge_sync_ledger ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " idem_key TEXT NOT NULL UNIQUE,"
        " source TEXT NOT NULL,"
        " direction TEXT NOT NULL,"
        " remote_id TEXT NOT NULL,"
        " content_hash TEXT NOT NULL DEFAULT '',"
        " payload TEXT NOT NULL DEFAULT '',"
        " state TEXT NOT NULL,"
        " attempts INTEGER NOT NULL DEFAULT 1,"
        " last_error TEXT NOT NULL DEFAULT '',"
        " detail_json TEXT NOT NULL DEFAULT '{}',"
        " created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL);"
        "CREATE INDEX IF NOT EXISTS idx_ksync_ledger_state"
        " ON knowledge_sync_ledger(state);"
        "CREATE INDEX IF NOT EXISTS idx_ksync_ledger_src"
        " ON knowledge_sync_ledger(source, remote_id);"
    )


def register_pusher(source: str, fn: Optional[Callable[..., Any]] = None):
    """登记外部推送函数：`fn(source, remote_id, content, idem_key) -> rev|dict|None`。
    可作装饰器 `@register_pusher("kb")` 或直接 `register_pusher("kb", fn)`。"""
    def _reg(f: Callable[..., Any]):
        _PUSHERS[source] = f
        return f
    if fn is not None:
        return _reg(fn)
    return _reg


def register_remote_hasher(source: str, fn: Optional[Callable[[str, str], Optional[str]]] = None):
    """登记远端内容探针：`fn(source, remote_id) -> 远端当前内容 hash | None`。
    用于 push 前检测远端是否已被别人改过（决定是否记 conflict）。"""
    def _reg(f):
        _REMOTE_HASHERS[source] = f
        return f
    if fn is not None:
        return _reg(fn)
    return _reg


def _get_record(source: str, remote_id: str) -> Optional[Dict[str, Any]]:
    rows = db.query(
        "SELECT * FROM external_knowledge_records WHERE source=? AND remote_id=?",
        (source, remote_id))
    return rows[0] if rows else None


def _get_ledger(idem_key: str) -> Optional[Dict[str, Any]]:
    rows = db.query("SELECT * FROM knowledge_sync_ledger WHERE idem_key=?", (idem_key,))
    return rows[0] if rows else None


def _parse_detail(raw: Any) -> Dict[str, Any]:
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_ledger(idem_key: str, source: str, direction: str, remote_id: str,
                  content: str, content_hash: str, state: str,
                  attempts: int = 1, error: str = "",
                  detail: Optional[Dict[str, Any]] = None) -> int:
    now = _now()
    detail_json = json.dumps(detail or {}, ensure_ascii=False)
    existing = _get_ledger(idem_key)
    if existing:
        db.execute(
            "UPDATE knowledge_sync_ledger SET state=?, attempts=?, last_error=?, "
            "detail_json=?, updated_at=? WHERE id=?",
            (state, attempts, error[:500], detail_json, now, existing["id"]))
        return int(existing["id"])
    return db.execute_insert(
        "INSERT INTO knowledge_sync_ledger(idem_key, source, direction, remote_id, "
        "content_hash, payload, state, attempts, last_error, detail_json, "
        "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (idem_key, source, direction, remote_id, content_hash, content, state,
         attempts, error[:500], detail_json, now, now))


def _result(state: str, action: str, idem_key: str, ledger_id: Optional[int],
            record: Optional[Dict[str, Any]], conflict: bool = False,
            error: str = "", detail: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "status": state,
        "action": action,
        "idem_key": idem_key,
        "ledger_id": ledger_id,
        "conflict": bool(conflict),
        "error": error,
        "detail": detail or {},
        "record": record,
    }


# ---------------------------------------------------------------- 本地编辑

def edit_local(source: str, remote_id: str, content: str) -> Dict[str, Any]:
    """本地修改外部知识副本：置 local_dirty=1，后续 pull 不会直接覆盖它。"""
    _ensure_schema()
    source = _req(source, "source")
    remote_id = _req(remote_id, "remote_id")
    content = content if content is not None else ""
    chash = _sha256(content)
    now = _now()
    rec = _get_record(source, remote_id)
    if rec is None:
        db.execute(
            "INSERT INTO external_knowledge_records(source, remote_id, content, "
            "content_hash, remote_rev, base_hash, local_dirty, conflict, "
            "conflict_detail, created_at, updated_at) "
            "VALUES(?,?,?,?, '', '', 1, 0, '', ?, ?)",
            (source, remote_id, content, chash, now, now))
    elif rec["content_hash"] != chash:
        db.execute(
            "UPDATE external_knowledge_records SET content=?, content_hash=?, "
            "local_dirty=1, updated_at=? WHERE id=?",
            (content, chash, now, rec["id"]))
    return _get_record(source, remote_id) or {}


# ---------------------------------------------------------------- pull

def _apply_pull(source: str, remote_id: str, content: str, chash: str,
                remote_rev: str, idem_key: str, attempts: int,
                payload: str) -> Dict[str, Any]:
    now = _now()
    rec = _get_record(source, remote_id)
    if rec is None:
        db.execute(
            "INSERT INTO external_knowledge_records(source, remote_id, content, "
            "content_hash, remote_rev, base_hash, local_dirty, conflict, "
            "conflict_detail, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,0,0,'',?,?)",
            (source, remote_id, content, chash, remote_rev, chash, now, now))
        lid = _write_ledger(idem_key, source, "pull", remote_id, payload, chash,
                            "applied", attempts=attempts, detail={"op": "created"})
        return _result("applied", "created", idem_key, lid,
                       _get_record(source, remote_id))

    if rec["conflict"]:
        lid = _write_ledger(idem_key, source, "pull", remote_id, payload, chash,
                            "conflict", attempts=attempts,
                            detail={"reason": "existing_conflict"})
        return _result("conflict", "skipped", idem_key, lid, rec, conflict=True,
                       detail={"reason": "existing_conflict"})

    local_changed = bool(rec["local_dirty"]) or rec["content_hash"] != rec["base_hash"]
    if local_changed and rec["content_hash"] != chash:
        detail = {
            "reason": "local_changed", "direction": "pull",
            "source": source, "remote_id": remote_id,
            "local_hash": rec["content_hash"], "local_content": rec["content"],
            "remote_hash": chash, "remote_content": content,
            "remote_rev": remote_rev,
        }
        db.execute(
            "UPDATE external_knowledge_records SET conflict=1, conflict_detail=?, "
            "updated_at=? WHERE id=?",
            (json.dumps(detail, ensure_ascii=False), now, rec["id"]))
        lid = _write_ledger(idem_key, source, "pull", remote_id, payload, chash,
                            "conflict", attempts=attempts, detail=detail)
        return _result("conflict", "skipped", idem_key, lid,
                       _get_record(source, remote_id), conflict=True, detail=detail)

    if rec["content_hash"] == chash:
        # 本地内容已与远端一致：只收敛 dirty/base，不重复写内容。
        db.execute(
            "UPDATE external_knowledge_records SET base_hash=?, local_dirty=0, "
            "remote_rev=COALESCE(NULLIF(?, ''), remote_rev), updated_at=? WHERE id=?",
            (chash, remote_rev, now, rec["id"]))
        lid = _write_ledger(idem_key, source, "pull", remote_id, payload, chash,
                            "skipped", attempts=attempts, detail={"op": "already_equal"})
        return _result("skipped", "skipped", idem_key, lid,
                       _get_record(source, remote_id), detail={"op": "already_equal"})

    db.execute(
        "UPDATE external_knowledge_records SET content=?, content_hash=?, base_hash=?, "
        "remote_rev=COALESCE(NULLIF(?, ''), remote_rev), local_dirty=0, conflict=0, "
        "conflict_detail='', updated_at=? WHERE id=?",
        (content, chash, chash, remote_rev, now, rec["id"]))
    lid = _write_ledger(idem_key, source, "pull", remote_id, payload, chash,
                        "applied", attempts=attempts, detail={"op": "updated"})
    return _result("applied", "updated", idem_key, lid,
                   _get_record(source, remote_id), detail={"op": "updated"})


def pull_item(source: str, remote_id: str, content: str,
              remote_rev: str = "") -> Dict[str, Any]:
    """拉取一条外部知识写入本地副本。幂等；本地已改则记冲突不覆盖。"""
    _ensure_schema()
    source = _req(source, "source")
    remote_id = _req(remote_id, "remote_id")
    content = content if content is not None else ""
    remote_rev = remote_rev or ""
    chash = _sha256(content)
    idem_key = _idem("pull", source, remote_id, chash)
    led = _get_ledger(idem_key)
    if led and led["state"] in _TERMINAL_STATES:
        rec = _get_record(source, remote_id)
        return _result(led["state"], "skipped", idem_key, int(led["id"]), rec,
                       conflict=led["state"] == "conflict",
                       detail=_parse_detail(led["detail_json"]))
    attempts = int(led["attempts"]) + 1 if led and led["state"] == "failed" else 1
    try:
        return _apply_pull(source, remote_id, content, chash, remote_rev,
                           idem_key, attempts, payload=content)
    except Exception as e:  # 失败留下 failed 行，供 retry_failed 复用同一 keys
        lid = _write_ledger(idem_key, source, "pull", remote_id, content, chash,
                            "failed", attempts=attempts, error=str(e),
                            detail={"op": "pull", "remote_rev": remote_rev})
        return _result("failed", "failed", idem_key, lid,
                       _get_record(source, remote_id), error=str(e))


# ---------------------------------------------------------------- push

def _hasher_for(source: str, override=None):
    return override if override is not None else _REMOTE_HASHERS.get(source)


def _pusher_for(source: str, override=None):
    return override if override is not None else _PUSHERS.get(source)


def _push_conflict(source: str, remote_id: str, rec: Dict[str, Any], chash: str,
                   remote_hash: str, idem_key: str, attempts: int,
                   detail_extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    now = _now()
    detail = {
        "reason": "remote_changed", "direction": "push",
        "source": source, "remote_id": remote_id,
        "local_hash": chash, "local_content": rec["content"],
        "remote_hash": remote_hash, "remote_content": "",
        "remote_rev": rec["remote_rev"],
    }
    if detail_extra:
        detail.update(detail_extra)
    db.execute(
        "UPDATE external_knowledge_records SET conflict=1, conflict_detail=?, "
        "updated_at=? WHERE id=?",
        (json.dumps(detail, ensure_ascii=False), now, rec["id"]))
    lid = _write_ledger(idem_key, source, "push", remote_id, rec["content"], chash,
                        "conflict", attempts=attempts, detail=detail)
    return _result("conflict", "skipped", idem_key, lid,
                   _get_record(source, remote_id), conflict=True, detail=detail)


def _mark_push_applied(rec: Dict[str, Any], chash: str, rev: str,
                       idem_key: str, source: str, remote_id: str, content: str,
                       state: str = "applied", detail: Optional[Dict[str, Any]] = None,
                       attempts: int = 1) -> Dict[str, Any]:
    now = _now()
    db.execute(
        "UPDATE external_knowledge_records SET base_hash=?, "
        "remote_rev=COALESCE(NULLIF(?, ''), remote_rev), local_dirty=0, conflict=0, "
        "conflict_detail='', updated_at=? WHERE id=?",
        (chash, rev or "", now, rec["id"]))
    lid = _write_ledger(idem_key, source, "push", remote_id, content, chash,
                        state, attempts=attempts, detail=detail or {"op": "updated"})
    return _result(state, "pushed", idem_key, lid, _get_record(source, remote_id),
                   detail=detail or {"op": "updated"})


def push_item(source: str, remote_id: str, pusher=None,
              remote_hash_fn=None) -> Dict[str, Any]:
    """把本地副本推到远端。幂等；远端已改且不同于本地 ⇒ conflict，不调用 pusher。"""
    _ensure_schema()
    source = _req(source, "source")
    remote_id = _req(remote_id, "remote_id")
    rec = _get_record(source, remote_id)
    if rec is None:
        raise LookupError(f"record not found: {source}/{remote_id}")
    chash = rec["content_hash"]
    idem_key = _idem("push", source, remote_id, chash)
    led = _get_ledger(idem_key)
    if led:
        if led["state"] in _TERMINAL_STATES:
            return _result(led["state"], "skipped", idem_key, int(led["id"]), rec,
                           conflict=led["state"] == "conflict",
                           detail=_parse_detail(led["detail_json"]))
        # failed 行：重复 push 不自动重试，显式走 retry_failed，避免重复写。
        return _result("failed", "skipped", idem_key, int(led["id"]), rec,
                       error=led["last_error"])
    if rec["conflict"]:
        return _result("conflict", "skipped", idem_key, None, rec, conflict=True,
                       detail={"reason": "existing_conflict"})

    attempts = 1
    hasher = _hasher_for(source, remote_hash_fn)
    if hasher is not None:
        try:
            remote_hash = hasher(source, remote_id) or ""
        except Exception as e:
            lid = _write_ledger(idem_key, source, "push", remote_id, rec["content"],
                                chash, "failed", attempts=attempts,
                                error=f"remote_hash_error: {e}",
                                detail={"phase": "remote_hash"})
            return _result("failed", "failed", idem_key, lid, rec,
                           error=f"remote_hash_error: {e}")
        if remote_hash == chash:
            return _mark_push_applied(
                rec, chash, "", idem_key, source, remote_id, rec["content"],
                detail={"op": "already_remote"}, attempts=attempts)
        # 远端相对 base_hash 被改过且不等于本地 ⇒ 不覆盖远端。
        if remote_hash and remote_hash != rec["base_hash"]:
            return _push_conflict(source, remote_id, rec, chash, remote_hash,
                                  idem_key, attempts)

    fn = _pusher_for(source, pusher)
    if fn is None:
        err = f"no pusher registered for source: {source}"
        lid = _write_ledger(idem_key, source, "push", remote_id, rec["content"],
                            chash, "failed", attempts=attempts, error=err,
                            detail={"phase": "resolve_pusher"})
        return _result("failed", "failed", idem_key, lid, rec, error=err)
    try:
        out = fn(source, remote_id, rec["content"], idem_key)
        if isinstance(out, dict):
            rev = str(out.get("rev") or out.get("remote_rev") or "")
        elif out:
            rev = str(out)
        else:
            rev = ""
    except Exception as e:
        lid = _write_ledger(idem_key, source, "push", remote_id, rec["content"],
                            chash, "failed", attempts=attempts, error=str(e),
                            detail={"phase": "push"})
        return _result("failed", "failed", idem_key, lid, rec, error=str(e))
    return _mark_push_applied(rec, chash, rev, idem_key, source, remote_id,
                              rec["content"], attempts=attempts)


# ---------------------------------------------------------------- retry

def _retry_one(row: Dict[str, Any], pusher=None, remote_hash_fn=None) -> Dict[str, Any]:
    source = row["source"]
    remote_id = row["remote_id"]
    chash = row["content_hash"]
    idem_key = row["idem_key"]
    attempts = int(row["attempts"]) + 1
    direction = row["direction"]
    rec = _get_record(source, remote_id)

    if direction == "pull":
        payload = row["payload"] or ""
        if _sha256(payload) != chash:
            # 账本 payload 与 hash 不一致（数据损坏），不写。
            _write_ledger(idem_key, source, "pull", remote_id, payload, chash,
                          "failed", attempts=attempts, error="payload_hash_mismatch")
            return {"idem_key": idem_key, "status": "failed",
                    "error": "payload_hash_mismatch"}
        if rec is not None and rec["content_hash"] == chash:
            # 已经落过：只改账本状态，不重复写记录。
            _write_ledger(idem_key, source, "pull", remote_id, payload, chash,
                          "applied", attempts=attempts, detail={"op": "already_applied"})
            return {"idem_key": idem_key, "status": "applied",
                    "action": "noop_already_applied"}
        rev = str(_parse_detail(row["detail_json"]).get("remote_rev") or "")
        try:
            r = _apply_pull(source, remote_id, payload, chash, rev, idem_key,
                            attempts, payload=payload)
            return {"idem_key": idem_key, "status": r["status"], "action": r["action"]}
        except Exception as e:
            _write_ledger(idem_key, source, "pull", remote_id, payload, chash,
                          "failed", attempts=attempts, error=str(e))
            return {"idem_key": idem_key, "status": "failed", "error": str(e)}

    if direction != "push":
        _write_ledger(idem_key, source, row["direction"], remote_id, row["payload"],
                      chash, "failed", attempts=attempts,
                      error=f"unknown direction: {direction}")
        return {"idem_key": idem_key, "status": "failed",
                "error": f"unknown direction: {direction}"}

    if rec is None:
        _write_ledger(idem_key, source, "push", remote_id, row["payload"], chash,
                      "skipped", attempts=attempts, detail={"reason": "record_missing"})
        return {"idem_key": idem_key, "status": "skipped",
                "action": "record_missing"}
    if rec["conflict"]:
        _write_ledger(idem_key, source, "push", remote_id, row["payload"], chash,
                      "conflict", attempts=attempts,
                      detail={"reason": "existing_conflict"})
        return {"idem_key": idem_key, "status": "conflict"}
    if rec["content_hash"] != chash:
        _write_ledger(idem_key, source, "push", remote_id, row["payload"], chash,
                      "skipped", attempts=attempts, detail={"reason": "local_changed"})
        return {"idem_key": idem_key, "status": "skipped",
                "action": "local_changed"}

    hasher = _hasher_for(source, remote_hash_fn)
    if hasher is not None:
        try:
            remote_hash = hasher(source, remote_id) or ""
        except Exception as e:
            _write_ledger(idem_key, source, "push", remote_id, row["payload"], chash,
                          "failed", attempts=attempts,
                          error=f"remote_hash_error: {e}")
            return {"idem_key": idem_key, "status": "failed",
                    "error": f"remote_hash_error: {e}"}
        if remote_hash == chash:
            _mark_push_applied(rec, chash, "", idem_key, source, remote_id,
                               rec["content"], detail={"op": "already_remote"},
                               attempts=attempts)
            return {"idem_key": idem_key, "status": "applied",
                    "action": "already_remote"}
        if remote_hash and remote_hash != rec["base_hash"]:
            _push_conflict(source, remote_id, rec, chash, remote_hash, idem_key,
                           attempts)
            return {"idem_key": idem_key, "status": "conflict"}

    fn = _pusher_for(source, pusher)
    if fn is None:
        err = f"no pusher registered for source: {source}"
        _write_ledger(idem_key, source, "push", remote_id, row["payload"], chash,
                      "failed", attempts=attempts, error=err)
        return {"idem_key": idem_key, "status": "failed", "error": err}
    try:
        out = fn(source, remote_id, rec["content"], idem_key)
        if isinstance(out, dict):
            rev = str(out.get("rev") or out.get("remote_rev") or "")
        elif out:
            rev = str(out)
        else:
            rev = ""
    except Exception as e:
        _write_ledger(idem_key, source, "push", remote_id, row["payload"], chash,
                      "failed", attempts=attempts, error=str(e),
                      detail={"phase": "push"})
        return {"idem_key": idem_key, "status": "failed", "error": str(e)}
    _mark_push_applied(rec, chash, rev, idem_key, source, remote_id,
                       rec["content"], attempts=attempts)
    return {"idem_key": idem_key, "status": "applied", "action": "retried"}


def retry_failed(source: Optional[str] = None, limit: int = 50,
                 pusher=None, remote_hash_fn=None) -> Dict[str, Any]:
    """重试所有 failed 账本行（复用同一行，attempts+1，不新插行）。"""
    _ensure_schema()
    sql = "SELECT * FROM knowledge_sync_ledger WHERE state='failed'"
    params: List[Any] = []
    if source:
        sql += " AND source=?"
        params.append(source)
    sql += " ORDER BY id ASC LIMIT ?"
    params.append(max(1, min(int(limit or 50), 500)))
    rows = db.query(sql, tuple(params))
    results = []
    counts: Dict[str, int] = {}
    for row in rows:
        r = _retry_one(row, pusher=pusher, remote_hash_fn=remote_hash_fn)
        results.append(r)
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"retried": len(rows), "counts": counts, "results": results}


# ---------------------------------------------------------------- conflict

def resolve_conflict(source: str, remote_id: str, choice: str) -> Dict[str, Any]:
    """显式选边解冲突：choice='local' 保留本地（并标 dirty 待推送）/ 'remote' 采用远端。"""
    _ensure_schema()
    source = _req(source, "source")
    remote_id = _req(remote_id, "remote_id")
    if choice not in ("local", "remote"):
        raise ValueError("choice 必须是 local 或 remote")
    rec = _get_record(source, remote_id)
    if rec is None:
        raise LookupError(f"record not found: {source}/{remote_id}")
    if not rec["conflict"]:
        raise RuntimeError("no conflict to resolve")
    detail = _parse_detail(rec["conflict_detail"])
    now = _now()
    if choice == "local":
        base_hash = detail.get("remote_hash") or rec["base_hash"]
        db.execute(
            "UPDATE external_knowledge_records SET base_hash=?, local_dirty=1, "
            "conflict=0, conflict_detail='', updated_at=? WHERE id=?",
            (base_hash, now, rec["id"]))
        new_state = "resolved_local"
    else:
        content = detail.get("remote_content") or ""
        chash = detail.get("remote_hash") or _sha256(content)
        rev = detail.get("remote_rev") or ""
        db.execute(
            "UPDATE external_knowledge_records SET content=?, content_hash=?, "
            "base_hash=?, remote_rev=COALESCE(NULLIF(?, ''), remote_rev), "
            "local_dirty=0, conflict=0, conflict_detail='', updated_at=? WHERE id=?",
            (content, chash, chash, rev, now, rec["id"]))
        new_state = "resolved_remote"
    db.execute(
        "UPDATE knowledge_sync_ledger SET state=?, updated_at=? "
        "WHERE source=? AND remote_id=? AND state='conflict'",
        (new_state, now, source, remote_id))
    return {"status": new_state, "record": _get_record(source, remote_id)}


# ---------------------------------------------------------------- 查询

def list_ledger(source: Optional[str] = None, state: Optional[str] = None,
                direction: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    _ensure_schema()
    sql = "SELECT * FROM knowledge_sync_ledger WHERE 1=1"
    params: List[Any] = []
    if source:
        sql += " AND source=?"
        params.append(source)
    if state:
        sql += " AND state=?"
        params.append(state)
    if direction:
        sql += " AND direction=?"
        params.append(direction)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(int(limit or 100), 500)))
    rows = db.query(sql, tuple(params))
    for r in rows:
        r["detail"] = _parse_detail(r.pop("detail_json", "{}"))
    return rows


def list_records(source: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
    _ensure_schema()
    sql = "SELECT * FROM external_knowledge_records WHERE 1=1"
    params: List[Any] = []
    if source:
        sql += " AND source=?"
        params.append(source)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(int(limit or 200), 500)))
    return db.query(sql, tuple(params))


def sync_status(source: Optional[str] = None) -> Dict[str, Any]:
    _ensure_schema()
    where = " WHERE source=?" if source else ""
    params: tuple = (source,) if source else ()
    by_state = {}
    for r in db.query(
            "SELECT state, COUNT(*) AS n FROM knowledge_sync_ledger" + where +
            " GROUP BY state", params):
        by_state[r["state"]] = int(r["n"])
    recs = db.query(
        "SELECT COUNT(*) AS n, "
        "SUM(CASE WHEN conflict=1 THEN 1 ELSE 0 END) AS conflicts, "
        "SUM(CASE WHEN local_dirty=1 THEN 1 ELSE 0 END) AS dirty "
        "FROM external_knowledge_records" + where, params)[0]
    return {
        "records": int(recs["n"] or 0),
        "conflicts": int(recs["conflicts"] or 0),
        "dirty": int(recs["dirty"] or 0),
        "ledger": by_state,
        "failed": by_state.get("failed", 0),
        "sources": [r["source"] for r in db.query(
            "SELECT DISTINCT source FROM external_knowledge_records" + where +
            " ORDER BY source", params)],
    }


# ---------------------------------------------------------------- 路由

class PullIn(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    remote_id: str = Field(min_length=1, max_length=400)
    content: str = Field(default="", max_length=200000)
    remote_rev: str = Field(default="", max_length=200)


class PushIn(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    remote_id: str = Field(min_length=1, max_length=400)


class LocalIn(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    remote_id: str = Field(min_length=1, max_length=400)
    content: str = Field(default="", max_length=200000)


class RetryIn(BaseModel):
    source: Optional[str] = Field(default=None, max_length=200)
    limit: int = Field(default=50, ge=1, le=500)


class ResolveIn(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    remote_id: str = Field(min_length=1, max_length=400)
    choice: str = Field(min_length=1, max_length=20)


@router.post("/api/knowledge/sync/pull")
async def route_pull(body: PullIn):
    try:
        return pull_item(body.source, body.remote_id, body.content, body.remote_rev)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/knowledge/sync/push")
async def route_push(body: PushIn):
    try:
        return push_item(body.source, body.remote_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/knowledge/sync/local")
async def route_local(body: LocalIn):
    try:
        rec = edit_local(body.source, body.remote_id, body.content)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"status": "saved", "record": rec}


@router.post("/api/knowledge/sync/retry")
async def route_retry(body: Optional[RetryIn] = None):
    b = body or RetryIn()
    return retry_failed(source=b.source, limit=b.limit)


@router.post("/api/knowledge/sync/resolve")
async def route_resolve(body: ResolveIn):
    try:
        return resolve_conflict(body.source, body.remote_id, body.choice)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/api/knowledge/sync/ledger")
async def route_ledger(source: Optional[str] = None, state: Optional[str] = None,
                       direction: Optional[str] = None,
                       limit: int = Query(default=100, ge=1, le=500)):
    return {"ledger": list_ledger(source, state, direction, limit)}


@router.get("/api/knowledge/sync/records")
async def route_records(source: Optional[str] = None,
                        limit: int = Query(default=200, ge=1, le=500)):
    return {"records": list_records(source, limit)}


@router.get("/api/knowledge/sync/status")
async def route_status(source: Optional[str] = None):
    return sync_status(source)
