"""记忆中心（M1/M2/M3 三层记忆模型，2026-11-07 起唯一口径）

- M1 短期工作记录：会话摘录、终端摘要、任务轨迹（默认 30 天）
- M2 长期知识经验：FTS/LIKE + TDAI 远程语义 + RRF，可按 Agent/项目/任务过滤
- M3 稳定用户与环境画像：稳定偏好、环境事实、禁止项；仅人工或带引用的晋升
- 注入通道：GET /api/memory/context 产出「开局上下文包」（M3+M1+M2）
- 外部 Wiki 仍是权威知识库；本模块只存引用与摘要，不复制 Wiki 正文、不建第二 Wiki

【v0.13.16 主权收口】记忆的**权威副本在 TDAI（:8420，实测 L1 233 / L0 5967 / L3 persona）**，
不在本模块的 `memories` 表（实测只有 4 行 2026-09-06 的陈旧便签）。因此检索与注入
一律**并联**本地与 TDAI 后 RRF 融合，**不得再写「本地无命中才查权威库」的短路**。
旧实现那一条把路径/方法/两个鉴权头写错、又用 `except: pass` 吞掉，对外只报
`{count:0, engine:"keyword"}` 的 HTTP 200 —— 属「全指标绿而功能层已死」。详见 tdai_client.py 顶部。
"""
import asyncio
import json
import os
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

import ctxmanifest
import db
import llm
import memfed
import memory_archive
import memory_guard
import memvitals
import runlog
import tdai_client
import writeauth

router = APIRouter()

# docs/CONTRACTS.md §2：M1 短期工作记录 / M2 长期知识经验 / M3 稳定用户与环境画像。
# 这里是层标签的单一真源；存量数据没有标签时读出来为 unknown，不回填、不编造。
MEMORY_LAYERS = {"M1": "短期工作记录", "M2": "长期知识经验", "M3": "稳定用户与环境画像"}
MEMORY_LAYER_UNKNOWN = "unknown"

CATEGORIES = {"fact", "decision", "constraint", "preference"}

#: RRF 常数。取文献惯例 60：名次差异在前几名被拉开、长尾被压平，
#: 且**不依赖各路原始分**（本地 LIKE 无分、TDAI 是余弦，量纲不可比）。
RRF_K = 60
#: 开局注入包里的 TDAI 调用预算。它坐在会话起始链路上，超了就必须放弃该路，
#: 不能把对话卡在记忆检索后面（v2 设计里唯一被完整采纳的一条约束）。
CONTEXT_TIMEOUT_S = float(os.getenv("MEMORY_CONTEXT_TIMEOUT", "1.2"))
#: 权威 persona 很長（实测数千字），给注入包留固定占比，不要把 L2/L1 挤光。
PROFILE_CHARS = int(os.getenv("MEMORY_PROFILE_CHARS", "1200"))
#: v0.13.65 D1.5：**检索端**默认开启的快路联邦集。取值不是猜的——2026-10-02 实测
#: `/api/memory/search?sources=<全9路>` 单轮并联墙钟 3.2s，逐路 ms：
#: workbuddy 47 / claude_mem 148 / claude_projects 261 / grok 593 / workspace 583
#: / hermes 1961 / pi_sessions 1894(超时) / codex_sessions 2028(超时)
#: / archived_sessions 2506(超时，要扫 5622 个文件)。
#: 为何不含后三路：默认行径上烧 3s 且三路必然超时——它们等 A4 的索引投影，不在这里硬开。
#: 为何 claude_mem 在列：9 路里**只有它有真索引**（sqlite FTS5），其余是每次全树 rg。
#: 为何把 experiences（P0-1 D18）加进来：它查的是 hub **自己的** agents.db（同进程连接，
#: 毫秒级，无 rg 扫树成本），且是**蒸馏过**的可复用单元 —— 默认召回它才是「经验接入联邦」
#: 的实际含义（只登记不默认召＝注册了但没人用）。
FED_FAST_SOURCES = ("local,tdai,magpie_memory,claude_mem,workbuddy_memory,claude_projects,experiences,unified_archive")
#: 注入段里单条记忆的截断长度（与 pi 扩展 fmtMem 的 160 字同口径，跨入口看起来一致）。
FED_ITEM_CHARS = 160


def _like_pat(q: str) -> str:
    """LIKE 模式转义（含 ESCAPE 子句所需的显式反斜杠）。

    LIKE 的通配符 % / _ 未转义时，用户查 "50%" 会匹配全表、查 "a_b" 会命中 "axb"
    ⇒ 检索结果与查询词无关。转义 + 显式 ESCAPE 是唯一正解（加 \ 本身也需转义）。
    抽成函数是因为**两个入口**都要用：`_local_l1`（联邦检索）与 `list_l1`
    （本机旧层列表）。2026-10-25 合并记忆存储页时发现后者一直没转义 —— 同一个库
    两个端点给两种答案，正是 09-24 复核在 `_local_l1` 上修过一次的同款分叉。
    """
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _local_l1(q: str, limit: int) -> list:
    # `layer='L1'` 不是多余过滤：`list_l1` 一直按 layer='L1' 取数，而检索路此前把全表混入
    # 融合，两个端点口径不一致（同一个库给两个答案）。09-24 独立复核发现。
    rows = db.query(
        "SELECT * FROM memories WHERE status='active' AND layer='L1' "
        "AND content LIKE ? ESCAPE '\\' "
        "ORDER BY updated_at DESC LIMIT ?", (_like_pat(q), limit))
    for r in rows:
        r["source"] = "local"
        r.setdefault("memory_layer", _L1_SOURCE_LAYER)
    return rows


# `sources` 只认白名单里的词。用白名单 + 400 而不是「未知词则忽略」，是因为忽略会造出
# **第三种静默零结果**：`?sources=tdaii`（手一抖）→ 两路全跳 → HTTP 200、
# `backends:[]`、无 error、count=0——与本次要修的缺陷对外表现一模一样。
# v0.13.26 批1：白名单动态扩容进 memfed 注册表（claude_mem / pi_sessions /
# codex_sessions / workspace_files / archived_sessions）。仍保持「local,tdai」为默认值：
# 联邦源是 opt-in，前端（批4）与注入通道（批5）点名后再开，避免默认行径突变。
SOURCE_WHITELIST = ("local", "tdai") + tuple(memfed.enabled_ids())
#: 联邦源路由：memfed 搜索结果 → RRF（routes 顺序即权威度顺序，权重从注册表取）
_FED_TAIL = tuple(memfed.enabled_ids())
_L1_SOURCE_LAYER = "M1"
_FED_SOURCE_LAYER = "M2"


def _ensure_memory_layer_column() -> None:
    """为存量 memories 表幂等补 memory_layer 列；NULL 表示未标注，不回填。"""
    if not db.is_open():
        return
    with db._lock:
        columns = {row[1] for row in db._conn.execute("PRAGMA table_info(memories)")}
        if "memory_layer" not in columns:
            db._conn.execute("ALTER TABLE memories ADD COLUMN memory_layer TEXT")
            db._conn.commit()


def layer_label(item: dict) -> str:
    """读取结果层标签；存量数据无标签时返回 unknown。"""
    value = str(item.get("memory_layer") or item.get("layer_label") or "").strip()
    return value if value in MEMORY_LAYERS or value == MEMORY_LAYER_UNKNOWN else MEMORY_LAYER_UNKNOWN


_ensure_memory_layer_column()


def _split_sources(sources: str) -> set:
    want = {s.strip() for s in (sources or "").split(",") if s.strip()}
    bad = sorted(want - set(SOURCE_WHITELIST))
    if bad:
        raise HTTPException(
            400, f"未知 sources: {bad}；可用值 {list(SOURCE_WHITELIST)}")
    if not want:
        raise HTTPException(400, "sources 不能为空")
    return want


# RRF 权重：权威库满权，原始会话略降，本地便签压到 0.2。
# 为何本地不是 0：它记的是「hub 自己看到的本机事实」（端口/部署），TDAI 里没有；
# 为何不是 1.0：只有 4 行且与权威库同权时，`sorted` 的稳定排序会让它**恰好压过
# TDAI 第一名**（rank0 双方同为 1/(K+1)），4 命中 3 条即占 3 席。
# 09-24 独立复核指出 `weights` 形参全仓无人传（死旋钮），已用真代码复现。
W_LOCAL, W_TDAI_L1, W_TDAI_L0 = 0.2, 1.0, 0.6

# ── 单源名次配额（v0.13.103 P0-1，2026-10-13）────────────────────────
#: 融合结果里**单个源最多占多少比例**的槽位（0 = 不限制，回退旧行为）。
#: 为什么必须加：TDAI L1 权重 1.0 且**每次返回满额 top-N、没有相关性下限**，
#: 于是 RRF 里连它第 10 名（1.0/(60+10)=0.0143）都高于其他源第 1 名
#: （其余源权重最高 0.8 ⇒ 0.8/61=0.0131）——**数学上其余 10 路永远进不了结果**。
#: 2026-10-13 实测（20 查询 × top10）：TDAI 独占 200/200 槽位；逐源单查平均
#: 5.2 路有货，融合后只剩 1 路（丢弃 81% 可用证据）。配额把「名次」与「总量」
#: 解耦：权威库仍排最前，但不许吃满，其余源按 RRF 名次补位。
#: 为何按比例而非固定值：limit 会随调用方变（KB_DEFAULT_K/limit 查询参数），
#: 固定 4 在 limit=50 时又变成 TDAI 独占 8 成。
FUSE_TOP_FRAC = float(os.getenv("MEMORY_FUSE_TOP_FRAC", "0.4"))


def _rank_cap(items, frac: float, limit: int):
    """多源融合结果的**轮转配额**：返回 `(out, rescued_sources)`，out 长度 = min(limit, len)。

    做法对齐本仓 `_fed_section` 已有的轮转口径（那里注释写得很清楚：**先 RRF 再截断
    会让某个命中多的源独占名额**）——这里是同一病灶在**主检索路径**上的版本。

    为什么不只是「每源截前 cap 条」：那样 kept 仍按全局 RRF 序排列（TDAI 全在前），
    截到 limit 时**排在后面的源依然一个名额都拿不到**（实测四源场景第 4 源 = 0 席）。
    轮转取（第 i 轮每源各出第 i 条）才能保证「只要该源有货，就轮到它」。

    cap = max(1, int(limit*frac))：单源在一轮里最多贡献 cap 条，防止某源轮次内刷屏。
    超出 cap 的条目按**原全局 RRF 序**回填，保证「没多样性时总量不缩水」。
    frac<=0 ⇒ 原样返回（保留「退回旧行为」开关，便于 A/B 与排障）。

    `rescued_sources` = 轮转后出现、而纯 RRF top-limit 里**没有**的源——这正是修复的
    直接证据（旧版 TDAI 独占时它非空，且非空是常态）。
    """
    if frac <= 0:
        return items[:limit], []
    cap = max(1, int(limit * frac))
    by_src: dict = {}
    order: list = []
    for it in items:
        s = it.get("source") or ""
        if s not in by_src:
            by_src[s] = []
            order.append(s)
        by_src[s].append(it)
    kept: list = []
    for i in range(cap):
        for s in order:                      # order 沿用全局 RRF 序 ⇒ 权重高的源在各轮里靠前
            if i < len(by_src[s]):
                kept.append(by_src[s][i])
    kept_ids = {id(x) for x in kept}
    overflow = [it for it in items if id(it) not in kept_ids]   # 保持全局 RRF 序
    out = (kept + overflow)[:limit]
    pure = {it.get("source") or "" for it in items[:limit]}
    rescued = sorted({it.get("source") or "" for it in out} - pure)
    return out, rescued


def _exc(e: BaseException) -> str:
    """异常 → 可外发的短字符串。**必须过 scrub**：上游异常文本里可能带 URL/头片段，
    直接 `str()` 进 `backends[].error` 是一条绕过脱敏的出口（09-24 复核发现的真漏 1）。
    与 `tdai_client` 共用同一个 scrub 实现，脱敏只能有一处。"""
    return tdai_client.scrub(f"{type(e).__name__}: {e}")[:160]


def _rrf_fuse(rankings, weights=None, limit=10):
    """Reciprocal Rank Fusion：score = Σ weight/(RRF_K + rank + 1)。

    为什么不用原分加权：本地那路是 LIKE，根本没有可比的分数；一旦拿
    `0.76 > 1` 这种比较去排序，就是在拿两侧量纲开源。只用名次。
    去重键带 source，避免本地整型 id 与 TDAI 的 `m_xxx` 字符串 id 撞车。
    """
    pool: dict = {}
    n = len(rankings)
    w = weights or [1.0] * n
    for ri, lst in enumerate(rankings):
        for rank, it in enumerate(lst or []):
            key = f"{it.get('source','')}|{it.get('id') or (it.get('content') or '')[:80]}"
            e = pool.get(key)
            if e is None:
                e = dict(it)
                e["rrf"] = 0.0
                e["from"] = []
                pool[key] = e
            e["rrf"] += w[ri] / (RRF_K + rank + 1)
            src = it.get("source")
            if src and src not in e["from"]:
                e["from"].append(src)
    out = sorted(pool.values(), key=lambda x: -x["rrf"])[:limit]
    for o in out:
        o["rrf"] = round(o["rrf"], 5)
    return out


# ── 同源近分「新者优先」（2026-10-21）──────────────────────────────
#: 带宽（相对 RRF 差）。实测反例：查「openrouter auto 扣费」时 TDAI 回
#: 0.910「严厉禁止 openrouter/auto」与 0.909「统一使用 openrouter/auto 免费档」，
#: 两条 created_at 只差 16 分钟、RRF 相对差 1.6% —— 名次由语义分的小抖动决定，
#: 与「哪条是现行结论」无关。带宽内改按 created_at 新→旧，才符合「改判不删原文、
#: 但现行结论要压住被改判的那条」。
#: 为何只做同源：跨源分值不可比（local 那路是 LIKE，没有分数量纲），混排会把
#: 联邦源顶到权威库之前——正是 09-24 复核修掉的那个方向错误。
#: 为何是「相邻段」而不是按源分组：`_rank_cap` 的轮转靠**跨源交织**保多样性，
#: 按源重排会把 TDAI 的若干条重新聚拢，等于把配额修掉的病灶装回去。
RECENCY_TIE_REL = float(os.getenv("MEMORY_RECENCY_TIE_REL", "0.02"))


def _ts_of(it: dict) -> float:
    """条目时间戳（epoch 秒）。取不到 ⇒ 0.0（视作最旧，不参与「更新」方向置换）。"""
    for k in ("created_at", "updated_at", "ts", "mtime"):
        v = it.get(k)
        if not v:
            continue
        if isinstance(v, (int, float)):
            return float(v)
        try:
            return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
    return 0.0


def _recency_tiebreak(items: list, band: float = None) -> list:
    """同源相邻段内、**与段首条**的相对差 < band 的条目 ⇒ 按时间新→旧。

    ⚠️ 必须与**段首（该段最高分）**比，不能与**前一条**比：RRF 按名次递减，
    相邻两名的相对差近似常数（实测约 1.6%），拿前一条作基准会让整条同源阶梯
    每一步都「在带宽内」⇒ 整段按时间重排，名次信号被彻底抹掉
    （2026-10-21 影子实例实测：0.01639 的「禁令」被排到第 4，0.01449 的无关条目升到第 1）。

    band<=0 原样返回（保留 A/B 开关）。跨源次序逐位不变。
    """
    band = RECENCY_TIE_REL if band is None else band
    if band <= 0 or len(items) < 2:
        return items
    out = list(items)
    i = 0
    while i < len(out):
        src = out[i].get("source") or ""
        top = float(out[i].get("rrf") or 0)
        j = i + 1
        while j < len(out) and (out[j].get("source") or "") == src:
            j += 1
        # 段内**只取与段首（该段最高分）相对差 ≤band 的前缀**；余下原样。
        k = i + 1
        if top > 0:
            while k < j and abs(top - float(out[k].get("rrf") or 0)) / top <= band:
                k += 1
        if k - i > 1:
            out[i:k] = sorted(out[i:k],
                              key=lambda x: (-_ts_of(x), -float(x.get("rrf") or 0)))
        i = j
    return out


def _backend(name: str, r: dict) -> dict:
    """把一次各路调度的结果压成可读诊断字段。**ok=false 时必须带 error**。"""
    return {"name": name, "ok": bool(r.get("ok")), "count": int(r.get("count") or 0),
            "ms": r.get("ms"), "error": r.get("error") if not r.get("ok") else None}


# ── T-21 语义面自报（2026-12-13）───────────────────────────────────────
#: 背景：本机唯一的语义后端 turbovec 已删（`kb.py:73-77,527` 取证），此后语义
#: 只能来自远程 TDAI；而旧口径「FTS + 向量 + RRF」仍在 CONTRACTS/README 里挂着，
#: 回包也没有任何字段能让调用方分辨「语义真跑了」和「只有词法命中」。
#: 这两件事叠在一起就是本项目反复治理的「假绿」：结果非空 ⇒ 看起来语义可用。
SEMANTIC_REMOTE = "remote_tdai"
SEMANTIC_DEGRADED = "none_degraded"


def semantic_state_of(backends, tdai_requested: bool) -> str:
    """判定本次检索的语义面：远程 TDAI 在役，还是**显式**降级为纯词法。

    判据只能是「TDAI 这一路真跑了且 ok」——**不能用结果非空来判**：词法命中同样
    能让结果非空，而那正是 T-21 要消灭的「伪装语义命中」（CONTRACTS.md:26 红线）。

    `tdai_requested=False`（调用方没请求 tdai 路）与 tdai 挂掉同判 `none_degraded`：
    对调用方而言两者的后果一致——本次结果里没有语义成分。
    """
    if not tdai_requested:
        return SEMANTIC_DEGRADED
    for b in backends or []:
        if str((b or {}).get("name", "")).startswith("tdai") and (b or {}).get("ok"):
            return SEMANTIC_REMOTE
    return SEMANTIC_DEGRADED


def semantic_note(state: str) -> str:
    """给人看的一句话口径。前后端共用，避免各自措辞漂移成第三份真相。"""
    if state == SEMANTIC_REMOTE:
        return "语义面：TDAI 远程在用（FTS/LIKE + TDAI 语义 + RRF 融合）"
    return "语义面：未启用语义（本机无向量实现，本次仅词法 FTS/LIKE，不构成语义融合）"


def _tag_memory_layers(items: list, source: str) -> None:
    """按来源给结果补 M 层标签；显式标签优先，缺失时 local/TDAI L1 归 M1。"""
    layer = _L1_SOURCE_LAYER if source in ("local", "tdai_l1", "l1_fused") else _FED_SOURCE_LAYER
    for item in items or []:
        if layer_label(item) == MEMORY_LAYER_UNKNOWN:
            item["memory_layer"] = layer


# ── T5-04 检索质量：过滤 / 跨源去重 / 降级可见（2026-12-20）──────────────
def _parse_layer_filter(layer: Optional[str]) -> set:
    """解析 layer 过滤（逗号分隔，M1/M2/M3）；未知值 400，不静默忽略。"""
    if not layer:
        return set()
    want = {s.strip().upper() for s in str(layer).split(",") if s.strip()}
    bad = sorted(want - set(MEMORY_LAYERS))
    if bad:
        raise HTTPException(400, f"未知 layer: {bad}；可用值 {list(MEMORY_LAYERS)}")
    return want


def _parse_ts_bound(value: Optional[str], name: str, end: bool = False) -> Optional[float]:
    """解析时间边界：epoch 秒或 ISO8601；纯日期作 until 时含当天整天。"""
    if value is None or str(value).strip() == "":
        return None
    raw = str(value).strip()
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        dtv = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, f"{name} 时间格式无效: {raw!r}（需 ISO8601 或 epoch 秒）")
    if dtv.tzinfo is None:
        dtv = dtv.replace(tzinfo=timezone.utc)
    ts = dtv.timestamp()
    if end and len(raw) == 10:
        ts += 86399.999999
    return ts


def _filter_items(items: list, project_id: Optional[str] = None,
                  agent_id: Optional[str] = None, layers: Optional[set] = None,
                  since_ts: Optional[float] = None,
                  until_ts: Optional[float] = None) -> list:
    """按项目/agent/层/时间过滤。被点名过滤而条目缺该字段时剔除（不放行未知）。"""
    out = []
    for it in items or []:
        if project_id and str(it.get("project_id") or "").strip() != project_id:
            continue
        if agent_id and str(it.get("agent_id") or "").strip() != agent_id:
            continue
        if layers and layer_label(it) not in layers:
            continue
        if since_ts is not None or until_ts is not None:
            ts = _ts_of(it)
            if ts <= 0:
                continue
            if since_ts is not None and ts < since_ts:
                continue
            if until_ts is not None and ts > until_ts:
                continue
        out.append(it)
    return out


def _content_key(it: dict) -> str:
    """跨源去重键：归一化空白 + casefold 的正文；空正文退回 source|id。"""
    txt = " ".join(str(it.get("content") or "").split()).casefold()
    if txt:
        return "c:" + txt
    return f"{it.get('source', '')}|{it.get('id', '')}"


def _dedup_items(items: list) -> tuple:
    """跨源内容去重：保留 RRF 排名最高的一条，合并 from/sources 证明。返回 (out, dropped)。"""
    seen: dict = {}
    out = []
    dropped = 0
    for it in items or []:
        key = _content_key(it)
        first = seen.get(key)
        if first is None:
            seen[key] = it
            out.append(it)
            continue
        dropped += 1
        prov = list(first.get("from") or [])
        if first.get("source") and first["source"] not in prov:
            prov.append(first["source"])
        for s in [it.get("source")] + list(it.get("from") or []):
            if s and s not in prov:
                prov.append(s)
        first["from"] = prov
        first["sources"] = prov
        first["dedup_count"] = int(first.get("dedup_count") or 1) + 1
    return out, dropped


class MemoryIn(BaseModel):
    content: str = Field(min_length=1, max_length=8000)
    category: str = "fact"
    source: str = "manual"
    session_id: Optional[str] = None
    source_ref: Optional[str] = None
    project_id: Optional[str] = None
    agent_id: Optional[str] = None
    confidence: Optional[float] = None
    expires_at: Optional[str] = None


class MemoryPatchIn(BaseModel):
    """L1 局部更新：两个字段都可省，但都省等于空操作 ⇒ 端点回 400（见 update_l1）。"""
    content: Optional[str] = Field(default=None, min_length=1, max_length=8000)
    category: Optional[str] = None
    expected_version: Optional[int] = None


class ArchiveIn(BaseModel):
    """统一归档写入口的请求体（v0.13.161）。

    `agent` 是**必填身份**（body 或 X-Agent-ID 头二选一）——统一接口的意义就在
    「谁写的能追回去」；不标识身份的写入会被 400 拒绝并列出现在册值。
    `kind=manual` 时 `agent` 必须为 'manual'（手动补齐的归属就是manual，
    不允许冒充某个 agent——审计要能追责到人）。
    """
    content: str = Field(min_length=1, max_length=8000)
    category: str = "fact"
    agent: str = ""
    kind: str = "distilled"
    session_id: Optional[str] = None
    note: str = ""
    citation_ref: str = ""
    source_ref: Optional[str] = None
    project_id: Optional[str] = None
    agent_id: Optional[str] = None
    confidence: Optional[float] = None
    expires_at: Optional[str] = None


class MemoryBatchIn(BaseModel):
    items: list[MemoryIn] = Field(max_length=200)


class DocIn(BaseModel):
    content: Optional[str] = None
    manual: Optional[str] = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── L1 ────────────────────────────────────────────────────────────────

@router.get("/api/memory/l1")
async def list_l1(category: Optional[str] = None, q: Optional[str] = None,
                  limit: int = Query(default=50, le=200)):
    """本机 L1 便签列表（记忆中心「本机旧层」块的读入口）。

    `total` 与 `count` 分开：`count` 是本次回包条数（受 limit 截断），`total` 是
    同一筛选条件下的全量条数。旧版只回 count，前端无法区分「只有 4 条」与
    「有 80 条但只显示 50 条」—— 截断静默，用户以为记忆丢了。
    """
    where = "FROM memories WHERE status='active' AND layer='L1'"
    params: list = []
    if category:
        where += " AND category=?"
        params.append(category)
    if q:
        where += " AND content LIKE ? ESCAPE '\\'"
        params.append(_like_pat(q))
    total = (db.query("SELECT COUNT(*) AS n " + where, tuple(params)) or [{"n": 0}])[0]["n"]
    # total_unfiltered = 不带筛选的全库条数（v0.13.161，与归档列表同口径）：
    # 前端「筛选结果 X / 全部 Y」的 Y 用它，total 是筛选后的不能当「全库」。
    total_unfiltered = (db.query("SELECT COUNT(*) AS n FROM memories "
                                 "WHERE status='active' AND layer='L1'")
                        or [{"n": 0}])[0]["n"]
    rows = db.query("SELECT * " + where + " ORDER BY id DESC LIMIT ?",
                    tuple(params + [limit]))
    return {"memories": rows, "count": len(rows), "total": int(total or 0),
            "total_unfiltered": int(total_unfiltered or 0),
            "limit": limit, "truncated": int(total or 0) > len(rows)}


@router.put("/api/memory/l1/{mid}")
async def update_l1(mid: int, body: "MemoryPatchIn", request: Request):
    """改一条 L1 便签（正文 / 分类）。

    为什么补这个端点：合并前只有「新增 + 删除」，改一个字要删了重加 —— 而删除是
    软删（status='deleted'），旧条目留在表里、新条目换 id，审计链上看起来像
    「删了 1 条又加了 1 条」，追不到是同一条被修过。
    """
    if body.content is None and body.category is None:
        raise HTTPException(400, "content 与 category 至少给一个")
    if body.category is not None and body.category not in CATEGORIES:
        raise HTTPException(400, f"category must be one of {sorted(CATEGORIES)}")
    sets, params = [], []
    if body.content is not None:
        sets.append("content=?")
        params.append(body.content)
    if body.category is not None:
        sets.append("category=?")
        params.append(body.category)
    sets.append("updated_at=?")
    params.append(_now())
    sets.append("version=COALESCE(version,0)+1")
    where = " WHERE id=? AND status='active' AND layer='L1'"
    query_params = params + [mid]
    if body.expected_version is not None:
        where += " AND version=?"
        query_params.append(body.expected_version)
    n = db.execute(
        "UPDATE memories SET " + ",".join(sets) + where, tuple(query_params))
    if not n:
        exists = db.query(
            "SELECT version FROM memories WHERE id=? AND status='active' AND layer='L1'",
            (mid,))
        if body.expected_version is not None and exists:
            raise HTTPException(409, "version conflict")
        raise HTTPException(404, "memory not found")
    current = db.query("SELECT version FROM memories WHERE id=?", (mid,))
    # 与 create/delete 同口径：只记字段与字符数，不记正文（正文已在 memories 表）
    db.log_asset_event("memory_l1", str(mid), "update", writeauth.actor_of(request),
                       {"touched": [k for k in ("content", "category")
                                    if getattr(body, k) is not None],
                        "chars": len(body.content) if body.content is not None else None,
                        "category": body.category})
    return {"status": "updated", "id": mid,
            "version": int(current[0]["version"]) if current else None}


# ── 统一归档层（v0.13.161，PT-20261025-11）────────────────────────────────
# 用户令「所有 agent 的记忆数据统一归档到记忆中心供统一接口自动调用」的写侧落点。
# 与 L1 旧层的分工：L1 = 被 TDAI 取代的旧便签（vitals 的 note 已判）；ARCH = 在役
# 归档，同表不同 layer。质量门（scrub/精确去重/近似 supersede/每 agent 上限）
# 全部在 memory_archive.submit —— 路由层只做参数装配与审计，不重复实现门逻辑
# （接缝唯一，define-design B3）。写鉴权由 main.py 的 write_gate 中间件统一负责。

@router.post("/api/memory/archive")
async def archive_create(body: ArchiveIn, request: Request):
    agent = (body.agent or request.headers.get("x-agent-id") or "").strip()
    try:
        out = memory_archive.submit(
            body.content, body.category, agent, body.kind,
            session_id=body.session_id, note=body.note,
            citation_ref=body.citation_ref,
            source_ref=body.source_ref, project_id=body.project_id,
            agent_id=body.agent_id, confidence=body.confidence,
            expires_at=body.expires_at,
            actor=writeauth.actor_of(request))
    except ValueError as e:
        # 400 必须把「合法值有哪些」说全——调用方（可能是 agent）看不到我们的文档，
        # 一条「未知 agent: foo」不带可用值等于让它盲猜。
        raise HTTPException(400, str(e))
    db.log_asset_event("memory_archive", str(out["id"]), "create",
                       writeauth.actor_of(request),
                       {"agent": agent, "kind": body.kind, "category": body.category,
                        "status": out["status"], "chars": out["chars"],
                        "session_id": body.session_id, "note": body.note,
                        "citation_ref": body.citation_ref or ""})
    return out


@router.get("/api/memory/archive")
async def archive_list(agent: str = "", category: str = "", q: str = "",
                       include_superseded: bool = False, limit: int = 50):
    """归档列表。口径与 /api/memory/l1 对齐：total/count/truncated 三者分开回，
    截断不再静默（v0.13.160 同款修复）。"""
    return memory_archive.list_rows(agent=agent, category=category, q=q,
                                    include_superseded=include_superseded, limit=limit)


@router.get("/api/memory/archive/matrix")
async def archive_matrix():
    """看板矩阵：agent ×（既有记忆源 / 读写状态 / 归档计数）。**零内容拷贝**——
    源状态现取 memfed 注册表与探针，归档计数现取 memories 表，都不复制正文。"""
    import profiles
    agents = [{"id": p["id"], "name": p.get("name") or p["id"]}
              for p in profiles.PROFILES if p.get("kind") == "agent"]
    counts = memory_archive.counts_by_agent(active_only=False)
    last_write = memory_archive.last_write_by_agent()
    out_agents = []
    for a in agents:
        src_ids = memory_archive.AGENT_SOURCE_MAP.get(a["id"], [])
        srcs = []
        for sid in src_ids:
            fs = memfed.REGISTRY.get(sid)
            srcs.append({"id": sid, "label": fs.label if fs else sid,
                         "enabled": bool(fs and fs.enabled)})
        c = counts.get(a["id"], {})
        out_agents.append({
            "id": a["id"], "name": a["name"], "sources": srcs,
            "archive_active": c.get("active", 0),
            "archive_superseded": c.get("superseded", 0),
            "last_write": last_write.get(a["id"], ""),
            "mcp_wired": a["id"] in memory_archive.mcp_wired_agents(),
        })
    # manual/hub 两个非 agent 提交方也进矩阵（手动补齐框的归属人）
    for sid in (memory_archive.MANUAL_SOURCE, "hub"):
        c = counts.get(sid, {})
        out_agents.append({
            "id": sid, "name": "手动补齐" if sid == memory_archive.MANUAL_SOURCE else "hub 自身",
            "sources": [], "archive_active": c.get("active", 0),
            "archive_superseded": c.get("superseded", 0),
            "last_write": last_write.get(sid, ""), "mcp_wired": True,
        })
    return {"schema": 1, "agents": out_agents,
            "unified_api": {"rest": "/api/memory/archive",
                            "mcp_tool": "hub_memory_archive",
                            "read_tools": ["hub_memory_search", "hub_memory_context"]},
            "stats": memory_archive.stats(),
            "fed_sources": [{"id": s.id, "label": s.label, "enabled": s.enabled,
                             "weight": s.weight}
                            for s in memfed.REGISTRY.values()]}


@router.post("/api/memory/l1")
async def create_l1(body: MemoryIn, request: Request):
    if body.category not in CATEGORIES:
        raise HTTPException(400, f"category must be one of {sorted(CATEGORIES)}")
    mid = db.add_memory(
        body.content, body.category, body.source, body.session_id,
        source_ref=body.source_ref, project_id=body.project_id,
        agent_id=body.agent_id, confidence=body.confidence,
        expires_at=body.expires_at)
    # detail 不记正文（正文已在 memories 表；重复记 = 体积翻倍且多一处凭据面）
    db.log_asset_event("memory_l1", str(mid), "create", writeauth.actor_of(request),
                       {"category": body.category, "source": body.source,
                        "chars": len(body.content or ""), "session_id": body.session_id})
    return {"id": mid, "status": "created"}


@router.post("/api/memory/l1/batch")
async def create_l1_batch(body: MemoryBatchIn, request: Request):
    ids = []
    for item in body.items:
        cat = item.category if item.category in CATEGORIES else "fact"
        ids.append(db.add_memory(
            item.content, cat, item.source or "extract", item.session_id,
            source_ref=item.source_ref, project_id=item.project_id,
            agent_id=item.agent_id, confidence=item.confidence,
            expires_at=item.expires_at))
    db.log_asset_event("memory_l1", "batch", "create", writeauth.actor_of(request),
                       {"count": len(ids), "ids": ids[:50]})   # 汇总一行；ids 截 50 防单行爆体积
    return {"ids": ids, "count": len(ids)}


@router.delete("/api/memory/l1/{mid}")
async def delete_l1(mid: int, request: Request):
    rows = db.query("SELECT id, layer FROM memories WHERE id=?", (mid,))
    if not rows:
        raise HTTPException(404, "memory not found")
    if rows[0].get("layer") != "L1":
        # M2/M3 不走 L1 删除接口：M3 只能人工审批，绝不静默软删。
        raise HTTPException(403, "非 M1 记录不能走 L1 删除接口（M3 仅人工审批）")
    n = db.execute(
        "UPDATE memories SET status='deleted', updated_at=?, "
        "version=COALESCE(version,0)+1 WHERE id=?", (_now(), mid))
    if not n:
        raise HTTPException(404, "memory not found")
    db.log_asset_event("memory_l1", str(mid), "delete", writeauth.actor_of(request),
                       {"soft": True})          # 软删（status='deleted'），不是物理删除
    return {"status": "deleted", "id": mid}


@router.get("/api/memory/search")
@runlog.track("mem.search")
async def search_memory(request: Request,
                        q: str = Query(min_length=1), limit: int = Query(default=10, le=50),
                        sources: str = Query(default=FED_FAST_SOURCES),
                        episodic: int = Query(default=0, ge=0, le=20),
                        project_id: Optional[str] = Query(default=None),
                        agent_id: Optional[str] = Query(default=None),
                        layer: Optional[str] = Query(default=None),
                        since: Optional[str] = Query(default=None),
                        until: Optional[str] = Query(default=None),
                        dedup: bool = Query(default=True)):
    """记忆检索：本地 L1（LIKE）与 TDAI 权威库（语义）**并联**后 RRF 融合。

    为什么不保留 v0.13.15 及以前的「本地无命中才打 TDAI」短路：
    本地 `memories` 实测只有 4 行 09-06 陈旧便签，一旦它命中就会把权威库整个屏蔽；
    更重的是原实现的 TDAI 分支路径/方法/两个鉴权头全错且被 `except: pass` 吞掉，
    导致对外只报 `{count:0, engine:"keyword"}` 的 HTTP 200——「全指标绿而功能层已死」。

    `episodic>0` 时额外并一路 L0 原始会话检索（TDAI）。
    失败不抛错、不静默：`backends[]` 逐路报 ok/count/ms/error，前端与闸门都能断言。

    T5-04（2026-12-20）：`project_id/agent_id/layer/since/until` 过滤（缺字段的条目
    在被点名过滤时剔除）；`dedup` 跨源内容去重并合并来源证明；回包带 `filters`、
    `dedup` 统计与 `degraded_detail`（失败源的 error 字符串）。
    """
    t0 = time.monotonic()
    want = _split_sources(sources)
    proj = (project_id or "").strip() or None
    agent = (agent_id or "").strip() or None
    want_layers = _parse_layer_filter(layer)
    since_ts = _parse_ts_bound(since, "since")
    until_ts = _parse_ts_bound(until, "until", end=True)
    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        raise HTTPException(400, "since 不能晚于 until")
    has_filters = bool(proj or agent or want_layers
                       or since_ts is not None or until_ts is not None)

    def _keep(items):
        return _filter_items(items, proj, agent, want_layers, since_ts, until_ts)

    # 有过滤时上游多取候选，过滤后再截 limit；无过滤保持旧取数量不变。
    fetch_n = min(max(limit * 5, 50), 200) if has_filters else limit
    backends = []
    routes = []                      # [(name, items, weight)] 顺序即权威度顺序

    local = _local_l1(q, fetch_n) if "local" in want else []
    if "local" in want:
        _tag_memory_layers(local, "local")
        local = _keep(local)[:limit]
        routes.append(("local", local, W_LOCAL))
        backends.append({"name": "local", "ok": True, "count": len(local),
                         "ms": None, "error": None})

    tdai_hits = []
    if "tdai" in want:
        tasks = [tdai_client.search_memories(q, fetch_n, timeout_s=CONTEXT_TIMEOUT_S * 2.5)]
        if episodic:
            tasks.append(tdai_client.search_conversations(q, episodic,
                                                          timeout_s=CONTEXT_TIMEOUT_S * 2.5))
        res = await asyncio.gather(*tasks, return_exceptions=True)
        c = res[0]
        if isinstance(c, Exception):        # gather 兼容：客户端本不应抛，抛了也不能择掉
            c = {"ok": False, "count": 0, "error": _exc(c)}
        tdai_hits = c.get("items") or []
        _tag_memory_layers(tdai_hits, "tdai_l1")
        tdai_hits = _keep(tdai_hits)
        if c.get("ok"):
            c = dict(c, count=len(tdai_hits))
        backends.append(_backend("tdai_l1", c))
        # L1 先入 rankings、L0 后入：旧写法把 L0 排在 L1 前面，同一名次下
        # **原始会话会压过结构化记忆**，方向反了（09-24 独立复核）。
        routes.append(("tdai_l1", tdai_hits, W_TDAI_L1))
        if episodic:
            e = res[1] if len(res) > 1 else {"ok": False, "count": 0, "error": "未执行"}
            if isinstance(e, Exception):
                e = {"ok": False, "count": 0, "error": _exc(e)}
            e_items = e.get("items") or []
            _tag_memory_layers(e_items, "tdai_l0")
            e_items = _keep(e_items)
            if e.get("ok"):
                e = dict(e, count=len(e_items))
            backends.append(_backend("tdai_l0", e))
            if e.get("ok"):
                routes.append(("tdai_l0", e_items, W_TDAI_L0))

    # 联邦外部源（claude-mem / 各 CLI 会话 / 工作区文件 / 归档）：与 TDAI 并联、
    # 各自独立超时、失败逐路报 degraded。权重低、粒度是「文件/观察级」，
    # 在 RRF 里天然排在结构化记忆之后——不压过权威库，但不再缺席。
    fed_want = want & set(_FED_TAIL)
    fed_results = await memfed.search_fed(q, fetch_n, fed_want) if fed_want else {}
    for sid in _FED_TAIL:
        if sid not in fed_want:
            continue
        r = fed_results.get(sid) or {"ok": False, "count": 0, "items": [],
                                     "error": "未执行"}
        if r.get("ok"):
            items = r.get("items") or []
            _tag_memory_layers(items, sid)
            items = _keep(items)
            r = dict(r, count=len(items), items=items)
        backends.append(_backend(sid, r))
        if r.get("ok") and r.get("items"):
            routes.append((sid, r["items"], memfed.fed_weight(sid)))

    # 先按 limit 取「配额后仍可能补齐」的候选池，再做单源配额，最后截到 limit。
    # 为何取大池：若先截 limit 再配额，被砍掉的源腾出的空位没有后备可补，
    # 结果总数会缩水（用户看到 10 条变 6 条）。池子够大才能「砍掉一路、补上另一路」。
    pool_cap = max(limit, limit * 4)
    ranked = _rrf_fuse([r[1] for r in routes],
                       weights=[r[2] for r in routes], limit=pool_cap)
    fused, capped_src = _rank_cap(ranked, FUSE_TOP_FRAC, limit)
    dedup_dropped = 0
    if dedup:
        fused, dedup_dropped = _dedup_items(fused)
        if dedup_dropped:
            # 去重腾出的槽位从候选池按 RRF 序回填，避免结果总数缩水。
            kept_ids = {id(x) for x in fused}
            kept_keys = {_content_key(x) for x in fused}
            for cand in ranked:
                if len(fused) >= limit:
                    break
                ck = _content_key(cand)
                if id(cand) in kept_ids or ck in kept_keys:
                    continue
                kept_ids.add(id(cand))
                kept_keys.add(ck)
                fused.append(cand)
    for item in fused:
        if not item.get("sources"):
            item["sources"] = list(item.get("from") or
                                   ([item["source"]] if item.get("source") else []))
    fused = _recency_tiebreak(fused)      # 同源近分按时间新→旧（见函数注释）
    _tag_memory_layers(fused, "mixed")
    # T5-06 记忆污染防护：项目权限过滤 + 提示注入隔离 + 脱敏 + 冲突检测 + 可信度标签
    caller = memory_guard.caller_from_request(request)
    fused, guard_report = memory_guard.annotate(fused, caller)
    engines = [b["name"] for b in backends if b["ok"] and b["count"]]
    degraded = [b["name"] for b in backends if not b["ok"]]
    #: T-21：本次语义面自报（词法命中不得冒充语义命中）
    sem_state = semantic_state_of(backends, "tdai" in want)
    #: 配额生效的直接证据：轮转救回、而纯 RRF top-limit 里没有的源。
    #: 不静默——旧版「TDAI 吃满 200/200」在回包里是**看不出来**的。
    return {
        "memories": fused,
        "layers": {mid: layer_label(m) for mid, m in enumerate(fused)},
        "count": len(fused),
        # 保留 `engine` 与 `tdai` 两个旧字段：hubmcp.hub_memory_search 还在读。
        # 旧实现里它拿 `bool(data.get("tdai"))` 把 TDAI 结果整个丢弃，所以即使透传通了
        # 也会回 count=0；现在 TDAI 条目已入 fused，count 自然对了。
        "engine": "+".join(engines) + "|rrf" if engines else "none",
        "tdai": bool(tdai_hits),
        "backends": backends,
        "degraded": degraded,
        "degraded_detail": {b["name"]: b.get("error") for b in backends if not b["ok"]},
        "filters": {"project_id": proj, "agent_id": agent,
                    "layer": sorted(want_layers) or None,
                    "since": since, "until": until, "applied": has_filters},
        "dedup": {"enabled": bool(dedup), "dropped": dedup_dropped},
        "guard": guard_report,
        # T-21（CONTRACTS.md:26 红线）：语义面必须自报，别让「结果非空」被读成「语义可用」
        "semantic_state": sem_state,
        "semantic_note": semantic_note(sem_state),
        "cap": {"frac": FUSE_TOP_FRAC, "cap_n": max(1, int(limit * FUSE_TOP_FRAC)),
                "rescued_sources": capped_src,
                "sources_in_result": sorted({m.get("source") for m in fused if m.get("source")})},
        "took_ms": round((time.monotonic() - t0) * 1000, 1),
    }


# ── L2 / L3 文档 ──────────────────────────────────────────────────────

def _get_doc(layer: str) -> dict:
    rows = db.query("SELECT * FROM memory_docs WHERE layer=?", (layer,))
    if rows:
        return rows[0]
    return {"layer": layer, "content": "", "manual": "", "updated_at": None}


def _put_doc(layer: str, content: Optional[str], manual: Optional[str]) -> dict:
    cur = _get_doc(layer)
    new_content = content if content is not None else cur["content"]
    new_manual = manual if manual is not None else cur["manual"]
    db.execute(
        """INSERT INTO memory_docs(layer,content,manual,updated_at) VALUES(?,?,?,?)
           ON CONFLICT(layer) DO UPDATE SET content=excluded.content,
             manual=excluded.manual, updated_at=excluded.updated_at""",
        (layer, new_content, new_manual, _now()))
    return _get_doc(layer)


def _audit_doc(layer: str, body: "DocIn", request) -> None:
    """L2/L3 变更审计。touched 必须点名动了哪个字段 —— `manual` 是用户手写补充，
    09-23 曾被 rebuild 静默覆盖过（见 writeauth.py docstring 记录的事故），它被动过要单独留痕。
    只记字符数不记正文：正文在 memory_docs 表里，审计不是第二份副本。"""
    touched = [k for k, v in (("content", body.content), ("manual", body.manual))
               if v is not None]
    db.log_asset_event("memory_doc", layer, "update", writeauth.actor_of(request),
                       {"touched": touched,
                        "content_chars": len(body.content) if body.content is not None else None,
                        "manual_chars": len(body.manual) if body.manual is not None else None})



@router.get("/api/memory/l2")
async def get_l2():
    return _get_doc("L2")


@router.put("/api/memory/l2")
async def put_l2(body: DocIn, request: Request):
    _audit_doc("L2", body, request)
    return _put_doc("L2", body.content, body.manual)


@router.get("/api/memory/l3")
async def get_l3():
    return _get_doc("L3")


@router.put("/api/memory/l3")
async def put_l3(body: DocIn, request: Request):
    _audit_doc("L3", body, request)
    return _put_doc("L3", body.content, body.manual)


@router.post("/api/memory/l2/rebuild")
async def rebuild_l2(request: Request):
    """用近 30 天 L1 压缩生成 L2.content 草稿（LLM 不可用时返回降级拼接）"""
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    rows = db.query(
        "SELECT category,content,created_at FROM memories "
        "WHERE status='active' AND layer='L1' AND created_at>=? ORDER BY id DESC LIMIT 300",
        (since,))
    if not rows:
        raise HTTPException(400, "近30天无 L1 记忆可压缩")
    raw = "\n".join(f"- [{r['category']}] {r['content']} ({r['created_at'][:10]})" for r in rows)
    llm_used = False
    model_used = ""
    content = ""
    if llm.configured():
        # 非会话文本提炼（2026-10-18 裁定）：走免费档 + 具体 :free 兜底，
        # 空正文/审核标签均视为失败 ⇒ 下面降级为机械拼接，绝不把空串写进 L2。
        content, model_used = await llm.complete_free(
            "你是记忆整理器。把下面的记忆条目压缩为按主题分组的中文要点文档（Markdown，"
            "去重合并，保留数值/路径/ID），不要添加条目中没有的内容。直接输出文档正文。",
            raw)
        llm_used = bool(model_used)
    if not content:
        content = f"# 近30天工作记忆（机械压缩 {len(rows)} 条）\n\n{raw}"
    doc = _put_doc("L2", content, None)  # manual 不动
    db.log_asset_event("memory_doc", "L2", "rebuild", writeauth.actor_of(request),
                       {"items": len(rows), "llm": llm_used,
                        "llm_model": model_used or None,
                        "manual_untouched": True})   # _put_doc(…, None) ⇒ manual 一字未动，如实记

    return {"status": "rebuilt", "items": len(rows), "llm": llm_used,
            "updated_at": doc["updated_at"]}


def _fed_section(fed_results: Dict[str, Dict], fed_want: set,
                 top: int, max_chars: int):
    """把联邦结果压成注入包的第 4 段。返回 (lines, done, skipped_budget, failed, chars)。

    为什么**轮转**取而不是先 RRF 再截断：先 RRF 会让某个命中多的源（archived_sessions
    权重 0.4 但扫 5622 文件、极易多命中）独占名额，其他路一条露不出脸；轮转保证每路
    都按注册表序（= 权重降序）轮到，预算不够时也是「均匀地被砍」而不是「整路消失」。
    """
    done: list = []
    skipped: list = []
    failed: list = []
    pools: list = []
    for sid in _FED_TAIL:
        if sid not in fed_want:
            continue
        r = fed_results.get(sid) or {}
        if r.get("ok"):
            done.append(sid)
            items = r.get("items") or []
            if items:
                pools.append((sid, items))
        elif r.get("error") == memfed.SKIPPED_BUDGET:
            skipped.append(sid)
        else:
            failed.append(sid)

    labels = {s.id: s.label for s in memfed.REGISTRY.values()}
    lines: list = []
    used = 0
    if pools:
        depth = max(len(items) for _, items in pools)
        stop = False
        for i in range(min(top, depth)):
            for sid, items in pools:
                if i >= len(items):
                    continue
                it = items[i] if isinstance(items[i], dict) else {}
                if it.get("quarantined"):      # T5-06：疑似注入，不展示（已在 guard 报告归因）
                    continue
                text = str(it.get("content") or it.get("title") or "")[:FED_ITEM_CHARS]
                if not text.strip():
                    continue
                line = memory_guard.format_line(it, labels.get(sid, sid), text)
                if used + len(line) + 1 > max_chars:
                    stop = True
                    break
                lines.append(line)
                used += len(line) + 1
            if stop:
                break
    # 预算与故障都**写在段里**：模型看到「只有 2 路」时得知道另外 7 路的下落，
    # 否则它会以为「这就是全部」——这正是本次修复要消灭的静默丢弃的换皮。
    if skipped:
        lines.append(f"- （另有 {len(skipped)} 路未在时间预算内返回：{', '.join(skipped)}）")
    if failed:
        lines.append(f"- （另有 {len(failed)} 路检索失败：{', '.join(failed)}）")
    return lines, done, skipped, failed, used


# ── 注入通道 ──────────────────────────────────────────────────────────

@router.get("/api/memory/context")
@runlog.track("mem.context")
async def injection_context(request: Request, q: Optional[str] = None,
                            max_chars: int = Query(default=6000, le=20000),
                            sources: str = Query(default="local,tdai"),
                            scenes: int = Query(default=0, ge=0, le=20),
                            fed_chars: int = Query(default=2000, ge=0, le=4000),
                            fed_top: int = Query(default=3, ge=1, le=10)):
    """SessionStart 注入包：L3 + L2(content+manual) + 相关 L1（本地与权威库融合）。

    为什么 L3 要回落到 TDAI：hub 自己的 `memory_docs` 实测只有 L2 一行，**L3 为空**，
    所以旧版返回的开局包里根本不会出现「## 长期 Profile」段——实测只有 357 字、
    且是 18 天前的 L2 旧稿。权威 L3（persona）在 TDAI `/v2/core/read`。

    时间预算：本函数坐在会话起始链路上，TDAI 各路给 `MEMORY_CONTEXT_TIMEOUT`（默认 1.2s），
    超时即**弃该路并记入 degraded**，绝不把对话卡在记忆检索后面。
    """
    t0 = time.monotonic()
    caller = memory_guard.caller_from_request(request)
    guard_reports: List[Dict[str, Any]] = []
    want = _split_sources(sources)
    l3 = _get_doc("L3")
    l2 = _get_doc("L2")

    # 一开始就把所有 TDAI 调用并发发出去，不串行等
    calls = {}
    if "tdai" in want and not (l3["content"] or l3["manual"]):
        calls["profile"] = tdai_client.core_read(timeout_s=CONTEXT_TIMEOUT_S)
    if "tdai" in want and q:
        calls["l1"] = tdai_client.search_memories(q, 10, timeout_s=CONTEXT_TIMEOUT_S)
    if "tdai" in want and scenes:
        calls["scenes"] = tdai_client.scenario_ls(timeout_s=CONTEXT_TIMEOUT_S)
    results = dict(zip(calls.keys(), await asyncio.gather(*calls.values(),
                                                         return_exceptions=True))) \
        if calls else {}
    backends = []
    for name, r in results.items():
        if isinstance(r, Exception):
            r = {"ok": False, "count": 0, "error": _exc(r)}
            results[name] = r
        if name == "profile" and r.get("ok"):
            # /v2/core/read 的契约里没有 items，不补这一刀会出现
            # 「ok:true 但 count:0」这个歧义信号——而歧义信号正是本次要消除的东西。
            r["count"] = 1 if (r.get("content") or "").strip() else 0
        backends.append(_backend(f"tdai_{name}", r))
    if "local" in want:
        backends.append({"name": "local", "ok": True,
                         "count": int(bool(l3["content"] or l3["manual"]))
                         + int(bool(l2["content"] or l2["manual"])),
                         "ms": None, "error": None})

    # ── 联邦外部源（v0.13.65 D1）──
    # 改前这里**没有这段**：`sources` 里的联邦 id 过完 _split_sources 白名单就被丢掉，
    # 回包 backends 只有 tdai_profile/local，HTTP 200、无异常、无告警——agent 的开局包
    # 永远拿不到任何其他 agent 的记忆。现在接上，并给墙钟（CONTEXT_TIMEOUT_S）：
    # 坐在会话起始链路上，宁可少给一路，也不能把开局卡死在记忆检索后面。
    fed_want = want & set(_FED_TAIL)
    fed_results: Dict[str, Dict] = {}
    fed_skip_reason: Optional[str] = None
    if fed_want:
        if fed_chars <= 0:
            # 旧版这里把 fed_chars=0 静默当成「没配联邦」，回包仍报 sources=N，
            # 于是「计数绿、内容空」。现在把原因说清楚。
            fed_skip_reason = f"未执行：fed_chars={fed_chars}（≤0 表示明确关闭联邦段）"
        elif not q:
            # **无查询词 ⇒ 取各源最新条目**（P0-3，2026-10-13 修）。
            # 旧版直接跳过联邦 ⇒ 会话起始注入的「其他 Agent 记忆」段永远是 0 字符，
            # 而回包仍报 `fed.sources=N`——这正是本仓库反复警惕的「指标绿、功能死」。
            # 会话开始时没有查询词是**常态**（pi 门面就是无 q 调这个端点），
            # 此时「最近各 agent 在做什么」恰恰是有用的开场上下文；用 __recent__ 哨兵召回。
            fed_results = await memfed.search_fed(memfed.RECENT_Q, 20, fed_want,
                                                  wall_s=CONTEXT_TIMEOUT_S)
        else:
            fed_results = await memfed.search_fed(q, 20, fed_want, wall_s=CONTEXT_TIMEOUT_S)
        for sid in _FED_TAIL:
            if sid not in fed_want:
                continue
            backends.append(_backend(sid, fed_results.get(sid) or {
                "ok": False, "count": 0, "items": [],
                "error": fed_skip_reason or "未执行（无 q 或 fed_chars=0）"}))
    fed_meta = {"sources": len(fed_want), "done": [], "skipped_budget": [],
                "failed": [], "chars": 0}
    if fed_skip_reason:
        fed_meta["reason"] = fed_skip_reason

    # P1-1：`parts` 是文本（现状不变），`mparts` 是同一批内容的**清单条目**（一一对应）。
    # 用同一个 `_add` 落两处，避免「清单与文本各自漂移」—— 那正是 manifest 要防的病。
    parts: List[str] = []
    mparts: List[Dict[str, Any]] = []

    def _add(label: str, text: str, source: str, **kw: Any) -> None:
        parts.append(text)
        mparts.append(ctxmanifest.entry(label, text, source, **kw))

    m3_label = f"[M3/{MEMORY_LAYERS['M3']}]"
    m1_label = f"[M1/{MEMORY_LAYERS['M1']}]"
    m2_label = f"[M2/{MEMORY_LAYERS['M2']}]"
    if l3["content"] or l3["manual"]:
        _add(f"长期 Profile {m3_label}", f"## 长期 Profile {m3_label}\n{l3['content']}\n{l3['manual']}",
             "l3", memory_layer="M3", as_of=l3.get("updated_at"),
             trust=memory_guard.TRUSTED)
    else:
        pr = results.get("profile") or {}
        if pr.get("ok") and pr.get("content"):
            _add(f"长期 Profile {m3_label}（TDAI 权威源）",
                 f"## 长期 Profile {m3_label}（TDAI 权威源）\n" + pr["content"][:PROFILE_CHARS],
                 "l3_tdai", memory_layer="M3", trust=memory_guard.TRUSTED)
    if l2["content"] or l2["manual"]:
        _add(f"近30天工作记忆 {m1_label}", f"## 近30天工作记忆 {m1_label}\n{l2['content']}\n{l2['manual']}",
             "l2", memory_layer="M1", as_of=l2.get("updated_at"),
             trust=memory_guard.INTERNAL)

    if q:
        local_rows = _local_l1(q, 10)
        tdai_rows = (results.get("l1") or {}).get("items") or []
        # 注入包同样过单源配额（P0-1）：否则 TDAI 满额 top10 会把本地/联邦挤光，
        # 开局「相关记忆」段等于只有权威库一家。
        fused = _rrf_fuse([local_rows, tdai_rows],
                          weights=[W_LOCAL, W_TDAI_L1], limit=30)
        fused = _rank_cap(fused, FUSE_TOP_FRAC, 10)[0]
        fused = _recency_tiebreak(fused)   # 与 /api/memory/search 同一口径，避免两处给两个答案
        _tag_memory_layers(fused, "l1_fused")
        fused, g_l1 = memory_guard.annotate(fused, caller)
        guard_reports.append(g_l1)
        shown = [m for m in fused if not m.get("quarantined")]
        if shown:
            lines = [memory_guard.DATA_NOTICE] + [
                memory_guard.format_line(
                    m, m.get('category') or m.get('type') or 'l1', m.get('content', ''))
                for m in shown]
            _add(f"相关记忆 {m1_label}", f"## 相关记忆 {m1_label}\n" + "\n".join(lines),
                 "l1_fused", memory_layer="M1",
                 trust=memory_guard.summarize_trust(shown),
                 ids=[str(m.get("id") or m.get("memory_id") or "") for m in shown
                      if (m.get("id") or m.get("memory_id"))],
                 as_of=max((str(m.get("created_at")) for m in shown if m.get("created_at")),
                           default=None))

    if scenes:
        ent = (results.get("scenes") or {}).get("entries") or []
        if ent:
            _add(f"场景索引 {m2_label}（TDAI L2）", f"## 场景索引 {m2_label}（TDAI L2）\n"
                 + "\n".join(f"- {e.get('path','')}" for e in ent[:scenes]), "scenes_tdai",
                 memory_layer="M2", trust=memory_guard.INTERNAL,
                 ids=[str(e.get("path") or "") for e in ent[:scenes] if e.get("path")])

    if fed_want:
        for sid in _FED_TAIL:
            if sid not in fed_want:
                continue
            fr = fed_results.get(sid)
            if not (isinstance(fr, dict) and fr.get("ok")):
                continue
            fitems = [it for it in (fr.get("items") or []) if isinstance(it, dict)]
            for it in fitems:
                if not it.get("source"):
                    it["source"] = sid
            kept_f, g_fed = memory_guard.annotate(fitems, caller)
            guard_reports.append(g_fed)
            fr["items"] = kept_f
        fed_lines, done, skipped, failed, fed_used = _fed_section(
            fed_results, fed_want, fed_top, fed_chars)
        fed_meta = {"sources": len(fed_want), "done": done,
                    "skipped_budget": skipped, "failed": failed, "chars": fed_used}
        # 用「召回到的条目数」而非「跑了几路」判断联邦段是否真的有用：跑通 3 路
        # 但一条没召回（如各源都空），对模型而言与「没跑」等价，必须能区分。
        # T5-06：被隔离的条目不算「有用」——全被隔离时同样翻成 degraded。
        fed_visible = [
            x for s in fed_want
            for x in ((fed_results.get(s) or {}).get("items") or [])
            if isinstance(x, dict) and not x.get("quarantined")]
        fed_meta["matched"] = len(fed_visible)
        if fed_skip_reason:
            fed_meta["reason"] = fed_skip_reason
        if fed_lines:
            _add(f"其他 Agent 记忆 {m2_label}（联邦）",
                 f"## 其他 Agent 记忆 {m2_label}（联邦）\n{memory_guard.DATA_NOTICE}\n"
                 + "\n".join(fed_lines), "federated", memory_layer="M2",
                 trust=memory_guard.summarize_trust(fed_visible),
                 ids=list(fed_meta.get("done") or []))

    text = "\n\n".join(parts)
    truncated = len(text) > max_chars
    body = text[:max_chars]
    degraded = [b["name"] for b in backends if not b["ok"]]
    # 「绿而空」是一种必须说出口的故障：联邦源声明了几路、却一条没召回
    # （或压根没执行），回包形状看着成功。这里把它翻成显式 degraded 标记。
    if fed_want and not (fed_meta.get("matched") or fed_meta.get("chars")):
        fed_meta["degraded"] = True
    took_ms = round((time.monotonic() - t0) * 1000, 1)
    # ── P1-1：Context Manifest（A7/C9）──
    # 排除项 = 本次**没进 prompt** 的那几路 + 被预算砍掉的尾部。归因问的是「为什么没有」，
    # 所以理由必填（`ctxmanifest.excluded()` 把 reason 定为必填参数）。
    excl: List[Dict[str, Any]] = []
    for b in backends:
        if not b["ok"]:
            excl.append(ctxmanifest.excluded(b["name"], b.get("error") or "该路未成功返回"))
    for s in (fed_meta.get("skipped_budget") or []):
        excl.append(ctxmanifest.excluded(s, "联邦预算不足未取"))
    for s in (fed_meta.get("failed") or []):
        excl.append(ctxmanifest.excluded(s, "联邦该路失败"))
    # T5-06：被隔离（疑似注入）与被跨项目权限拦下的条目，逐条记排除理由。
    guard_all = memory_guard.merge_reports(*guard_reports)
    for qrec in guard_all.get("quarantined") or []:
        excl.append(ctxmanifest.excluded(f"memory:{qrec.get('id')}", "疑似提示注入，已隔离"))
    for brec in guard_all.get("blocked_cross_project") or []:
        excl.append(ctxmanifest.excluded(
            f"memory:{brec.get('id')}",
            f"跨项目权限拒绝（project_id={brec.get('project_id')}）"))
    manifest = ctxmanifest.build_manifest(mparts, budget_chars=max_chars,
                                          truncated=truncated, excluded_items=excl)
    # 紧凑摘要落 profile_events（完整清单随回包给前端；账本只留可聚合的几个量）。
    # **落库失败不得影响注入** —— 与 P1-6 的 sink 同口径（可观测不得反噬调用）。
    try:
        db.log_profile_event("ctx_manifest", "injection_context",
                             "degraded" if degraded else "ok", int(took_ms),
                             detail=ctxmanifest.summarize(manifest))
    except Exception:  # noqa: BLE001
        pass
    return {"context": body, "truncated": truncated, "chars": len(body),
            "backends": backends, "degraded": degraded, "fed": fed_meta,
            "manifest": manifest, "guard": guard_all,
            "took_ms": took_ms}


# ── 健康探针投影（PT-20261018-08 P0）──────────────────────────────────

@router.get("/api/memory/vitals")
async def memory_vitals():
    """记忆中心健康探针的**只读投影**。

    数据由 `memvitals` oneshot（`agenthub-memvitals.timer`，10 分钟）采集落盘。
    本端点**不探测、不打源**：进页 0 等待，且 `as_of` 明确说明这是什么时候的数据 ——
    改前页面在进页时现场探测 1.9s，且整个会话只加载一次，绿点会静默变旧。

    返回 `verdict=unknown` 的两种情形必须区分：
      · 文件不存在  ⇒ timer 从没跑过（`reason` 写明）；
      · 文件太旧    ⇒ `stale=true`，前端不得把它渲染成现在。
    """
    try:
        data = json.loads(memvitals.OUT.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema": memvitals.SCHEMA, "verdict": "unknown", "as_of": None,
                "stale": True, "reason": "尚无探测结果：memvitals 还没跑过（检查 agenthub-memvitals.timer）",
                "anomalies": [], "notes": [], "checks": [], "sources": [], "probes": []}
    except Exception as e:  # noqa: BLE001
        return {"schema": memvitals.SCHEMA, "verdict": "unknown", "as_of": None,
                "stale": True, "reason": f"探测结果不可解析：{type(e).__name__}: {e}",
                "anomalies": [], "notes": [], "checks": [], "sources": [], "probes": []}

    age = memvitals._age_hours(data.get("as_of"))
    data["age_h"] = age
    # 超过 2 个周期（20 分钟）没更新 ⇒ 标记 stale，但不改 verdict（改判定会掩盖真状态）
    data["stale"] = bool(age is None or age > (20.0 / 60.0))
    return data


def sweep_expired_m1(retention_days: int = 30) -> int:
    """清理过期 M1 短期工作记忆，并走既有资产审计留痕。"""
    if not db.is_open():
        return 0
    if retention_days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    rows = db.query(
        "SELECT id FROM memories WHERE status='active' AND layer='L1' "
        "AND datetime(created_at) < datetime(?) ORDER BY id", (cutoff,))
    ids = [int(row["id"]) for row in rows]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    updated_at = _now()
    db.execute(
        "UPDATE memories SET status='deleted', updated_at=?, "
        "version=COALESCE(version,0)+1 "
        f"WHERE id IN ({placeholders}) AND status='active'",
        tuple([updated_at] + ids))
    db.log_asset_event("memory_l1", "expired", "delete", "system:retention",
                       {"ids": ids, "count": len(ids),
                        "reason": "m1_retention_expired",
                        "retention_days": retention_days})
    return len(ids)
