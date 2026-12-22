"""网关清单逐模型 1-token 真调用（model canary）—— `/health` 的 `model_canary` 情报源。

## 为什么要有它（2026-12-22 用户令）

`gwprobe` 只断言「模型 ID 仍在 `/v1/models` 清单里」，证不出「这个 ID 真能出话」：
2026-11-02 `alibaba/decision-model-preview` 在册但每次 400（见 modelgate 模块头 F6），
`/health` 全绿而功能层已死。清单当前 88 个模型（2026-12-22 实测），逐个打一发
`max_tokens=1` 的 `/v1/chat/completions`，成本 = 88 × 几个 token / 天（几毛钱级），
把「在册但不可调用」从「等用户撞上」提前到「当天可见」。

## 口径

- 与 gwprobe 同族：**纯读缓存、零阻塞**。`/health` 只读最近一次巡检结果；冷缓存
  `state=unknown` 并排队一次后台巡检，绝不现场发 88 个请求。
- TTL 24h（`HUB_MODEL_CANARY_TTL_S`），过期 stale-while-revalidate（先回旧值）。
- 单飞：同一时刻最多一个巡检线程（`_INFLIGHT` 里还活着就不再起）。
- 只兑情报、**不改 status**：模型调不通 ≠ hub 坏了（同 `code_stale` / `memory_backend`）。
- 免费池（`:free` / `/free`）照样打，但失败单列 `free_fail_count`，**verdict 不看免费池**：
  免费池每天 12:00 轮换（军规第 4 条），拿它判死只会天天红。
- 「不是 chat 模型」不算死：2026-12-22 实测 `openrouter/google/lyria-4` 回
  `400 ... requires "modalities" to include "audio"`，这类响应归 `soft_fail_count`
  （探过、但不是聊天通道），不进 `fails` 的判死口径。
- 并发 4（`HUB_MODEL_CANARY_CONC`）、单模型超时 10s（`HUB_MODEL_CANARY_TIMEOUT_S`）、
  规模封顶 `HUB_MODEL_CANARY_MAX`；`HUB_MODEL_CANARY=0` 可整条关。
- 凭据只进请求头；输出只给 `key_present` / `key_len`，端点只给 `scheme://host:port`。
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import gwprobe  # is_free / endpoint 口径的单一真源；本模块不反写它

TTL_S = float(os.getenv("HUB_MODEL_CANARY_TTL_S", "86400"))
TIMEOUT_S = float(os.getenv("HUB_MODEL_CANARY_TIMEOUT_S", "10"))
MAX_MODELS = int(os.getenv("HUB_MODEL_CANARY_MAX", "200"))
CONC = max(1, int(os.getenv("HUB_MODEL_CANARY_CONC", "4")))
MAX_FAILS = 20           # /health 的失败明细上限（88 条错误不能全塞进去）
PROBE_TEXT = "1"         # 单字符：输入侧最小，输出 1 token
NET_STOP = 5             # 连续这么多次「连不上且一次没成功」⇒ 判网关不可达，提前停

_CFG: Dict[str, Any] = {"base": "", "key": ""}
_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None, "runs": 0}
_LOCK = threading.Lock()
_INFLIGHT: List[threading.Thread] = []


def enabled() -> bool:
    return os.getenv("HUB_MODEL_CANARY", "1").strip().lower() not in ("0", "off", "false", "no")


def configure(base: str = "", key: str = "") -> None:
    """启动时注入真值（main.py 从 config 取），本模块不 import 任何项目内模块 ⇒ L0 可直读。"""
    with _LOCK:
        _CFG["base"] = (base or "").rstrip("/")
        _CFG["key"] = key or ""


def chat_url(base: Optional[str] = None) -> Optional[str]:
    """base 归一成 `.../v1/chat/completions`（三种写法都认，同 gwprobe.models_url 口径）。"""
    b = (base if base is not None else _CFG["base"]) or ""
    b = b.rstrip("/")
    if not b:
        return None
    if b.endswith("/chat/completions"):
        return b
    if b.endswith("/v1"):
        return b + "/chat/completions"
    return b + "/v1/chat/completions"


def endpoint_label(base: str = "") -> str:
    """只回 `scheme://host:port` —— path/query 一律不带（防止凭据形态的串漏进 /health）。"""
    b = base or _CFG["base"] or ""
    if not b:
        return ""
    try:
        p = urlsplit(b)
        return "%s://%s" % (p.scheme, p.netloc) if p.netloc else b
    except Exception:  # noqa: BLE001
        return ""


def _reason(code: int, raw: bytes) -> str:
    """把错误体压成一行（≤120 字）：优先取 `error.message`，取不到就原文前 120 字。"""
    txt = (raw or b"").decode("utf-8", "replace")
    try:
        j = json.loads(txt) or {}
        err = j.get("error") if isinstance(j, dict) else None
        if isinstance(err, dict):
            txt = str(err.get("message") or err.get("code") or err)
        elif err:
            txt = str(err)
    except Exception:  # noqa: BLE001 —— 非 JSON 错误体按原文截断
        pass
    return ("http_%d %s" % (code, " ".join(txt.split()))).strip()[:120]


def _soft(why: str) -> bool:
    """「探过，但不是聊天通道」的响应 —— 不计入判死。

    2026-12-22 实测：`openrouter/google/lyria-4` 回 `requires "modalities" to include
    "audio"`（音乐模型），把这类算成 dead 会让 canary 每天都红。
    """
    w = (why or "").lower()
    return any(k in w for k in ("modalities", "max_tokens", "not support", "unsupported",
                                "not a chat", "embedding"))


def _post_one(model: str) -> Dict[str, Any]:
    """真网络调用（单模型）。**模块级函数**，L0 测试直接替换它 ⇒ 零网络取证。"""
    url = chat_url()
    if not url:
        return {"ok": False, "http": None, "ms": None, "error": "no_base_url"}
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": PROBE_TEXT}],
        "max_tokens": 1,
        "stream": False,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if _CFG["key"]:
        headers["Authorization"] = "Bearer " + _CFG["key"]
    t0 = time.monotonic()
    try:
        req = Request(url, data=body, headers=headers, method="POST")
        with urlopen(req, timeout=TIMEOUT_S) as r:  # noqa: S310 —— 只打配置里的内网网关
            code = int(r.getcode() or 0)
            raw = r.read(2048)
        ms = round((time.monotonic() - t0) * 1000, 1)
        if code == 200:
            return {"ok": True, "http": code, "ms": ms, "error": ""}
        return {"ok": False, "http": code, "ms": ms, "error": _reason(code, raw)}
    except HTTPError as e:  # 4xx/5xx 会抛，不是连接失败
        ms = round((time.monotonic() - t0) * 1000, 1)
        try:
            raw = e.read(2048)
        except Exception:  # noqa: BLE001
            raw = b""
        return {"ok": False, "http": int(e.code or 0), "ms": ms,
                "error": _reason(int(e.code or 0), raw)}
    except (URLError, TimeoutError, OSError) as e:
        ms = round((time.monotonic() - t0) * 1000, 1)
        return {"ok": False, "http": None, "ms": ms,
                "error": "%s: %s" % (type(e).__name__, str(e)[:80])}
    except Exception as e:  # noqa: BLE001 —— 单个模型炸不许中断整轮
        ms = round((time.monotonic() - t0) * 1000, 1)
        return {"ok": False, "http": None, "ms": ms,
                "error": "%s: %s" % (type(e).__name__, str(e)[:80])}


def _empty_result() -> Dict[str, Any]:
    return {
        "state": "unknown", "error": "", "checked_at": None,
        "models_total": 0, "ok_count": 0, "fail_count": 0,
        "free_total": 0, "free_fail_count": 0, "paid_fail_count": 0,
        "soft_fail_count": 0, "rate_limited_count": 0,
        "fails": {}, "slowest_ms": None, "elapsed_ms": None,
        "endpoint": endpoint_label(),
        "key_present": bool(_CFG["key"]), "key_len": len(_CFG["key"]),
    }


def _run_once(models: List[str]) -> Dict[str, Any]:
    """同步跑一轮全部模型（后台线程里调）。返回聚合结果，异常在内部消化成 error 态。"""
    out = _empty_result()
    out["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    ids = [str(m) for m in (models or []) if m][:MAX_MODELS]
    out["models_total"] = len(ids)
    if not chat_url():
        out.update({"state": "error", "error": "no_base_url"})
        return out
    if not ids:
        out.update({"state": "unknown", "error": "catalog_empty"})
        return out

    t0 = time.monotonic()
    results: Dict[str, Dict[str, Any]] = {}
    lock = threading.Lock()
    net_errors = [0]
    stop = threading.Event()

    def _one(m: str) -> None:
        if stop.is_set():
            return
        r = _post_one(m)
        with lock:
            results[m] = r
            if not r.get("ok") and not r.get("http"):
                net_errors[0] += 1
                if net_errors[0] >= NET_STOP and not any(x.get("ok") for x in results.values()):
                    stop.set()      # 网关整体不可达，别再烧剩下的模型

    with ThreadPoolExecutor(max_workers=CONC) as ex:
        list(ex.map(_one, ids))

    ok_count = 0
    fails: Dict[str, str] = {}
    free_fail = paid_fail = soft_fail = rate_limited = 0
    slowest = 0.0
    for m in ids:
        r = results.get(m) or {}
        slowest = max(slowest, float(r.get("ms") or 0.0))
        if r.get("ok"):
            ok_count += 1
            continue
        why = str(r.get("error") or "unknown")
        # 429 / rate limit 是外部条件（同 vitals 的 rate_limited/flaky），不判死：
        # 2026-12-22 实测 lyria 三个模型回 `free-models-per-min` 限流，曾被算成 paid_fail
        # 而把告警 reason 的前三条全带成音乐模型 —— 噪声盖住了 raccoon 积分、dumate 403 这类真故障。
        if r.get("http") == 429 or "rate limit" in why.lower():
            rate_limited += 1
        elif gwprobe.is_free(m):
            free_fail += 1
        elif _soft(why):
            soft_fail += 1
        else:
            paid_fail += 1
            if len(fails) < MAX_FAILS:
                fails[m] = why[:120]

    if ok_count == 0 and net_errors[0] >= NET_STOP:
        state, err = "error", "gateway_unreachable"
    elif paid_fail or ok_count == 0:
        state, err = "degraded", ""
    else:
        state, err = "ok", ""
    out.update({
        "state": state, "error": err,
        "ok_count": ok_count, "fail_count": len(ids) - ok_count,
        "free_total": sum(1 for m in ids if gwprobe.is_free(m)),
        "free_fail_count": free_fail, "paid_fail_count": paid_fail,
        "soft_fail_count": soft_fail, "rate_limited_count": rate_limited,
        "fails": fails,
        "slowest_ms": round(slowest, 1),
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    })
    return out


def _commit(d: Dict[str, Any]) -> None:
    with _LOCK:
        _CACHE["data"] = d
        _CACHE["ts"] = time.monotonic()
        _CACHE["runs"] += 1


def _schedule(models: List[str]) -> bool:
    """后台起一轮巡检；已有在飞的就不再起（单飞）。返回是否真的起了新线程。"""
    with _LOCK:
        for t in _INFLIGHT:
            if t.is_alive():
                return False
        _INFLIGHT.clear()
    snapshot = list(models or [])

    def run() -> None:
        try:
            _commit(_run_once(snapshot))
        except Exception as e:  # noqa: BLE001 —— 线程里抛出会静默杀掉刷新能力
            d = _empty_result()
            d.update({"state": "error", "error": "%s: %s" % (type(e).__name__, str(e)[:120])})
            _commit(d)

    t = threading.Thread(target=run, name="modelcanary", daemon=True)
    with _LOCK:
        _INFLIGHT.append(t)
    t.start()
    return True


def status(catalog: Optional[List[str]] = None) -> Dict[str, Any]:
    """/health 专用：**只读缓存**，永不阻塞。

    `catalog` 传 gwprobe 已取到的模型清单（8x 个，后台线程取的），免得 /health 再发一次网络；
    不传时懒导入 gwprobe.status() 兜底（它也是纯读缓存）。
    """
    if not enabled():
        d = _empty_result()
        d.update({"state": "disabled", "enabled": False, "ttl_s": TTL_S, "runs": 0,
                  "age_s": None, "stale": True, "probing": False,
                  "error": "disabled by HUB_MODEL_CANARY"})
        return d
    if catalog is None:
        try:
            catalog = list(gwprobe.status().get("models") or [])
        except Exception:  # noqa: BLE001 —— 兜底取清单失败不许把 /health 打挂
            catalog = []
    with _LOCK:
        d, ts, runs = _CACHE["data"], _CACHE["ts"], _CACHE["runs"]
        probing = any(t.is_alive() for t in _INFLIGHT)
    age = round(time.monotonic() - ts, 1) if ts else None
    base = {"enabled": True, "ttl_s": TTL_S, "runs": runs, "probing": probing,
            "endpoint": endpoint_label(), "key_present": bool(_CFG["key"]),
            "key_len": len(_CFG["key"])}
    if d is None:
        if catalog:
            _schedule(catalog)
        return {**base, "state": "unknown", "stale": True, "age_s": None,
                "checked_at": None, "models_total": len(catalog or []),
                "ok_count": 0, "fail_count": 0, "free_total": 0,
                "free_fail_count": 0, "paid_fail_count": 0, "soft_fail_count": 0,
                "fails": {}, "slowest_ms": None, "elapsed_ms": None,
                "error": "" if catalog else "catalog_empty"}
    stale = bool(age is not None and age > TTL_S)
    if stale and catalog:
        _schedule(catalog)          # 先回旧值，刷新在后台
    out = dict(d)
    out.update(base)
    out["age_s"] = age
    out["stale"] = stale
    out["probing"] = probing or bool(stale and catalog)
    return out


def probe_now(models: List[str]) -> Dict[str, Any]:
    """同步跑一轮并落缓存。给 L2 live 闸门 / 手工验证 / 测试用；**/health 绝不调它**。"""
    d = _run_once(models)
    _commit(d)
    return d


def reset_cache_for_test() -> None:
    with _LOCK:
        _CACHE["ts"] = 0.0
        _CACHE["data"] = None
        _CACHE["runs"] = 0
        _INFLIGHT.clear()