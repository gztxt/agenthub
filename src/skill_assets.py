# -*- coding: utf-8 -*-
"""技能资产管理（P1-5 其余四件；手册 A9：Skill 当**软件资产**管）。

五件套里的 **digest** 已由 P1-5 首片落地（`src/skill_scan.py::package_digest`，断环F 自 skill.py 迁入）。
本模块补其余四件 —— **owner / version / scope / 状态机** —— 并**把 digest 接进准入**。

【为什么 digest 与状态机必须合起来才成立】

单有整包摘要，只能**发现**包变了（C8）；单有状态机，只能**声明**它处于哪一态（A9）。
两者分开都拦不住最要命的那种情况：**包被改了、资产还挂着 published** ——
改一个 `scripts/foo.py` 而没重新评审的包，仍在以「已发布」身份被 agent 依赖。
故本模块把二者焊在一起：

    published 记录「发布那一刻的整包 digest」；
    之后每次读资产，都用当前盘上的 digest 与它比 —— 不等 ⇒ `effective_status()='stale'`。
    **stale 不是 published 的修饰，是另一个态**：它不该被依赖，要重新走 Test→Review→Publish。

【状态机】（A9 的 Draft→Test→Review→Publish→Deprecate）

    draft ──▶ tested ──▶ reviewed ──▶ published ──▶ deprecated
      ▲          │           │            │             │
      └──────────┴───────────┴────────────┴─────────────┘
                        revise（重新起草）

规则（`transition_reason()` 逐条给理由，不是一句「非法」）：
  · **只能走 allowed 边**：跳级（draft→published）与跨级回退一律拒；
  · **publish 必须带上 digest**（或给 `path` 由本模块现算）—— 没有指纹的「已发布」
    等于不可追溯，那不是资产、是承诺；
  · `deprecated` 仍可 `revise` 回 draft（弃用≠删除，历史要留）。

【owner / version / scope 的口径】
  · owner：责任人。**空值不允许** —— 无主资产正是「无主副本必删」那条军规的成因；
  · version：`MAJOR.MINOR.PATCH`（可带 `-pre` 后缀），**只许前进**：已发布过的版本不得被
    「改回去」，否则下游对比会静默错位；
  · scope：`global` | `route:<名>` | `agent:<id>`，白名单。作用域是**影响面声明**，
    自由文本等于没有声明。

本模块的判定部分是纯函数 ⇒ L0 可整层测；存储部分走 `db`（幂等建表）。
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import db
import skill_scan

router = APIRouter()

#: 状态机。**显式列边**（不是「除了终态都能到」那种隐式规则）——
#: 隐式规则在加态时必然出错，而这里的每一条边都要能对上手册的那一步。
TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "draft": ("tested",),
    "tested": ("reviewed", "draft"),
    "reviewed": ("published", "draft"),
    "published": ("deprecated", "draft"),
    "deprecated": ("draft",),
}
STATES: Tuple[str, ...] = tuple(TRANSITIONS)
#: 只有这个态可以被 agent 依赖（其余态必须显式引用，见 A9 的「准入」语义）。
DEPENDABLE = "published"

_VERSION_RE = re.compile(r"\A(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.\-]+)?\Z")
_SCOPE_RE = re.compile(r"\A(?:global|route:[A-Za-z0-9_.\-]{1,40}|agent:[A-Za-z0-9_.\-]{1,64})\Z")


# ── 纯判定 ────────────────────────────────────────────────────────────
def parse_version(v: str) -> Optional[Tuple[int, int, int]]:
    """`MAJOR.MINOR.PATCH` → 三元组；不合法返回 None（**不猜**）。"""
    m = _VERSION_RE.match((v or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def compare_version(a: str, b: str) -> Optional[int]:
    """比较两个版本；任一方非法返回 None（调用方据此拒绝，而不是当 0 处理）。"""
    pa, pb = parse_version(a), parse_version(b)
    if pa is None or pb is None:
        return None
    return (pa > pb) - (pa < pb)


def validate_scope(scope: str) -> Optional[str]:
    """作用域白名单校验；返回**错误原因**（None = 合法）。"""
    s = (scope or "").strip()
    if not s:
        return "scope 不能为空（必须是 global / route:<名> / agent:<id> 之一）"
    if not _SCOPE_RE.match(s):
        return ("scope 形状非法：%r —— 只接受 global、route:<名>、agent:<id>" % s)
    return None


def transition_reason(frm: str, to: str) -> Optional[str]:
    """能否从 `frm` 走到 `to`；返回**拒绝原因**（None = 允许）。纯函数。"""
    frm, to = (frm or "").strip(), (to or "").strip()
    if frm not in TRANSITIONS:
        return "未知起始态 %r（可用 %s）" % (frm, ", ".join(STATES))
    if to not in TRANSITIONS:
        return "未知目标态 %r（可用 %s）" % (to, ", ".join(STATES))
    if to == frm:
        return "状态未变化（%s → %s）：重复推进不得当成功" % (frm, frm)
    if to not in TRANSITIONS[frm]:
        return ("不允许 %s → %s（从 %s 只能到 %s —— 状态机是显式列边的，"
                "跳级与跨级回退都要走 revise→draft）"
                % (frm, to, frm, " / ".join(TRANSITIONS[frm])))
    return None


def is_stale(rec: Dict[str, Any], current_digest: Optional[str]) -> bool:
    """**已发布但指纹变了** ⇒ 陈旧。

    两个前提都要成立才判 stale：
      · 资产处于 published（其余态本来就不可依赖，谈不上「陈旧」）；
      · 盘上算得出当前 digest（算不出＝不可判定，**不许**当成 stale —— 判不了就不拦，
        与 P0-4 的 `insufficient` 同口径）。
    """
    if (rec or {}).get("status") != DEPENDABLE:
        return False
    recorded = rec.get("digest")
    if not current_digest or not recorded:
        return False
    return recorded != current_digest


def effective_status(rec: Dict[str, Any], current_digest: Optional[str]) -> str:
    """对外状态：published 且指纹不符 ⇒ `stale`（**它是独立态，不是 published 的修饰**）。"""
    return "stale" if is_stale(rec, current_digest) else (rec or {}).get("status", "draft")


# ── 存储 ──────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_assets (
    slug        TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    version     TEXT NOT NULL,
    scope       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'draft',
    path        TEXT,
    digest      TEXT,
    deps        TEXT NOT NULL DEFAULT '[]',
    models      TEXT NOT NULL DEFAULT '[]',
    note        TEXT,
    by_whom     TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""


def ensure_schema() -> None:
    db.execute_script(SCHEMA)


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def get(slug: str) -> Optional[Dict[str, Any]]:
    ensure_schema()
    rows = db.query("SELECT * FROM skill_assets WHERE slug=?", (slug,))
    return dict(rows[0]) if rows else None


def list_assets(limit: int = 200) -> List[Dict[str, Any]]:
    ensure_schema()
    return [dict(r) for r in db.query(
        "SELECT * FROM skill_assets ORDER BY updated_at DESC LIMIT ?", (int(limit),))]


def upsert(slug: str, owner: str, version: str, scope: str, *,
           deps: Optional[List[str]] = None, models: Optional[List[str]] = None,
           note: Optional[str] = None, by_whom: str = "system") -> Dict[str, Any]:
    """登记/更新资产的元数据（owner/version/scope）。

    **两条不许悄悄发生的改动**：
      · 已发布资产的 **version 倒退** ⇒ 拒（下游对比会静默错位）；
      · 改 scope ⇒ 允许，但会写进 `note` 的审计尾巴（影响面变化必须留痕）。
    """
    import json as _json
    ensure_schema()
    slug = (slug or "").strip()
    if not slug:
        raise ValueError("slug 不能为空")
    owner = (owner or "").strip()
    if not owner:
        raise ValueError("owner 不能为空（无主资产＝无主副本，军规直接禁止）")
    if parse_version(version) is None:
        raise ValueError("version 必须是 MAJOR.MINOR.PATCH：%r" % version)
    err = validate_scope(scope)
    if err:
        raise ValueError(err)
    cur = get(slug)
    if cur and cur["status"] == DEPENDABLE:
        cmp_ = compare_version(version, cur["version"])
        if cmp_ is not None and cmp_ < 0:
            raise ValueError("已发布资产的版本不得倒退：%s → %s" % (cur["version"], version))
    now = _now()
    trail = note
    if cur and cur["scope"] != scope:
        trail = "%s｜scope 变更 %s → %s（by %s）" % (note or "", cur["scope"], scope, by_whom)
    db.execute(
        "INSERT INTO skill_assets(slug,owner,version,scope,status,path,digest,deps,models,"
        "note,by_whom,created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(slug) DO UPDATE SET owner=excluded.owner,version=excluded.version,"
        "scope=excluded.scope,deps=excluded.deps,models=excluded.models,note=excluded.note,"
        "by_whom=excluded.by_whom,updated_at=excluded.updated_at",
        (slug, owner, version, scope, (cur or {}).get("status", "draft"),
         (cur or {}).get("path"), (cur or {}).get("digest"),
         _json.dumps(list(deps or []), ensure_ascii=False),
         _json.dumps(list(models or []), ensure_ascii=False),
         trail, by_whom, (cur or {}).get("created_at") or now, now))
    return get(slug)


def transition(slug: str, to: str, *, path: Optional[str] = None,
               digest: Optional[str] = None, by: str = "system",
               note: Optional[str] = None) -> Dict[str, Any]:
    """推进状态机。非法转移抛 ValueError（带逐条理由）。

    `to == 'published'` 时**必须能确定整包指纹**：给了 `path` 就现算
    （`skill_scan.package_digest`），或直接给 `digest`。两者都没有 ⇒ 拒 ——
    「发布了但不知道发布的是什么」不可接受（那是承诺不是资产）。
    """
    rec = get(slug)
    if not rec:
        raise KeyError(slug)
    why = transition_reason(rec["status"], to)
    if why:
        raise ValueError(why)
    new_digest = rec.get("digest")
    if to == DEPENDABLE:
        if not digest:
            if not path:
                raise ValueError("publish 必须给 path（现算整包摘要）或 digest —— "
                                 "没有指纹的「已发布」不可追溯")
            d = skill_scan.package_digest(path)
            if d.get("error") or not d.get("digest"):
                raise ValueError("整包摘要算不出来（%s），拒绝 publish"
                                 % (d.get("error") or "空摘要"))
            digest = d["digest"]
            new_digest = d["digest"]
            path = path
        else:
            new_digest = digest
    now = _now()
    db.execute(
        "UPDATE skill_assets SET status=?,digest=COALESCE(?,digest),path=COALESCE(?,path),"
        "note=?,by_whom=?,updated_at=? WHERE slug=?",
        (to, new_digest if to == DEPENDABLE else None, path, note or rec.get("note"),
         by, now, slug))
    return get(slug)


# ── 端点 ──────────────────────────────────────────────────────────────
class AssetIn(BaseModel):
    owner: str = Field(min_length=1, max_length=120)
    version: str = Field(min_length=5, max_length=64)
    scope: str = Field(min_length=1, max_length=80)
    deps: Optional[List[str]] = None
    models: Optional[List[str]] = None
    note: Optional[str] = Field(default=None, max_length=500)


class TransitionIn(BaseModel):
    to: str = Field(min_length=1, max_length=32)
    path: Optional[str] = Field(default=None, max_length=500)
    digest: Optional[str] = Field(default=None, max_length=64)
    note: Optional[str] = Field(default=None, max_length=500)


def _current_digest(rec: Dict[str, Any], check_fresh: bool) -> Optional[str]:
    """读盘上当前整包摘要（用于判 stale）。算不出 ⇒ None（不可判定，不当 stale）。"""
    if not check_fresh or not rec.get("path"):
        return None
    try:
        return skill_scan.package_digest(rec["path"]).get("digest") or None
    except Exception:  # noqa: BLE001
        return None


@router.get("/api/skill-assets")
async def list_skill_assets(check_fresh: int = Query(default=1, ge=0, le=1),
                            limit: int = Query(default=200, le=500)):
    """资产清单。`check_fresh=1`（默认）时逐条读盘比对整包摘要 —— 代价是有界 IO，
    所以 `limit` 有上限；不需要新鲜度就传 0（纯读库）。"""
    out = []
    for rec in list_assets(limit):
        cur = _current_digest(rec, bool(check_fresh))
        item = dict(rec)
        item["current_digest"] = cur
        item["effective_status"] = effective_status(rec, cur)
        item["stale"] = is_stale(rec, cur)
        item["dependable"] = item["effective_status"] == DEPENDABLE
        out.append(item)
    return {"assets": out, "count": len(out), "states": list(STATES),
            "transitions": {k: list(v) for k, v in TRANSITIONS.items()}}


@router.get("/api/skill-assets/{slug}")
async def get_skill_asset(slug: str, check_fresh: int = Query(default=1, ge=0, le=1)):
    rec = get(slug)
    if not rec:
        raise HTTPException(404, "资产未登记：%s" % slug)
    cur = _current_digest(rec, bool(check_fresh))
    item = dict(rec)
    item["current_digest"] = cur
    item["effective_status"] = effective_status(rec, cur)
    item["stale"] = is_stale(rec, cur)
    return item


@router.post("/api/skill-assets/{slug}")
async def upsert_skill_asset(slug: str, body: AssetIn):
    try:
        return upsert(slug, body.owner, body.version, body.scope, deps=body.deps,
                      models=body.models, note=body.note, by_whom="api")
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/skill-assets/{slug}/transition")
async def transition_skill_asset(slug: str, body: TransitionIn):
    try:
        return transition(slug, body.to, path=body.path, digest=body.digest,
                          by="api", note=body.note)
    except KeyError:
        raise HTTPException(404, "资产未登记：%s" % slug)
    except ValueError as e:
        raise HTTPException(409 if "不允许" in str(e) or "状态未变化" in str(e) else 400, str(e))


# ── T-32：技能三真相对账（2026-12-13）──────────────────────────────────
#: **权威口径（一次说清，后续引用这一处）**：
#:   ① 内容真相 = 磁盘各 agent 家目录里 `SKILL.md` 的 frontmatter（描述/触发词/正文）；
#:   ② 治理元数据真相 = 本模块的 `skill_assets` 表（owner / version / scope / status / 依赖）；
#:   ③ `catalog` 的 `x_skill` 只是**投影**，不存第二份可写副本 —— 它由扫描决定，
#:      写操作只许经 `upsert()` / `transition()`（本模块），不许直接改投影。
#: 三方不一致**不静默修正**：一律走 `reconcile()` 出差异报告，由技能健康面
#: （`/api/skill/status.assets_reconcile`）呈现。要改就改对的那一面：
#: 内容变了 ⇒ 改 frontmatter；治理变更 ⇒ 走 `upsert()`/`transition()`；投影滞后 ⇒ 重扫。


def disk_face(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """把 `skill_scan._scan_*` 的条目归一成 `{slug: {...}}`。

    slug 口径与扫描层的 `name` 一致（frontmatter `name` 优先，否则目录名），
    小写去空白 —— `skill_assets.slug` 的主键就是这个形式。同名条目后者覆盖前者
    （扫描层已按真实路径去重，这里只是防御）。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        slug = str(it.get("slug") or it.get("name") or "").strip().lower()
        if not slug:
            continue
        path = str(it.get("realpath") or it.get("path") or "").strip()
        out[slug] = {
            "name": str(it.get("name") or ""),
            "version": str(it.get("fm_version") or "").strip(),
            "scope": str(it.get("fm_scope") or "").strip(),
            "digest": it.get("pkg_digest"),
            "path": path,
            "route": it.get("route"),
        }
    return out


def _skill_md(path: str) -> str:
    """把目录路径归一成 `.../SKILL.md`（catalog 的 native_key 是文件级路径）。"""
    p = (path or "").rstrip("/")
    if not p:
        return ""
    return p if p.endswith(".md") else p + "/SKILL.md"


def reconcile(disk: Dict[str, Dict[str, Any]],
              asset_rows: List[Dict[str, Any]],
              catalog_paths: Optional[List[str]] = None) -> Dict[str, Any]:
    """二面对账 + （可选）投影比对。**纯函数，不写任何库**。

    判据：
    - `disk_only`：盘上有、台账没有 ⇒ 未登记治理元数据（不知道谁负责、什么 scope）；
    - `assets_only`：台账有、盘上没了 ⇒ 悬空台账（据它派活必然失败）；
    - `version_mismatch`：frontmatter 的 `version` 与台账不一致 ⇒ 内容改过但没走治理写口；
    - `digest_mismatch`：台账存的整包摘要与盘上当前摘要不一致 ⇒ 同上的可执行证据。

    `catalog_paths` 只看「投影是否覆盖」，**不影响 `ok`**：投影滞后是重扫能解决的
    运维问题，不是三方语义冲突（把它算进 ok 会让每次重扫前都红）。
    """
    assets = {str(r.get("slug") or "").strip().lower(): r for r in (asset_rows or [])}
    disk_only = sorted(set(disk) - set(assets))
    assets_only = sorted(set(assets) - set(disk))
    version_mismatch: List[Dict[str, Any]] = []
    digest_mismatch: List[Dict[str, Any]] = []
    for slug in sorted(set(disk) & set(assets)):
        d, a = disk[slug], assets[slug]
        dv = str(d.get("version") or "").strip()
        av = str(a.get("version") or "").strip()
        if dv and av and dv != av:
            version_mismatch.append({"slug": slug, "disk": dv, "assets": av})
        ad = str(a.get("digest") or "").strip()
        dd = str(d.get("digest") or "").strip()
        if ad and dd and ad != dd:
            digest_mismatch.append({"slug": slug, "assets": ad[:12], "disk": dd[:12]})
    out: Dict[str, Any] = {
        "disk": len(disk), "assets": len(assets),
        "disk_only": disk_only, "assets_only": assets_only,
        "version_mismatch": version_mismatch, "digest_mismatch": digest_mismatch,
        "ok": not (disk_only or assets_only or version_mismatch or digest_mismatch),
        "authority": {"content": "disk frontmatter", "governance": "skill_assets",
                      "catalog": "projection-only"},
    }
    if catalog_paths is not None:
        cat = {str(p) for p in catalog_paths if p}
        live = {_skill_md(v.get("path") or "") for v in disk.values()} - {""}
        out["catalog"] = {
            "rows": len(cat),
            "catalog_only": sorted(cat - live)[:50],
            "disk_not_projected": sorted(live - cat)[:50],
            "counts": {"catalog_only": len(cat - live),
                       "disk_not_projected": len(live - cat)},
        }
    return out


def _catalog_skill_paths(limit: int = 5000) -> Optional[List[str]]:
    """读 catalog 投影里的技能路径（只读）。库不在/读不了 ⇒ None（不比对，不当失败）。"""
    import sqlite3
    from pathlib import Path
    p = Path(__file__).resolve().parents[1] / "data" / "catalog.db"
    if not p.is_file():
        return None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=2)
        try:
            rows = con.execute(
                "SELECT native_key FROM obj WHERE domain='skill' LIMIT ?",
                (int(limit),)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return [r[0] for r in rows if r[0]]


def reconcile_live(disk_items: List[Dict[str, Any]], catalog: bool = True) -> Dict[str, Any]:
    """读三面（盘 = 传入的扫描结果，台账 = 表，投影 = catalog.db）后对账。

    **只读**：不写 `skill_assets`，也不改 catalog 投影 —— 对账永远不许顺手修正，
    否则「差异」就再也没人看见了（本仓「假绿」家族的老配方）。
    """
    disk = disk_face(disk_items)
    try:
        rows = list_assets(limit=1000)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:160])}
    paths = _catalog_skill_paths() if catalog else None
    return reconcile(disk, rows, paths)