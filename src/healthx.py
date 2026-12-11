"""/health 的**纯函数**辅助层：把"画像最近检测时间"这类派生量从 main.py 里抽出来。

为什么单独一个模块（而不是直接写在 /health 里）：
  项目分层铁律 —— L0 hermetic **不 import `src.main`**（见 tests/README.md）。
  /health 里的字段一旦写在 main.py，就只能靠 L2 live 探针去验，而 live 探针需要
  服务在跑、会产生副作用。抽成 stdlib-only 纯函数后，"三轮没扫 ⇒ stale"这种判据
  可以在空 HOME 下红绿对照，不必碰生产。

口径与 `code_stale` / `memory_backend` 一致：**只兑情报，不改 `status`**。
心跳停了不等于 hub 坏了（可能是 VITALS_SWEEP_SEC 被调大、也可能是刚启动还没到首轮）。
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, Optional

# 几轮没扫就算"心跳停了"。3 轮是容忍度与灵敏度的折中：
# 1 轮会把"扫描本身慢于周期"误报成红（本机实测一轮 sweep 墙钟 avg 18.23s、
# 抖动期可达 1276s/70 轮），2 轮仍可能被一次长扫吞掉。
STALE_ROUNDS = 3


def profiles_last_check(snap: Optional[Dict[str, Any]],
                        last_sweep: Optional[float],
                        sweep_every: Optional[float],
                        now: Optional[float] = None) -> Dict[str, Any]:
    """把 vitals 的内存快照折成"最近检测时间"情报。

    参数全部由调用方注入（不在这里 import vitals）⇒ 本函数无 I/O、无全局态、可断言。

    返回字段的用意：
      · `last_sweep_age_s` —— 上一轮**开始/结束**距今多久；None = 从未扫过。
      · `checked` / `agents` —— 有 `checked_at` 的家数 vs 在册家数；两者长期不等
        说明有人在册却从没被扫到（正是 09-22 "在册却静默不可用 21 天" 的形态）。
      · `oldest_check_age_s` —— **最陈旧那一家**的年龄。只看 last_sweep 会被
        "新一轮扫了 6 家、漏了第 7 家"骗过去，所以必须给最坏值。
      · `stale` —— 心跳判据：last_sweep 超过 STALE_ROUNDS 轮，或从未扫过。
    """
    now_ts = time.time() if now is None else float(now)
    snap = snap or {}
    every = float(sweep_every or 0) or None
    ages = []
    for _aid, ev in snap.items():
        c = (ev or {}).get("checked_at") if isinstance(ev, dict) else None
        if not c:
            continue
        try:
            a = now_ts - float(c)
        except (TypeError, ValueError):
            continue
        if math.isfinite(a):
            ages.append(a)

    ls: Optional[float] = None
    if last_sweep:
        try:
            v = float(last_sweep)
            # NaN/Inf 必须当"没有值"处理：它们会被 json 序列化成裸 `NaN`/`Infinity`，
            # 那不是合法 JSON ⇒ 前端 JSON.parse(/health) 会整页炸掉（而 /health 是自证端点，
            # 它炸了等于所有判据一起失明）。float("NaN") 不抛异常，所以光靠 try 拦不住。
            ls = v if math.isfinite(v) else None
        except (TypeError, ValueError):
            ls = None

    out: Dict[str, Any] = {
        "agents": len(snap),
        "checked": len(ages),
        "unchecked": max(0, len(snap) - len(ages)),
        "sweep_every_sec": every,
        "last_sweep_age_s": round(now_ts - ls, 1) if ls else None,
        "oldest_check_age_s": round(max(ages), 1) if ages else None,
        "newest_check_age_s": round(min(ages), 1) if ages else None,
        "stale_rounds": STALE_ROUNDS,
    }
    if not ls:
        out["state"] = "never_swept"
        out["stale"] = True
    else:
        age = now_ts - ls
        out["stale"] = bool(every and age > STALE_ROUNDS * every)
        out["state"] = "stale" if out["stale"] else "ok"
    return out


def _as_count(v) -> Optional[int]:
    """把计数折成 int；不可判定时返回 None（bool 不是计数，单独排除）。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, (list, tuple, set, frozenset)):
        return len(v)
    return None


def authz_health(gaps: Optional[Dict[str, Any]], err_count) -> Dict[str, Any]:
    """T-04：enforce 可观测面折成 /health 可读的三态（纯函数，无 I/O）。

    返回 `{"state", "unscoped", "enforce_errors", "reason"}`：
      · `degraded`     —— 未声明写端点 >0，或 enforce 判定异常累计 >0
        （fail-open 放行过，但证据链有洞，不能报 ok）；
      · `ok`           —— 两者皆 0（且 `gaps` 可用，有据可查的 0）；
      · `insufficient` —— `gaps` 为 None / 非 dict / 取不到 `unscoped`，
        或 `err_count` 不可判定。**缺数据不许缺省 ok**：没查过 ≠ 查过且为 0。
    `reason` 在 `ok` 时为 None，其余给出人话原因。
    """
    n_unscoped = _as_count(gaps.get("unscoped")) if isinstance(gaps, dict) else None
    n_err = _as_count(err_count)
    out: Dict[str, Any] = {
        "state": "insufficient",
        "unscoped": n_unscoped if n_unscoped is not None else 0,
        "enforce_errors": n_err if n_err is not None else 0,
        "reason": None,
    }
    if n_unscoped is None or n_err is None:
        out["reason"] = "authz 自检数据不可用（gaps 缺失或 err_count 不可判定），不缺省 ok"
        return out
    if n_unscoped > 0 or n_err > 0:
        out["state"] = "degraded"
        parts = []
        if n_unscoped > 0:
            parts.append(f"未声明写端点 {n_unscoped} 条")
        if n_err > 0:
            parts.append(f"enforce 判定异常 {n_err} 次（已 fail-open 放行）")
        out["reason"] = "；".join(parts)
        return out
    out["state"] = "ok"
    return out


def _int_count(v) -> Optional[int]:
    """严格 int 计数折叠：bool 不是计数，非 int / 负数一律不可判定（None）。"""
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if v >= 0 else None


def judge_health(stats: Optional[Dict[str, Any]], submitted_24h,
                 mode: Optional[str] = None) -> Dict[str, Any]:
    """T-02：判官调用面折成 /health 可读的三态（纯函数，无 I/O）。

    返回 ``{"state", "mode", "calls", "ok", "fail", "consecutive_fail",
    "alert", "submitted_24h", "reason"}``（计数不可判定时的占位为 0，与
    ``authz_health`` 同口径）：
      · ``insufficient`` —— ``stats`` 为 None / 非 dict / 缺 ``calls`` 键，或任一
        已给计数不可判定（bool 不是计数）。**缺数据不许缺省 ok**；
      · ``degraded``     —— ``calls==0`` 且 ``submitted_24h>0``（有提交却零判定
        = 静默失效，「判不了 != PASS」），或 ``consecutive_fail>=3``，
        或 ``alert is True``；
      · ``ok``           —— ``calls>0`` 且无上述告警。
    ``calls==0`` 且 ``submitted_24h`` 为 0/None 时归 ``insufficient``：从未调用过
    判官就没有「判官可用」的样本，不能报 ok。``mode`` 先取显式参数，再取
    ``stats["mode"]``，都没有则 None（纯函数不在这里读 env）。
    """
    st = stats if isinstance(stats, dict) else {}
    mode_out = mode if (isinstance(mode, str) and mode) else (
        st.get("mode") if isinstance(st.get("mode"), str) and st.get("mode") else None)
    alert = st.get("alert") is True
    submitted = _int_count(submitted_24h)
    out: Dict[str, Any] = {
        "state": "insufficient",
        "mode": mode_out,
        "calls": 0,
        "ok": 0,
        "fail": 0,
        "consecutive_fail": 0,
        "alert": alert,
        "submitted_24h": submitted,
        "reason": None,
    }
    if not isinstance(stats, dict) or "calls" not in stats:
        out["reason"] = ("判官统计不可用（stats 缺失或缺 calls 键），"
                         "不缺省 ok；submitted_24h=%s" % submitted_24h)
        return out
    calls = _int_count(stats.get("calls"))
    # 已给的计数若不可判定（bool/负数/非 int）=> 数据不可信，不拿占位 0 冒充实测 0。
    others = {}
    bad = calls is None
    for key in ("ok", "fail", "consecutive_fail"):
        if key in stats:
            others[key] = _int_count(stats.get(key))
            bad = bad or others[key] is None
        else:
            others[key] = 0
    if calls is not None:
        out["calls"] = calls
    for key, val in others.items():
        out[key] = val if val is not None else 0
    if bad:
        out["reason"] = ("判官统计不可判定（计数须为非负 int，bool 不是计数），"
                         "不缺省 ok")
        return out
    parts = []
    if calls == 0 and submitted is not None and submitted > 0:
        parts.append(
            f"近 24h 已提交 {submitted} 条却零判定（calls=0，判不了≠PASS）")
    if out["consecutive_fail"] >= 3:
        parts.append(f"连续失败 {out['consecutive_fail']} 次")
    if alert:
        parts.append("判官告警态 alert=true")
    if parts:
        out["state"] = "degraded"
        out["reason"] = "；".join(parts)
        return out
    if calls > 0:
        out["state"] = "ok"
        return out
    out["reason"] = ("判官尚无调用样本（calls=0），"
                     "不足以判 ok；submitted_24h=%s" % submitted_24h)
    return out
