"""T3-04 智能调度：按能力/成功率/负载/成本/截止时间选执行者（向后兼容）。

两段式：
  · `decide(...)` 纯函数：输入任务行 + 候选集 + manifest + 统计 + 负载 + 剩余秒数，
    输出决策字典；**没有调度元数据（schedule_mode/required_caps/allowed_agents/
    verifier_agent 全空）一律返回 None**，调用方保持既有派发行为。
  · `resolve_schedule(...)` 生产包装：从 registry / manifest / db 装配上下文后调
    `decide`（测试可 monkeypatch `default_context` 注入）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

MODES = ("manual", "auto", "multi", "agent_set")
SCHEDULE_FIELDS = ("schedule_mode", "required_caps", "allowed_agents", "verifier_agent")

# 自动排序权重（见 _auto_score）：成功率主项，负载/成本轻罚，任务类型命中微奖。
W_SUCCESS = 0.50
W_LOAD = 0.20
W_COST = 0.10
W_TYPE_HIT = 0.05

_READ_FS = {"read", "read_write", "read-write", "rw", "ro", "readonly"}
_WRITE_FS = {"write", "write_only", "write-only", "read_write", "read-write", "rw"}
_SHELL_TRUTHY = {"true", "1", "yes", "on", "full", "allow", "allowed",
                 "sandbox", "read_only", "readonly", "exec", "shell"}


def _as_dict(row: Any) -> Dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    try:
        return dict(row)
    except Exception:  # noqa: BLE001
        return {}


def _as_list(value: Any) -> List[str]:
    """JSON 文本 / 列表 / 逗号分隔串 → 去空字符串列表；未知/None ⇒ []。"""
    if value is None:
        return []
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                value = json.loads(s)
            except Exception:  # noqa: BLE001
                value = [x.strip() for x in s.split(",")]
        else:
            value = [x.strip() for x in s.split(",")]
    if isinstance(value, (list, tuple, set)):
        out = []
        for x in value:
            t = str(x).strip()
            if t:
                out.append(t)
        return out
    return []


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _is_unknown(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip().lower() in ("", "unknown", "none?", "null"):
        return True
    return False


def scheduling_requested(row: Any) -> bool:
    d = _as_dict(row)
    for f in SCHEDULE_FIELDS:
        v = d.get(f)
        if isinstance(v, (list, tuple)):
            if any(str(x).strip() for x in v):
                return True
            continue
        if isinstance(v, str):
            s = v.strip()
            if not s or s in ("[]", "{}", "null", "None"):
                continue
            if s.startswith("["):
                try:
                    if not any(str(x).strip() for x in json.loads(s)):
                        continue
                except Exception:  # noqa: BLE001
                    pass
            return True
        if v not in (None, "", [], ()):
            return True
    return False


def _fs_readable(m: Dict[str, Any]) -> bool:
    v = _norm(m.get("filesystem_access"))
    return v in _READ_FS


def _fs_writable(m: Dict[str, Any]) -> bool:
    v = _norm(m.get("filesystem_access"))
    return v in _WRITE_FS


def _shell_ok(m: Dict[str, Any]) -> bool:
    v = m.get("shell_access")
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    return _norm(v) in _SHELL_TRUTHY


def _manifest_list(m: Dict[str, Any], key: str) -> List[str]:
    return _as_list(m.get(key))


def unmet_caps(manifest: Optional[Dict[str, Any]], required: Iterable[str]) -> List[str]:
    """返回未满足的能力项；`unknown` 永不满足（宁可拒派也不盲派）。"""
    req = [str(x).strip() for x in (required or []) if str(x).strip()]
    if not req:
        return []
    if not manifest:
        return list(req)
    m = dict(manifest)
    unmet: List[str] = []
    for raw in req:
        tok = raw.strip()
        low = tok.lower()
        ok = False
        if low in ("fs:read", "filesystem:read", "fs_read", "filesystem_read"):
            ok = _fs_readable(m)
        elif low in ("fs:write", "filesystem:write", "fs_write", "filesystem_write"):
            ok = _fs_writable(m)
        elif low in ("shell", "shell:exec", "shell_exec", "sh"):
            ok = _shell_ok(m)
        elif low in ("tools", "tools:any", "tool:any"):
            tools = _manifest_list(m, "tools")
            ok = bool(tools) and not all(_is_unknown(t) for t in tools)
        elif low.startswith("tool:"):
            name = tok.split(":", 1)[1].strip()
            ok = name in _manifest_list(m, "tools")
        elif low.startswith("mode:"):
            name = tok.split(":", 1)[1].strip()
            ok = name in _manifest_list(m, "supported_modes")
        elif low.startswith("model:"):
            name = tok.split(":", 1)[1].strip()
            ok = name in _manifest_list(m, "supported_models")
        elif low.startswith("permission:") or low.startswith("perm:"):
            name = tok.split(":", 1)[1].strip()
            prof = m.get("permission_profile")
            if isinstance(prof, (list, tuple)):
                ok = name in [str(x).strip() for x in prof]
            elif isinstance(prof, str):
                ok = prof.strip() == name
        else:
            name = tok.split(":", 1)[1].strip() if ":" in tok else tok
            caps = _manifest_list(m, "capabilities")
            tools = _manifest_list(m, "tools")
            ok = name in caps or name in tools or tok in caps or tok in tools
        if not ok:
            unmet.append(tok)
    return unmet


def _stat_entry(stats: Optional[Dict[str, Any]], agent_id: str,
                task_type: str) -> Dict[str, Any]:
    ent = (stats or {}).get(agent_id) or {}
    if not isinstance(ent, dict):
        return {}
    if "by_type" in ent:
        bt = ent.get("by_type") or {}
        if task_type and isinstance(bt, dict) and task_type in bt:
            return bt.get(task_type) or {}
        return ent.get("total") or {}
    return ent


def success_rate(entry: Dict[str, Any]) -> float:
    """Laplace 平滑：无数据 0.5，3/3 → 0.8；避免小样本全胜压过稳定执行者。"""
    try:
        n = int(entry.get("attempts") or 0)
        s = int(entry.get("success") or 0)
    except Exception:  # noqa: BLE001
        n, s = 0, 0
    return (s + 1.0) / (n + 2.0)


def avg_cost(entry: Dict[str, Any]) -> float:
    try:
        n = int(entry.get("attempts") or 0)
        c = float(entry.get("cost_total") or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0
    return (c / n) if n > 0 else 0.0


def _auto_score(entry: Dict[str, Any], load: int, task_type: str,
                has_type_data: bool) -> float:
    sr = success_rate(entry)
    return (W_SUCCESS * sr
            - W_LOAD * min(max(load, 0), 10) / 10.0
            - W_COST * min(max(avg_cost(entry), 0.0), 1.0)
            + (W_TYPE_HIT if has_type_data else 0.0))


def _auto_key(entry: Dict[str, Any], load: int, task_type: str,
              has_type_data: bool, agent_id: str):
    # 分高优先；同分按 agent_id 稳定排序，保证决策可复现。
    return (-_auto_score(entry, load, task_type, has_type_data), agent_id)


def _multi_key(entry: Dict[str, Any], load: int, agent_id: str):
    # 多 agent 模式先摊负载，其次成功率、成本。
    return (load, -success_rate(entry), avg_cost(entry), agent_id)


def _deadline_skip(manifest: Dict[str, Any], remaining_s: Optional[float]) -> Optional[str]:
    if remaining_s is None:
        return None
    if remaining_s <= 0:
        return "deadline_passed"
    tout = manifest.get("execution_timeout")
    if isinstance(tout, (int, float)) and tout > 0 and remaining_s < float(tout):
        return "deadline_insufficient"
    return None


def _parse_deadline_remaining(deadline_at: Any, now: Optional[datetime] = None) -> Optional[float]:
    s = str(deadline_at or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = now or datetime.now(timezone.utc)
        return (dt - now).total_seconds()
    except Exception:  # noqa: BLE001
        return None


def decide(row: Any, *, candidates: Iterable[str], manifests: Dict[str, Dict[str, Any]],
           stats: Optional[Dict[str, Any]] = None, loads: Optional[Dict[str, int]] = None,
           remaining_s: Optional[float] = None,
           faults: Optional[Dict[str, str]] = None,
           agent_caps: Optional[Dict[str, int]] = None) -> Optional[Dict[str, Any]]:
    """纯调度决策。无调度元数据 ⇒ None；否则返回含 ok/error/agent_id 的字典。

    faults: agent_id -> 隔离原因（T3-05）；agent_caps: agent_id -> 并发上限覆盖。
    两者缺省为空 ⇒ 与旧行为逐字节一致。
    """
    r = _as_dict(row)
    if not scheduling_requested(r):
        return None
    faults = faults or {}
    agent_caps = agent_caps or {}

    candidate_ids = [str(c) for c in (candidates or []) if str(c).strip()]
    if not candidate_ids and manifests:
        candidate_ids = list(manifests.keys())
    cand_set = set(candidate_ids)
    manifests = manifests or {}
    stats = stats or {}
    loads = loads or {}
    task_type = str(r.get("task_type") or "").strip()

    allowed = _as_list(r.get("allowed_agents"))
    required = _as_list(r.get("required_caps"))
    requested_mode = _norm(r.get("schedule_mode"))
    if not requested_mode:
        if allowed or required:
            mode = "auto"
        elif str(r.get("agent_id") or "").strip():
            mode = "manual"
        else:
            mode = "auto"
    else:
        mode = requested_mode

    skipped: Dict[str, str] = {}
    ranked: List[Dict[str, Any]] = []

    def _fail(err: str) -> Dict[str, Any]:
        return {"ok": False, "error": err, "mode": mode, "task_type": task_type,
                "agent_id": None, "verifier_agent": None, "reason": err,
                "ranked": ranked, "skipped": skipped}

    if mode not in MODES:
        return _fail("unknown_mode:%s" % mode)

    if mode == "manual":
        pick = str(r.get("agent_id") or "").strip()
        if not pick:
            return _fail("missing_agent")
        pool = [pick]
    elif mode == "agent_set":
        if not allowed:
            return _fail("empty_agent_set")
        pool = allowed
    elif mode == "multi":
        pool = allowed or candidate_ids
        if not pool:
            return _fail("empty_agent_set")
    else:  # auto
        pool = allowed or candidate_ids
        if not pool:
            return _fail("no_candidates")

    # 去重保持顺序
    pool = list(dict.fromkeys(pool))

    eligible: List[Dict[str, Any]] = []
    for aid in pool:
        if cand_set and aid not in cand_set:
            skipped[aid] = "not_dispatchable"
            continue
        manifest = manifests.get(aid)
        if not manifest:
            skipped[aid] = "no_manifest"
            continue
        bad = unmet_caps(manifest, required)
        if bad:
            skipped[aid] = "capability_mismatch:" + ",".join(bad)
            continue
        dl = _deadline_skip(manifest, remaining_s)
        if dl:
            skipped[aid] = dl
            continue
        iso = str(faults.get(aid) or "").strip()
        if iso:
            skipped[aid] = "isolated:" + iso
            continue
        load = int(loads.get(aid) or 0)
        lim = manifest.get("concurrency_limit")
        cap = agent_caps.get(aid)
        if isinstance(cap, (int, float)) and cap > 0:
            lim = cap
        if isinstance(lim, (int, float)) and lim > 0 and load >= int(lim):
            skipped[aid] = "concurrency_limit_reached"
            continue
        ent = _stat_entry(stats, aid, task_type)
        has_type_data = bool(task_type and isinstance((stats.get(aid) or {}), dict)
                             and task_type in (((stats.get(aid) or {}).get("by_type")) or {}))
        eligible.append({
            "agent_id": aid,
            "load": load,
            "success_rate": round(success_rate(ent), 4),
            "avg_cost": round(avg_cost(ent), 4),
            "score": round(_auto_score(ent, load, task_type, has_type_data), 4),
            "_entry": ent,
            "_type_hit": has_type_data,
        })

    if not eligible:
        # 报最有信息量的原因：优先能力不匹配
        reasons = list(dict.fromkeys(skipped.values()))
        err = "no_eligible_agent"
        if reasons:
            err += ":" + ";".join(reasons[:5])
        return _fail(err)

    if mode == "manual":
        ordered = eligible
    elif mode == "multi":
        ordered = sorted(eligible, key=lambda e: _multi_key(
            e["_entry"], e["load"], e["agent_id"]))
    else:
        ordered = sorted(eligible, key=lambda e: _auto_key(
            e["_entry"], e["load"], task_type, e["_type_hit"], e["agent_id"]))

    ranked = [{"agent_id": e["agent_id"], "score": e["score"],
               "success_rate": e["success_rate"], "avg_cost": e["avg_cost"],
               "load": e["load"]} for e in ordered]

    chosen = ordered[0]["agent_id"]

    verifier = None
    v_raw = str(r.get("verifier_agent") or "").strip()
    if v_raw:
        if v_raw.lower() == "auto":
            for e in ordered:
                if e["agent_id"] != chosen:
                    verifier = e["agent_id"]
                    break
            if not verifier:
                return _fail("verifier_unavailable")
        else:
            if v_raw == chosen:
                return _fail("verifier_not_independent")
            if cand_set and v_raw not in cand_set:
                return _fail("verifier_unavailable")
            if manifests and v_raw not in manifests:
                return _fail("verifier_unavailable")
            verifier = v_raw

    if mode == "manual":
        reason = "manual:%s" % chosen
    elif mode == "multi":
        reason = "multi:load=%d" % ordered[0]["load"]
    elif mode == "agent_set":
        reason = "agent_set:score=%.3f" % ordered[0]["score"]
    else:
        reason = "auto:score=%.3f" % ordered[0]["score"]

    return {"ok": True, "error": None, "mode": mode, "task_type": task_type,
            "agent_id": chosen, "verifier_agent": verifier, "reason": reason,
            "ranked": ranked, "skipped": skipped}


# ── 生产上下文装配（全部依赖懒加载；测试可整段 monkeypatch）──────────────

def _load_candidates_and_manifests():
    try:
        import registry
        candidates = list(registry.dispatchable_ids())
    except Exception:  # noqa: BLE001
        return [], {}
    try:
        import registry as _reg
        from adapters import manifest as _mf
        adapters = {}
        for cid in candidates:
            try:
                adapters[cid] = _reg.get_adapter(cid)
            except Exception:  # noqa: BLE001
                pass
        manifests = _mf.all_manifests(adapters=adapters)
    except Exception:  # noqa: BLE001
        manifests = {}
    return candidates, manifests or {}


def _load_stats():
    try:
        import db
        rows = db.query(
            "SELECT t.agent_id AS agent_id,"
            " COALESCE(NULLIF(t.task_type,''), NULLIF(t.role,''), '') AS task_type,"
            " COUNT(*) AS attempts,"
            " SUM(CASE WHEN a.status IN ('success','submitted') THEN 1 ELSE 0 END) AS success,"
            " SUM(COALESCE(a.cost,0)) AS cost_total"
            " FROM task_attempts a JOIN tasks t"
            " ON t.run_id=a.run_id AND t.task_id=a.task_id"
            " WHERE t.agent_id IS NOT NULL AND t.agent_id!=''"
            " GROUP BY t.agent_id, 3")
    except Exception:  # noqa: BLE001
        try:
            import db
            rows = db.query(
                "SELECT agent_id, '' AS task_type, COUNT(*) AS attempts,"
                " SUM(CASE WHEN status IN ('success','submitted') THEN 1 ELSE 0 END) AS success,"
                " SUM(COALESCE(cost,0)) AS cost_total"
                " FROM task_attempts WHERE agent_id IS NOT NULL AND agent_id!=''"
                " GROUP BY agent_id")
        except Exception:  # noqa: BLE001
            return {}
    out: Dict[str, Any] = {}
    for row in rows or []:
        aid = row.get("agent_id")
        if not aid:
            continue
        tt = str(row.get("task_type") or "")
        ent = out.setdefault(aid, {"by_type": {}, "total": {
            "attempts": 0, "success": 0, "cost_total": 0.0}})
        rec = {"attempts": int(row.get("attempts") or 0),
               "success": int(row.get("success") or 0),
               "cost_total": float(row.get("cost_total") or 0.0)}
        if tt:
            ent["by_type"][tt] = rec
        tot = ent["total"]
        tot["attempts"] += rec["attempts"]
        tot["success"] += rec["success"]
        tot["cost_total"] += rec["cost_total"]
    return out


def _load_loads(assigned_loads: Optional[Dict[str, int]] = None) -> Dict[str, int]:
    loads: Dict[str, int] = {}
    try:
        import db
        rows = db.query(
            "SELECT agent_id, COUNT(*) AS c FROM tasks"
            " WHERE status IN ('running','verifying') AND agent_id IS NOT NULL"
            " GROUP BY agent_id")
        for row in rows or []:
            if row.get("agent_id"):
                loads[row["agent_id"]] = int(row.get("c") or 0)
    except Exception:  # noqa: BLE001
        pass
    for k, v in (assigned_loads or {}).items():
        try:
            loads[k] = loads.get(k, 0) + int(v)
        except Exception:  # noqa: BLE001
            continue
    return loads


def _load_remaining_s(run_id: Optional[str]) -> Optional[float]:
    if not run_id:
        return None
    try:
        import db
        rows = db.query("SELECT deadline_at FROM task_runs WHERE run_id=?", (run_id,))
        if not rows:
            return None
        return _parse_deadline_remaining(rows[0].get("deadline_at"))
    except Exception:  # noqa: BLE001
        return None


def _load_faults_and_caps(agent_ids: Iterable[str]) -> Tuple[Dict[str, str], Dict[str, int]]:
    """T3-05：从 resilience.isolation 取隔离原因与并发上限覆盖。异常一律视为空。"""
    faults: Dict[str, str] = {}
    caps: Dict[str, int] = {}
    try:
        import resilience
        if not resilience.isolation_enabled():
            return faults, caps
        iso = getattr(resilience, "isolation", None)
        if iso is None:
            return faults, caps
        for aid in agent_ids:
            aid_s = str(aid or "").strip()
            if not aid_s:
                continue
            reason = ""
            try:
                reason = iso.isolated_reason(aid_s) or ""
            except Exception:  # noqa: BLE001
                reason = ""
            if reason:
                faults[aid_s] = reason
            try:
                cap = int(iso.agent_cap(aid_s) or 0)
            except Exception:  # noqa: BLE001
                cap = 0
            if cap > 0:
                caps[aid_s] = cap
    except Exception:  # noqa: BLE001
        return faults, caps
    return faults, caps


def default_context(row: Any, run_id: Optional[str] = None,
                    assigned_loads: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    candidates, manifests = _load_candidates_and_manifests()
    faults, agent_caps = _load_faults_and_caps(
        list(dict.fromkeys(list(candidates) + list(manifests.keys()))))
    return {"candidates": candidates, "manifests": manifests,
            "stats": _load_stats(), "loads": _load_loads(assigned_loads),
            "remaining_s": _load_remaining_s(run_id),
            "faults": faults, "agent_caps": agent_caps}


def resolve_schedule(row: Any, run_id: Optional[str] = None,
                     assigned_loads: Optional[Dict[str, int]] = None
                     ) -> Optional[Dict[str, Any]]:
    """生产入口：无调度元数据直接返回 None（零查询、零行为变化）。"""
    if not scheduling_requested(row):
        return None
    ctx = default_context(row, run_id=run_id, assigned_loads=assigned_loads)
    return decide(row, **ctx)
