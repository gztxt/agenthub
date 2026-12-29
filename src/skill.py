"""技能门面 /api/skill/* —— 只读列出/读取本机磁盘上**真实在用**的 SKILL.md，并对照 TDAI 注册表。

【为什么不建 hub 自己的技能表】
与 `kb.py` 同一口径：hub 只做**门面 + 归并 + 审计**，一个字都不存。技能的权威副本就是
磁盘上那些 `SKILL.md`（pi/claude 直接读它们），在 hub 里建一张 `skills` 表就是
**第二权威副本**——它会腐烂、会与源头不一致，正是 0924 方案被否决的那条路
（见 /fs/1000/ftp/技术文档/PENDING-TASKS.md PT-20260924-08：「本机记忆/技能/文档索引/嵌入
四项权威实现均已存在，hub 只当门面」）。所以本模块**只读、不写、不缓存副本**。
（条数口径：2026-10-19 实测 21 路 + local 条件路，walked 487、按 realpath 去重后 **371** 条；
本 docstring 早期记的「37 个」是 2026-09-24 首版时的四路口径，勿再引用。）

【磁盘侧的四条实测事实（2026-09-24 13:0x，Python 3.11.2，本会话亲自取证）】
① **`Path.rglob()` 会漏报**：`/home/gztxt/.pi/agent/skills/agent-dispatch` 是**软链目录**
   （→ `/fs/1000/ftp/技术文档/skills/agent-dispatch`），`rglob` 默认不跟随软链 ⇒ 只数到 37；
   `os.walk(followlinks=True)` 数到 **38**。所以本模块一律用 `os.walk(..., followlinks=True)`。
② **38 ≠ 37**：多出来那条就是上面的软链，同一 realpath 在 `pi` 与 `techdocs` 两路各出现一次。
   ⇒ 必须**按 realpath 去重**，但**保留别名**（`aliases[]`），否则用户看不到"pi 路是软链"这个事实。
   规范条目取 `path == realpath` 的那一份（真实文件所在路），软链路只当别名。
③ **3 个文件没有 frontmatter**：`claude/agent-ecosystem`、`claude/system-memory`、
   `claude/system-rules`（都是 800~930B 的裸正文）。⇒ 解析器必须容错：`fm=false`、
   `name` 回退成目录名，**绝不因为解析不出 frontmatter 就把整条丢掉**（丢条目＝另一种静默）。
   ⚠ **2026-10-22 复测与改判**：这三条已于 **10-19 20:14 补上 frontmatter**（fm=True，
   1194/1193/1267B），全库 `fm=false` 现只剩 **2** 条。上面「3 个」保留作 09-24 的历史读数；
   引用时必须带时点 —— 把旧读数当现值，正是本仓反复禁的「判据量错对象」。
④ **值形态不统一**：`claude/caveman` 写的是 `name: "caveman"`（带引号），最大文件
   `superpowers/subagent-driven-development` 28077B。⇒ 去引号 + 读取上限保护。

【TDAI 注册表这一路】
`tdai_client.skill_list()` 打 `POST /v3/skill/list`，实测 **HTTP 200 但 0 行**。
本门面把它**如实并列报出**（`ok=true, count=0`），不做 ETL、不灌数据——
「技能权威源到底是磁盘还是 TDAI 注册表」是 PT-20260924-08 的待裁项 **T2-1**，未裁前不动。
口径照抄 `kb.py` 对 wigolo 的处理：**禁止用字段缺失表达"不接/为空"**，必须给出
`available` + `why`/`note`，让面板能一眼看出"注册表是空的"而不是"hub 没查"。

【失败表态纪律（承接 P0/P1）】
每路必回 `backends[] = {name, ok, count, ms, error}`（5 键，与 `kb.py:_backend` 同形）；
任何一路挂了都要说得出「挂的是哪路、为什么挂、这次少了什么」。
**禁止 `except: pass`、禁止静默返回空**。所有对外文本（含 `error`、`content`）一律过
`tdai_client.scrub`——技能正文是**凭据高危面**（技能里写 curl 带 key 是本机常见形态），
脱敏只能有一个实现（见 `memory.py:79-81` 与 `tdai_client.scrub` 的注释）。
"""
import asyncio
import json
import local_judge
import logging
import os
import re
import skill_relevance
import skill_rerank
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

import db
import runlog
import skill_scan as _scan
import skill_usage
import skill_weights
import tdai_client
import writeauth

log = logging.getLogger("hub.skill")
router = APIRouter(prefix="/api/skill", tags=["skill"])

# ── 断环F：扫描地基迁 skill_scan，门面 re-export 同一对象 ──────────────────
# 可变全局（SKILL_DIRS/_scan_cache/_STATUS_CACHE/ARCHIVE_ROOTS_ACTIVE 等）
# 与地基是同一对象，原地 mutate 传导；**禁止 rebinding 门面名**
# （`skill.SKILL_DIRS = {...}` 不传导到地基/skill_store），赋值 patch
# 必须打 skill_scan（tests 已同步）。本模块内部调用一律走 `_scan.`
# 模块属性，与 patch 点同源。
from skill_scan import (  # noqa: E402,F401
    _HOME_DIR,
    _DEFAULT_DIRS,
    EXCLUDED_DIRS,
    ARCHIVE_ROOTS,
    ROUTE_NOTES,
    _LOCAL_ROUTE,
    _LOCAL_ROOTS_REL,
    _local_roots_base,
    local_roots,
    expand_roots,
    route_roots,
    _load_dirs,
    _load_archive_roots,
    SKILL_DIRS,
    ARCHIVE_ROOTS_ACTIVE,
    TDAI_ROUTE,
    SCAN_TIMEOUT_S,
    READ_MAX_BYTES,
    SKIP_DIR_NAMES,
    _INFO_TTL_S,
    _STATUS_CACHE,
    _SCAN_TTL_S,
    _scan_cache,
    _scan_locks,
    disk_routes,
    all_routes,
    _FM_RE,
    _KEY_RE,
    _FOLDED,
    parse_frontmatter,
    _INLINE_OK_KEY,
    _TASK_KIND_KEYS,
    _TASK_KIND_VALUES,
    _TRUE_WORDS,
    _fm_truthy,
    inline_meta,
    _read_text,
    _allowed_roots,
    _inside,
    PKG_MAX_FILES,
    PKG_MAX_BYTES,
    package_digest,
    skill_state,
    _scan_many,
    _is_nested_doc,
    _scan_one,
    _scan_one_uncached,
    _invalidate_scan_cache,
    _scan_async,
    _dedup,
    _find_disk,
    _roots_sig,
    _scan_sync_cached,
    _guard_inside_whitelist,
    _resolve_skill,
)


def _attach_magpie_managed(items: List[dict]) -> dict:
    """把 magpie library 的托管关系贴到技能条目上（只读，不写 magpie）。

    判据：按**真实目录** join（实测 3 条不同名同目录，按名字会漏）。
    读不到 library.json ⇒ 全部保持 `magpie=None` 并在返回里带 error，
    不用「全部未托管」冒充正常（那会让用户以为技能都丢了）。
    """
    try:
        import magpie_client
        m, why = magpie_client.library_skills_map()
    except Exception as e:  # noqa: BLE001 —— 互调失败不得让技能页 500
        return {"managed": 0, "matched": 0, "error": "%s: %s" % (type(e).__name__, e)}
    if not m:
        return {"managed": 0, "matched": 0, "error": why or "library 为空"}
    hit = 0
    for it in items:
        rp = it.get("realpath") or it.get("path") or ""
        if not rp:
            continue
        d = os.path.realpath(os.path.dirname(rp))
        info = m.get(d)
        if not info:
            # 未托管也显式写 None：调用方不必区分「没这个键」和「不在库里」
            it["magpie"] = None
            continue
        it["magpie"] = {"managed": True, "agents": info["agents"],
                        "from": info["from"], "kind": info["kind"],
                        "name": info["name"]}
        hit += 1
    # 2026-11-27（收尾项1）：双源并存的**书面口径** ——
    # hub 扫描 386 条（含包/扩展/各 agent 目录），magpie 托管 68 条（全部来自
    # `/fs/1000/ftp/技术文档/skills`）。重叠 68 条，其余 318 条 magpie 不管。
    # 这里把两个数一起报出来，避免有人看到 managed=68 就以为「hub 少了 318 条」。
    return {"managed": len(m), "matched": hit, "unmanaged": max(0, len(items) - hit),
            "error": "",
            "note": ("magpie 托管 %d 条（全部来自 技术文档/skills）；其余 %d 条由 hub 从"
                     "包/扩展/各 agent 目录扫描得到，magpie 不管这类来源"
                     % (len(m), max(0, len(items) - hit)))}


async def _tdai_async() -> Dict[str, Any]:
    """TDAI 技能注册表这一路。`skill_list()` 已把字段收敛过，这里只做门面侧再归一。"""
    t0 = time.perf_counter()
    try:
        r = await tdai_client.skill_list(limit=100)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "items": [],
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": tdai_client.scrub(f"{type(e).__name__}: {e}")[:200]}
    if not r.get("ok"):
        return {"ok": False, "items": [], "ms": r.get("ms"),
                "error": tdai_client.scrub(r.get("error") or "未知失败")[:200]}
    items = [{"name": tdai_client.scrub(h.get("name") or h.get("id") or "(无名)"),
              "description": tdai_client.scrub(h.get("description") or ""),
              "route": _scan.TDAI_ROUTE, "path": None, "realpath": None, "via_symlink": False,
              "fm": None, "fm_keys": [], "encoding": None, "bytes": None, "mtime": None,
              "id": h.get("id"), "version": h.get("version"), "status": h.get("status"),
              "owner_agent_id": h.get("owner_agent_id"), "source": "tdai"}
             for h in (r.get("items") or [])]
    return {"ok": True, "items": items, "ms": r.get("ms"), "error": None,
            "total": r.get("total")}


def _backend(name: str, r: Dict[str, Any]) -> Dict[str, Any]:
    """与 `kb.py:_backend` **同形 5 键**。⚠ count 的算法必须与各路返回的形状配套：
    本模块各路回 `items`（不回 `count`），所以这里数 `len(items)`——
    抄 `memory.py:116` 那种 `int(r.get("count") or 0)` 会让 count 恒为 0，
    于是 `engines` 空、`engine="none"`、HTTP 200 + 空结果，正是要消灭的静默形态。"""
    return {"name": name, "ok": bool(r.get("ok")), "count": len(r.get("items") or []),
            "ms": r.get("ms"),
            "error": tdai_client.scrub(r.get("error"))[:300] if r.get("error") else None}


# ── `q` 的模糊口径（v0.13.73）───────────────────────────────────────────────────
# 【病根】`q` 此前是纯子串：搜 `crawl1ai`（数字 1）找不到 `crawl4ai`。
# 而前端搜索框在 v0.13.72 已改模糊 ⇒ **同一台机器、同一份数据，两套口径**：
# UI 里搜得到，MCP 门面（`hubmcp.py`）与资产面板三路检索（`07-asset-panel.js`）
# 走 `/api/skill/list?q=` 却搜不到。而这两条链路才是 pi / Claude 注入时真正用的那条。
#
# 【为什么不引库 / 为什么不复用 skill_relevance】那套 BM25F 是给
# `/api/skill/relevant`（相关性实验室、注入排序）用的，语义是「说一段任务描述→找回技能」，
# 与 `q` 的「我大致记得这个名字」不是一件事。而模糊匹配的口径必须与**前端那套逐字一致**，
# 否则两边又不同源。故此处手写一份与 `static/hub/01-core-boot.js` 的 `fuzzyMatch`
# **逐条对齐**的实现（容忍度、字段权重、精确快路都相同），
# 再由 `tests/test_skill_list_q_parity.py` 把两侧跑**同一批夹具**、逐条比对结果——
# 两份实现可以各写各的，但**漂移会被闸门当场抓住**，而不是等用户在 UI 与 API 之间
# 各搜出不同结果时才发现。
#
# 【为什么不把四字段拼成一个大串再算距离】拼接后编辑距离会把分隔符算进失配：
# `crawl1ai` 对 `'crawl4ai some description'` 会被后面无关的词抵掉。
# 必须**逐字段**算，再取最优（同前端 `renderPorts` 的注释）。

#: 查询长度 → 容忍的编辑距离。与前端 `_fuzzyTolerance` 逐字一致。
def _fuzzy_tolerance(q: str) -> int:
    if len(q) >= 8:
        return 2
    if len(q) >= 5:
        return 1
    return 0


def _levenshtein(a: str, b: str, limit: int) -> int:
    """带上限早退的编辑距离；超限即返回 ``limit + 1``（不做完整 DP）。"""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        if min(cur) > limit:
            return limit + 1
        prev = cur
    return prev[len(b)]


#: 分隔符类。**必须与 JS 的 `/[\s,，、:：()（）\-_/.]+/` 逐字相同**——
#: 少一个 `，`/`、` 不会报错，只会安静地少切词 ⇒ 编辑距离算在更长的整段上 ⇒ 少召回。
#: 2026-10-03 对账时真抓到过这个漂移（JS 有、Python 无），已补 `，`、`、` 并在
#: `tests/test_skill_list_q_parity.py` 加了带中文标点的夹具钉住它。
_SEP_RE = re.compile(r"[\s,，、;:：()（）\-_/.]+")


def _fuzzy_field_score(field: str, q: str, tol: int) -> int:
    """单字段得分，与 JS `_fuzzyFieldScore` **逐条对齐**。

    对齐点是「先切段逐段比、再整串比一次」这个顺序，不是公式——
    顺序反了会在短段命中时把整串的长失配也带进来。
    """
    best = 0
    for part in (p for p in _SEP_RE.split(field) if p):
        if abs(len(part) - len(q)) > tol:
            continue
        d = _levenshtein(q, part, tol)
        if d <= tol:
            best = max(best, (tol + 1 - d) * 10)
    d2 = _levenshtein(q, field, tol)
    if d2 <= tol:
        best = max(best, (tol + 1 - d2) * 10)
    return best


#: `q` 参与匹配的字段 → 权重。**权重与前端的调用点一一对应**：
#: 技能中心传的是同一张表，故两侧分数可直接比对（不是只比「命不命中」）。
#: `realpath` 是 v0.13.74 补的：不加它就搜不到「按来源仓名找技能」
#: （`q=mattpocock` 命中 0，因为 `path` 是**软链那一侧**，`mattpocock-skills`
#: 只出现在 `realpath` 里）。
_Q_FIELDS = (("name", 3), ("description", 1), ("path", 1), ("route", 1), ("realpath", 1))


def _q_score(it: Dict[str, Any], ql: str) -> int:
    """`q` 对一条技能的得分：0 = 不命中，>0 = 命中（越大越靠前）。

    与 JS `fuzzyMatch(pairs, q)` **逐行对齐**：空查询返 1（表示「全匹配」），
    任一字段精确子串命中即返 1000（压倒一切近似），否则取「各字段近似分 × 权重」的最大值。

    【为什么返回分数而不只是 bool】v0.13.74 起 `/list` 按分数排序（精确在前、近似在后），
    与前端一致；只返 bool 就得在上层再算一遍，两处算法又要分家。
    """
    q = str(ql or "").strip().lower()
    if not q:
        return 1
    tol = _fuzzy_tolerance(q)
    best = 0
    for key, weight in _Q_FIELDS:
        t = str(it.get(key) or "").lower()
        if not t:
            continue
        if q in t:
            return 1000                      # 精确子串压倒一切近似（同前端）
        if not tol:
            continue
        s = _fuzzy_field_score(t, q, tol)
        if s > 0:
            best = max(best, s * weight)
    return best


def _match_q(it: Dict[str, Any], ql: str) -> bool:
    """`q` 的命中判定（保留布尔出口，供只需要「在不在结果里」的地方用）。"""
    return _q_score(it, ql) > 0


@router.get("/list")
@runlog.track("skill.list")
async def skill_list(request: Request,
                     q: str = Query(default="", max_length=200,
                                   description="对 name/description/path/route 做不区分大小写匹配；"
                                               "先精确子串，容忍手误则按编辑距离（口径与前端搜索框一致）"),
                     limit: int = Query(
                         default=200, ge=1, le=1000,
                         description="单次最多返回条数（默认 200，上限 1000）。"
                                     "被截断时响应必带 total 与 truncated=true——"
                                     "**不许把截断读成『本机只有这么多』**（PT-20261019-03）"),
                     routes: Optional[str] = Query(
                         default=None,
                         description="逗号分隔；不传＝全部路。传空串＝400（与 /api/kb 同口径）")):
    """列出本机技能资产：磁盘四路（真实在用）+ TDAI 注册表一路（当前 0 行），逐路表态。

    `routes` 走白名单，未知值直接 400 —— 这不是防攻击，是防**手一抖打出静默空结果**
    （P0 的 `sources=tdaii`、P1 的 `routes=nope` 都是这个形态）。
    """
    t0 = time.monotonic()
    allowed = set(_scan.all_routes())
    if routes is None:
        want = set(allowed)
    else:
        want = {x.strip() for x in routes.split(",") if x.strip()}
        bad = sorted(want - allowed)
        if bad:
            raise HTTPException(400, f"未知 routes: {bad}；可用值 {sorted(allowed)}")
        if not want:
            raise HTTPException(400, "routes 不能为空")

    names: List[str] = []
    tasks: List[Any] = []
    for r in _scan.disk_routes():
        if r in want:
            names.append(r)
            tasks.append(_scan._scan_async(r, _scan.route_roots(r)))
    if _scan.TDAI_ROUTE in want:
        names.append(_scan.TDAI_ROUTE)
        tasks.append(_tdai_async())

    res = await asyncio.gather(*tasks, return_exceptions=True)
    backends: List[Dict[str, Any]] = []
    disk_items: List[Dict[str, Any]] = []
    tdai_items: List[Dict[str, Any]] = []
    skipped_all: List[Dict[str, Any]] = []
    walked = 0
    for name, r in zip(names, res):
        if isinstance(r, Exception):
            r = {"ok": False, "items": [], "ms": None,
                 "error": tdai_client.scrub(f"{type(r).__name__}: {r}")[:200]}
        backends.append(_backend(name, r))
        walked += len(r.get("items") or [])
        for s in (r.get("skipped_outside") or []):
            skipped_all.append({"route": name, **s})
        if r.get("ok"):
            (tdai_items if name == _scan.TDAI_ROUTE else disk_items).extend(r.get("items") or [])

    unique, aliases = _scan._dedup(disk_items)
    ql = (q or "").strip().lower()
    merged = [x for x in unique + tdai_items if _match_q(x, ql)]
    # v0.13.74：排序与前端口径对齐（精确在前、近似按接近度在后）。
    # **为什么现在才改**：之前只做「在不在结果里」，排序留的是 `(route, name)` 稳定序，
    # 于是 MCP 门面搜 `crawl1ai` 会把近似命中和精确命中混在一起排，用户看不出哪个更相关。
    # 同分时退回原稳定序 ⇒ 排序是**全序且可复现**的，不会因为同分而抖动。
    # 无 `q` 时**不重排**（score 恒 1，等于保持原序）—— 免得把「列出全部」的既有次序打乱。
    if ql:
        merged = sorted(merged, key=lambda x: (-_q_score(x, ql),
                                               str(x.get("route") or ""), str(x.get("name") or "")))
    # v0.13.128（PT-20261019-03）：截断必须自报。此前 `merged[:limit]` 静默切掉尾部，
    # 响应里只剩 `count=len(merged)` ⇒ 371 条只回 200 条、12 路整路不可见，
    # 前端把 200 当总量统计。**丢哪批还取决于路由迭代序**，不是稳定口径。
    # 现在 total=截断前的条数、truncated 明示是否少收；调用方据此收窄或分页。
    total = len(merged)
    merged = merged[:limit]

    engines = [b["name"] for b in backends if b["ok"] and b["count"]]
    degraded = [b["name"] for b in backends if not b["ok"]]
    notes: List[str] = []
    if degraded:
        notes.append(f"{degraded} 本次弃用，结果不完整")
    if not engines and not degraded:
        notes.append("全部可用路都返回零命中")
    if ql and not merged and not degraded:
        notes.append(f"过滤词 {q!r} 未命中任何技能（不是路挂了）")
    # 注册表空但磁盘有货 ⇒ 必须说出来，否则面板会读成"hub 没查到技能"
    tdai_b = next((b for b in backends if b["name"] == _scan.TDAI_ROUTE), None)
    if tdai_b and tdai_b["ok"] and tdai_b["count"] == 0 and len(unique):
        notes.append(f"TDAI 技能注册表 0 行，而磁盘有 {len(unique)} 条在用："
                     "权威源未裁（PT-20260924-08 T2-1），本门面只读不灌")
    if skipped_all:
        notes.append(f"{len(skipped_all)} 个 SKILL.md 因 realpath 越界被拒读（明细见 skipped_outside）")
    # 2026-11-27（S3）：把 magpie 的托管关系贴到条目上（只读）。
    # 为什么在返回前统一补而不是扫描时补：同一条技能可能经多条 route 到达，
    # 扫描层补会被覆盖多次；出口补只有一处真值。
    mp = _attach_magpie_managed(merged)
    return {
        "items": merged,
        "count": len(merged),
        # magpie 托管面：managed = library 里的条数，matched = 本次结果里命中的条数
        "magpie": mp,
        # total/truncated 是一对：只有 count 时「200」既可能是全部也可能是截断，
        # 这正是 PT-20261019-03 的病灶。二者必须同时出现且口径一致。
        "total": total,
        "truncated": total > len(merged),
        "engine": "+".join(engines) if engines else "none",
        "backends": backends,
        "degraded": degraded,
        "note": "；".join(notes) if notes else None,
        "dedup": {"walked": walked, "unique": len(unique), "aliases": aliases,
                  "why": "os.walk(followlinks=True) 会把软链目录里的技能重复数到，按 realpath 归一"},
        "skipped_outside": skipped_all,
        "took_ms": round((time.monotonic() - t0) * 1000, 1),
    }


@router.get("/read")
@runlog.track("skill.read")
async def skill_read(request: Request,
                     name: str = Query(min_length=1, max_length=200),
                     route: Optional[str] = Query(default=None),
                     with_body: bool = Query(default=True, description="false 则只回元信息不回正文")):
    """读一个技能的全文（脱敏后）。同名多路 ⇒ 409 报候选，**不静默挑一个**。

    v0.13.127：route 校验放行 `local`（项目本地路）；解析逻辑提取到
    `_resolve_skill`（与 /invoke 共用，见那里的注释）。
    """
    if route is not None and route not in _scan.SKILL_DIRS and route != _scan._LOCAL_ROUTE:
        raise HTTPException(400, f"未知 route: {route!r}；可用值 {sorted(_scan.all_routes())}")
    return await _scan._resolve_skill(name, route, with_body)


# ── v0.13.127 PT-20261019-01：统一调用（激活）入口 ───────────────────────────
# Grill 裁定 1（2026-10-19，用户逐条确认）：hub 代理「**激活 + 记账**」——返回技能的
# SKILL.md 指令正文（Agent Skills 开放标准 L2），**执行仍由各 agent 在自己的工具
# 环境里完成**。hub 不建沙箱、不代跑技能自带脚本：那会击穿本模块「只读门面」的
# 立身之本，且标准方（skill.md）与三个生态先例（AgentBrew / SkillHub / mcp-hub）
# 无一例外都是「技能作为工具返回指令」这个语义。
#
# 与 /read 的分工（Grill 裁定 5「查看与操作分钮」）：
#   /read   = 查看：不记账、无 caller/task；
#   /invoke = 操作：记账（subject=skill.invoke）+ 可带 caller（谁调的）与
#             task（想干什么，审计上下文）。
# 找路 / 越界闸门 / 409 candidates / 截断 / 脱敏的口径**单一出处**
# （`_resolve_skill`）——两份实现必然漂移，而漂移的形态是「同一技能两条链路
# 读出不同正文」，正是本仓反复禁的静默形态。
class InvokeRequest(BaseModel):
    name: str
    route: Optional[str] = None
    caller: str = ""            # 自报身份：MCP 工具传 agent 名（如 "codex"），web 传 "web"
    task: str = ""              # 调用方想用它干什么（截断后落 detail，供调用记录面板）
    with_body: bool = True      # false＝只激活记账不回正文（注入链只想留痕时用）
    #: v0.13.135：本地找不到时是否允许「搜商店 → 装 → 再解析」。
    #: **默认关**（web/旧客户端不该因为打错一个名字就往磁盘装东西）；
    #: MCP 的 `hub_skill_invoke` 默认开——agent 场景才是「没有就自动补货」的语义。
    allow_store: bool = False


@router.post("/invoke")
@runlog.track("skill.invoke")
async def skill_invoke(req: InvokeRequest, request: Request):
    """激活一个技能：回传其 SKILL.md 指令正文，并记一条调用流水。

    - **caller 三层回落**：显式字段 > `x-hub-channel` 头（MCP 轨为 "mcp"）> "anonymous"。
      自报身份**不是协议取证**（hubmcp 读不到 MCP clientInfo），detail 里落
      `caller_reported=true` 明示——把自报当取证用，早晚出一张「看起来很确定」的假表。
    - 同名多路 409 带 candidates（镜像 /read）；未知名 404；软链越界 400。
    - 记账经 `runlog.track("skill.invoke")`：成功/失败都留痕，subject 计入
      `skill_usage._SUBJECTS` ⇒ 被显式调用过的技能不再上零调用僵尸榜。
    - 鉴权：POST 过 writeauth 全局中间件（浏览器 Cookie 会话 / 机器 HTTP Basic）。
    """
    if len(req.caller) > 64:
        raise HTTPException(400, "caller 过长（≤64 字符）")
    if len(req.task) > 2000:
        raise HTTPException(400, "task 过长（≤2000 字符）")
    # 空串 route＝未指定（表单/MCP 工具的默认形态就是 ""）——不当成未知值 400，
    # 否则「不传 route」在 JSON body 里必然踩空（GET 查询串省略即 None，JSON 省略不了）。
    route = (req.route or "").strip() or None
    if route is not None and route not in _scan.SKILL_DIRS and route != _scan._LOCAL_ROUTE:
        raise HTTPException(400, f"未知 route: {route!r}；可用值 {sorted(_scan.all_routes())}")
    caller = (req.caller.strip() or request.headers.get("x-hub-channel")
              or "anonymous")[:64]
    try:
        out = await _scan._resolve_skill(req.name.strip(), route, req.with_body)
    except HTTPException as e:
        # v0.13.135：本地没有 → 自动从商店补货（**只在调用方显式允许时**）。
        # 失败仍然是失败：补货没找到就原文抛出 404 的 detail，不把「没装到」说成「调用成功」。
        if e.status_code != 404 or not req.allow_store:
            raise
        import skill_store          # 延迟导入：门面聚合下层（断环F 后无环，保留惰性）
        try:
            fb = await skill_store.acquire(req.name.strip(), caller=caller,
                                           task=req.task.strip(), allow_install=True)
        except skill_store.StoreError as se:
            raise HTTPException(404, {
                "error": f"未找到技能 {req.name!r}（route={route or '全部'}），"
                         f"商店兜底也失败：{se}",
                "store_fallback": {"ok": False, "reason": str(se)},
            })
        if not fb.get("ok") or not fb.get("content") and req.with_body:
            raise HTTPException(404, {
                "error": f"未找到技能 {req.name!r}（route={route or '全部'}），商店兜底未命中",
                "store_fallback": {"ok": False,
                                   "reason": (fb.get("store") or {}).get("reason") or "无匹配",
                                   "local": fb.get("local")},
            })
        out = {k: v for k, v in fb.items()
               if k in ("name", "route", "path", "realpath", "content", "encoding",
                        "truncated", "bytes_total", "bytes", "via_symlink", "note")}
        out["store_fallback"] = {
            "used": True, "source": fb.get("source"), "slug": fb.get("slug"),
            "version": fb.get("version"), "trust": fb.get("trust"),
            "warning": fb.get("warning"), "install": (fb.get("store") or {}).get("install"),
        }
    out["caller"] = caller
    out["task"] = tdai_client.scrub(req.task.strip())[:500]
    out["caller_reported"] = True           # 自报，不是协议取证（见 docstring）
    out["recorded_subject"] = "skill.invoke"
    return out


class AutoRequest(BaseModel):
    #: 一句任务描述（不是技能名）。服务端自己选技能——这是「自动调用」与
    #: `/invoke`（点名调用）的唯一差别。
    task: str
    caller: str = ""
    #: false = 只用本地，**不联网、不写盘**（注入钩子/短预算场景用）。
    allow_store: bool = True


@router.post("/auto")
@runlog.track("skill.invoke",
              skip_when=lambda d: not (isinstance(d, dict) and d.get("ok")),
              mode="auto_invoke")
async def skill_auto(req: AutoRequest, request: Request):
    """按任务描述**自动选一个技能并激活**：本地优先，本地不够像才走商店。

    与两个既有入口的分工（三者不重叠，避免「同一件事三条链路各写一套」）：
      · `/relevant` 只给候选（名字+用途，**不激活**）——注入钩子用，预算 500ms；
      · `/invoke`   **点名**激活（调用方已经知道技能名）；
      · `/auto`     **不点名**激活：收一句任务描述，由服务端排序后直接回正文。
        agent 在工具环里不知道「该用哪个技能」时调它，一次调用就拿到说明书。

    选人逻辑**完全复用** `/api/skill/store/acquire`（本地 BM25 归一化 ≥0.40 ⇒ 本地；
    否则商店六维择优 + 安全报告 + 免 Key 优先 + 小时额度）。本端点不另立门槛：
    两套门槛必然漂移，而漂移的形态是「同一个任务在两个入口选出不同技能」。

    记账：成功时落 `skill.invoke`，`mode=auto_invoke`。**不与 explicit_invoke 混桶**
    （`skill_weights` 单列 `auto_use`，权重 1；有人点名的是 2）——「服务端选的」
    与「人点名的」在账上必须能分开，否则热门榜会被自动取用刷成另一张榜。

    失败一律 **200 + ok=false + reason**（与 acquire 同口径）：对 agent 来说
    「没找到」是正常结果，不该用 404 逼它猜是路径错还是真没有。
    未命中时回 `local.candidates` 与 `store.ranking`，供它换词重试或人工挑。
    """
    task = (req.task or "").strip()
    if not task:
        raise HTTPException(400, "task 不能为空：传一句你想做的事（不是技能名）")
    if len(task) > 2000:
        raise HTTPException(400, "task 过长（≤2000 字符）")
    caller = (req.caller.strip() or request.headers.get("x-hub-channel")
              or "anonymous")[:64]
    import skill_store          # 延迟导入：门面聚合下层（断环F 后无环，保留惰性）
    try:
        got = await skill_store.acquire(task, caller=caller, task=task,
                                        allow_install=bool(req.allow_store),
                                        local_only=not req.allow_store)
    except skill_store.StoreError as se:
        # 参数错 / 额度满 / 目标不可写：这些是「这次没做成」，不是「没有这个技能」。
        # 保留 HTTP 语义（429/409），正文带 auto 块说明这一步停在哪。
        raise HTTPException(se.status, {
            "error": str(se), "activated": False, "auto": True,
            "source": "none", "caller": caller,
            "task": tdai_client.scrub(task)[:500],
        })
    keep = ("name", "route", "content", "truncated", "bytes", "bytes_total", "path",
            "matched", "matched_in", "slug", "version", "trust", "warning",
            "reason", "would_install", "local", "store", "took_ms")
    out = {k: got.get(k) for k in keep if k in got}
    out.update({
        "ok": bool(got.get("ok")),
        "activated": bool(got.get("ok")),
        "auto": True,
        "source": got.get("source") or "none",
        "caller": caller,
        "task": tdai_client.scrub(task)[:500],
        "caller_reported": True,          # 自报，不是协议取证（同 /invoke）
        "recorded_subject": "skill.invoke" if got.get("ok") else "",
    })
    return out


@router.get("/catalog")
async def skill_catalog(route: Optional[str] = None,
                        q: str = Query(default="", max_length=200),
                        limit: int = Query(default=500, ge=1, le=1000)):
    """Level-1 技能说明目录（Agent Skills 标准的「发现层」语义，Grill 裁定 2）。

    给两类调用方：① agent 启动时发现「本机有什么技能可用」（MCP `hub_skill_catalog`）；
    ② 前端目录视图。**只给静态面**：调用次数走 `/invocations` 与 `/zombies`，
    不在这里混记账数据（单一出处，混一处就会两处不一致）。

    与 `/budget` 的分工：budget＝注入通道的 token 裁剪（三档降级）；
    catalog＝不裁剪的完整 L1 面，多给整包 `digest`（供「技能是否被改过」的比对）。

    **刻意不埋点**：`/list` 已按技能逐条记 `skill.list`，catalog 是它的投影，
    再记一遍 = 同一动作双账（且每回一行会刷出 limit 条事件）。
    """
    t0 = time.monotonic()
    if route is not None and route not in _scan.SKILL_DIRS and route != _scan._LOCAL_ROUTE:
        raise HTTPException(400, f"未知 route: {route!r}；可用值 {sorted(_scan.all_routes())}")
    want_routes = [route] if route else list(_scan.disk_routes())
    scans = await asyncio.gather(*[_scan._scan_async(r, _scan.route_roots(r)) for r in want_routes])
    items: List[Dict[str, Any]] = []
    for s in scans:
        items.extend(s.get("items") or [])
    unique, _aliases = _scan._dedup(items)
    ql = (q or "").strip().lower()
    if ql:
        unique = [x for x in unique if _match_q(x, ql)]
    rows = [{
        "name": x.get("name"),
        "description": x.get("description"),
        "route": x.get("route"),
        "routes": x.get("routes"),
        "digest": x.get("pkg_digest"),
        "pkg_files": x.get("pkg_files"),
        "pkg_bytes": x.get("pkg_bytes"),
        "bytes": x.get("bytes"),
        "fm": x.get("fm"),
        "est_tokens": int(len("%s: %s" % (x.get("name") or "", x.get("description") or ""))
                          / _CHARS_PER_TOKEN) + 1,
    } for x in sorted(unique, key=lambda x: (x.get("name") or "").lower())]
    return {"items": rows[:limit], "count": len(rows[:limit]), "total": len(rows),
            "q": ql or None, "took_ms": round((time.monotonic() - t0) * 1000, 1)}


@router.get("/invocations")
async def skill_invocations(name: str = Query(default="", max_length=200),
                            caller: str = Query(default="", max_length=64),
                            days: int = Query(default=7, ge=1, le=365),
                            limit: int = Query(default=100, ge=1, le=500)):
    """调用流水（Grill 裁定 3）：`profile_events` 里 `subject='skill.invoke'` 的只读投影。
    前端「调用记录」视图的数据源；**零新表**（复用 runlog 埋点，runlog.py:4 定势）。

    过滤为什么在 Python 侧而不用 SQL `json_extract`：detail 是 JSON TEXT，
    **坏 detail 行**（非 JSON / 非对象）会让整条 WHERE 抛错 ⇒ 一行脏数据打挂整个面板。
    Python 侧逐行 try 解析、坏行跳过并计数（`bad_detail`），与 `skill_usage._name_of`
    同一条纪律。本地量级（invoke 事件）下全窗口扫描足够；窗口上限 `fetch_cap` 明示。
    """
    t0 = time.monotonic()
    d = max(1, min(365, int(days)))
    since = (datetime.now(timezone.utc) - timedelta(days=d)).isoformat()
    fetch_cap = min(max(limit * 20, 500), 5000)
    try:
        rows = db.query(
            "SELECT id, source, status, duration_ms, detail, created_at FROM profile_events "
            "WHERE source IN (?, ?) AND subject = 'skill.invoke' AND created_at >= ? "
            "ORDER BY id DESC LIMIT ?",
            skill_usage._SOURCES + (since, fetch_cap))
    except Exception as e:  # noqa: BLE001 — 读不到账要表态，不装成空流水
        raise HTTPException(500, tdai_client.scrub(f"查询调用流水失败：{type(e).__name__}: {e}")[:200])

    want_name = name.strip().lower()
    want_caller = caller.strip().lower()
    parsed: List[Dict[str, Any]] = []
    bad = 0
    for r in rows or []:
        det = r.get("detail")
        try:
            det = json.loads(det) if isinstance(det, str) else det
        except Exception:  # noqa: BLE001
            bad += 1
            continue
        if not isinstance(det, dict):
            bad += 1
            continue
        parsed.append({
            "id": r.get("id"),
            # rest=hub 显式调用；scan=转录采集（agent 自己读了 SKILL.md）。
            # 面板必须能分开看：两类证据的可信度与补齐方式不同。
            "source": r.get("source"),
            "name": str(det.get("name") or "").strip(),
            # 技能来自哪一路（哪个 agent 的发现点）——同名技能可存在于多路，
            # 只记名字无法回答「用了谁的技能」，也无法按来源做权重。
            "route": str(det.get("route") or "").strip(),
            "caller": (str(det.get("caller") or "").strip() or "anonymous"),
            "task": tdai_client.scrub(str(det.get("task") or ""))[:200],
            "channel": det.get("channel"),
            "caller_reported": bool(det.get("caller_reported")),
            # 这条是「有人点名要这个技能」；与自动下发（skill.inject / 旧账 skill.relevant）分开计，
            # 否则「机器推的」和「人点的」在同一张表里无法区分。
            "mode": str(det.get("mode") or "explicit_invoke"),
            "status": r.get("status"),
            "duration_ms": r.get("duration_ms"),
            "created_at": r.get("created_at"),
        })
    hit = [p for p in parsed
           if (not want_name or p["name"].lower() == want_name)
           and (not want_caller or p["caller"].lower() == want_caller)]
    # 自动下发（skill.inject；灰度期也读旧账 skill.relevant）单独一桶：
    # 与「谁点名要了哪个技能」是两种证据。权重若把两者混加，等于把曝光当使用。
    # 读不到就报 auto_error，不静默当 0——「0 次自动下发」和「查询失败」必须可区分。
    auto: Dict[str, Any] = {"total": 0, "by_caller": {}, "by_skill": {}, "unknown_caller": 0,
                            "query": 0, "legacy": 0}
    auto_error = ""
    try:
        # skill.inject = 注入链（2026-10-27 起；以前混记在 skill.relevant 里）。
        # 两个 subject 都读，否则灰度期内新账看不见——「今天注入 0 次」是假话。
        arows = db.query(
            "SELECT subject, detail FROM profile_events "
            "WHERE source = ? AND subject IN ('skill.relevant','skill.inject') "
            "AND created_at >= ? ORDER BY id DESC LIMIT ?",
            (skill_usage._SOURCE, since, fetch_cap))
    except Exception as e:  # noqa: BLE001
        arows = []
        auto_error = tdai_client.scrub(f"{type(e).__name__}: {e}")[:160]
    a_bad = 0
    for r in arows or []:
        det = r.get("detail")
        try:
            det = json.loads(det) if isinstance(det, str) else det
        except Exception:  # noqa: BLE001
            a_bad += 1
            continue
        if not isinstance(det, dict):
            a_bad += 1
            continue
        # 用与权重榜**同一个**分类函数：这个端点过去把整张 skill.relevant 都算成
        # 「自动下发」，于是 653 条无 mode 的旧账 + 人工查询全被计入，界面显示 656 次
        # 而权重榜只有 6 次——同一个词在两处指两件事。判据只留一份。
        bucket, nm = skill_weights.classify(str(r.get("subject") or ""), det)
        if bucket == "query":
            auto["query"] += 1
            continue
        if bucket != "auto":
            auto["legacy"] += 1
            continue
        auto["total"] += 1
        who = str(det.get("caller") or "").strip().lower()
        if who:
            auto["by_caller"][who] = auto["by_caller"].get(who, 0) + 1
        else:
            auto["unknown_caller"] += 1
        if nm:
            auto["by_skill"][nm] = auto["by_skill"].get(nm, 0) + 1
    auto["by_caller"] = dict(sorted(auto["by_caller"].items(), key=lambda kv: -kv[1]))
    auto["by_skill"] = dict(sorted(auto["by_skill"].items(), key=lambda kv: -kv[1])[:20])
    auto["bad_detail"] = a_bad
    auto["error"] = auto_error
    auto["scope"] = ("同一抓取窗口内的自动下发：`skill.inject`（注入链，2026-10-27 起）"
                     "+ `skill.relevant` 中声明 mode=auto_inject/via=hook 的旧账；"
                     "query=人工检索、legacy=旧客户端未自报 mode，两者单列不计入")
    by_caller: Dict[str, int] = {}
    by_route: Dict[str, int] = {}
    by_skill: Dict[str, int] = {}
    for p in parsed:                      # 汇总按**整个抓取窗口**算，不按 limit 截断后的
        by_caller[p["caller"]] = by_caller.get(p["caller"], 0) + 1
        if p["route"]:
            by_route[p["route"]] = by_route.get(p["route"], 0) + 1
        if p["name"]:
            by_skill[p["name"]] = by_skill.get(p["name"], 0) + 1
    return {
        "items": hit[:limit],
        "count": len(hit[:limit]),
        "matched_total": len(hit),
        "days": d,
        "window_fetched": len(rows or []),
        "fetch_cap": fetch_cap,
        "bad_detail": bad,
        "summary": {
            "by_caller": dict(sorted(by_caller.items(), key=lambda kv: -kv[1])),
            "by_route": dict(sorted(by_route.items(), key=lambda kv: -kv[1])),
            "by_skill": dict(sorted(by_skill.items(), key=lambda kv: -kv[1])[:20]),
            "scope": "仅统计本次抓取窗口（window_fetched 条）内的流水，不是全历史",
        },
        "auto": auto,
        "note": ("窗口内 0 条 ⇒ 没有调用记录（或都被过滤掉了）；"
                 "bad_detail>0 ⇒ 有坏事件行，已跳过并计数"),
        "took_ms": round((time.monotonic() - t0) * 1000, 1),
    }


@router.get("/usage")
async def skill_usage_report(days: int = Query(default=30, ge=1, le=365),
                             route: str = Query(default="", max_length=40),
                             caller: str = Query(default="", max_length=64),
                             limit: int = Query(default=100, ge=1, le=500)):
    """技能权重榜（PT-20261020-01）：`use` 与 `auto` 分开报，再给一个可解释的 score。

    口径与公式写在 `skill_weights` 模块 docstring 里（本端点不另立第二套）：
    `use = 2*explicit + read + auto_use`，`score = use²/(use+auto)`——**曝光只作分母**。
    `auto_use`＝`/auto` 自动激活（服务端选的，交付了正文）⇒ 算使用但按 1 分，
    与有人点名的 `explicit`（2 分）分桶；只当曝光的 `auto` 仍是 0 分。
    `caller` 过滤是**先过滤再算分**（按某个 agent 自己的使用与曝光重算），
    不是对全机榜单做后过滤；后者会把别人的曝光算进它的分母。
    读库失败抛 500 而不是回空榜：空榜的语义是「这个窗口没人用」，不能与故障同形。
    """
    try:
        return skill_weights.load(days=days, route=route, caller=caller, limit=limit)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, tdai_client.scrub(
            f"查询技能权重失败：{type(e).__name__}: {e}")[:200])


@router.get("/status")
async def skill_status(force: bool = Query(default=False)):
    """资产面板用：每路是否可用、条目数、frontmatter 缺失清单、软链别名、注册表空不空。

    全实测不猜；带 60s TTL 缓存（技能文件是人工编辑的，不需要每次请求都重扫磁盘）。
    返回形状是**按后端名分组的 dict**（与 `/api/kb/status` 同族），不是 `backends[]`——
    面板要按路取字段，别让它自己去数组里找。
    """
    now = time.monotonic()
    if not force and _scan._STATUS_CACHE["data"] is not None and (now - _scan._STATUS_CACHE["ts"]) < _scan._INFO_TTL_S:
        return {**_scan._STATUS_CACHE["data"], "cached": True}

    t0 = time.monotonic()
    names = list(_scan.disk_routes()) + [_scan.TDAI_ROUTE]
    tasks = [_scan._scan_async(r, _scan.route_roots(r)) for r in _scan.disk_routes()] + [_tdai_async()]
    res = await asyncio.gather(*tasks, return_exceptions=True)

    disk_out: Dict[str, Any] = {}
    all_items: List[Dict[str, Any]] = []
    tdai_raw: Dict[str, Any] = {}
    for name, r in zip(names, res):
        if isinstance(r, Exception):
            r = {"ok": False, "items": [], "ms": None,
                 "error": tdai_client.scrub(f"{type(r).__name__}: {r}")[:200]}
        if name == _scan.TDAI_ROUTE:
            tdai_raw = r
            continue
        items = r.get("items") or []
        all_items.extend(items)
        disk_out[name] = {
            "available": bool(r.get("ok")),
            "state": _scan.skill_state(r, len(items)),
            "dir": (tdai_client.scrub(_scan.SKILL_DIRS.get(name, ""))
                    if name in _scan.SKILL_DIRS
                    else "（项目本地，base=%s）" % tdai_client.scrub(_scan._local_roots_base())),
            # v0.13.127 PT-20261002-14 验收项：每路必须说清自己是全局根还是项目本地根
            "kind": "project-local" if name == _scan._LOCAL_ROUTE else "global",
            "roots": [tdai_client.scrub(x) for x in _scan.route_roots(name)],
            # v0.13.127：路由级注记（opencode 假发现点的证伪事实在这里落面板）
            "note": _scan.ROUTE_NOTES.get(name),
            "entries": len(items),
            "fm_missing": sorted(i["name"] for i in items if not i.get("fm")),
            "via_symlink": sorted(i["name"] for i in items if i.get("via_symlink")),
            "skipped_outside": r.get("skipped_outside") or [],
            "total_bytes": sum(int(i.get("bytes") or 0) for i in items),
            "newest_mtime": max([i.get("mtime") or 0 for i in items], default=None),
            "ms": r.get("ms"),
            "error": _backend(name, r)["error"],
        }
    unique, aliases = _scan._dedup(all_items)
    tdai_items = tdai_raw.get("items") or []
    # 判定状态只取一次：下面既要用字段，也要用 status() 自己派生的 note。
    judge_st = local_judge.status()
    data = {
        "disk": disk_out,
        "dedup": {"walked": len(all_items), "unique": len(unique), "aliases": aliases},
        "excluded": dict(_scan.EXCLUDED_DIRS),
        "tdai": {
            "available": bool(tdai_raw.get("ok")),
            "rows": len(tdai_items),
            "total": tdai_raw.get("total"),
            "ms": tdai_raw.get("ms"),
            "error": _backend(_scan.TDAI_ROUTE, tdai_raw)["error"],
            "backend": tdai_client.backend_status(),
            "why": ("注册表 HTTP 200 但 0 行：技能实际以磁盘 SKILL.md 形态在用，"
                    "hub 不做 ETL（权威源未裁，PT-20260924-08 T2-1）"
                    if tdai_raw.get("ok") and not tdai_items else
                    "注册表有数据" if tdai_items else "注册表这一路本次不可用，原因见 error"),
        },
        # 2026-10-23：外部 jev（api.typesafe.ai）已下线 ⇒ 判定后端由 JUDGE_BACKEND 决定
        # （默认 remote=deepseek-flash）。这里只报判定就绪状态（后端在不在、真调用过几次、
        # 上次错误），不再报 key / 区域封禁——那套判据随端点一起作废（判例 244 §5.3）。
        # ⚠ 文案必须由 status() 派生：这里曾写死「本机 Ollama（jev-decision 技能）」，
        # 接上 remote 后同一对象里出现 backend=deepseek-flash + note=Ollama（判例 251）。
        "judge": dict(judge_st,
                      note=judge_st["note"] +
                      "；ready=false = 该后端未配置（remote 看网关地址、ollama 看脚本在不在），"
                      "/relevant 的判定附注整体降级"),
        "gap": {
            "disk_unique": len(unique),
            "tdai_rows": len(tdai_items),
            "note": ("磁盘 %d 条在用 vs 注册表 %d 行；两者未打通是**已知待裁项**，不是故障。"
                     "本门面只读、不写任何一侧，故不构成第二权威副本。"
                     % (len(unique), len(tdai_items))),
        },
        "took_ms": round((time.monotonic() - t0) * 1000, 1),
        "cached": False,
    }
    # T-32（2026-12-13）：技能三真相对账 —— 盘上 frontmatter（内容权威）vs
    # skill_assets 表（治理权威）vs catalog x_skill（只投影）。**只读**，差异只报告、
    # 不静默修正：一旦自动对齐，「谁跟谁不一致」就永远没人看见了。
    try:
        import skill_assets
        data["assets_reconcile"] = skill_assets.reconcile_live(unique)
    except Exception as e:  # noqa: BLE001 — 对账面挂了不许把健康面整体打挂
        data["assets_reconcile"] = {"ok": False,
                                    "error": "%s: %s" % (type(e).__name__, str(e)[:160])}
    _scan._STATUS_CACHE.update(ts=time.monotonic(), data=data)
    return data


# ── v0.13.26 批2：技能安装管理（软链双发现点）+ 预算化清单 ───────────────
#
# 设计依据（56 号文档实测）：各 CLI 的技能发现点互不相通（claude 只读 ~/.claude/skills，
# codex 等共享 ~/.agents/skills，workbuddy 读 ~/.workbuddy/skills）。让一个技能对多个
# agent 可见的唯一手段＝把**权威副本目录**软链到各发现点——本机已有 39 条这样的软链。
#
# 两条安全铁律：
# 1. **只建/删软链，不复制文件**：同源唯一副本（09-19「唯一权威副本」主权原则），
#    重复副本必然漂移；
# 2. **remove 只删软链**（islink 才动手）：真目录是权威本体，从 HTTP 端点删本体
#    属不可逆破坏，一律 409 拒绝（无主副本处置另行裁定，不在本端点顺手做）。
# 鉴权：POST/DELETE 自动过 writeauth 全局中间件（Cookie 会话 / HTTP Basic）；审计入 asset_audit
# （action=bind/unbind，asset_type=skill）。

_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,80}\Z")

#: P1-1：hub 发现点路由 → magpie agent 名。**只映射文件系统路径与 magpie 自身
#: home 目录一致的 7 家**（实测 library.json home.entries）：
#: claude→~/.claude/skills、pi→~/.pi/agent/skills、codex→~/.codex/skills、
#: workbuddy→~/.workbuddy/skills、codebuddy→~/.codebuddy/skills、
#: hermes→~/.hermes/skills、grok→~/.grok/skills。
#: 不映射：
#: - qoder：hub 路是 ~/.qoder/security/skills，magpie 写 ~/.qoder/skills（路径不同）；
#: - agents：共享目录 ~/.agents/skills，在 magpie 里以共享位处理，不走单 agent 开关；
#: - techdocs/superpowers/hermes-*/grok-bundled/picoclaw/qoderwake*/qoder-alpha/opencode：
#:   无对应 magpie agent（扫描面/归档根/厂商目录）。
#: 技能源由 magpie 托管（library.json 按 realpath 命中）时，这些目标的增删委托
#: magpie CLI（唯一分发权威），其余目标仍走 hub 直接软链。
MAGPIE_AGENT_ROUTES: Dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "pi": "pi",
    "workbuddy": "workbuddy",
    "codebuddy": "codebuddy",
    "hermes": "hermes",
    "grok": "grok",
}


class InstallRequest(BaseModel):
    name: str
    from_route: str                      # 源发现点（软链指向它的真实目录）
    targets: List[str]                    # 目标发现点列表


@router.post("/install")
async def skill_install(req: InstallRequest, request: Request):
    """把 from_route 发现点的技能软链到 targets 各发现点（幂等：同 realpath 已存在则 no-op）。"""
    if not _NAME_RE.match(req.name):
        raise HTTPException(400, f"技能名不合法（只允许字母数字._-，且不以 . 开头）：{req.name!r}")
    if req.from_route not in _scan.SKILL_DIRS:
        raise HTTPException(400, f"未知 from_route: {req.from_route!r}；可用 {sorted(_scan.SKILL_DIRS)}")
    bad = [t for t in req.targets if t not in _scan.SKILL_DIRS]
    if bad:
        raise HTTPException(400, f"未知目标发现点: {bad}；可用 {sorted(_scan.SKILL_DIRS)}")
    if req.from_route in req.targets:
        raise HTTPException(400, "from_route 不能同时是目标（自链无意义）")

    src_root = _scan.SKILL_DIRS[req.from_route]
    src = os.path.join(src_root, req.name)
    if not os.path.isdir(src):
        raise HTTPException(404, f"源技能不存在：{req.from_route}/{req.name}")
    if not os.path.isfile(os.path.join(src, "SKILL.md")):
        raise HTTPException(400, f"{req.from_route}/{req.name} 没有 SKILL.md，不是可安装技能")
    src_rp = os.path.realpath(src)
    pre_exist = {t: os.path.lexists(os.path.join(_scan.SKILL_DIRS[t], req.name))
                 for t in req.targets}

    # ── P1-1：magpie 托管的技能，分发目标增删委托 magpie（唯一权威）──────────
    magpie_info = None
    magpie_agents_added: List[str] = []
    magpie_targets = [t for t in req.targets if t in MAGPIE_AGENT_ROUTES]
    if magpie_targets:
        import magpie_client
        m, _why = magpie_client.library_skills_map()
        info = m.get(src_rp) if m else None
        if info and info.get("name"):
            magpie_info = info
            # 冲突检查先于写：已有指向别的副本 ⇒ 409（与 hub 路径同口径，绝不覆盖）
            for t in req.targets:
                dst = os.path.join(_scan.SKILL_DIRS[t], req.name)
                if os.path.lexists(dst) and os.path.realpath(dst) != src_rp:
                    raise HTTPException(409, f"目标已存在且指向不同的副本：{t}/{req.name} → "
                                             f"{os.path.realpath(dst)}（拒绝覆盖，先人工处置）")
            cur = [str(a) for a in (info.get("agents") or [])]
            want: List[str] = []
            for t in magpie_targets:
                a = MAGPIE_AGENT_ROUTES[t]
                if a not in cur and a not in want:
                    want.append(a)
            if want:
                ok, msg = magpie_client.library_skill_set_agents(
                    info["name"], cur + want)
                if not ok:
                    raise HTTPException(502, f"magpie 托管失败（library skill agents）：{msg}")
                magpie_agents_added = want

    created: List[str] = []
    existed: List[str] = []
    delegated = set(magpie_targets) if magpie_info else set()
    for t in req.targets:
        dst = os.path.join(_scan.SKILL_DIRS[t], req.name)
        if t in delegated:
            # 软链由 magpie CLI 落盘；回读确认，不在就是真失败（不许报成功）
            if not (os.path.lexists(dst) and os.path.realpath(dst) == src_rp):
                raise HTTPException(502, f"magpie 已接受 {magpie_info['name']}，"
                                         f"但目标软链未就位：{t}/{req.name}")
            (existed if pre_exist[t] else created).append(t)
            continue
        if os.path.lexists(dst):
            if os.path.realpath(dst) == src_rp:
                existed.append(t)          # 幂等：同源软链已就位
                continue
            raise HTTPException(409, f"目标已存在且指向不同的副本：{t}/{req.name} → "
                                     f"{os.path.realpath(dst)}（拒绝覆盖，先人工处置）")
        os.symlink(src_rp, dst)
        created.append(t)
    via = "magpie" if delegated else "hub"
    db.log_asset_event("skill", req.name, "bind", writeauth.actor_of(request), {
        "from_route": req.from_route, "created": created, "existed": existed,
        "src_realpath": src_rp, "via": via,
        "magpie_agents_added": magpie_agents_added})
    _scan._invalidate_scan_cache(req.from_route)   # 新装的要立刻可见，不等 30s TTL
    out = {"status": "installed", "name": req.name, "created": created,
           "existed": existed, "src": src_rp, "via": via}
    if magpie_info:
        out["magpie"] = {"name": magpie_info["name"],
                         "agents_added": magpie_agents_added}
    return out


@router.delete("/remove")
async def skill_remove(name: str = Query(min_length=1, max_length=100),
                       route: str = Query(min_length=1, max_length=40),
                       request: Request = None):
    """删指定发现点上的**软链**（islink 才删）。真目录=权威本体，409 拒绝。"""
    if route not in _scan.SKILL_DIRS:
        raise HTTPException(400, f"未知 route: {route!r}；可用 {sorted(_scan.SKILL_DIRS)}")
    if not _NAME_RE.match(name):
        raise HTTPException(400, f"技能名不合法：{name!r}")
    target = os.path.join(_scan.SKILL_DIRS[route], name)
    if not os.path.lexists(target):
        raise HTTPException(404, f"{route}/{name} 不存在")
    if not os.path.islink(target):
        raise HTTPException(409, f"{route}/{name} 是真实目录（权威副本），不从本端点删除；"
                                 f"只删软链（软链的删除不伤本体）")
    realpath = os.path.realpath(target)
    via = "hub"
    # P1-1：magpie 托管技能且该 agent 由 library 勾选 ⇒ 走 magpie CLI 撤回，由它删软链
    if route in MAGPIE_AGENT_ROUTES:
        import magpie_client
        m, _why = magpie_client.library_skills_map()
        info = m.get(realpath) if m else None
        if info and info.get("name"):
            agent = MAGPIE_AGENT_ROUTES[route]
            cur = [str(a) for a in (info.get("agents") or [])]
            if agent in cur:
                ok, msg = magpie_client.library_skill_set_agents(
                    info["name"], [a for a in cur if a != agent])
                if not ok:
                    raise HTTPException(502, f"magpie 撤回失败（library skill agents）：{msg}")
                if os.path.lexists(target):
                    raise HTTPException(502, f"magpie 已撤回 {info['name']} 的 {agent}，"
                                             f"但软链仍在：{route}/{name}")
                via = "magpie"
    if via == "hub":
        os.unlink(target)
    db.log_asset_event("skill", name, "unbind", writeauth.actor_of(request), {
        "route": route, "realpath": realpath, "via": via})
    _scan._invalidate_scan_cache(route)   # 删掉的要立刻消失，不等 30s TTL
    return {"status": "removed", "name": name, "route": route, "via": via}


# ── 相关性检索（D2）──────────────────────────────────────────────────
#: 本地判定在请求路径上的**上限秒数**。BM25 已经能出结果，判定只是附注信号，
#: 而本端点会被注入通道调用（那条链路有自己的预算），所以宁可超时降级也不能拖住它。
#: 2026-10-23：原值是给外部 jev 的 5s；本地模型是 CPU 推理，**同载荷实测跨度大**：
#: 空闲 6.4~8.6s、10.4s（4 候选）；生产 :3102 在负载 2.4 时同请求 20s 踩线超时。
#: 取 45s（覆盖实测最坏的 2 倍余量）。不要为了「看起来快」压到 20s——
#: 那样负载一起来就必然超时，等于「附注功能在真实负载下不存在」（实测已踩一次）。
#: 该信号**默认关闭**（见下方 rerank 参数）：开了就是实验室场景，等一会儿可接受。
JUDGE_TIMEOUT_S = 45.0


def _rel_row(x: Dict[str, Any]) -> Dict[str, Any]:
    """把 `skill_relevance` 的打分结果整成对外行。`matched`/`matched_in` 是给
    「相关性实验室」看命中依据用的——只给分数就答不出「为什么这条排第一」。"""
    it = x["item"]
    # T-22（additive）：path + 内联资格随相关行走，默认注入块就能给「路径」，
    # 内联时也有归因字段；老调用方读不到新键不受影响。
    return {"name": it.get("name"), "description": it.get("description"),
            "route": it.get("route"), "routes": it.get("routes"),
            "path": it.get("path"),
            "inline_ok": bool(it.get("inline_ok")),
            "task_type": bool(it.get("task_type")),
            "bm25": x["score"], "matched": x["matched"], "matched_in": x["matched_in"],
            "judge": None, "tokens_est": 0}


@router.get("/zombies")
async def skill_zombies(days: int = Query(default=7, ge=1, le=365)):
    """近 N 天零调用的技能榜。

    **置信度封顶 `medium`**：本批只接了 hub 通道（`profile_events` 里
    `source='rest'` 的 `skill.read` / `skill.inject`），各家 agent 直接读自己技能目录的
    旁路统计**未实现**。设计书 §7 的口径是「两源皆零 → high」，而第二源不存在时那条口径
    不成立——照抄会得到一个看起来很确定、实际是仪表盘盲区自欺的榜。
    `direct_source` 与 `counted` 两个字段就是让这个盲区在返回值里可断言。
    """
    routes = _scan.disk_routes()
    scans = await asyncio.gather(*[_scan._scan_async(r, _scan.route_roots(r)) for r in routes])
    items: List[Dict[str, Any]] = []
    for s in scans:
        items.extend(s.get("items") or [])
    unique, _aliases = _scan._dedup(items)
    return skill_usage.snapshot(unique, days)


@router.get("/relevant")
@runlog.track("skill.relevant")
async def skill_relevant(request: Request,
                         q: str = Query(min_length=1, max_length=2000),
                         n: int = Query(default=5, ge=1, le=20),
                         max_tokens: int = Query(default=0, ge=0, le=8000),
                         rerank: bool = Query(
                             default=False,
                             description="附注一路本地模型判定信号（choice 原语、"
                                         "不改 BM25 排序）。默认关：实测开启时该端点"
                                         "多花数秒（CPU 推理），而注入通道预算 600ms"),
                         caller: str = Query(default="", max_length=64),
                         via: str = Query(default="", max_length=16),
                         routes: Optional[str] = Query(
                             default=None,
                             description="逗号分隔；**只扫这些路**（白名单，未知 400）。"
                                         "不传＝全部路。为注入钩子而加：全扫实测墙钟 780ms"
                                         "（claude 612ms / agents 608ms 最慢），而 pi 的 input"
                                         "钩子预算 500ms ⇒ 不窄化就永远超时丢弃（实测 235 次"
                                         "skill.inject 账上、transcript 里只 3 次真投递）"),
                         llm_rerank: bool = Query(default=False,
                                                  description="用免费模型（CCR openrouter/free）"
                                                              "在 top-N 内重排（默认关，见 PT-20261022-13）"),
                         llm_timeout: float = Query(
                             default=skill_rerank.DEFAULT_TIMEOUT_S, ge=0.2, le=30.0,
                             description="重排超时；默认取模块常量（实测免费池 p50 2.5s，"
                                         "给 2s 必然超时）")):
    """按一段自然语言任务描述，从**真实在用**的技能里排最相关的 n 条。

    **返回值刻意把 `bm25` 与 `judge` 分开报，不合成一个数字。**
    - `bm25.items[]` 永远有值：同步内存打分，不依赖任何外部服务、不联网；
    - `judge` 为 null = 没调；为 `{"ok": false, ...}` = 调了但没判成，`why` 说明原因。

    **判定只做附注，不改写排序。** 外部 jev 时代的实测依据（2026-10-22）仍然成立：
    choice 在中文上置信常 1.00，而 score 用于主观刻度时置信会掉到 0.3 左右——
    「技能对某个任务的相关程度」正是主观刻度。2026-10-23 外部端点下线后，
    附注信号改由**本地模型**（`local_judge` → Ollama）以 choice 原语给出：
    每个候选一个概率 + 选中项与置信度，逐行回传，**排序权威仍是 BM25**。
    要真改排序有 `llm_rerank`（显式开启、把选中项提第一），不在这里夹带。

    `caller` / `via` 只进埋点，不参与检索：`via=hook` 表示这是 agent 输入钩子
    自动打的（机器选候选），其它值/缺省表示人在查。**落库的 subject 不同**
    （2026-10-27 起）：`via=hook` 且确有候选 ⇒ `skill.inject`（真注入），
    其它 ⇒ `skill.relevant`（人工检索）。同一请求只落一种，不会双记；
    两者在权重统计里分属「曝光」与「查询」，不能混加。
    """
    t0 = time.monotonic()
    allowed = list(_scan.disk_routes())
    if routes is None:
        want = allowed
    else:
        want = [x.strip() for x in routes.split(",") if x.strip()]
        bad = sorted(set(want) - set(allowed))
        if bad:
            raise HTTPException(400, f"未知 routes: {bad}；可用值 {sorted(allowed)}")
        if not want:
            raise HTTPException(400, "routes 不能为空")
    scans = await asyncio.gather(*[_scan._scan_async(r, _scan.route_roots(r)) for r in want])
    items: List[Dict[str, Any]] = []
    backends: List[Dict[str, Any]] = []
    for r, s in zip(want, scans):
        items.extend(s.get("items") or [])
        backends.append(_backend(r, s))
    unique, _aliases = _scan._dedup(items)

    # 2026-10-22 批 C5：先多取几倍，再按 name 折叠，最后截 n。
    # 不直接 rank(n) 再折叠的原因：折叠后会不足 n 条（380 行→276 名）。
    res = skill_relevance.rank(q, unique, n=max(n, min(20, n * 5)))
    xrows = skill_relevance.collapse_by_name(res.get("items") or [], keep=1)[:n]
    rows = [_rel_row(x) for x in xrows]
    for r, x in zip(rows, xrows):
        if int(x.get("same_name_count") or 1) > 1:
            # 副本数如实上报：折叠≠假装只有一份（审计要看得出「还有 3 份在别的路」）
            r["same_name_count"] = x["same_name_count"]
            r["same_name_routes"] = x.get("same_name_routes") or []
    for r in rows:
        r["tokens_est"] = int(len("%s: %s" % (r["name"], r["description"] or "")) / _CHARS_PER_TOKEN) + 1

    # ── 本地判定附注信号（2026-10-23，替代已下线外部 jev）──
    # 纪律与 jev 时代相同：**只附注、不改序**。choice 原语给 top-N 各一个概率，
    # 模型选中谁、置信多少，逐行回传供人判断；BM25 仍是排序权威。
    # 失败（脚本缺失 / Ollama 不在 / 超时 / 输出不可解析）如实回 ok=false + why，
    # 原序保留——不静默当成「模型认为原序就对」。
    judge_block: Optional[Dict[str, Any]] = None
    if rerank and len(rows) >= 2:
        cands = rows[:skill_rerank.MAX_CANDIDATES]
        t_j = time.monotonic()
        try:
            ans = await asyncio.to_thread(
                local_judge.judge_one,
                {"type": "choice",
                 "instructions": "任务描述：%s\n哪个候选技能最适合完成该任务？"
                                 % (q or "").strip()[:400],
                 "criteria": {r["name"]: str(r.get("description") or "")[:120]
                              for r in cands}},
                state="候选技能已按 BM25 相关分排序：%s"
                      % "; ".join("%s(%.2f)" % (r["name"], r["bm25"]) for r in cands),
                timeout_s=JUDGE_TIMEOUT_S)
            a = (ans.get("answers") or {}).get("q") or {}
            probs = a.get("probabilities") or {}
            picked = a.get("choice")
            for r in rows:
                if r["name"] in probs:
                    r["judge"] = {"prob": probs[r["name"]],
                                  "picked": bool(picked) and r["name"] == picked}
            judge_block = {"ok": True, "picked": picked,
                           # 概率闸结论必须回传：picked=None 有两种原因（模型没选 vs 未过闸），
                           # 不在回包里写清楚，前端只能把两者显示成同一个「没结果」。
                           "decided": a.get("decided"), "max_p": a.get("max_p"),
                           "confidence": a.get("confidence"),
                           "model": ans.get("model"),
                           "ms": int((time.monotonic() - t_j) * 1000),
                           "why": ("本地模型 choice 附注（不改 BM25 排序）"
                                   if a.get("decided") is not False else
                                   "未过闸：max_p=%s < %s，不给选中（概率仍逐行列出）"
                                   % (a.get("max_p"),
                                      (a.get("gate") or {}).get("threshold")))}
        except local_judge.LocalJudgeUnavailable as e:
            judge_block = {"ok": False, "picked": None, "why": str(e),
                           "ms": int((time.monotonic() - t_j) * 1000)}
        except Exception as e:  # noqa: BLE001 — 附注信号不许带倒检索
            judge_block = {"ok": False, "picked": None,
                           "why": "%s: %s" % (type(e).__name__, str(e)[:120]),
                           "ms": int((time.monotonic() - t_j) * 1000)}
    elif rerank:
        judge_block = {"ok": False, "picked": None, "why": "候选不足 2 条，未判定"}
    else:
        judge_block = {"ok": False, "picked": None,
                       "why": "调用方显式关闭判定附注（rerank=false）"}

    # ── A4 替代：免费模型重排（2026-10-22，PT-13）──
    # 只做「把模型选中的那条提到第一」，其余相对顺序不变；失败保留 BM25 顺序并如实回 why。
    llm_block: Optional[Dict[str, Any]] = None
    if llm_rerank and len(rows) >= 2:
        pick = await skill_rerank.choose(q, [r for r in rows], timeout_s=llm_timeout)
        llm_block = dict(pick)
        if pick.get("ok"):
            before = [r["name"] for r in rows]
            rows = skill_rerank.reorder(rows, pick.get("name"))
            llm_block["reordered"] = [r["name"] for r in rows] != before
            llm_block["before"] = before[:5]
        else:
            llm_block["reordered"] = False
    elif llm_rerank:
        llm_block = {"ok": False, "reordered": False,
                     "error": "候选不足 2 条，未重排"}

    truncated = 0
    if max_tokens and rows:
        used, keep = 0, []
        for r in rows:
            if used + r["tokens_est"] <= max_tokens:
                keep.append(r)
                used += r["tokens_est"]
            else:
                truncated += 1
        rows, total_est = keep, used
    else:
        total_est = sum(r["tokens_est"] for r in rows)

    return {
        "q": q, "n": n, "total": len(unique),
        "bm25": {"items": rows,
                 "query_tokens": res["query_tokens"],
                 "short_query": res["short_query"],
                 "total_hits": res.get("total_hits"),
                 "weights": res.get("weights"),
                 "why": res.get("why")},
        "judge": judge_block,
        "llm_rerank": llm_block,
        "backends": backends,
        "max_tokens": max_tokens or None,
        "tokens_est": total_est,
        "truncated": truncated,
        "took_ms": round((time.monotonic() - t0) * 1000, 1),
    }


#: 预算化清单的 token 估算：CJK 与英文混排取字符/2.5 的粗估。这个数只影响装填顺序，
#: 不影响正确性（超估=保守装填，宁少勿膨胀）。
_CHARS_PER_TOKEN = 2.5


@router.get("/budget")
async def skill_budget(
    max_tokens: int = Query(default=1200, ge=50, le=8000),
    route: str = Query(default="", description="逗号分隔的路名过滤（如 claude,codex）；空=全部"),
):
    """按 token 预算裁剪的技能清单——**诊断面板用**，不是注入通道的数据源。

    ⚠️ 历史注释曾写「批5 注入通道 hub-facade 的数据源」，实测已不成立：
    `~/.pi/agent/extensions/hub-facade.ts:116` 与 `scripts/hub_skill_inject.py:105`
    都打 `/api/skill/relevant`（top-3 / max_tokens=600），没有 agent 调本端点。
    本端点的真实用途是 UI「技能预算」面板，回答「这个预算够装多少条」。

    56 号文档结论：把全部技能描述注入上下文会吃掉可观预算（39 技能 desc 全量约数
    千 token）；agent 侧需要的是「花 N 个 token 知道有哪些技能」。策略：
    - 全条目（name+desc）贪心装填到预算的 70%；
    - 装不下的降级为 name-only（一行一个名字，最便宜）；
    - name-only 也装不下则截断，返回 truncated 与 total——如实说「被裁了」。
    """
    t0 = time.monotonic()
    route_names = _scan.disk_routes()
    tasks = [_scan._scan_async(r, _scan.route_roots(r)) for r in route_names]
    scans = await asyncio.gather(*tasks, return_exceptions=True)
    items: List[Dict[str, Any]] = []
    # 扫描失败的路必须**逐路表态**：`_scan_one_uncached` 超时返回 `ok=False, items=[]`，
    # 若照旧直接 extend，整路技能会像"这一路本来就没有"一样消失。
    # 实测 hermes 路 124 条在 trimafs 上会撞 SCAN_TIMEOUT_S=2.0s ⇒ total 从 375 掉到 257，
    # 而面板显示得一切正常。这正是本仓反复禁止的「静默形态」。
    routes_failed: List[Dict[str, Any]] = []
    for name, s in zip(route_names, scans):
        if isinstance(s, BaseException):
            routes_failed.append({"route": name, "ms": None,
                                  "error": tdai_client.scrub(f"{type(s).__name__}: {s}")[:200]})
            continue
        if not s.get("ok"):
            routes_failed.append({"route": name, "ms": s.get("ms"),
                                  "error": s.get("error") or "扫描失败（原因未提供）"})
            continue
        items.extend(s.get("items") or [])
    unique, _aliases = _scan._dedup(items)

    # 分路过滤必须在 _dedup 之后：`routes` 是去重时才聚合的（同一 realpath 经多条
    # 软链可见），早于它过滤会把「多路共享」误判成单路，还会让路由统计失真。
    wanted = [r.strip() for r in route.split(",") if r.strip()]
    routes_available = sorted({str(r) for it in unique for r in (it.get("routes") or [])})
    route_unknown = [r for r in wanted if r not in routes_available]
    if wanted:
        wanted_set = set(wanted)
        unique = [it for it in unique
                  if wanted_set & {str(r) for r in (it.get("routes") or [])}]

    # 父技能的子章节（`_is_nested_doc`）不是可选技能：它们没有 description，
    # 旧口径会把它们降级成 name-only **白占预算**（实测 ima-skills 两条），
    # 而模型据此选择时还会绕过父级的写前校验强制规则。
    # 单独归类并如实给出名单 —— 是「不该进名录」，不是「丢了」。
    nested_docs = sorted(str(it.get("name") or "") for it in unique if it.get("nested"))
    if nested_docs:
        unique = [it for it in unique if not it.get("nested")]

    def est(s: str) -> int:
        return int(len(s) / _CHARS_PER_TOKEN) + 1

    full_cap = int(max_tokens * 0.7)
    full, dropped, used = [], [], 0
    for it in sorted(unique, key=lambda x: (x.get("name") or "").lower()):
        name = str(it.get("name") or "")
        desc = str(it.get("description") or "").strip()
        c = est(f"{name}: {desc}")
        if used + c <= full_cap:
            full.append({"name": name, "description": desc, "routes": it.get("routes"),
                         "est_tokens": c})
            used += c
        else:
            dropped.append(name)
    # ⚠ 必须在**仅名循环之前**取：取在之后就等于 `full_used == used`，
    # `name_used_est` 恒 0，面板会把「仅名区用了 373 tok」说成 0。
    # 首版正是取在之后，直到用真盘跑 E2E 才看见（单测里两个字段之和恒等于 used，看不出来）。
    full_used = used
    name_only: List[str] = []
    for n in dropped:
        c = est(n)
        if used + c <= max_tokens:
            name_only.append(n)
            used += c
        else:
            break
    # 2026-10-20 实测：预算 1200 时 full 9 条吃了 824（档位上限 840）、仅名 61 个吃 373、
    # 剩 3 tok ⇒ 下一个名字装不下就 `break`，其后 308 条一条不剩被裁。
    # 面板原先只报「被裁 308」，用户无法回答「为什么只剩 3 条」——把三段占用与
    # 第一个装不下的名字一起报出来，让截断位置可核对（不是「随机少了 308 条」）。
    truncated = len(dropped) - len(name_only)
    return {"budget": max_tokens, "used_est": used, "full": full,
            "name_only": name_only,
            "truncated": truncated,
            "full_cap": full_cap,           # 全条目档位上限（预算的 70%）
            "full_used_est": full_used,     # 全条目档位实际吃掉多少 tok
            "name_used_est": used - full_used,
            "remaining_est": max(0, max_tokens - used),
            # 第一个装不下因而触发 break 的名字；未截断时为 None。
            # `break` 语义 = 名字装不下就停，后面按名排序的整段一起丢 ⇒ 被裁是连续尾段。
            "truncated_head": dropped[len(name_only)] if truncated else None,
            "total": len(unique), "took_ms": round((time.monotonic() - t0) * 1000, 1),
            # 分路可见性：`total` 是**过滤后**的条数；routes_available 供前端填下拉，
            # 不写死路名，磁盘加一路就自动多一项。
            "route_filter": wanted, "routes_available": routes_available,
            "route_unknown": route_unknown,
            # 本次扫描失败的路（total 偏低时据此判断"是少了东西"而非"本来就没有"）
            "routes_failed": routes_failed,
            # 被判定为「父技能子章节」而排除在名录外的条目（见 _is_nested_doc）。
            # 不静默：面板能说出「这 2 条不是技能，是 ima-skill 的分册」。
            "nested_docs": nested_docs}
