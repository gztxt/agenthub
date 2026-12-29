"""模型配置源地基（断环阶段E，2026-12-29 从 modelcfg.py 抽出）。

网关口/凭据解析、CCR 模型清单（catalog）与 hub 侧 per-agent 模型读侧是
writers / verify / modelgate / tasks_tiers 四方共同的配置源；此前它们定义在
门面 modelcfg.py，四方只能延迟 import 门面回调，与门面的顶层 star import
构成 SCC。本模块只依赖标准库 + db（hub_model 读 agent_models 表），
不 import 任何 modelcfg 兄弟模块；门面 re-export 同一对象/函数。

patch 口径：`_CATALOG`/`_CTX_CACHE` 为可变容器，门面与本模块同一对象，
原地 update 传导、**禁 rebinding**；`CATALOG_TTL_S`/`_CCR_CONFIG_DB`/
`_CCR_MODELS_CACHE` 为值常量，赋值 patch 须打本模块，打门面不传导；
函数 patch 打门面只拦截门面内部裸调用，本模块内部与 verify/modelgate/
tasks_tiers 经 `modelcfg_core.` 属性调用不传导——打桩请打本模块。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Tuple

import db


def _home() -> Path:
    """每次调用现取：L0 用例靠改 HOME 造假盘，模块级常量会让夹具失效。"""
    return Path(os.path.expanduser("~"))


def _ccr_api_key() -> str:
    """CCR 的本地 key 只从网关配置里现读，不在本文件里硬编码任何凭据。

    grok 的 [model.*] 块必须带 api_key 才能打 CCR；优先复用文件里**已有的** CCR
    块（那把 key 是本机已在用的），没有才回落到网关凭据，再没有就留空并在 changes
    里如实标注（宁可让用户自己补，也不猜一个假 key）。

    ⚠ 2026-10-27 修：旧实现只读 `~/.claude-code-router/config.json`，而本机 CCR 已迁
    到 `config.sqlite`，该文件不存在 ⇒ 恒返回 ""。表现是「grok 的块里 api_key 被写成
    空串」——写入成功、调用 401。现按 config.py 的同一条解析链取值（与网关客户端同源，
    不新增凭据）：HUB_GATEWAY_OPENAI_KEY → ~/.config/jcode/provider-ccr.env → HUB_GATEWAY_TOKEN。"""
    env_key = os.getenv("HUB_GATEWAY_OPENAI_KEY", "")
    if env_key:
        return env_key
    p = _home() / ".config" / "jcode" / "provider-ccr.env"
    try:
        m = re.search(r"JCODE_PROVIDER_CCR_API_KEY=(\S+)", p.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    except OSError:
        pass
    if os.getenv("HUB_GATEWAY_TOKEN"):
        return os.getenv("HUB_GATEWAY_TOKEN", "")
    try:
        d = json.loads((_home() / ".claude-code-router" / "config.json").read_text(encoding="utf-8"))
        return str(d.get("APIKEY") or "")
    except Exception:  # noqa: BLE001
        return ""


# ── CCR 模型清单（执行逻辑的判据源）──────────────────────────────────
# 为什么设置页需要它：`agent_models` 里存的是**写入当时**的模型 ID，而网关清单会变
# （人工增删模型、免费池轮换）。设置页只证明"写进去了"，证明不了"这个 ID 现在还在"。
# 存着一个已经不在清单里的 ID ⇒ 新开终端照旧注入它，agent 报 unknown model 或上游
# 回落，用户看到的就是"设置好了没用"。本节的 catalog_* 就是补这条。
_CATALOG = {"ts": 0.0, "ids": set(), "names": {}, "contexts": {}, "checked": False,
            "size": 0, "error": ""}
CATALOG_TTL_S = float(os.getenv("HUB_MODEL_CATALOG_TTL", "60"))


def _ccr_base() -> str:
    # 2026-11-17：旧网关下线，网关位由 magpie :3425 接替
    return os.getenv("HUB_GATEWAY_URL", "http://127.0.0.1:3425").rstrip("/")


#: CCR config.sqlite 路径（readonly，与 memfed 同模式）。
_CCR_CONFIG_DB = Path.home() / ".claude-code-router" / "config.sqlite"


def _fetch_catalog_from_sqlite() -> Tuple[set, str]:
    """从 CCR config.sqlite 读 enabled providers 的全部模型 ID，作为 /v1/models 不可靠时的兜底。

    触发场景：CCR 启动时 CDN 刷新 openrouter 模型失败（日志 'CDN refresh failed'
    ⇒ /v1/models 只暴露静态配置的 ~22 条），但配置里实际有 90 条。本函数按
    provider 前缀展开（provider-xxx → xxx），把所有 enabled provider 的模型拼成
    'prefix/model' 形状（与 /v1/models 返回格式一致），供 catalog_ids 降级用。

    ⚠ ID 形状对齐：SQLite 里 provider ID 带短 hash 后缀（如 'alibaba-b600d5a733'），
    而 /v1/models 返回时 CCR 会去掉后缀（变成 'alibaba'）。这里用正则剥掉，确保
    fallback 返回的 ID 与网关完全一致，不会造成应用侧 ID 与清单闸门对不上。

    返回 (ids, error)。error 非空时 ids 仍可能非空（部分失败也要用）。
    """
    import re as _re
    # provider ID 形如 'alibaba-b600d5a733'，末尾是 -<8+位hex> 短 hash；
    # /v1/models 返回时会剥掉这段，变成 'alibaba'。这里同步剥掉，确保 fallback ID 与网关一致。
    _PROVIDER_SUFFIX_RE = _re.compile(r'^(.*)-[0-9a-f]{8,}$')
    try:
        conn = sqlite3.connect(f"file:{_CCR_CONFIG_DB}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT value_json FROM app_config WHERE key='default'").fetchall()
        conn.close()
    except Exception as e:  # noqa: BLE001
        return set(), f"sqlite read failed: {e}"
    if not rows:
        return set(), "no default config row"
    try:
        cfg = json.loads(rows[0]["value_json"])
    except json.JSONDecodeError as e:
        return set(), f"json decode: {e}"
    ids = set()
    for p in (cfg.get("Providers") or []):
        if not p.get("account", {}).get("enabled", False):
            continue
        raw_prefix = p.get("id", "").replace("provider-", "")
        # 去掉末尾 -<8位hex> 后缀，与 /v1/models 的简化前缀对齐
        vendor = _PROVIDER_SUFFIX_RE.match(raw_prefix)
        vendor = vendor.group(1) if vendor else raw_prefix
        for m in (p.get("models") or []):
            if m:
                ids.add(f"{vendor}/{m}")
    if not ids:
        return set(), "no enabled providers in config"
    return ids, ""


#: CCR 自带的模型目录缓存（5092 条，`limits.contextTokens`）。
_CCR_MODELS_CACHE = Path.home() / ".claude-code-router" / "app-data" / "cache" / "models.json"
_CTX_CACHE = {"key": None, "map": {}}


def _catalog_contexts() -> dict:
    """CCR 侧已知的上下文窗口 `{catalog_id: tokens}`。

    为什么需要它：`/v1/models` **只回 id / display_name，不带任何容量字段**（2026-11-04
    实测 26 条全无），所以任何"从清单推上下文"的写法都只能靠编。CCR 自己知道的值在
    两个地方，按权威度取：

      ① `config.sqlite` → `Providers[].modelMetadata[<裸模型 ID>].contextWindow`
         —— CCR UI 里**显式钉住**的值（带 `contextWindowPinned`），provider 级最准；
         这里按 `<provider 名>/<裸 ID>` 展开成与 /v1/models 同形的 catalog id。
      ② `app-data/cache/models.json` → `limits.contextTokens`（CCR 的 5092 条目录缓存），
         按 catalog id 精确匹配。

    两处都没有的 id **不返回** —— 调用方宁缺不猜：写个假数（131072）会让 agent 在远小于
    模型真实容量的阈值上压缩，用户侧就是"1M 的模型只用得上 128k"。
    """
    out: dict = {}
    try:
        conn = sqlite3.connect(f"file:{_CCR_CONFIG_DB}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT value_json FROM app_config WHERE key='default'").fetchall()
        conn.close()
        cfg = json.loads(rows[0]["value_json"]) if rows else {}
        for p in (cfg.get("Providers") or []):
            if not isinstance(p, dict):
                continue
            # catalog id 的前缀是 provider 的**显示名**（`商汤/x`），不是带 hash 的 id
            prefix = str(p.get("name") or "").strip() or _provider_vendor(p)
            for mid, meta in (p.get("modelMetadata") or {}).items():
                cw = (meta or {}).get("contextWindow") if isinstance(meta, dict) else None
                if isinstance(cw, int) and not isinstance(cw, bool) and cw > 0:
                    out[f"{prefix}/{mid}"] = cw
    except Exception:  # noqa: BLE001 —— 读不到就退到目录缓存，不许拖垮设置页
        pass
    # ② 目录缓存（15MB）：按 (mtime, size) 缓存，避免每轮同步都重新解析
    try:
        st = _CCR_MODELS_CACHE.stat()
        key = (str(_CCR_MODELS_CACHE), st.st_mtime_ns, st.st_size)
        if _CTX_CACHE["key"] != key:
            data = json.loads(_CCR_MODELS_CACHE.read_text(encoding="utf-8", errors="replace"))
            cmap = {}
            for m in (data.get("models") or []):
                lim = (m or {}).get("limits") or {}
                cw = lim.get("contextTokens")
                if m.get("id") and isinstance(cw, int) and not isinstance(cw, bool) and cw > 0:
                    cmap[str(m["id"])] = cw
            _CTX_CACHE.update({"key": key, "map": cmap})
        for k, v in _CTX_CACHE["map"].items():
            out.setdefault(k, v)
    except Exception:  # noqa: BLE001
        pass
    return out


def _provider_vendor(p: dict) -> str:
    """provider id → /v1/models 的前缀（剥 `provider-` 与末尾 8+ 位 hex hash）。"""
    raw = str(p.get("id") or "").replace("provider-", "")
    m = re.match(r"^(.*)-[0-9a-f]{8,}$", raw)
    return m.group(1) if m else raw


def _clean_display_name(v) -> str:
    """`display_name` 归一：去空白、压多空格、剥控制字符。空值返回 ''（调用方回退 id）。"""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(v or "")).strip()
    return re.sub(r"\s{2,}", " ", s)



def _fetch_catalog_ids() -> Tuple[set, dict, dict, str]:
    """真去网关拉一次清单。返回 (ids, names, contexts, error)。

    `names` 是 `{id: display_name}`，只含**非空** display_name；CCR 里 9/26 条没有
    display_name（如 `alibaba/qwen-image-3.0-pro`），这类不进 names，调用方回退用 id。

    v0.13.190：加 SQLite 兜底。当 /v1/models 返回 0 条或明显少于配置时（CCR CDN
    刷新失败的那类间歇性故障），自动从 config.sqlite 读 enabled providers 的完整
    模型清单补全，保证设置页至少能展示可用的候选。
    v0.13.192：多带一份 display_name（dsh 目录的 `name:` 字段以 CCR 为准）。
    v0.13.193：多带一份 contexts（`{id: 上下文窗口}`，来自 CCR 自己的元数据 ——
    /v1/models 不带容量字段）。缺的 id 不出现，调用方宁缺不猜。
    """
    try:
        req = urllib.request.Request(
            _ccr_base() + "/v1/models",
            headers={"Authorization": "Bearer " + _ccr_api_key()})
        with urllib.request.urlopen(req, timeout=4) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        if not isinstance(data, dict):
            raise ValueError(f"unexpected payload type: {type(data).__name__}")
        rows = [m for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
        api_ids = {str(m["id"]).strip() for m in rows if str(m["id"]).strip()}
        names = {}
        for m in rows:
            mid = str(m["id"]).strip()
            nm = _clean_display_name(m.get("display_name"))
            if mid and nm:
                names[mid] = nm
        # 2026-12-17：CCR 已退役，config.sqlite 里是过时的旧清单（74 条只与网关 80 条重合 3 条），
        # 再当兜底会把 71 条死模型并进来（catalog 151）。只认网关实时 /v1/models；
        # 网关空/异常 ⇒ 如实报错（checked=False，同步侧跳过），不得拿旧配置冒充。
        contexts = _catalog_contexts()
        if not api_ids:
            return set(), {}, contexts, "gateway returned empty"
        return api_ids, names, contexts, ""
    except Exception as e:  # noqa: BLE001 —— 取不到只影响判断，不许打断设置页
        return set(), {}, _catalog_contexts(), f"{type(e).__name__}: {e}"


def catalog_ids(force: bool = False) -> dict:
    """CCR 当前模型清单（同步、带 TTL 缓存）。

    返回 `{"checked": bool, "ids": set, "names": {id: display_name},
    "contexts": {id: 上下文窗口}, "size": int, "error": str}`。
    `checked=False` 表示**取不到**（网关挂着/无凭据），调用方必须把"取不到"与
    "清单里没有"分开：前者不能判死，后者才是真问题（与 intake 的 count=0 口径同源）。
    `HUB_MODEL_CATALOG=off` 可整条关掉（L0 单测用，生产不要关）。

    v0.13.190：命中 SQLite 兜底时 error 会带上 'sqlite fallback' 字样，前端可据此
    显示提示（如'清单来自配置缓存，网关实时数据暂不可用'）。
    v0.13.192：`names` 只含网关给了非空 display_name 的 id；缺名字的由调用方回退 id。
    v0.13.193：`contexts` 只含 CCR 元数据里确有值的 id；缺的由调用方保持原值/省略。
    """
    if os.getenv("HUB_MODEL_CATALOG", "").lower() in ("0", "off", "false", "no"):
        return {"ts": 0.0, "ids": set(), "names": {}, "contexts": {}, "checked": False,
                "size": 0, "error": "disabled by HUB_MODEL_CATALOG"}
    now = time.monotonic()
    if not force and _CATALOG["checked"] and (now - _CATALOG["ts"]) < CATALOG_TTL_S:
        return _CATALOG
    ids, names, contexts, err = _fetch_catalog_ids()
    _CATALOG.update({"ts": now, "ids": ids, "names": names, "contexts": contexts,
                     "checked": bool(ids), "size": len(ids), "error": err})
    return _CATALOG


# ── Hub 侧 per-agent 模型（拉起终端时注入用）────────────────────────
def _ensure_table() -> None:
    db.execute("CREATE TABLE IF NOT EXISTS agent_models ("
               "agent_id TEXT PRIMARY KEY, model TEXT NOT NULL, updated_at TEXT NOT NULL)")


def hub_model(agent_id: str) -> str:
    try:
        _ensure_table()
        rows = db.query("SELECT model FROM agent_models WHERE agent_id=?", (agent_id,))
    except Exception:  # noqa: BLE001 —— 表没建好只影响注入，不许拖垮设置页
        return ""
    return str(rows[0]["model"]) if rows else ""
