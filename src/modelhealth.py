"""watch × canary × L4 三层合成（`/health.model_health`，2026-12-22 用户令「优化组合」）。

三层各证一件事，**任何一层都不能替代另一层**：

| 层 | 来源 | 证明什么 | 证明不了什么 |
|---|---|---|---|
| registry | `gwprobe.watch` | ID 仍在网关清单里（改名/下架当天可见） | 能不能出话 |
| canary | `modelcanary` | ID 真能出话（在册却 400 的模型在这里现形） | agent 的 CLI 链路是否通 |
| l4 | `vitals` 的 `rt_state` | **agent 端到端**能应答（CLI 参数/信任/鉴权一起验） | 其他模型、其他 agent 的模型 |

合成规则（**纯函数、无 IO**）：

- `watch[id] is False` → `registry_missing`：配置写了、网关没有（改名/下架/写错前缀）；
- canary `fails` 里列出的模型 → `canary_fail`：在册但调不通（额度/鉴权/上游 400）；
- L4 `rt_state == probe_rejected` → `l4_rejected`：CLI 自己的参数/信任检查就拦了，没到模型；
- 三层都取不到 → `verdict=unknown`；无问题 → `green`；有问题 → `degraded`。

口径（与上游模块同源，避免这里制造它们不认的红）：

- `watch[id] is None`（清单取不到/空清单）按**未知**处理，不判死；
- L4 的 `timeout` / `rate_limited` / `answered_with_warning` 是外部条件（vitals 里同叫
  `rt_flaky`），24h 窗内自行复测，不进 problems；
- `skipped`（agent 没声明 verify_argv）不算测量，也不判死；
- `labels` 只回传「配置点 → 模型」，便于定位是哪一处写死（manager/tier/agent_probe…）。

本模块**不改 `/health.status`**：降级仍由 `model_gate` 旧判据管，这里只负责把
「哪一层坏了」说清楚，避免读的人自己在三处字段之间拼。
"""

from __future__ import annotations

from typing import Optional, Tuple

#: L4 里「外部条件失败」不判死（与 vitals.judge 的 rt_flaky 口径同源）。
_L4_FLAKY = ("timeout", "rate_limited", "answered_with_warning")


def _watch_problems(watch: dict) -> Tuple[list, bool]:
    probs = []
    known = any(v is not None for v in (watch or {}).values())
    for m, v in (watch or {}).items():
        if v is False:
            probs.append({"layer": "registry", "model": m, "detail": "not in catalog"})
    return probs, known


def _canary_problems(canary: Optional[dict]) -> Tuple[list, bool]:
    c = canary or {}
    known = str(c.get("state") or "") in ("ok", "degraded")
    probs = [{"layer": "canary", "model": str(m), "detail": str(why)[:120]}
             for m, why in (c.get("fails") or {}).items()]
    return probs, known


def _l4_problems(l4: Optional[dict]) -> Tuple[list, int]:
    probs, measured = [], 0
    for aid, rec in (l4 or {}).items():
        if not isinstance(rec, dict):
            continue
        state = str(rec.get("rt_state") or "")
        model = str(rec.get("rt_model") or rec.get("run_model") or "")
        if state and state != "skipped":
            measured += 1
        if state == "probe_rejected":
            probs.append({"layer": "l4", "agent": str(aid), "model": model,
                          "detail": "probe rejected by CLI (never reached the model)"})
    return probs, measured


def build(watch: Optional[dict] = None,
          canary: Optional[dict] = None,
          l4: Optional[dict] = None,
          labels: Optional[dict] = None) -> dict:
    """合成三层判据。参数都只读，不改任何输入。"""
    watch = dict(watch or {})
    w_probs, w_known = _watch_problems(watch)
    c_probs, c_known = _canary_problems(canary)
    l_probs, l_measured = _l4_problems(l4)
    problems = w_probs + c_probs + l_probs

    if not (w_known or c_known or l_measured):
        verdict = "unknown"
    elif problems:
        verdict = "degraded"
    else:
        verdict = "green"

    c = canary or {}
    if w_probs:
        reg = "missing"
    elif w_known:
        reg = "ok"
    else:
        reg = "unknown"
    if any(p["layer"] == "l4" for p in l_probs):
        l4_state = "rejected"
    elif l_measured:
        l4_state = "ok"
    else:
        l4_state = "unknown"
    return {
        "verdict": verdict,
        "problems": problems[:60],
        "counts": {
            "registry_watched": len(watch),
            "registry_missing": len(w_probs),
            "canary_checked": int(c.get("ok_count") or 0) + int(c.get("paid_fail_count") or 0),
            "canary_failed": len(c_probs),
            "l4_agents_measured": l_measured,
            "l4_problems": len(l_probs),
        },
        "layers": {"registry": reg, "canary": str(c.get("state") or "unknown"), "l4": l4_state},
        "labels": dict(labels or {}),
    }