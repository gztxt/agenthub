#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Per-task magpie gateway key（成本精确归因，2026-12-17）。

## 为什么

同一模型被多个 agent/任务并发时，`cost_backfill` 只能按「时间窗 + 模型 + agent」
近似匹配；账本里区分不了是哪个 run。magpie 的 `gateway-key issue --ttl` 能给每次
派发一枚**短命** key，账本 `caller_key_name` 就会写成这枚 key 的名字 ⇒ 回填可唯一
收敛（`exact`），且 key 到期自动失效，无需清理。

## 开关与边界（用户令）

- **默认关闭**：`COST_EXACT_KEYS=0`；打开才在派发时签发。
- **只对实测支持环境变量鉴权的 CLI 开启**（2026-12-17 逐家实机验证，caller 列命中
  `hub-cost-probe`）：
  * `claude-code`：`ANTHROPIC_API_KEY`（settings 的 `ANTHROPIC_AUTH_TOKEN` 不再压过它）；
  * `codex`：`MAGPIE_RUN_KEY` + `-c model_providers.magpie.env_key="MAGPIE_RUN_KEY"`；
  * `dsh`：`MAGPIE_GATEWAY_KEY`（dsh settings.yaml `apiKeyEnv`）。
  * **不含 pi**：`--api-key` 可用但环境变量不被采纳（会把密钥放进 argv，违背本轮约束）；
  * 不含 omp/codebuddy/grok/hermes/cursor：鉴权来自静态配置，进程环境改不动。
- key 只经环境变量交给子进程（codex 的 argv 只带**变量名**），不出现在 argv/日志/响应。
- 签发失败 **不阻断派发**：返回 None，按旧近似口径继续；原因写日志。

## 名字与 TTL

`hub-<tag>`（tag=`task-<trace>-<task>`，只留 `[A-Za-z0-9._-]`，截断 48）。同一 tag
在进程内缓存复用（重试不重发）；剩余寿命 < 10 分钟则重签。TTL 默认 `6h`
（`COST_KEY_TTL`），覆盖最长任务墙钟（2h）并留重试余量。
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from typing import Any, Dict, Optional, Tuple

log = logging.getLogger("cost_keys")

#: 默认关闭；truthy 才启用（1/true/yes/on）
_ON_VALUES = ("1", "true", "yes", "on")

#: 只列**实机验证过**环境变量能改鉴权的 CLI。
SUPPORTED: Dict[str, Dict[str, Any]] = {
    "claude-code": {"env": ("ANTHROPIC_API_KEY",)},
    "codex": {"env": ("MAGPIE_RUN_KEY",),
              "argv": ("-c", 'model_providers.magpie.env_key="MAGPIE_RUN_KEY"')},
    "dsh": {"env": ("MAGPIE_GATEWAY_KEY",)},
}

_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def enabled() -> bool:
    return (os.getenv("COST_EXACT_KEYS", "0") or "0").strip().lower() in _ON_VALUES


def _ttl() -> str:
    return (os.getenv("COST_KEY_TTL", "6h") or "6h").strip()


def key_name(tag: str) -> str:
    """tag → gateway key 名（稳定、可检索、不含敏感信息）。"""
    raw = _NAME_RE.sub("-", str(tag or "")).strip("-") or "task"
    return ("hub-" + raw)[:48]


def _magpie_bin() -> str:
    return os.getenv("MAGPIE_BIN", "/vol1/magpie-bin/magpie")


def _issue(name: str) -> Tuple[Optional[dict], str]:
    """`magpie gateway-key issue --ttl … --name … --json`；返回 (dict, reason)。"""
    cmd = [_magpie_bin(), "gateway-key", "issue", "--ttl", _ttl(),
           "--name", name, "--json"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "%s: %s" % (type(e).__name__, str(e)[:160])
    if p.returncode != 0:
        return None, "magpie 退出 %d: %s" % (p.returncode, (p.stderr or p.stdout or "")[:160])
    import json
    try:
        d = json.loads((p.stdout or "").strip())
    except ValueError:
        return None, "回包不是 JSON"
    if not isinstance(d, dict) or not d.get("key"):
        return None, "回包无 key 字段"
    return d, ""


_CACHE: Dict[str, dict] = {}
_LOCK = threading.Lock()


def prepare(agent_id: str, tag: str) -> Optional[dict]:
    """给一次派发准备密钥材料；不支持/未开启/签发失败 ⇒ None（不阻断）。

    返回 `{name, env, argv}`：
      * `env` 是要注入子进程的环境变量（**含密钥值**，调用方不得记录）；
      * `argv` 只有 codex 用（只含变量名，不含密钥）。
    """
    if not enabled() or not str(tag or "").startswith("task-"):
        return None
    spec = SUPPORTED.get(agent_id)
    if not spec:
        return None
    name = key_name(tag)
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(name)
        if hit and hit.get("exp", 0) - now > 600:
            return {k: hit[k] for k in ("name", "env", "argv")}
        d, why = _issue(name)
        if not d:
            log.warning("[cost_keys] 签发失败（不阻断派发，回落近似归因）：%s", why)
            _CACHE.pop(name, None)
            return None
        key = str(d.get("key") or "")
        env = {var: key for var in spec.get("env") or ()}
        argv = list(spec.get("argv") or ())
        exp = _expiry_ts(d.get("expires"))
        _CACHE[name] = {"name": name, "env": env, "argv": argv, "exp": exp}
        return {"name": name, "env": env, "argv": argv}


def _expiry_ts(raw) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not raw:
        return time.time() + 3600
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(raw)).timestamp()
    except ValueError:
        return time.time() + 3600


def task_of_tag(tag: str) -> Optional[Tuple[str, str]]:
    """`task-<trace>-<task>` → (trace, task)；非该形状返回 None。"""
    s = str(tag or "")
    if not s.startswith("task-"):
        return None
    parts = s.split("-", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]
