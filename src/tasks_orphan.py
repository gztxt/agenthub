"""孤儿进程周期清扫（T-11B）：属主 run 不在活跃集且过画像护栏才 TERM。

拆分阶段6 自 tasks_runner.py 逐字搬运（只搬运不改行为）。
活跃集读 tasks_recovery._runners（与门面同一 dict 对象，禁止 rebinding）。
值常量 ORPHAN_SWEEP_LIMIT 随迁，赋值 patch 须改指本模块（门面赋值不传导）；
_PROFILE_MATCH_CACHE 为同一 dict 对象 re-export，禁止 rebinding。
logger 暂保 "tasks_runner"（日志检索口径，改名另行批准）。
"""
import logging
import os
import re
import signal
import time
from typing import Any, Dict, Optional

import adapters.cli_agent as _cli_agent

import db

from tasks_recovery import _runners

log = logging.getLogger("tasks_runner")


# ── 孤儿进程周期清扫（T-11B）─────────────────────────────────────────
#: 单轮最多处置的孤儿候选数：防一轮扫到长尾、把 sweep 心跳拖死。剩下的下轮继续。
ORPHAN_SWEEP_LIMIT = 20

_KILLABLE_PROFILE_KINDS = ("agent", "gateway", "service", "tool", "memory")
_PROFILE_MATCH_CACHE: Dict[str, Any] = {"ts": 0.0, "profiles": []}


def _tag_belongs_to_run(tag: str, run_id: str) -> bool:
    """进程登记 tag 是否属于 run：现行 `task-<run>-<task>`，兼容旧 `<run>/<task>`。"""
    if not tag or not run_id:
        return False
    return (tag == run_id or tag.startswith("task-%s-" % run_id)
            or tag.startswith("%s/" % run_id))


def _parse_tag_owner(tag: str) -> str:
    """从 tag 粗解属主 run（仅用于日志/trace；活跃判定用 `_tag_belongs_to_run`
    对活跃集逐个匹配，不靠这个粗解——run/task 名里带 `-` 时粗解会错位）。"""
    tag = str(tag or "")
    if tag.startswith("task-") and "-" in tag[5:]:
        return tag[5:].rsplit("-", 1)[0]
    if "/" in tag:
        return tag.split("/", 1)[0]
    return ""


def _read_proc_identity(pid: int, proc_root: str = "/proc") -> Optional[dict]:
    """读 `/proc/<pid>/{comm,cmdline}`；读不到（已退出/无权限）⇒ None。"""
    try:
        with open(os.path.join(proc_root, str(pid), "comm"), "r") as fh:
            comm = fh.read().strip()
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as fh:
            cmdline = fh.read().replace(b"\0", b" ").decode(errors="ignore")[:300]
    except OSError:
        return None
    return {"comm": comm, "cmdline": cmdline}


def _killable_profile_id(comm: str, cmdline: str) -> str:
    """按 resources kill 同口径做画像归类：进程 comm/cmdline 命中某个可杀画像
    （kind ∈ agent/gateway/service/tool/memory）的 /proc 模式才返回画像 id。
    MainThread 通用名必须有 cmdline 佐证（与 resources._collect/kill、profiles 同口径）。
    归类不出 ⇒ 空串（处置时跳过，不猜）。画像表 30s 缓存，避免逐候选重查。"""
    now_mono = time.monotonic()
    profs = _PROFILE_MATCH_CACHE.get("profiles") or []
    if now_mono - float(_PROFILE_MATCH_CACHE.get("ts") or 0) > 30 or not profs:
        try:
            import profiles as _profiles  # 延迟导入：runner 在依赖链底端
            profs = _profiles.all_profiles(include_blocked=True)
        except Exception:  # noqa: BLE001 — 归类面不可用 ⇒ 不处置（fail-closed 于杀戮）
            return ""
        _PROFILE_MATCH_CACHE.update({"ts": now_mono, "profiles": profs})
    for p in profs:
        if p.get("kind") not in _KILLABLE_PROFILE_KINDS:
            continue
        for rx in ((p.get("detect") or {}).get("proc") or []):
            pat = re.compile(rx)
            if not (pat.search(comm or "") or pat.search(cmdline or "")):
                continue
            if rx == "MainThread" and ".ccr" not in (cmdline or "") \
                    and "claude-code-router" not in (cmdline or ""):
                continue
            return str(p.get("id") or "")
    return ""


def _term_pid(pid: int) -> bool:
    """信号处置（先 TERM）：与 cli_agent.reap_orphans 同形——TERM 整个进程组，
    组拿不到就单杀 pid。进程已不存在 ⇒ False（reap 同口径不记 killed）。"""
    try:
        pgid = os.getpgid(pid)
    except Exception:  # noqa: BLE001
        pgid = pid
    try:
        os.killpg(pgid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    except Exception:  # noqa: BLE001
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except Exception:  # noqa: BLE001
            return False


def sweep_orphan_processes(*, live=None, active_runs=None, identity_of=None,
                           profile_of=None, term_of=None, now_mono=None,
                           limit: int = ORPHAN_SWEEP_LIMIT,
                           min_age_s: Optional[float] = None) -> dict:
    """周期清扫孤儿进程：属主 run 不在活跃集、且过 resources kill 同口径护栏的，
    才 TERM。任一护栏不过即跳过并记原因；本函数不抛错（调用方在 sweep 心跳里）。

    数据源：现行 live 登记 `_cli_agent.live_processes()`（pid/tag/t0）与活跃 run 集
    `_runners`（还有活协程的 run）。属主判定按 tag 对活跃集逐个匹配
    （`task-<run>-<task>`）。处置护栏（缺一不可，顺序即代码序）：
      ① pid ∈ 本轮采集集合（live 快照）且 pid 合法、非自身；
      ② 属主可解（tag 非空）且属主不在活跃集；
      ③ 年龄护栏：登记 t0 可得且年龄 ≤ min_age_s（默认 reap 同值 120s）⇒ 太年轻跳过
         （刚拉起、登记与活跃集有并发窗口时不误杀）；t0 不可得则不以此拦；
      ④ 现场校归属：重读 /proc comm/cmdline，读不到跳过；
      ⑤ 画像归类：comm/cmdline 命中可杀画像 /proc 模式（MainThread 佐证同 resources 口径）；
      ⑥ TERM（`_term_pid`，进程组 TERM，同 reap）。
    单轮最多处置 `limit` 个孤儿候选（活跃属主条目只是便宜跳过、不占额度），
    超出计 truncated、下轮再扫——防长尾拖死心跳。
    每轮有 killed/skipped 时落一条既有事件面 `task_run/reap_orphans`
    （execsem.STATUS_MAP 已登记，不新增事件名）；全空轮不落（同 reap_orphans 旧口径）。
    测试面：live/active_runs/identity_of/profile_of/term_of/now_mono 全可注入，
    测试用伪造登记 + 假 term_of，绝不 signal 真实 PID。
    """
    result: Dict[str, Any] = {"killed": [], "skipped": [], "scanned": 0,
                              "active_skipped": 0, "truncated": 0,
                              "limit": int(limit)}
    try:
        entries = list(live) if live is not None else _cli_agent.live_processes()
        if active_runs is None:
            active = {rid for rid, t in list(_runners.items())
                      if t is not None and not t.done()}
        else:
            active = set(active_runs)
        if identity_of is None:
            identity_of = _read_proc_identity
        if profile_of is None:
            profile_of = _killable_profile_id
        if term_of is None:
            term_of = _term_pid
        if min_age_s is None:
            min_age_s = float(getattr(_cli_agent, "REAP_MIN_AGE_S", 120.0))
        if now_mono is None:
            now_mono = time.monotonic()
        collected = {e.get("pid") for e in entries if isinstance(e, dict)}
        handled = 0
        for e in entries:
            if not isinstance(e, dict):
                continue
            result["scanned"] = int(result["scanned"]) + 1
            pid = e.get("pid")
            tag = str(e.get("tag") or "")
            owner_hit = next((r for r in active if _tag_belongs_to_run(tag, r)), "")
            if owner_hit:
                result["active_skipped"] = int(result["active_skipped"]) + 1
                continue
            if handled >= int(limit):
                result["truncated"] = int(result["truncated"]) + 1
                continue
            handled += 1
            owner = _parse_tag_owner(tag)

            def _skip(reason: str) -> None:
                result["skipped"].append({"pid": pid, "reason": reason, "owner": owner})

            if pid not in collected or not isinstance(pid, int) or pid <= 1 \
                    or pid == os.getpid():
                _skip("pid_not_collected")
                continue
            if not owner:
                _skip("no_owner_tag")
                continue
            t0 = e.get("t0")
            if isinstance(t0, (int, float)) and (now_mono - float(t0)) < min_age_s:
                _skip("too_young")
                continue
            try:
                ident = identity_of(pid)
            except Exception:  # noqa: BLE001
                ident = None
            if not ident:
                _skip("proc_unreadable")
                continue
            try:
                prof = profile_of(ident.get("comm", ""), ident.get("cmdline", ""))
            except Exception:  # noqa: BLE001
                prof = ""
            if not prof:
                _skip("no_killable_profile")
                continue
            try:
                ok = bool(term_of(pid))
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                _skip("term_failed")
                continue
            result["killed"].append(pid)
            try:
                _cli_agent._LIVE.pop(pid, None)
            except Exception:  # noqa: BLE001
                pass
        if result["killed"] or result["skipped"]:
            first_owner = (result["skipped"][0]["owner"] if result["skipped"]
                           else _parse_tag_owner(
                               next((str(x.get("tag") or "") for x in entries
                                     if x.get("pid") in result["killed"]), "")))
            db.log_profile_event(
                "task_run", "runner", "reap_orphans", 0,
                trace_id=first_owner or None,
                detail={"killed": result["killed"], "skipped": result["skipped"],
                        "scanned": result["scanned"],
                        "active_skipped": result["active_skipped"],
                        "truncated": result["truncated"],
                        "sweep": "orphan_cycle"})
    except Exception as e:  # noqa: BLE001 — 周期清扫不得带倒 sweep 心跳
        result["error"] = "%s: %s" % (type(e).__name__, e)
        log.warning("[orphan-sweep] 清扫失败：%s", result["error"])
    return result
