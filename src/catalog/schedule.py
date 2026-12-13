"""编目扫描调度（PT-20261025-12 P1 遗留项）。

**为什么必须有**：P1 上线后扫描只有手动入口，生产实测 10 天没人跑
（`src.last_ok_at` 停在 2026-10-25，`lag_s` 86 万），统一编目就成了「旧快照」——
用户看到的检索结果与现状不符，而且没有任何告警。

设计：
- 到期判据复用 `verify.LAG_SLO`（会话 15min / 技能 6h / 文档·日志 24h），
  不另设一套阈值（两套阈值必然漂移）。
- 每个到期源**单独起子进程**跑 `scripts/hub-catalog-scan.sh`：扫描是 CPU/IO 重的，
  放进 hub 进程会占 GIL、且崩溃会连坐 API。
- 串行执行，单源超时 30 分钟；失败只记录，不重试风暴（下一 tick 自然再到期）。
- `HUB_CATALOG_SCAN=0` 可整段关掉；`HUB_CATALOG_SCAN_TICK_S` 调心跳（默认 600s）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import store
from .verify import LAG_SLO

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "hub-catalog-scan.sh"
#: 允许子进程直接清掉 missing 对象（跳过即出库）。
PURGE_SOURCES = {"docs.filesystem", "sessions.archived", "logs.hub"}
#: 迁移源没有周期入口，调度跳过。
MANUAL_ADAPTERS = {"migrate"}


#: 单轮预算（T-34，2026-12-13）：一轮里各源是**串行**跑的，单源上限 30min ⇒
#: 4 个源就能把一轮拖到 2 小时。没有总预算时，排在后面的源会长期排不上队
#: （「一轮永远跑不完」= 饿死，且表现为「某些源永远滞后」而无任何提示）。
#: 超预算的源本轮跳过并记进 `round_status()`，下一 tick 自然再到期。
ROUND_BUDGET_S = float(os.getenv("HUB_CATALOG_ROUND_BUDGET_S", "1200") or 1200)

#: 最近一轮的实况（供日志/排查；不做端点，避免再多一个"读不到就是全绿"的面）。
_LAST_ROUND: Dict[str, Any] = {}


def _lags(now: float | None = None) -> List[Tuple[Optional[float], str, str]]:
    """读各源滞后：`[(lag_s | None, src_id, domain)]`。`None` = 从未扫过。

    与 `due_sources` 共用同一份读库口径（一个 SQL、一套 SLO 表），
    避免「到期判定」和「滞后上报」各算一遍再互相不一致。
    """
    import time
    import datetime as _dt
    now = now or time.time()
    try:
        con = store.connect(readonly=True)
    except Exception:  # noqa: BLE001
        return []
    out: List[Tuple[Optional[float], str, str]] = []
    try:
        for row in con.execute(
                "SELECT src_id, domain, last_ok_at, adapter FROM src WHERE enabled=1"):
            if (row["adapter"] or "") in MANUAL_ADAPTERS:
                continue
            if not row["last_ok_at"]:
                out.append((None, row["src_id"], row["domain"]))
                continue
            try:
                ts = _dt.datetime.fromisoformat(
                    row["last_ok_at"].replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                out.append((None, row["src_id"], row["domain"]))
                continue
            out.append((now - ts, row["src_id"], row["domain"]))
    except Exception:  # noqa: BLE001
        return []
    finally:
        con.close()
    return out


def percentile(values: List[float], q: float) -> Optional[float]:
    """线性插值分位（q∈[0,1]）；空列表返回 None。本仓不引 numpy，故自备。

    为什么报分位而不是只报最大：单看 max 无法区分「一个源坏了」与
    「整体都在退」，而 p50/p90 一起看就能（本轮实测 p50 与 p90 差一个量级时，
    问题在长尾；两者一起涨才是调度整体跟不上）。
    """
    vals = sorted(float(v) for v in values)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * max(0.0, min(1.0, float(q)))
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def summarize_lags(pairs: List[Tuple[Optional[float], str]]) -> Dict[str, Any]:
    """滞后摘要：`{n, p50_s, p90_s, worst_src, worst_s}`。

    `worst_s` 与 `/health.catalog_worst_src` 同口径（全量启用源里 lag 最大者，
    排除 `adapter=migrate`），两处数字必须一致 —— 否则「health 说 A 最慢、
    调度日志说 B 最慢」又是一次口径漂移。
    """
    vals = [float(lag) for lag, _ in pairs if lag is not None]
    worst = max(((float(lag), src) for lag, src in pairs if lag is not None),
                default=None)
    return {'n': len(vals),
            'p50_s': None if not vals else round(percentile(vals, 0.5), 1),
            'p90_s': None if not vals else round(percentile(vals, 0.9), 1),
            'worst_src': None if worst is None else worst[1],
            'worst_s': None if worst is None else int(worst[0])}


def lag_snapshot(now: float | None = None) -> Dict[str, Any]:
    """此刻全源滞后摘要（纯读库，不改状态）。"""
    return summarize_lags([(lag, sid) for lag, sid, _ in _lags(now)])


def due_sources(now: float | None = None) -> List[str]:
    """返回已过 SLO 的源（按 lag 从大到小）。读不了库就返回空。"""
    out: List[Tuple[float, str]] = []
    for lag, src, domain in _lags(now):
        slo = LAG_SLO.get(domain, 24 * 3600)
        if lag is None:                     # 从未扫过：按「刚超线」排队
            out.append((slo + 1, src))
        elif lag > slo:
            out.append((lag, src))
    out.sort(reverse=True)
    return [src for _, src in out]


def budget_exhausted(started: float, budget_s: float = None, now: float = None) -> bool:
    """本轮预算是否已用完（纯函数，便于测试；monotonic 口径）。"""
    import time
    budget = ROUND_BUDGET_S if budget_s is None else float(budget_s)
    return (time.monotonic() if now is None else float(now)) - started > budget


def round_status() -> Dict[str, Any]:
    """最近一轮的实况快照（深拷贝，调用方只读）。"""
    return {k: (dict(v) if isinstance(v, dict) else v) for k, v in _LAST_ROUND.items()}


async def _run_source(src: str, timeout_s: int = 1800) -> None:
    argv = ["bash", str(SCRIPT), "--source", src]
    if src in PURGE_SOURCES:
        argv.append("--purge")
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
        if proc.returncode == 0:
            log.info("[catalog] 扫描完成 %s: %s", src, out.decode()[-300:])
        else:
            log.warning("[catalog] 扫描失败 %s rc=%s: %s", src,
                        proc.returncode, err.decode()[-300:])
    except asyncio.TimeoutError:
        log.warning("[catalog] 扫描超时 %s（>%ss），保留上轮结果", src, timeout_s)
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


async def scan_loop() -> None:
    tick = int(os.getenv("HUB_CATALOG_SCAN_TICK_S", "600"))
    log.info("[catalog] 扫描调度启动，心跳 %ss，单轮预算 %ss", tick, ROUND_BUDGET_S)
    while True:
        await asyncio.sleep(tick)
        try:
            due = await asyncio.to_thread(due_sources)
        except Exception as exc:  # noqa: BLE001
            log.warning("[catalog] 到期判定失败：%s", exc)
            continue
        import time as _time
        started = _time.monotonic()
        ran: List[str] = []
        skipped: List[str] = []
        for src in due:
            if budget_exhausted(started):
                skipped = due[len(ran):]
                log.warning("[catalog] 单轮预算 %ss 用尽，本轮跳过 %s（下一 tick 再到期）",
                            ROUND_BUDGET_S, skipped)
                break
            await _run_source(src)
            ran.append(src)
        try:
            snap = await asyncio.to_thread(lag_snapshot)
        except Exception:  # noqa: BLE001
            snap = {}
        _LAST_ROUND.clear()
        _LAST_ROUND.update({
            'at': int(_time.time()), 'due': len(due), 'ran': ran,
            'skipped_budget': skipped, 'budget_s': ROUND_BUDGET_S,
            'elapsed_s': round(_time.monotonic() - started, 1),
            'p50_s': snap.get('p50_s'), 'p90_s': snap.get('p90_s'),
            'worst_src': snap.get('worst_src'), 'worst_s': snap.get('worst_s'),
        })
        log.info("[catalog] 本轮完：due=%s ran=%s skipped=%s 用时%.1fs "
                 "滞后 p50=%sh p90=%sh 最差=%s(%sh)",
                 len(due), len(ran), len(skipped), _LAST_ROUND['elapsed_s'],
                 None if snap.get('p50_s') is None else round(snap['p50_s'] / 3600, 1),
                 None if snap.get('p90_s') is None else round(snap['p90_s'] / 3600, 1),
                 snap.get('worst_src'),
                 None if snap.get('worst_s') is None else round(snap['worst_s'] / 3600, 1))
