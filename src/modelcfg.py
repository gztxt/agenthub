"""各 Agent 默认模型的统一设置后端（v0.13.41：设置 → 模型子菜单）。

口径（2026-09-27 用户裁定，三条）：
  ① **双写**：Hub 侧落 per-agent 模型（拉起终端时按白名单注入 --model）+ 同时写入
     该 agent **自己的**配置文件；
  ② **CCR 网关自身的 Router（default/think/longContext/webSearch/background）
     只读展示、不写** —— 它属三方互斥军规保护面，且 ccr 运行时写 config.json
     会被运行态覆盖（fileConfig 只是落盘投影）；
  ③ 写前预览 + 口令 + 时间戳备份三件套（军规铁律：无备份禁止写入）。

为什么不做"通用配置文件编辑器"：每家 agent 的模型落点形状都不同（json / toml /
yaml，pi 还要顺带补模型清单、grok 要建命名 profile），逐一白名单化才给得出
**可读的 diff** 与**可回滚的落点**。一个通用写手必然退化成"整文件重写"，那正是
09-07 pi 改 CCR 配置时把同文件其它 profile 一起改坏的同款事故面。

落点（本机 09-27 实测，与官方文档互证）：
  claude  ~/.claude/settings.json     model + env.{ANTHROPIC_MODEL,CCR_CLAUDE_CODE_MODEL,CODEXL_CLAUDE_CODE_MODEL}
  jcode   ~/.jcode/config.toml        [provider].default_model（+ [providers.ccr].default_model 若存在）
  codex   ~/.codex/config.toml        CCR 托管块内 model = "..."
  pi      ~/.pi/agent/settings.json   defaultModel / defaultProvider（模型不在清单时补进 models.json）
  grok    ~/.grok/config.toml         [model.ccr-hub] 块 + [models].default
  hermes  ~/.hermes/config.yaml       model.default / model.provider
  codebuddy  ~/.codebuddy/models.json（独立 CLI，**对象格式**）
             + ~/.workbuddy/models.json（WorkBuddy 桌面端/包内 CLI，**数组格式**）
          两份都写（2026-11-09 修正，见 _codebuddy_write）：hub 终端跑 ~/.local/bin/codebuddy，
          它只读前者；旧实现只写后者 ⇒ 设置页成功、终端报 model 不存在。
          条目直写 CCR 的 provider/model ID（alibaba/xxx）；provider 把它们并进 /model 清单
          （带 custom-local: 前缀，原 id 同时进 aliases）。2026-11-03 实测入册（判例 321）。
  dsh     ~/.dsh/profiles/{web,tui,headless}/cordis.patch.yml
          llm-deepseek.models（可选目录，**由 hub 定期从 CCR 清单同步**）+
          agent-default-model.model（新会话默认值，三份同批写）

agent 清单怎么来（2026-10-25 用户令「应该是自动发现并添加」）：
  ① SPECS/UNSUPPORTED 两张硬编码表（逐家实测的读写器与理由）；
  ② **注册表自动发现**：profiles.all_profiles() 里在册的 agent 若两张表都没登记
     （如将来新接入的 agent），以「未接入」+ 如实原因出现在设置页，置灰 ——
     宁可显示「设不了 + 为什么」，也不让用户在页面上找不到这个 agent。
  已按此登记：omp（argv-only，见 _omp_read）、dsh（profile 配置文件，见 _dsh_write；
  2026-11-04 从 UNSUPPORTED 移出 —— 旧判据只看 `dsh --help` 无 --model，漏了
  ~/.dsh/profiles/*/cordis.patch.yml 这个真源）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import db
import jsonspan

log = logging.getLogger(__name__)

# ── 模型 ID 形状闸门 ────────────────────────────────────────────────
# CCR /v1/models 实测形状：alibaba/qwen3.8-max、openrouter/poolside/laguna-xs-2.1:free。
# 收紧到这个字符集：模型 ID 会被写进 JSON/TOML 的**双引号字符串**与终端 argv，
from modelcfg_shape import *  # noqa: F401,F403
from modelcfg_writers import _toml_get  # 兼容旧调用方（测试直接打这个私有名） —— 对外仍从 modelcfg 取这些名字
from modelcfg_writers import *  # noqa: F401,F403
from modelcfg_writers import _atomic_write, _backup, _home, _now, _read_text  # 私有名
from modelcfg_writers import _dsh_sync_models  # 私有名：dsh 目录同步
from modelcfg_writers import _pi_sync_models   # 私有名：pi 目录同步（2026-11-05）
from modelcfg_writers import _acquire_hub_lock, _release_hub_lock  # 私有名：T-06 flock
from modelcfg_verify import *  # noqa: F401,F403

# 放宽字符集等于给引号逃逸与 argv 注入开门。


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


def _drop_known_dead(ids) -> set:
    """T-23：sqlite 兜底只补「在册但网关响应截断」的 ID，登记表死 ID 不补回。

    死名单单一真源在 ``modelgate.KNOWN_DEAD_*``；过滤只作用于 sqlite 来源，
    网关直返的 api_ids 不动（网关在册即活，登记表过期不许误杀）。
    """
    try:
        import modelgate
        return {i for i in ids if not modelgate.is_known_dead(i)}
    except Exception:  # noqa: BLE001 —— 登记表读不到不许让清单整体失效
        return set(ids)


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




# ── dsh 模型目录自动同步（2026-11-04 用户令：CCR 模型配置更新自动同步到 dsh）──
# dsh 的模型下拉是静态目录（llm-deepseek.models），CCR 侧增删模型不会自动出现。
# 这里把 CCR 当前清单定期落到三份 profile：只增删**目录条目**，不动默认模型。
# 护栏：① 清单取不到 ⇒ 跳过（不把"取不到"当"全部下线"）；② 清单条数 < 现有的
# 60% ⇒ 只增不删（网关 CDN 抖动时 /v1/models 只回 22 条的已知故障面）；③ 每次写盘带
# 时间戳备份（_dsh_sync_models 内调 _backup）。
DSH_SYNC_SEC = max(60, int(os.getenv("HUB_DSH_SYNC_SEC", "600")))


def sync_dsh_catalog() -> dict:
    """供后台循环调用：CCR 清单 → dsh 三份 profile 的 llm-deepseek.models。"""
    if os.getenv("HUB_DSH_SYNC", "").lower() in ("0", "off", "false", "no"):
        return {"ok": False, "skipped": True, "error": "disabled by HUB_DSH_SYNC"}
    cat = catalog_ids()
    if not cat["checked"]:
        return {"ok": False, "skipped": True,
                "error": cat["error"] or "CCR 清单不可用，本轮跳过"}
    out = _dsh_sync_models(cat["ids"], names=cat.get("names") or {},
                           contexts=cat.get("contexts") or {})
    out["catalog_size"] = cat["size"]
    return out


# ── pi 目录自动同步（2026-11-05 用户报障「pi web 没有同步更新 ccr 模型」）──
# pi 的 ccr-free provider 是静态目录（models.json），pi-web 的「刷新模型」只刷
# 内置 provider（自定义 provider 没有 fetchModels ⇒ changed=false 是常态）。
# 这里按与 dsh 同一套护栏把 CCR 清单落到 models.json + settings.enabledModels：
# 只增删目录条目与白名单，不动默认模型。
PI_SYNC_SEC = max(60, int(os.getenv("HUB_PI_SYNC_SEC", "600")))


def sync_pi_catalog() -> dict:
    """供后台循环调用：CCR 清单 → ~/.pi/agent/models.json（ccr-free）+ 白名单。"""
    if os.getenv("HUB_PI_SYNC", "").lower() in ("0", "off", "false", "no"):
        return {"ok": False, "skipped": True, "error": "disabled by HUB_PI_SYNC"}
    cat = catalog_ids()
    if not cat["checked"]:
        return {"ok": False, "skipped": True,
                "error": cat["error"] or "CCR 清单不可用，本轮跳过"}
    out = _pi_sync_models(cat["ids"], names=cat.get("names") or {},
                          contexts=cat.get("contexts") or {})
    out["catalog_size"] = cat["size"]
    return out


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


def set_hub_model(agent_id: str, model: str) -> None:
    _ensure_table()
    db.execute("INSERT INTO agent_models(agent_id, model, updated_at) VALUES(?,?,?) "
               "ON CONFLICT(agent_id) DO UPDATE SET model=excluded.model, updated_at=excluded.updated_at",
               (agent_id, model, _now()))


def clear_hub_model(agent_id: str) -> None:
    """撤掉 hub 侧默认值（2026-10-07）——**删行，不写空串**。

    为什么要它：设置页有「默认（网关路由）」这个选项，但保存路径只认非空 model
    ⇒ 用户选它会被 400 拒（`validate_model("")` 抛"模型 ID 为空"），而前端又在
    自动补预览处静默返回 —— 表现就是**点了保存什么都不发生**。
    语义上"恢复默认"＝「不再由 hub 注入 --model」＝删掉这行持久化值，
    而不是存一个空字符串（存空串会让 `drift_report` 的 `if not want: continue` 与
    `chat_model` 的回退都走到另一条分支，属隐式歧义）。"""
    _ensure_table()
    db.execute("DELETE FROM agent_models WHERE agent_id=?", (agent_id,))


#: 原生字段与 CCR 模型 ID 形状不同、**不能互比**的 agent（2026-10-07）。
#: qoder 的 `model.name` 收的是本家原生名（`qwencli --list-models` 实测 Qwen3.8-Max /
#: Qwen3.8-Flash），CCR 的 `alibaba/xxx` 塞进去不被接受（`_qoder_write` 硬拒）。
#: ⇒ 它的「hub 持久化值（CCR ID）」与「文件现值（原生名）」本来就**必然不等**，
#: 拿它们比会**恒报漂移**，而 `repair_drift` 又会去写一个 qoder 不认的值 ⇒ 假警报 + 真风险。
#: 这类 agent 的漂移比对跳过，由设置页文案说明「CCR 模型只经 --model 注入生效」。


def chat_model(agent_id: str, requested: Optional[str] = None) -> str:
    """对话 / 任务通道（`POST /api/agents/{id}/chat`）的模型取值。

    v0.13.50：这条通道以前**压根不知道 hub 侧的持久化模型** —— adapter 的
    default_model 是**服务启动时**由 config 算出来的常量（.env 未配 CLAUDE_CHAT_MODEL
    就写死 "qwen3.8-flash"），于是设置页改了模型，协同子任务 / 定时任务 / 对话页
    照旧把旧模型发出去（09-28 实弹：POST /api/agents/claude/chat 打给 CCR 的仍是
    qwen3.8-flash，而 agent_models 里存的是 agnes/agnes-2.5-flash）。
    取值顺序：请求显式带 > 本 Agent 的持久化默认值 > adapter 自兜。"""
    req = (requested or "").strip()
    if req:
        return req
    return hub_model(agent_id)


# ── 「设置好了到底有没有效」：三通道 × 清单的单一判定 ────────────────
# 2026-10-27（用户令「重点优化执行逻辑，要设置好了能真正有效」）。
# 病根：保存成功只证明**写进去了**，证明不了**会用上**。四条静默失效路径各自有案例：
#   ① 存了个已经不在 CCR 清单里的 ID ⇒ 终端注入死 ID，报 unknown model；
#   ② agent 没有 --model 白名单 ⇒ 只写配置文件，而该文件可能不是它真正的取值源；
#   ③ argv-only（omp）没有配置文件 ⇒ 只要不走 hub 终端就完全不生效；
#   ④ 配置文件被别的进程改回去（CCR 重写 claude env 三兄弟）⇒ 只有巡检那一轮能修。
# 本节的 effective_state/verify_model 把"会用什么、从哪来、哪条通道生效、有没有风险"
# 一次算齐，供设置页直接展示，而不是让用户靠"改了试试看"去猜。

#: 有静态聊天适配器、且**适配器真的会把 model 传下去**的 agent。
#: ⚠ 只列 claude/jcode：这两家用 OpenAICompatAdapter（body["model"] = 入参）。
#: pi 自 v0.13.175 起是 CLI 适配器（`pi -p --model`），模型在**派发/对话调用时**才注入，
#: 与「设置页改完落盘、下次启动由 CLI 自己读」不是同一条通道 —— 列进来会让人以为
#: 设置页那一栏也管它。tdai 是记忆后端，不在本页范围。


# ── 对外：状态 / 预览 / 落笔 ────────────────────────────────────────
def _registry_agent_ids() -> List[str]:
    """hub 注册表里在册的 agent id（静态画像 + 动态 CLI 发现）。

    为什么设置页要合并它（2026-10-25 用户报障「模型设置页面也没有自动发现并添加
    dsh omp 等agent，应该是自动发现并添加」）：本页原先只列 SPECS+UNSUPPORTED 两张
    硬编码表 ⇒ 画像里新登记的 agent（dsh 10-23、omp 10-24）在设置页**零存在感**，
    用户既设不了、也看不到为什么设不了。判据：注册表在册 ⇒ 必须出现在本页
    （可设置，或带实测理由的置灰）。动态发现自带 30s 缓存，成本可接受。"""
    try:
        import profiles
        ids = [p["id"] for p in profiles.all_profiles() if p.get("kind") == "agent"]
    except Exception:  # noqa: BLE001 —— 注册表读取失败不能把设置页搞垮
        ids = []
    # v0.13.155：扫描登记进 custom_agents 的 agent 也要出现（否则「菜单有了、
    # 模型页没有」—— 这正是 2026-10-25 用户报障的第二半）。
    try:
        rows = db.query("SELECT id FROM custom_agents "
                        "WHERE COALESCE(kind,'service')='agent'")
        ids += [str(r["id"]) for r in rows]
    except Exception:  # noqa: BLE001
        pass
    return list(dict.fromkeys(ids))


def agent_state(agent_id: str) -> dict:
    spec = SPECS.get(agent_id)
    if not spec:
        reason = UNSUPPORTED.get(agent_id)
        if not reason:
            # 注册表在册但两张表都没登记 ⇒ 自动发现的新 agent：如实说「未接入」，
            # 不假装能设、也不假装不存在（2026-10-25 用户令「自动发现并添加」）。
            reason = ("未接入模型设置：注册表自动发现的 agent（尚无配置文件读写器、"
                      "CLI 未实测 --model 支持）") \
                if agent_id in set(_registry_agent_ids()) else "不在模型设置白名单内"
        return {"id": agent_id, "supported": False, "writable": False,
                "reason": reason,
                # write_mode 统一给 "argv" 之外的语义：这两个 agent 连注入都不做，
                # 故用 "none"，前端据此不显示"字段认什么"那行（没有字段可认）。
                "write_mode": "none",
                "value_prefix": "", "models": [],
                "current": "", "hub_model": hub_model(agent_id)}
    try:
        st = spec["read"]()
    except ModelCfgError as e:
        st = {"current": "", "files": [], "note": e.args[0]}
    files = st.get("files") or []
    # argv_only（omp）：没有配置文件可落，「writable」的语义是「hub 侧可设置」
    # （落点 = 拉起终端时的 --model 注入），不是「配置文件可写」。
    argv_only = bool(spec.get("argv_only"))
    # 真实会追加的 argv（grok 注入的是 profile 表头键 `ccr-hub`，不是模型 ID）——
    # 页面此前只显示 flag 名 `--model`，用户以为会注入 `--model <上面那个 ID>`，
    # 与实际差一层。这里给出**实际命令**，避免"设置页说一套、终端跑另一套"。
    want = hub_model(agent_id)
    # 清单型落点（codebuddy 的 models.json）：hub 值在册即显示为现值。
    # 否则页面会出现「文件现值 A／hub 侧 B」并存，而两者其实都已生效（该文件是
    # 多值目录，A 只是排序第一的条目，不代表当前模型）。
    cur = st.get("current", "")
    _ids = st.get("catalog_ids")
    if _ids is not None and want and want in [str(x) for x in _ids]:
        cur = want
    return {"id": agent_id, "name": spec["name"], "supported": True,
            "writable": argv_only or (bool(files) and all(Path(f).exists() for f in files)),
            "current": cur, "provider": st.get("provider", ""),
            "extra": st.get("extra", {}), "note": st.get("note", ""),
            "files": files, "argv": MODEL_ARGV.get(agent_id, ""),
            "argv_effective": terminal_argv(agent_id, want) if want else [],
            "effective": effective_state(agent_id),
            # v0.13.86：设置页拿这两列才能摆出"点了真能写进去"的选项 ——
            # value_prefix 让选项值等于该 agent 字段真正要的形状（opencode 的 ccr/），
            # models 让只认原生名的 agent（qoder）摆原生清单而不是必然被拒的 CCR 清单。
            "value_prefix": VALUE_PREFIX.get(agent_id, ""),
            "models": NATIVE_MODELS.get(agent_id, []),
            # v0.13.85：把「这个 agent 的模型字段认什么」摆到设置页，否则用户会把
            # 原生名/CCR ID/只有注入三条路混着用，改了不生效却看上去"保存成功"。
            "write_mode": WRITE_MODE.get(agent_id, "argv"),
            # v0.13.181：上次落笔的时间（有值 ⇒ 页面上「撤销上次保存」才有东西可撤）
            "undo_at": (last_write(agent_id) or {}).get("at", ""),
            "hub_model": hub_model(agent_id)}


def list_agents() -> List[dict]:
    """SPECS（可设置）+ UNSUPPORTED（置灰带理由）+ 注册表自动发现（2026-10-25）。

    顺序即页面顺序：先两张硬编码表（按加入序），再注册表里漏掉的新 agent。
    重复 id 去重（静态表优先）——qoder 等在册且已登记的不出现两次。"""
    ids = list(SPECS.keys()) + list(UNSUPPORTED.keys())
    for aid in _registry_agent_ids():
        if aid not in ids:
            ids.append(aid)
    return [agent_state(i) for i in ids]


def ccr_router_view() -> dict:
    """网关只读视图（2026-11-17：CCR 已下线，改 magpie）。

    ✨ 前端字段仍叫 `ccr`（兼容既有渲染），但内容来自 magpie 网关 :3425：
    显示网关地址、模型数与「到 magpie web 面板配置」提示。绝不写网关配置。
    """
    base = _ccr_base()  # 已从 .env 指向 magpie :3425
    out = {"file": base, "router": {}, "fallback": {}, "read_only": True,
           "name": "magpie"}
    try:
        import urllib.request
        req = urllib.request.Request(base + "/v1/models",
                                     headers={"Authorization": "Bearer " + os.getenv("HUB_GATEWAY_TOKEN", "")})
        with urllib.request.urlopen(req, timeout=2) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        n = len(d.get("data") or [])
        out["router"] = {"网关地址": base, "可用模型": str(n)}
        out["note"] = ("magpie 尚未配置 provider（0 模型）。到 magpie web 面板（:3430）添加账号后即可用。"
                       if n == 0 else "")
    except Exception as e:
        out["note"] = f"读不到 magpie 网关（{base}）：{type(e).__name__}。确认 magpie.service 在跑。"
    return out


def _spec_or_raise(agent_id: str) -> dict:
    spec = SPECS.get(agent_id)
    if not spec:
        raise ModelCfgError(UNSUPPORTED.get(agent_id, f"{agent_id} 不在模型设置白名单内"), 400)
    return spec


def preview_clear(agent_id: str) -> dict:
    """「默认（网关路由）」的预览：**不写任何文件**，只撤销 hub 侧的注入。

    为什么清空不去改 agent 配置文件（2026-10-07 定）：我们无法知道该文件
    「原本」是什么值 —— hub 首次落笔时覆盖掉的就是用户原先的默认模型，而那个值
    只存在于时间戳备份里，不保证还在（可被清理）。凭猜测往用户配置里写一个"默认"
    是**制造**错误而非修复。故清空的语义严格限定为：「hub 不再注入 --model」。
    设置页必须把这句原样说出来，否则用户会以为"配置也被还原了"。"""
    spec = _spec_or_raise(agent_id)
    return {"agent_id": agent_id, "model": "", "mode": "clear",
            "write_mode": WRITE_MODE.get(agent_id, "argv"),
            "value_prefix": VALUE_PREFIX.get(agent_id, ""),
            "models": NATIVE_MODELS.get(agent_id, []),
            "hub_model_from": hub_model(agent_id), "hub_model_to": "",
            "argv": [], "files": [],
            "note": f"只撤销 hub 侧默认模型，不再向 {spec['name']} 注入 --model；"
                    f"该 agent 自己的配置文件保持现值不变（不猜测、不回写）。"}


def clear_model(agent_id: str) -> dict:
    """落笔版的清空：删 hub 持久化行。不碰任何配置文件，故无需备份。"""
    spec = _spec_or_raise(agent_id)
    was = hub_model(agent_id)
    clear_hub_model(agent_id)
    return {"agent_id": agent_id, "model": "", "mode": "clear", "applied": [],
            "hub_model_from": was, "hub_model_to": "", "argv": [], "at": _now(),
            "note": f"已撤销 hub 侧默认模型（原 {was or '（无）'}）；"
                    f"{spec['name']} 的配置文件未改动。"}


def preview(agent_id: str, model: str) -> dict:
    """写前预览：只算 diff，落零字节。

    `model == ""` ⇒ **清空语义**（对应设置页的「默认（网关路由）」），只撤 hub 侧注入，
    不动任何 agent 配置文件（理由见 clear_model）。"""
    if not (model or "").strip():
        return preview_clear(agent_id)
    model = validate_model(model)
    spec = SPECS.get(agent_id)
    if not spec:
        raise ModelCfgError(UNSUPPORTED.get(agent_id, f"{agent_id} 不在模型设置白名单内"), 400)
    try:
        writes = spec["write"](model)
    except ModelCfgError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ModelCfgError(f"生成变更失败：{e}", 500) from e
    files = []
    for p, _new, changes in writes:
        files.append({"file": str(p), "exists": p.exists(),
                      # v0.13.44：预览就把"能不能写"摆出来（09-27 报障：pi 的
                      # settings.json 被 chattr +i 设了不可变，保存一路走到 500，
                      # 用户只看到一句 4 秒就消失的 toast ⇒ 观感「保存不生效」）。
                      "writable": os.access(p, os.W_OK),
                      "backup": str(p) + ".bak-<时间戳>-hub-modelcfg-" + agent_id,
                      "changes": [c for c in changes if c.get("op") != "skip"]})
    return {"agent_id": agent_id, "model": model, "mode": "set",
            "hub_model_from": hub_model(agent_id), "hub_model_to": model,
            "write_mode": WRITE_MODE.get(agent_id, "argv"),
            "value_prefix": VALUE_PREFIX.get(agent_id, ""),
            "models": NATIVE_MODELS.get(agent_id, []),
            "argv": terminal_argv(agent_id, model), "files": files}


# ── 写代理（2026-11-27 波3 S2）：把「改 agent 模型」的写者收敛到 magpie ──
# 背景：hub 的 `apply_model()` 与 magpie 都在写同样 5 类配置文件
#     （hub: src/modelcfg.py:17-21；magpie: ~/.config/magpie/applied.json 里有 codex/pi/…）
# ⇒ codex 与 pi 存在**双写者**：谁后写谁生效，出问题两边日志都「成功」。
# 处置：`MODELCFG_WRITER=magpie` 时改由 `magpie <agent> <model>` 落笔，hub 只读回验证。
# 默认仍是 `hub`（生产行为不变），切换须显式改 .env 并重启。
MAGPIE_BIN = os.getenv("MAGPIE_BIN", "/vol1/magpie-bin/magpie")
#: magpie CLI 认得的 agent 键（`magpie ls` 的 id 列）。不在表里的仍走 hub 写手。
#: 2026-12-17（用户令：写者全收敛）：temp HOME 实测 magpie 可写全部 13 家；
#: 能安全代理（写后文件形态与 hub reader 对齐）的 9 家入表：
#:   claude/codex/pi/jcode/grok（原有）+ hermes/opencode/dsh/codebuddy（本轮消双写）
#: 仍留 hub 的 4 家：
#:   qoder（native 模型名，magpie 会写成 provider/model）；
#:   cursor（temp 实测 magpie cursor 拒绝 magpie/ 形式，rc=1）；
#:   omp（hub 侧 argv-only 不写文件，与 magpie 文件写不冲突；前缀见 VALUE_PREFIX）；
#:   kimi（ccr 别名块需 hub 补 models 段）。
MAGPIE_WRITABLE = {"claude", "codex", "pi", "jcode", "grok",
                   "hermes", "opencode", "dsh", "codebuddy"}


def writer_mode() -> str:
    return (os.getenv("MODELCFG_WRITER", "hub") or "hub").strip().lower()


def _magpie_cli_model(agent_id: str, model: str) -> str:
    """hub 落点值 → magpie CLI 认的模型参数。

    magpie 把 `magpie/<provider>/<model>` 视为「经 magpie 网关的模型」；
    裸 ID 会被当作 agent 自带 provider（temp HOME 实测：pi/hermes/dsh 会
    「disconnected from magpie」）。所以先剥 hub/历史包装前缀，再加 `magpie/`。
    上下文后缀（`[1m]`）不进 CLI 参数（magpie 自己按 agent 能力写回）。
    """
    bare = normalize_for_compare(model, agent_id)
    return "magpie/" + bare


def _model_matches_readback(agent_id: str, want: str, st: dict) -> bool:
    """回读判据：current 归一相等，或清单型落点（codebuddy）的 catalog_ids 含目标。"""
    got = str((st or {}).get("current") or "")
    if models_equal(got, want, agent_id):
        return True
    cat = (st or {}).get("catalog_ids")
    if cat is not None:
        want_n = normalize_for_compare(want, agent_id)
        return any(normalize_for_compare(x, agent_id) == want_n for x in (cat or []))
    return False


def _apply_via_magpie(agent_id: str, model: str) -> dict:
    """让 magpie 落笔，再用 hub 自己的读取器回读验证（**不信任何一方的自述**）。"""
    import subprocess
    spec = _spec_or_raise(agent_id)
    # T-23：magpie 私有路径先问死 ID 登记表（不打网络；清单闸在 apply_model 共用）。
    _bare_m = bare_model_id(agent_id, model)
    try:
        import modelgate as _modelgate
        _is_dead = _modelgate.is_known_dead(_bare_m)
    except Exception:  # noqa: BLE001
        _is_dead = False
    if _is_dead:
        raise ModelCfgError(
            f"模型 {_bare_m} 已登记下线（modelgate 死 ID 登记表），拒绝经 magpie 写入；"
            f"请从下拉里重新选一个在册模型", 409)
    before = ""
    try:
        st_before = spec["read"]() or {}
        before = str(st_before.get("current") or "")
    except Exception:  # noqa: BLE001
        st_before = {}
        pass
    arg_model = _magpie_cli_model(agent_id, model)
    try:
        cp = subprocess.run([MAGPIE_BIN, agent_id, arg_model], capture_output=True,
                            text=True, timeout=float(os.getenv("MAGPIE_APPLY_TIMEOUT", "25")))
    except (OSError, subprocess.SubprocessError) as e:
        raise ModelCfgError("magpie 写入调用失败：%s: %s" % (type(e).__name__, e), 500)
    if cp.returncode != 0:
        raise ModelCfgError("magpie 拒绝写入（rc=%d）：%s" % (
            cp.returncode, (cp.stderr or cp.stdout or "").strip()[:300]), 502)
    # 回读验证：文件里读到的必须等价于刚设的值（容忍 [1m] 后缀 / magpie 前缀 /
    # 清单型落点）；不信 magpie 自述。
    st_after = {}
    try:
        st_after = spec["read"]() or {}
    except Exception:  # noqa: BLE001
        st_after = {}
    got = str(st_after.get("current") or "")
    ok = _model_matches_readback(agent_id, model, st_after)
    if not ok:
        raise ModelCfgError(
            "magpie 返回成功但文件里读不到 %s（读到 %s）⇒ 判失败，未记入 hub"
            % (model, got or "空"), 502)
    # 记 hub 侧账（agent_models / model_writes）。**失败不许反过来报「设置失败」**：
    # 文件已经被 magpie 改了，此时报错会让用户以为没生效、再点一次。
    # 记账失败单独带出，由前端决定要不要提示。
    book_err = ""
    try:
        set_hub_model(agent_id, model)
        _record_write(agent_id, before, [{"file": "magpie:%s" % agent_id, "backup": "",
                                          "changes": [{"op": "set", "to": model}]}])
    except Exception as e:  # noqa: BLE001
        book_err = "%s: %s" % (type(e).__name__, e)
    # 2026-11-27 实测差异（S5 取证）：magpie 的写面**小于** hub 的写面。
    # 例：jcode 的 `[provider].default_model` 与 `[providers.ccr].default_model` 是两个键，
    # `magpie jcode <model>` 只改前者，后者保持陈旧 —— 一旦 jcode 走 ccr provider 块，
    # 拿到的就是旧模型。hub 原写手两个键都改（`src/modelcfg.py:18`）。
    # 结论：magpie 写手**不完整**，因此（a）默认仍是 hub；（b）走 magpie 时把差异说出去。
    surface = ""
    patched = []
    if agent_id == "jcode":
        # B1（2026-11-29 用户裁定）：magpie 是唯一写者；jcode 的第二个字段是
        # **白名单例外** —— magpie 只改 [provider]，hub 只补 [providers.ccr]。
        # 只改这一处，不重写 [provider]（避免两个写者互相覆盖）。
        try:
            import modelcfg_writers as _w
            from pathlib import Path as _P
            fp = _P.home() / ".jcode" / "config.toml"
            text = _w._read_text(fp)
            new_text, change = _w._set_kv(text, "default_model", model,
                                          section="providers.ccr")
            if change.get("to") != change.get("from"):
                bkp = fp.with_name(fp.name + ".bak-" + time.strftime("%Y%m%d_%H%M%S")
                                   + "-jcode2")
                bkp.write_text(fp.read_text(encoding="utf-8"), encoding="utf-8")
                fp.write_text(new_text, encoding="utf-8")
                patched.append(str(fp))
                surface = ("jcode 第二字段 [providers.ccr] 由 hub 补写（magpie 只改 "
                           "[provider]）；已回读验证")
        except Exception as e:  # noqa: BLE001 — 补写失败要报，但不能抹掉 magpie 已改的事实
            surface = ("jcode 第二字段补写失败：%s: %s；[provider] 已是新值，"
                       "[providers.ccr] 可能陈旧" % (type(e).__name__, e))
    return {"agent_id": agent_id, "model": model, "mode": "set", "writer": "magpie",
            "verified": True, "before": before, "bookkeeping_error": book_err,
            "surface_warning": surface,
            "applied": ([{"file": "magpie:%s" % agent_id,
                          "changes": [{"op": "set", "to": model}]}]
                        + [{"file": x, "changes": [{"op": "set", "to": model}]}
                           for x in patched]),
            "write_mode": WRITE_MODE.get(agent_id, "argv"),
            "argv": terminal_argv(agent_id, model), "at": _now()}


def _verify_hub_readback(agent_id: str, model: str, spec: dict, writes) -> None:
    """hub 写后回读（T-06）：逐目标文件读回须包含期望 model 片段，不一致抛 ModelCfgError。

    判据复用 _apply_via_magpie 的回读逻辑（不新发明）：
      ① 文件文本子串包含 model（bare id 形状兜底：含 bare 或 model 含 got）；
      ② spec.read() 的 current 与 model 满足 got==model 或 got.endswith(model) 或 model.endswith(got)。
    pi/codebuddy 的 models.json 是清单型：写入≠默认落点，① 子串仍成立（清单含新 id）。
    grok 的写面是 [model.ccr-hub].model=model，read() current 同为该 id ⇒ ② 成立。
    skip-only 的写条目（to==期望值）仍须子串在盘上，与改动与否无关。
    """
    write_paths = {str(p) for p, _n, _c in writes}
    fails = []
    got_by_file = {}
    for p, _new, _c in writes:
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            fails.append("%s: 读不回" % p)
            continue
        if model in text:
            continue
        try:
            bare = bare_model_id(agent_id, model)
        except Exception:  # noqa: BLE001
            bare = ""
        if bare and bare in text:
            continue
        fails.append("%s: 文本不含 %s" % (p, model))
    try:
        got = str((spec["read"]() or {}).get("current") or "")
    except Exception:  # noqa: BLE001
        got = ""
    # 清单型 read：current 是第一条 ≠ 默认值，用 catalog_ids 兜（与 drift_report 同口径）
    try:
        st = spec["read"]() or {}
    except Exception:  # noqa: BLE001
        st = {}
    catalog_ids_read = st.get("catalog_ids")
    got_core = got.split("#")[0].strip() if got else ""
    read_ok = (models_equal(got, model, agent_id)
               or models_equal(got_core, model, agent_id)
               or (got and (got.endswith(model) or model.endswith(got)))
               or (got_core and got_core.endswith(model)))
    if catalog_ids_read is not None:
        want_n = normalize_for_compare(model, agent_id)
        if any(normalize_for_compare(x, agent_id) == want_n
               for x in (catalog_ids_read or [])):
            read_ok = True
    if write_paths and not read_ok:
        fails.append("%s: 回读 current=%s ≠ 期望 %s" % (agent_id, got or "空", model))
    if fails:
        raise ModelCfgError(
            "hub 写入后回读不一致（未记成功账）：%s" % "; ".join(fails), 502)


def _assert_model_in_catalog(agent_id: str, model: str) -> None:
    """T-23 共用清单闸：ccr 模式且清单取到时不在册 ⇒ ModelCfgError 409。

    hub 与 magpie 两条写手共用同一判据与现行错误口径（不自造错误类）。
    清单取不到（checked=False）⇒ 放行并记 warning（维持现口径：取不到 ≠ 没有）。
    """
    if WRITE_MODE.get(agent_id) != "ccr":
        return
    bare = bare_model_id(agent_id, model)
    cat = catalog_ids(force=True)
    if not cat.get("checked"):
        log.warning("[modelgate] 网关清单取不到（%s），模型 %s 未经清单闸校验即放行（fail-open）",
                    cat.get("error") or "unknown", bare)
        return
    if bare not in (cat.get("ids") or set()):
        raise ModelCfgError(
            f"模型 {bare} 不在 CCR 当前清单（{cat.get('size', 0)} 条）中，写下去只会让 agent "
            f"报 unknown model。请从下拉里重新选一个在册模型；"
            f"若刚在网关侧新增，等 {int(CATALOG_TTL_S)}s 后再试", 409)


def apply_model(agent_id: str, model: str) -> dict:
    """落笔：先备份 → 再写 → 再存 Hub 侧。任一步失败即抛错（不半写）。"""
    if not (model or "").strip():
        return clear_model(agent_id)
    model = validate_model(model)
    # 2026-11-27（S2）：写者收敛。只有显式 MODELCFG_WRITER=magpie 且该 agent 在
    # magpie 的写名单里才走代理；否则逐字走原路径（默认值，生产不变）。
    if writer_mode() == "magpie" and agent_id in MAGPIE_WRITABLE:
        _assert_model_in_catalog(agent_id, model)
        return _apply_via_magpie(agent_id, model)
    spec = _spec_or_raise(agent_id)
    # ⚠ 顺序要紧：**先让写手做它自己的形状校验，再问清单**。
    # 反过来的话，opencode 的「缺 provider 前缀」会被清单闸门抢先报成 409
    # （它自己的 400 更精确，且带"正确形状长什么样"）。写手是纯函数，不落盘。
    writes = spec["write"](model)
    # 2026-10-27：写入前再问一句「这个 ID 现在还活着吗」。
    # 只拦**明确不在册**的情况；网关取不到清单时放行（不能把"取不到"当成"没有"）。
    # 这条挡的是最常见的"设置好了没用"：存进去的是早已下线的模型 ID，终端照旧注入，
    # agent 报 unknown model —— 而设置页显示"已生效"。
    _assert_model_in_catalog(agent_id, model)
    for p, _new, _c in writes:
        if not p.exists():
            raise ModelCfgError(f"配置文件不存在，拒绝新建：{p}", 404)
        # v0.13.44 预检：先问"能不能写"再落备份。顺序反过来的话（09-27 pi 事故面）
        # 会在不可写的文件旁留下一堆备份、再抛 500，用户既没改成也多出一堆垃圾。
        if not os.access(p, os.W_OK):
            raise ModelCfgError(
                f"配置文件不可写：{p}（常见原因是被设了不可变属性或只读挂载；"
                f"`lsattr {p}` 若见 i 标记，需 `chattr -i {p}` 后才能保存）", 409)
    # T-06：hub 写路径跨进程互斥（旁路 flock）。锁在算 diff 之后、备份之前拿，
    # 覆盖「备份→写→回读」全程；回读不过不记账（set_hub_model/_record_write 在回读后）。
    # ⚠ 多文件按排序序抢锁（防跨 agent 写同一文件时死锁）；进程退出 flock 自动释放。
    # magpie 路径（上方 _apply_via_magpie）不加 hub 锁：它在外部进程改同一文件，靠回读+漂移告警对冲。
    lock_fds = []
    try:
        for p in sorted({p for p, _n, _c in writes}, key=str):
            lock_fds.append(_acquire_hub_lock(p))
        backups = [_backup(p, agent_id) for p, _n, _c in writes]
        hub_from = hub_model(agent_id)
        applied = []
        try:
            for (p, new, changes), bak in zip(writes, backups):
                _atomic_write(p, new)
                applied.append({"file": str(p), "backup": bak,
                                "changes": [c for c in changes if c.get("op") != "skip"]})
        except OSError as e:  # noqa: BLE001
            for (p, _n, _c), bak in zip(writes, backups):
                try:
                    shutil.copy2(bak, p)
                except OSError:
                    pass
            raise ModelCfgError(f"写入失败已回滚：{e}", 500) from e
        _verify_hub_readback(agent_id, model, spec, writes)
        # 回读通过才记账：此前 set_hub_model/_record_write 紧跟写盘，写坏了也记成功账。
        set_hub_model(agent_id, model)
        _record_write(agent_id, hub_from, applied)
    finally:
        for fd in reversed(lock_fds):
            _release_hub_lock(fd)
    return {"agent_id": agent_id, "model": model, "mode": "set", "applied": applied,
            "write_mode": WRITE_MODE.get(agent_id, "argv"),
            "argv": terminal_argv(agent_id, model), "at": _now()}


# ── 撤销上一次写入（v0.13.181，借 magpie 的 disconnect 语义）──────────
# magpie 的卖点之一是「断开时把文件逐字节还回接入前的样子」。本机原来只有
# 「时间戳备份」——回滚要人自己去一目录里挑 .bak、判断哪份对、再手工 cp，
# 那一步在手机上根本做不了。这里把「刚写的那次」记账，一次点击还回去。
def _ensure_writes_table() -> None:
    db.execute("CREATE TABLE IF NOT EXISTS model_writes ("
               "agent_id TEXT PRIMARY KEY, at TEXT NOT NULL, "
               "hub_from TEXT NOT NULL, files TEXT NOT NULL)")


def _record_write(agent_id: str, hub_from: str, applied: List[dict]) -> None:
    """记下这次落笔的文件与备份路径（每个 agent 只留最近一次）。

    记账失败**不许**把已经成功的写入变成失败：写盘已经发生，报错只会让用户重试，
    而重试会再写一遍。故整段包 try。
    """
    try:
        _ensure_writes_table()
        db.execute("INSERT INTO model_writes(agent_id, at, hub_from, files) VALUES(?,?,?,?) "
                   "ON CONFLICT(agent_id) DO UPDATE SET at=excluded.at, "
                   "hub_from=excluded.hub_from, files=excluded.files",
                   (agent_id, _now(), hub_from or "",
                    json.dumps([{"file": a["file"], "backup": a["backup"]} for a in applied],
                               ensure_ascii=False)))
    except Exception:  # noqa: BLE001
        pass


def last_write(agent_id: str) -> Optional[dict]:
    try:
        _ensure_writes_table()
        rows = db.query("SELECT agent_id, at, hub_from, files FROM model_writes WHERE agent_id=?",
                        (agent_id,))
    except Exception:  # noqa: BLE001 —— 表没建好只影响撤销按钮
        return None
    return rows[0] if rows else None


def _undo_source(p: Path, backup: str) -> Path:
    """校验备份路径可安全用作还原源（防越界 + 防张冠李戴）。"""
    b = Path(backup)
    home = _home().resolve()
    try:
        rp = b.resolve()
    except OSError:
        raise ModelCfgError(f"备份路径不可解析：{backup}", 409) from None
    if home not in rp.parents:
        raise ModelCfgError(f"拒绝还原到 HOME 之外：{backup}", 409)
    if not rp.name.startswith(p.name + ".bak-"):
        raise ModelCfgError(f"备份文件名与目标不匹配：{rp.name} 不属于 {p.name}", 409)
    if not rp.exists():
        raise ModelCfgError(f"备份已不存在：{backup}（可能被清理）", 404)
    return rp


def undo_model(agent_id: str) -> dict:
    """把该 agent **最近一次** apply_model 的落点逐字节还原。

    三条边界：
      ① 只撤销 hub 自己记过账的那一次（文件与备份路径都取自 DB，不接收客户端传路径）；
      ② 撤销本身也是写入 ⇒ 先给对方现状做时间戳备份，撤错了还能再撤回去；
      ③ 清空（clear_model）不落盘，故不记账、也无从撤销 —— 由前端文案说明。
    """
    _spec_or_raise(agent_id)
    rec = last_write(agent_id)
    if not rec:
        raise ModelCfgError(f"{agent_id} 没有可撤销的写入记录"
                            f"（只记录经本页落过盘的成功写入）", 404)
    files = json.loads(rec.get("files") or "[]")
    if not files:
        raise ModelCfgError(f"{agent_id} 上次保存没有改动任何配置文件，无需撤销", 404)
    restored = []
    for f in files:
        p = Path(f["file"])
        src = _undo_source(p, f["backup"])
        if not p.exists():
            raise ModelCfgError(f"配置文件已不存在：{p}（撤销会新建它，需人工确认）", 409)
        _backup(p, f"undo-{agent_id}")      # 军规：撤销前也备份
        _atomic_write(p, src.read_text(encoding="utf-8"))
        restored.append({"file": str(p), "from_backup": str(src)})
    if rec.get("hub_from"):
        set_hub_model(agent_id, rec["hub_from"])
    else:
        clear_hub_model(agent_id)
    db.execute("DELETE FROM model_writes WHERE agent_id=?", (agent_id,))
    return {"agent_id": agent_id, "mode": "undo", "restored": restored,
            "hub_model_to": rec.get("hub_from") or "", "at": _now(),
            "note": "已按上次保存前的备份逐字节还原；清空操作不落盘，不在撤销范围。"}


# ── HTTP 层 ────────────────────────────────────────────────────────
# 2026-11-07 C 档：写端点一律由 writeauth.write_gate 的登录闸门保护，
# 不再自带 HUB_PASSCODE 校验、也不再登记 EXEMPT_PREFIXES 豁免。
from fastapi import APIRouter, HTTPException  # noqa: E402
from pydantic import BaseModel  # noqa: E402

router = APIRouter(tags=["modelcfg"])


class ApplyIn(BaseModel):
    agent_id: str
    model: str





def _guard(e: ModelCfgError) -> HTTPException:
    return HTTPException(e.status, e.args[0])


@router.get("/api/settings/models")
async def settings_models():
    """设置→模型子菜单的首屏数据：各 agent 现值 + CCR Router 只读视图 + 漂移体检。

    v0.13.164：每个 agent 多带 `effective`（三通道生效判定 + 风险），顶层多带 `catalog`
    （清单是否取到、多少条）。页面据此渲染「设置好了到底有没有效」，而不是只报"已保存"。
    """
    cat = catalog_ids()
    return {"agents": list_agents(), "ccr": ccr_router_view(), "drift": drift_report(),
            "catalog": {"checked": cat["checked"], "size": cat["size"],
                        "error": cat["error"]}}


@router.get("/api/settings/model/verify")
async def settings_model_verify(agent_id: str):
    """「验证生效」（静态）：逐条判据自证，只读、不产生任何调用。

    真实调用见 `POST /api/settings/model/verify-live`（另立 POST 端点，避免参数进 URL）。"""
    try:
        return verify_model(agent_id, live=False)
    except ModelCfgError as e:
        raise _guard(e) from e


class VerifyLiveIn(BaseModel):
    agent_id: str


class UndoIn(BaseModel):
    agent_id: str


@router.post("/api/settings/model/verify-live")
async def settings_model_verify_live(body: VerifyLiveIn):
    """「真实调用验证」：用当前模型真打一次 CCR（max_tokens=1），会计费（付费模型按量）。"""
    try:
        return verify_model(body.agent_id, live=True)
    except ModelCfgError as e:
        raise _guard(e) from e


@router.get("/api/settings/model/preview")
async def settings_model_preview(agent_id: str, model: str = ""):
    """`model` 允许为空（= 设置页的「默认（网关路由）」，清空语义，见 preview_clear）。

    2026-10-07 修：原先 `model: str` 是必填且空值会在 validate_model 里抛 400，
    而前端"保存自己补预览"那条路在拿不到 SET_DIFF 时**静默 return** ⇒
    用户选「默认」再点保存，看日志连一条请求都没有，表现就是"点了没反应"。"""
    try:
        return preview(agent_id, model)
    except ModelCfgError as e:
        raise _guard(e) from e


@router.post("/api/settings/model/apply")
async def settings_model_apply(body: ApplyIn):
    try:
        out = apply_model(body.agent_id, body.model)
    except ModelCfgError as e:
        raise _guard(e) from e
    act = "清空默认模型" if out.get("mode") == "clear" else f"设为 {body.model}"
    log.info(f"[settings] 模型设置落笔：{body.agent_id} → {act}")
    return out


@router.post("/api/settings/model/undo")
async def settings_model_undo(body: UndoIn):
    """撤销上一次保存（v0.13.181）：把配置文件还原到那次保存前的字节。

    它同样是写盘动作，且写的是 agent 自己的配置文件。
    """
    try:
        out = undo_model(body.agent_id)
    except ModelCfgError as e:
        raise _guard(e) from e
    log.info(f"[settings] 撤销模型写入：{body.agent_id} → "
             f"{len(out['restored'])} 个文件已还原")
    return out
