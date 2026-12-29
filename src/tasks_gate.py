"""配额/provider 排队/档位超时：进程级并发闸门与派发前等待。

拆分阶段3 自 tasks_runner.py 逐字搬运（只搬运不改行为）。
_agent_gates 为进程级单例 dict，门面 re-export 同一对象，禁止 rebinding
（原地 clear 才互通）；Semaphore 绑事件循环，生命周期不变。
logger 暂保 "tasks_runner"（assertLogs 与日志检索口径，改名另行批准）。
patch 点：_tiercfg_mod/_exec_timeout_s 等须 patch 本模块，门面赋值不传导。
"""
import asyncio
import logging
import os
import time
from typing import Dict, Optional

import db
import resilience

import tasks_tiers as _tiers

log = logging.getLogger("tasks_runner")

#: 无 `usage` 时的 token 估算粒度（字符/token）。见 `_estimate_tokens`。
TOKENS_PER_CHAR = 4


def _tiercfg_mod():
    """取 `tiercfg` 模块；取不到（并行开发未落地 / import 失败）⇒ None，调用方回落老行为。"""
    try:
        import tiercfg
    except Exception:  # noqa: BLE001
        return None
    return tiercfg


# ── T-13 进程级并发配额（per-agent + provider 联动）────────────────────────
#: agent_id -> (事件循环, Semaphore, cap)。`asyncio.Semaphore` 绑定创建它的事件循环，
#: 跨 loop 复用会抛 "bound to a different event loop"，所以换 loop / 换帽值都重建。
_agent_gates: Dict[str, tuple] = {}


def _agent_gate(agent_id: str):
    """取该 agent 的进程级信号量：返回 `(gate|None, cap, err)`。

    进程级 = 跨 run 共享，补 `MAX_CONCURRENCY` 只管单条 run 的缺口（N 条 run 同扇出
    到同一 agent 会叠加成 N×MAX_CONCURRENCY）。cap<=0（显式关闭 / 帽值非法读不到）
    ⇒ `(None, cap, err)`，调用方照旧直跑 —— 「不挡但记错」与 `blocked_providers()`
    的「读不到额度不挡」同口径。
    """
    iso_cap = 0
    try:
        iso = getattr(resilience, "isolation", None) if resilience.isolation_enabled() else None
        if iso is not None:
            iso_cap = int(iso.agent_cap(agent_id) or 0)
    except Exception:  # noqa: BLE001 —— 覆盖帽值读失败按未配置处理
        iso_cap = 0
    mod = _tiercfg_mod()
    fn = getattr(mod, "agent_concurrency_cap", None) if mod is not None else None
    if callable(fn):
        try:
            cap, err = fn()
        except Exception as e:  # noqa: BLE001 —— 帽值是增强，读失败不挡
            if iso_cap <= 0:
                return None, 0, "cap:%s" % type(e).__name__
            cap, err = iso_cap, ""
        try:
            cap = int(cap)
        except (TypeError, ValueError):
            if iso_cap <= 0:
                return None, 0, "cap:%r" % (cap,)
            cap, err = iso_cap, ""
    elif iso_cap > 0:
        cap, err = iso_cap, ""
    else:
        return None, 0, ""          # 旧版 tiercfg（并行开发未落地）⇒ 行为不变
    if iso_cap > 0:
        cap, err = iso_cap, ""
    if cap <= 0:
        return None, cap, err
    loop = asyncio.get_running_loop()
    got = _agent_gates.get(agent_id)
    if got is not None and got[0] is loop and got[2] == cap:
        return got[1], cap, ""
    gate = asyncio.Semaphore(cap)
    _agent_gates[agent_id] = (loop, gate, cap)
    return gate, cap, ""


def _model_provider(row) -> str:
    """任务实际模型的 provider（`vendor/model` 的前缀）；无模型 ⇒ 空串。

    与 `tasks_tiers._provider_ok()` 同一口径（`split("/", 1)[0]`），不另造 provider 表。
    """
    mid = str(row.get("model_planned") or row.get("model_choice") or "")
    return mid.split("/", 1)[0].strip() if "/" in mid else ""


def _provider_wait_budget_s() -> float:
    """blocked provider 的排队预算（秒）；每次派发现读，便于运维/测试调。"""
    try:
        return max(0.0, float(os.getenv("TASK_PROVIDER_WAIT_S") or 60.0))
    except (TypeError, ValueError):
        return 60.0


def _iso_record(agent_id: str, ok: bool, exc=None, *, rate_limited: bool = False) -> None:
    """T3-05：把单次派发结果记进 per-agent 隔离层；记账失败不得带倒任务。"""
    try:
        if not resilience.isolation_enabled():
            return
        iso = getattr(resilience, "isolation", None)
        if iso is None:
            return
        if ok:
            iso.record_success(agent_id)
            return
        limited = bool(rate_limited or
                       (exc is not None and resilience.is_rate_limited(exc)))
        iso.record_failure(agent_id, exc, rate_limited=limited)
    except Exception as e:  # noqa: BLE001 —— 记账是增强，失败只告警
        log.warning("[isolation] record failed: %s: %s", type(e).__name__, e)


def _iso_provider_remaining(provider: str) -> float:
    """T3-05：provider 限流窗剩余秒；未启用/读失败按 0（不挡）。"""
    try:
        if not resilience.isolation_enabled():
            return 0.0
        iso = getattr(resilience, "isolation", None)
        if iso is None:
            return 0.0
        return max(0.0, float(iso.provider_remaining_s(provider)))
    except Exception:  # noqa: BLE001
        return 0.0


async def _wait_provider_clear(run_id: str, row, agent_id: str) -> None:
    """已知 429/额度挡住的 provider 窗口内，先排队等它解除再派发。

    来源是 `tiercfg.blocked_providers()` 的现口径（闸门关 / 读不到 ⇒ `{}` ⇒ 直接过）。
    预算（`TASK_PROVIDER_WAIT_S`，默认 60s）耗尽 ⇒ 落 `provider_blocked_timeout` 事件后
    **照常派发**：排队是优化，不允许把 run 永久卡死（真正的止损在额度侧）。预算 <=0
    ⇒ 不等待、直接过。事件复用 `task_exec/parked`（execsem 已登记），靠 `detail.reason`
    区分 `provider_blocked_wait` / `provider_blocked_timeout`。
    """
    provider = _model_provider(row)
    if not provider:
        return
    mod = _tiercfg_mod()
    fn = getattr(mod, "blocked_providers", None) if mod is not None else None
    fn = fn if callable(fn) else None
    # T3-05：resilience.isolation 的 provider 限流窗与 tiercfg 闸门同口径排队；
    # 两者都不可用（旧版 tiercfg 且未启用隔离）⇒ 直接过，行为与改动前一致。
    if fn is None and _iso_provider_remaining(provider) <= 0:
        return
    budget = _provider_wait_budget_s()
    if budget <= 0:
        return
    deadline = time.monotonic() + budget
    poll = min(5.0, budget)
    waited = False
    while True:
        blocked = {}
        if fn is not None:
            try:
                blocked = fn() or {}
            except Exception:  # noqa: BLE001 —— 闸门故障不挡
                if _iso_provider_remaining(provider) <= 0:
                    return
        iso_rem = _iso_provider_remaining(provider)
        if provider not in blocked and iso_rem <= 0:
            return
        if time.monotonic() >= deadline:
            db.log_profile_event("task_exec", agent_id or "-", "parked", 0,
                                 trace_id=row.get("trace_id"),
                                 detail={"task": row["task_id"],
                                         "reason": "provider_blocked_timeout",
                                         "provider": provider})
            return
        if not waited:
            waited = True
            db.log_profile_event("task_exec", agent_id or "-", "parked", 0,
                                 trace_id=row.get("trace_id"),
                                 detail={"task": row["task_id"],
                                         "reason": "provider_blocked_wait",
                                         "provider": provider})
        wait_s = min(poll, max(0.0, deadline - time.monotonic()))
        if iso_rem > 0:
            wait_s = min(wait_s, iso_rem)
        await asyncio.sleep(max(0.001, wait_s))


def _timeout_s_for(tier) -> int:
    """该档位的超时秒数。优先 `tiercfg.timeout_for_tier`，取不到 ⇒ 全局 `TASK_TIMEOUT_S`。

    **绝不因函数缺失/抛异常而阻塞**：A 的改动没落地时，行为与改动前完全一致。
    """
    mod = _tiercfg_mod()
    # 断环阶段A：TASK_TIMEOUT_S 定义在 tiercfg，patch 点随之；模块缺失/无此名
    # 才回落 tasks_tiers 的 re-export 值（老行为）。
    fb = getattr(mod, "TASK_TIMEOUT_S", None) if mod is not None else None
    if isinstance(fb, bool) or not isinstance(fb, (int, float)) or fb <= 0:
        fb = _tiers.TASK_TIMEOUT_S
    fn = getattr(mod, "timeout_for_tier", None) if mod is not None else None
    if callable(fn):
        try:
            val = int(fn(tier))
        except Exception:  # noqa: BLE001
            return fb
        if val > 0:
            return val
    return fb


def _exec_timeout_s(tier, max_minutes) -> int:
    """派发墙钟超时（纯函数，便于 L0 钉死方向）。

    · 显式 `max_minutes` ⇒ **收紧**到它（尊重计划里的预算）；
    · 无预算（0/None）⇒ 档位超时只当下限，兜底到 `TASK_HARD_TIMEOUT_S`。
      旧实现把档位超时当硬墙（t2=600s）⇒ 还在干活的长任务被拦腰砍断：
      2026-11-30 实测 run acfcc06995 的 t1 在 kill 前 4s 心跳 ticks 仍在增长。
      真正的止损仍是心跳判据（CPU ticks 不增长才杀），墙钟只是防野跑的兜底。
    """
    t = _timeout_s_for(tier)
    try:
        mm = int(max_minutes or 0)
    except (TypeError, ValueError):
        mm = 0
    if mm > 0:
        return min(t, mm * 60)
    return max(t, _tiers.TASK_HARD_TIMEOUT_S)


def _prev_tier_of(tier) -> Optional[str]:
    """降一档。`tiercfg.prev_tier` 缺失/抛异常/已触底 ⇒ None（调用方保持原档）。"""
    mod = _tiercfg_mod()
    fn = getattr(mod, "prev_tier", None) if mod is not None else None
    if not callable(fn):
        return None
    try:
        return fn(tier) or None
    except Exception:  # noqa: BLE001
        return None


def _first_usable_of(tier, catalog, checked) -> Optional[str]:
    """该档位下第一个在清单里的模型；清单取不到 ⇒ None（调用方保留原模型，只降档号）。"""
    mod = _tiercfg_mod()
    fn = getattr(mod, "first_usable", None) if mod is not None else None
    if not callable(fn):
        return None
    try:
        tiers_cfg = mod.parse_tiers()
        model, _why = fn(tier, tiers_cfg, catalog, checked)
    except Exception:  # noqa: BLE001
        return None
    return model or None


def _estimate_tokens(prompt, response) -> int:
    """无 `usage` 时的 token 估算（可解释规则，不调用分词器）。

    规则：CJK 字符按 1 字符 = 1 token（保守下界），非 CJK 字符按
    `TOKENS_PER_CHAR`（4 字符/token）；两者相加，最小 1。
    旧版把中文也按 4 字符/token ⇒ 中文任务低估约 4 倍（实测 36 任务里 14 个数
    由估算而来，成本统计因此严重偏小）。仍是**下界**（不含工具调用/系统提示）。
    """
    text = "%s%s" % (prompt or "", response or "")
    cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff")
    return max(1, cjk + (len(text) - cjk) // TOKENS_PER_CHAR)


def _fix_retry_columns(run_id: str, task_id: str, exec_model, used_model,
                       tokens_estimated: int = 0, last_fail_kind=None,
                       tokens_source: Optional[str] = None) -> None:
    """补两条**新增**观测列：`model_sent`=本次实际下发值、`tokens_estimated`（+可选 `last_fail_kind`）。

    ⚠ **不写 `model` 列**：那是既有契约（adapter 回包观测值）。2026-11-03 集成裁决：
    「实发值」与「回包值」分成两列，才能同时答出「我们让谁跑」与「实际谁跑了」；
    把 `model` 改成实发值会吃掉 P0-a 的观测面（`test_task_attribution` 会红）。

    保留 `used_model` 形参只为调用点兼容（回包值仍由既有的 `model=?` UPDATE 写入）。
    """
    sets = ["model_sent=?", "tokens_estimated=?"]
    params: list = [exec_model, int(tokens_estimated)]
    if last_fail_kind is not None:
        sets.append("last_fail_kind=?")
        params.append(last_fail_kind)
    src = tokens_source or ("estimated" if tokens_estimated else "exact")
    sets.append("tokens_source=?")
    params.append(src)
    params += [run_id, task_id]
    try:
        db.execute("UPDATE tasks SET " + ",".join(sets) + " WHERE run_id=? AND task_id=?",
                   tuple(params))
    except Exception:  # noqa: BLE001 — 观测列写不进去不影响任务本身
        pass
