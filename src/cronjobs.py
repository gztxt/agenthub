"""定时任务引擎（部署方案 S4：croniter tick + shell/agent_prompt/http 三类）

安全边界（相对文档的有意收敛）：
- shell 类命令走 argv[0] 白名单（JOB_SHELL_ALLOW），杜绝 Web 面上任意执行
- 不写 /etc/cron.d（NAS 军规），纯应用层 tick（20s 轮询，本地时区语义）
- 每次执行留痕 jobs.last_* + profile_events(cron_run)
"""
import asyncio
import json
import logging
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Optional

from croniter import croniter
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import db
import execsem

log = logging.getLogger(__name__)

#: T-07：cron 的 success/fail 原始词从 execsem 词表反查（outcome→raw），
#: 不再在本文件自创一份字面量 —— 词表改名时这里自动跟随，存进 jobs.last_status 的字符串不变。
_CRON_BY_OUTCOME = {outcome: raw for raw, outcome in execsem.STATUS_MAP["cron_run"].items()}
_CRON_OK = _CRON_BY_OUTCOME["ok"]
_CRON_FAIL = _CRON_BY_OUTCOME["failed"]
#: 重入跳过同样从词表反查（STATUS_MAP["cron_run"]["skipped"]），不自创字面量。
_CRON_SKIPPED = _CRON_BY_OUTCOME.get("skipped", "skipped")

#: T-14：连续失败达到此数即在 cron 层升级可见（detail.escalated + warning 日志，
#: status 仍走词表 fail，不发明新原始词）
FAIL_STREAK_ESCALATE_AT = 3

#: T-14 并发帽（同 job 去重键）：已有 running 实例的 job id 集。
#: asyncio 单线程下「查集→add」在任何 await 之前同步完成，无竞态窗口。
_running_jobs: set = set()

router = APIRouter()

SHELL_ALLOW = {x.strip() for x in os.getenv(
    "JOB_SHELL_ALLOW", "echo,date,uptime,free,df,ls,whoami").split(",") if x.strip()}
SHELL_TIMEOUT = 120
TICK_S = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, name TEXT NOT NULL,
    cron TEXT NOT NULL,
    kind TEXT NOT NULL,               -- shell|agent_prompt|http
    payload TEXT NOT NULL,
    agent_id TEXT,
    enabled INTEGER DEFAULT 1,
    last_run TEXT, last_status TEXT, last_result TEXT,
    fail_streak INTEGER NOT NULL DEFAULT 0,  -- T-14：连续失败计数（成功清零）
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""

_ctx = {}
_engine_task = None


def set_context(chat_fn=None):
    if chat_fn:
        _ctx["chat_fn"] = chat_fn


def ensure_schema():
    db.execute_script(SCHEMA)
    # T-14：存量库幂等补列（CREATE TABLE IF NOT EXISTS 不会给旧表加列）
    cols = {r["name"] for r in db.query("PRAGMA table_info(jobs)")}
    if "fail_streak" not in cols:
        db.execute("ALTER TABLE jobs ADD COLUMN fail_streak INTEGER NOT NULL DEFAULT 0")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    cron: str = Field(min_length=9, max_length=100)
    kind: str = "shell"               # shell|agent_prompt|http
    payload: str = Field(min_length=1, max_length=4000)
    agent_id: Optional[str] = None
    enabled: bool = True


@router.post("/api/jobs")
async def create_job(body: JobIn):
    if body.kind not in ("shell", "agent_prompt", "http"):
        raise HTTPException(400, "kind 仅支持 shell|agent_prompt|http")
    if not croniter.is_valid(body.cron):
        raise HTTPException(400, f"非法 cron: {body.cron}")
    if body.kind == "shell":
        try:
            argv = shlex.split(body.payload)
        except ValueError as e:
            raise HTTPException(400, f"命令解析失败: {e}")
        if not argv or os.path.basename(argv[0]) not in SHELL_ALLOW:
            raise HTTPException(400,
                                f"shell 白名单拒绝（允许: {sorted(SHELL_ALLOW)}；可用 JOB_SHELL_ALLOW 扩展）")
    jid = f"{int(time.time()*1000):x}"
    now = _now_iso()
    db.execute(
        "INSERT INTO jobs(id,name,cron,kind,payload,agent_id,enabled,created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (jid, body.name, body.cron, body.kind, body.payload, body.agent_id,
         1 if body.enabled else 0, now, now))
    return {"id": jid, "status": "created"}


@router.get("/api/jobs")
async def list_jobs():
    return {"jobs": db.query("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 100"),
            "shell_allow": sorted(SHELL_ALLOW)}


class JobPatch(BaseModel):
    enabled: Optional[bool] = None
    cron: Optional[str] = None
    name: Optional[str] = None


@router.put("/api/jobs/{jid}")
async def patch_job(jid: str, body: JobPatch):
    sets, params = [], []
    if body.enabled is not None:
        sets.append("enabled=?")
        params.append(1 if body.enabled else 0)
    if body.cron:
        if not croniter.is_valid(body.cron):
            raise HTTPException(400, "非法 cron")
        sets.append("cron=?")
        params.append(body.cron)
    if body.name:
        sets.append("name=?")
        params.append(body.name)
    if not sets:
        raise HTTPException(400, "无字段更新")
    sets.append("updated_at=?")
    params += [_now_iso(), jid]
    if not db.execute(f"UPDATE jobs SET {','.join(sets)} WHERE id=?", tuple(params)):
        raise HTTPException(404, "job not found")
    return {"status": "updated"}


@router.delete("/api/jobs/{jid}")
async def delete_job(jid: str):
    if not db.execute("DELETE FROM jobs WHERE id=?", (jid,)):
        raise HTTPException(404, "job not found")
    return {"status": "deleted"}


@router.post("/api/jobs/{jid}/run")
async def run_job_now(jid: str):
    row = db.query("SELECT * FROM jobs WHERE id=?", (jid,))
    if not row:
        raise HTTPException(404, "job not found")
    await _fire(row[0])
    after = db.query("SELECT last_status,last_result FROM jobs WHERE id=?", (jid,))[0]
    return {"status": after["last_status"], "result": after["last_result"]}


async def _fire(job: dict) -> None:
    """T-14 并发帽：同 job 已有 running 实例时拒绝重入，跳过本轮并记 skipped 事件。

    不更新 last_run/last_status（被跳过不是一次执行结果）；下一轮 tick 仍会判到期，
    长任务结束后的首轮 tick 正常触发。手动 run（run_job_now）同走此门。
    """
    jid = job["id"]
    if jid in _running_jobs:
        db.log_profile_event("cron_run", jid, _CRON_SKIPPED, 0,
                             detail={"kind": job.get("kind"), "name": job.get("name"),
                                     "reason": "already_running"})
        log.warning(f"[cron] job {job.get('name') or jid} 已在运行，跳过本轮触发（already_running）")
        return _CRON_SKIPPED
    _running_jobs.add(jid)
    try:
        return await _fire_once(job)
    finally:
        _running_jobs.discard(jid)


async def _fire_once(job: dict) -> None:
    jid, kind, payload = job["id"], job["kind"], job["payload"]
    t0 = time.monotonic()
    status, result = _CRON_FAIL, None
    try:
        if kind == "shell":
            argv = shlex.split(payload)
            if os.path.basename(argv[0]) not in SHELL_ALLOW:
                result = f"白名单拒绝: {argv[0]}"
            else:
                proc = await asyncio.to_thread(
                    subprocess.run, argv, capture_output=True, text=True,
                    timeout=SHELL_TIMEOUT)
                ok = proc.returncode == 0
                status = _CRON_OK if ok else _CRON_FAIL
                result = (proc.stdout or proc.stderr)[:1000]
        elif kind == "agent_prompt":
            agent = job.get("agent_id") or "jcode"
            chat_fn = _ctx.get("chat_fn")
            if not chat_fn:
                result = "chat 引擎未就绪"
            else:
                trace_id = f"cron-{jid}-{int(t0)}"
                r = await chat_fn(agent, payload, trace_id)
                status = _CRON_OK if r.get("success") else _CRON_FAIL
                # T-14 预算计量：接现成 modelcalls.record（不自造账本）。
                # 仅当适配器回了真实 usage 才记——无 usage 时记一行 0 token 等于用假数
                # 冒充计量（modelcalls.record 的「行本身是证据」口径只适用于 llm.py
                # manager 调用）。scene 取 "other"：modelcalls.SCENES 白名单无 cron 场景
                # （改它须动 modelcalls.py，超出本任务白名单），request_id 保留 cron trace。
                usage = r.get("usage")
                if isinstance(usage, dict) and usage:
                    try:
                        import modelcalls
                        modelcalls.ensure_schema()
                        modelcalls.record(r.get("model") or "unknown", usage, scene="other",
                                          status="success" if r.get("success") else "error",
                                          duration_ms=int((time.monotonic() - t0) * 1000),
                                          request_id=trace_id,
                                          error=(r.get("error") or None) if not r.get("success") else None)
                    except Exception as _e:  # noqa: BLE001 — 计量失败不许带倒执行结果，但必须留痕
                        log.warning(f"[cron] job {job.get('name') or jid} modelcalls 计量失败: {_e!r}")
                result = (r.get("response") or r.get("error") or "")[:1000]
        elif kind == "http":
            import aiohttp
            async with aiohttp.ClientSession() as s:
                async with s.get(payload, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    status = _CRON_OK if resp.status < 400 else _CRON_FAIL
                    result = f"HTTP {resp.status}"
    except subprocess.TimeoutExpired:
        result = f"执行超时 {SHELL_TIMEOUT}s"
    except Exception as e:  # noqa: BLE001
        result = repr(e)[:500]
    # T-14 失败计数：从库里读现值（防 job 快照过期），成功清零、失败 +1。
    try:
        _rows = db.query("SELECT fail_streak FROM jobs WHERE id=?", (jid,))
        _prev_streak = int((_rows[0].get("fail_streak") or 0)) if _rows else 0
    except Exception as e:  # noqa: BLE001 — 存量库未 ensure_schema 时的兜底（见下方 UPDATE fallback）
        log.warning(f"[cron] job {job.get('name') or jid} 读取 fail_streak 失败，按快照值计: {e!r}")
        _prev_streak = int(job.get("fail_streak") or 0)
    fail_streak = 0 if status == _CRON_OK else _prev_streak + 1
    escalated = fail_streak >= FAIL_STREAK_ESCALATE_AT
    try:
        db.execute("UPDATE jobs SET last_run=?, last_status=?, last_result=?, fail_streak=?, updated_at=? WHERE id=?",
                   (_now_iso(), status, result, fail_streak, _now_iso(), jid))
    except Exception as e:  # noqa: BLE001 — 列缺失（未跑 ensure_schema 的存量库）退回旧 UPDATE，计数只留事件 detail
        log.warning(f"[cron] job {job.get('name') or jid} 写 fail_streak 失败，退回旧列更新: {e!r}")
        db.execute("UPDATE jobs SET last_run=?, last_status=?, last_result=?, updated_at=? WHERE id=?",
                   (_now_iso(), status, result, _now_iso(), jid))
    detail = {"kind": kind, "name": job.get("name"), "fail_streak": fail_streak}
    if escalated:
        detail["escalated"] = True
        log.warning(f"[cron] job {job.get('name') or jid} 连续失败 {fail_streak} 次（≥{FAIL_STREAK_ESCALATE_AT}），已升级可见")
    db.log_profile_event("cron_run", jid, status,
                         int((time.monotonic() - t0) * 1000),
                         detail=detail)
    return status


async def _tick_once() -> None:
    """单轮扫描：到期判定（逐 job 隔离）+ 并发触发（gather 异常隔离）。

    抽出为独立协程供 L0 直接驱动一轮；_tick_loop 只负责循环与兜底。
    """
    now = datetime.now()
    due = []
    for job in db.query("SELECT * FROM jobs WHERE enabled=1"):
        try:
            base = (datetime.fromisoformat(job["last_run"])
                    .astimezone().replace(tzinfo=None)
                    if job["last_run"]
                    else now.replace(second=0, microsecond=0))
            nxt = croniter(job["cron"], base).get_next(datetime)
            if nxt <= now:
                due.append(job)
        except Exception as e:  # noqa: BLE001 — 单 job 判定失败不许拖住本轮其余 job，但必须留痕
            log.warning(f"[cron] job {job.get('name') or job.get('id')} 到期判定失败（跳过本轮）: {e!r}")
            continue
    # 并发触发 + 异常隔离：串行 await 时一个 job 抛错会拖住本轮其余 job 的调度，
    # 且异常被 continue 吞掉、无日志，事后无从判断是哪个 job 没跑。
    if due:
        res = await asyncio.gather(*(_fire(j) for j in due), return_exceptions=True)
        for job, r in zip(due, res):
            if isinstance(r, BaseException):
                log.warning(f"[cron] job {job.get('name') or job.get('id')} 触发失败: {r!r}")


async def _tick_loop():
    """本地时区语义的分钟级 tick：last_run 早于本分钟窗口内应有触发点则执行"""
    while True:
        try:
            await _tick_once()
        except Exception:  # noqa: BLE001 — T-14：不再静默 pass；记日志后继续下一轮扫其它 job
            log.exception("[cron] tick 异常（本轮已中断，继续下一轮）")
        await asyncio.sleep(TICK_S)


def start_engine():
    global _engine_task
    if _engine_task is None or _engine_task.done():
        _engine_task = asyncio.create_task(_tick_loop())
