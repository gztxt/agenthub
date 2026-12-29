"""常量 + 基础工具（时间 / 缓存 / 脱敏 / token / HTTP 头）。被其余全部模块依赖，自身不 import 本包任何模块。

由 `src/refscout.py` 按拆分计划 §3.1 机械切出（纯搬运，无行为变更）。

**跨模块引用一律走模块属性**（`_rc_rank._enrich(...)` 而非 `from refscout_rank import _enrich`）：
名字绑定是拷贝，给某个模块打补丁时拷贝不会跟着变 —— 2026-10-31 实测踩过（5 条红）。
"""
from __future__ import annotations

from __future__ import annotations
import base64
import concurrent.futures as futures
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
import chain_judge
import db
import llm
import outbound
import tdai_client
import ghsettings
from config import config

log = logging.getLogger(__name__)


GH_API = 'https://api.github.com'
UA = 'agenthub-refscout/1.0'
CACHE_TTL_SEARCH = 7 * 86400
CACHE_TTL_ENRICH = 86400
CACHE_TTL_SOURCE = 6 * 3600
SOURCE_PAGE = 100
SOURCE_MAX_REPOS = 300
SOURCE_BONUS = 0.06
CACHE_README_CHARS = 6000
MAX_CANDIDATES = 8
ENRICH_LIMIT = 12
LIST_EXPAND_LISTS = 4
LIST_EXPAND_SUBPAGES = 12
LIST_EXPAND_PER_LIST = 30
LIST_EXPAND_TOTAL = 80
LIST_EXPAND_THREADS = 4
LIST_SIGNAL_LINKS = 8
SEARCH_PER_PAGE = 10
CARD_TTL_DAYS = 30
JOB_KEEP_DAYS = 14
LIST_RE = re.compile('awesome|curated|list of|\\bbooks?\\b|tutorial|course|roadmap|cheat|interview|examples?$', re.I)
DOC_RE = re.compile('docs?$|documentation|wiki|handbook|guide', re.I)
ARCH_TERMS = ('architecture', 'design', 'trade-off', 'tradeoff', 'why we', 'rationale', 'adr')
GPL_RE = re.compile('gpl|agpl', re.I)
STOP = {'the', 'and', 'for', 'with', 'from', 'your', 'this', 'that', 'into', 'over', 'based', 'using', 'simple', '基于', '实现', '支持', '一个', '以及', '相关'}
FALLBACK_CN = {'端口转发': 'port forwarding', '终端': 'terminal', '会话': 'session', '技能': 'skill', '检索': 'search', '扫描': 'scan', '缓存': 'cache', '转发': 'forward', '网关': 'gateway', '记忆': 'memory', '索引': 'index', '调用': 'invoke', '记录': 'record', '分析': 'analyze', '调度': 'scheduler', '任务': 'task', '审计': 'audit', '权限': 'permission', '配额': 'quota', '限流': 'rate limit', '消息': 'message', '队列': 'queue'}
SYNONYMS = {'health': ['healthcheck', 'health check', 'liveness', 'readiness', 'uptime', 'status page'], 'probe': ['healthcheck', 'health check', 'liveness', 'readiness'], 'uptime': ['status page', 'availability', 'monitoring', 'healthcheck'], 'monitor': ['monitoring', 'observability', 'watchdog', 'alerting'], 'monitoring': ['observability', 'watchdog', 'alerting', 'uptime'], 'watchdog': ['supervisor', 'healthcheck', 'auto restart', 'monitoring'], 'cron': ['crontab', 'cron expression', 'scheduler', 'scheduling'], 'scheduler': ['scheduling', 'job scheduler', 'cron', 'task scheduling', 'job queue'], 'scheduling': ['scheduler', 'cron', 'job scheduler', 'task queue'], 'task': ['job', 'worker', 'queue', 'task queue'], 'queue': ['task queue', 'job queue', 'message queue', 'worker'], 'search': ['search engine', 'full-text search', 'full text search', 'query'], 'engine': ['search engine', 'index engine'], 'index': ['indexing', 'inverted index'], 'indexing': ['inverted index', 'index engine', 'full-text search'], 'terminal': ['tty', 'pty', 'console', 'shell', 'web terminal'], 'websocket': ['socket', 'realtime', 'sse', 'server-sent events'], 'pty': ['tty', 'pseudo terminal', 'terminal emulator'], 'port': ['port forwarding', 'tunnel'], 'forwarding': ['port forwarding', 'tunnel', 'relay'], 'llm': ['language model', 'ai gateway', 'model gateway'], 'gateway': ['proxy', 'router', 'api gateway', 'reverse proxy'], 'proxy': ['gateway', 'relay', 'router'], 'router': ['routing', 'gateway', 'proxy'], 'failover': ['fallback', 'load balancing', 'retry', 'high availability'], 'cache': ['caching', 'memoization', 'key value store'], 'auth': ['authentication', 'oauth', 'sso']}
SCHEMA = "\nCREATE TABLE IF NOT EXISTS ref_cards (\n    id            TEXT PRIMARY KEY,\n    module        TEXT NOT NULL,\n    keywords      TEXT NOT NULL,          -- JSON array\n    lang          TEXT,\n    status        TEXT NOT NULL,          -- lexical|reranked|lexical_fallback\n    as_of         TEXT NOT NULL,\n    next_refresh  TEXT NOT NULL,\n    elapsed_s     REAL,\n    auto_refresh  INTEGER NOT NULL DEFAULT 1,\n    meta          TEXT NOT NULL,          -- JSON：arms / cache / rerank / degraded\n    candidates    TEXT NOT NULL,          -- JSON array\n    diff          TEXT,                   -- JSON：刷新时的新增/移除/变更\n    md            TEXT NOT NULL,\n    created_at    TEXT NOT NULL,\n    updated_at    TEXT NOT NULL\n);\nCREATE INDEX IF NOT EXISTS idx_ref_cards_module ON ref_cards(module);\nCREATE TABLE IF NOT EXISTS ref_jobs (\n    id          TEXT PRIMARY KEY,\n    card_id     TEXT,\n    module      TEXT NOT NULL,\n    payload     TEXT NOT NULL,\n    status      TEXT NOT NULL,            -- queued|running|done|failed\n    stage       TEXT NOT NULL DEFAULT '',\n    error       TEXT,\n    created_at  TEXT NOT NULL,\n    started_at  TEXT,\n    finished_at TEXT\n);\nCREATE INDEX IF NOT EXISTS idx_ref_jobs_status ON ref_jobs(status);\nCREATE TABLE IF NOT EXISTS ref_sources (\n    id          TEXT PRIMARY KEY,\n    kind        TEXT NOT NULL,            -- owner|repo|starred\n    value       TEXT NOT NULL,            -- gztxt | gztxt/agenthub | gztxt（星标）\n    label       TEXT NOT NULL DEFAULT '',\n    enabled     INTEGER NOT NULL DEFAULT 1,\n    created_at  TEXT NOT NULL,\n    synced_at   TEXT,\n    repo_count  INTEGER NOT NULL DEFAULT 0,\n    last_error  TEXT\n);\n-- 唯一键必须带 kind：同一个 `gztxt` 既可能是「他的仓」也可能是「他标星的仓」，\n-- 两者候选集完全不同，按 value 去重会把后者静默吞掉。\nDROP INDEX IF EXISTS idx_ref_sources_value;\nCREATE UNIQUE INDEX IF NOT EXISTS idx_ref_sources_kind_value ON ref_sources(kind, value);\n"
_POOL = futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix='refscout')
_INFLIGHT: Dict[str, str] = {}
_INFLIGHT_LOCK = threading.Lock()
_token_cache: Dict[str, Any] = {'value': '', 'at': 0.0}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

def _plus_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec='seconds')

def recover_stale_jobs() -> int:
    """启动回收：上次进程被杀/重启时在途的 queued/running 任务永远不会再跑，
    批量标 failed 收口（2026-12-29 清理 12 条陈旧 running 时加的治本项）。
    只在 ensure_schema（hub 启动）调用，此时线程池尚无本进程任务，安全。"""
    return db.execute(
        "UPDATE ref_jobs SET status='failed', stage='error', finished_at=?, "
        "error='stale: hub 重启遗留，无在途进程（启动回收）' "
        "WHERE status IN ('queued','running')", (_now(),))

def ensure_schema() -> None:
    db.execute_script(SCHEMA)
    recover_stale_jobs()
    # 2026-10-31：长期知识库（ref_repo_kb）同批建表 —— 检索垫池用它，缺表等于白跑一轮
    import refscout_kb
    refscout_kb.ensure_schema()

def token() -> str:
    """DB（设置页）→ env → token 文件首行。**真值不出本函数**。"""
    if _token_cache['value'] and time.time() - _token_cache['at'] < 60:
        return _token_cache['value']
    tok = ''
    try:
        tok = ghsettings.db_get('token') or os.getenv('GITHUB_TOKEN', '')
    except Exception:
        tok = os.getenv('GITHUB_TOKEN', '')
    if not tok:
        try:
            tok = ghsettings.token_file().read_text(encoding='utf-8', errors='ignore').splitlines()[0].strip()
        except (OSError, IndexError):
            tok = ''
    tok = (tok or '').strip()
    _token_cache.update({'value': tok, 'at': time.time()})
    return tok

def _scrub(text: str) -> str:
    try:
        return tdai_client.scrub(text, token())[:400]
    except Exception:
        return ''

def _cache_dir() -> str:
    p = config.data_dir / 'refscout-cache'
    p.mkdir(parents=True, exist_ok=True)
    return str(p)

def _cache_path(url: str) -> str:
    return os.path.join(_cache_dir(), hashlib.sha1(url.encode()).hexdigest() + '.json')

def cache_get(url: str, ttl_s: int):
    p = _cache_path(url)
    try:
        if time.time() - os.path.getmtime(p) > ttl_s:
            return None
        with open(p, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None

def cache_put(url: str, payload) -> None:
    try:
        tmp = _cache_path(url) + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(payload, fh)
        os.replace(tmp, _cache_path(url))
    except OSError:
        pass
    else:
        # T-34：写路径顺带做轮换（每 N 次算一次；默认报告模式不删文件）。
        # 缓存增长只由写入驱动，挂这里成本与数据量成正比，不用定时器空转。
        try:
            maybe_prune()
        except Exception:  # noqa: BLE001 —— 轮换失败绝不能影响取数
            pass

def cache_stats() -> Dict[str, Any]:
    d = _cache_dir()
    try:
        files = [os.path.join(d, f) for f in os.listdir(d) if f.endswith('.json')]
        size = sum((os.path.getsize(f) for f in files))
        return {'files': len(files), 'bytes': size, 'dir': d}
    except OSError:
        return {'files': 0, 'bytes': 0, 'dir': d}


# ── T-34 缓存轮换（2026-12-13）────────────────────────────────────────
#: 实测 2,986 文件 / 562MB，此前**只进不出**：`cache_get` 只看 mtime TTL，
#: 过期条目永远不删 ⇒ 目录随使用时长单调增长（root 盘只有 63G，见 MEMORY 判例）。
#: 两道闸：
#:   ① 超龄：默认 7 天。缓存 TTL 在各调用点是分钟级（`ttl_s` 参数），7 天前的
#:      条目业务上肯定不会再命中，留着纯占盘；
#:   ② 超量：默认 1024MB 上限，超了按 mtime **最旧优先**删到 watermark（90%），
#:      避免「刚过线删一个、下一轮又过线」的抖动。
#: 默认**报告模式**（`REFSCOUT_CACHE_PRUNE_APPLY` 不为 1 只算不删）：
#: 删除不可逆，先让删除计数进日志与 `cache_stats()` 观察一段再翻开关。
CACHE_CAP_MB = float(os.getenv('REFSCOUT_CACHE_CAP_MB', '1024') or 1024)
CACHE_MAX_AGE_H = float(os.getenv('REFSCOUT_CACHE_MAX_AGE_H', '168') or 168)
CACHE_PRUNE_APPLY = (os.getenv('REFSCOUT_CACHE_PRUNE_APPLY', '0') == '1')
CACHE_PRUNE_EVERY = int(os.getenv('REFSCOUT_CACHE_PRUNE_EVERY', '200') or 200)
PRUNE_WATERMARK = 0.9

_LAST_PRUNE: Dict[str, Any] = {'at': None, 'applied': False, 'deleted': 0,
                               'bytes_freed': 0, 'reason': 'never'}
_puts_since_prune = 0
_prune_lock = threading.Lock()


def _scan_cache(d: str) -> List[Tuple[str, float, int]]:
    """列出缓存目录里的 (path, mtime, size)。`.tmp` 也返回，由 prune 单独清。"""
    out: List[Tuple[str, float, int]] = []
    for name in os.listdir(d):
        p = os.path.join(d, name)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if not (name.endswith('.json') or name.endswith('.tmp')):
            continue
        out.append((p, st.st_mtime, st.st_size))
    return out


def prune_cache(cap_bytes: Optional[int] = None, max_age_s: Optional[float] = None,
                apply: Optional[bool] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """按「先超龄、后超量」挑出要删的文件；`apply=False` 只算不删（报告模式）。

    返回**删除计划本身**（各档计数 + 可腾出的字节），报告模式下用户能先看清
    「会删什么、腾多少」，而不是只拿到一个总数。`.tmp` 是 `cache_put` 半截写入的
    残留（进程被杀时留下），永远没有价值，随同清理。
    """
    now = time.time() if now is None else float(now)
    cap = int(CACHE_CAP_MB * 1024 * 1024) if cap_bytes is None else int(cap_bytes)
    max_age = float(CACHE_MAX_AGE_H * 3600) if max_age_s is None else float(max_age_s)
    do_apply = CACHE_PRUNE_APPLY if apply is None else bool(apply)
    d = _cache_dir()
    try:
        entries = _scan_cache(d)
    except OSError as exc:
        return {'ok': False, 'error': '%s: %s' % (type(exc).__name__, str(exc)[:160])}

    jsons = sorted([e for e in entries if e[0].endswith('.json')], key=lambda e: e[1])
    tmps = [e[0] for e in entries if e[0].endswith('.tmp')]
    size_of = {p: s for p, _, s in entries}
    total = sum(s for _, _, s in jsons)

    expired = [p for p, m, _ in jsons if now - m > max_age]
    kept = [(p, m, s) for p, m, s in jsons if p not in set(expired)]
    kept_bytes = sum(s for _, _, s in kept)
    over_cap: List[str] = []
    target = int(cap * PRUNE_WATERMARK)
    if kept_bytes > cap:
        for p, m, s in kept:                 # kept 已按 mtime 升序 = 最旧优先
            if kept_bytes <= target:
                break
            over_cap.append(p)
            kept_bytes -= s

    victims = expired + over_cap
    would_free = sum(size_of.get(p, 0) for p in victims)
    reason = 'under_cap' if not victims else ('expired+over_cap' if expired and over_cap
                                              else 'expired' if expired else 'over_cap')
    out: Dict[str, Any] = {
        'ok': True, 'at': int(now), 'applied': do_apply, 'reason': reason,
        'dir': d, 'cap_bytes': cap, 'max_age_h': round(max_age / 3600, 1),
        'files_before': len(jsons), 'bytes_before': total,
        'expired': len(expired), 'over_cap': len(over_cap),
        'would_delete': len(victims), 'would_free_bytes': would_free,
        'tmp_files': len(tmps), 'deleted': 0, 'bytes_freed': 0,
    }
    if do_apply and (victims or tmps):
        for p in victims + tmps:
            try:
                os.remove(p)
            except OSError:
                continue
            out['deleted'] += 1
            out['bytes_freed'] += size_of.get(p, 0)
        out['remain_files'] = len(jsons) - len(victims)
        out['remain_bytes'] = total - would_free
        log.info('[refscout] 缓存轮换：删 %s 个 / 腾 %.1fMB（%s）',
                 out['deleted'], out['bytes_freed'] / 1048576.0, reason)
    return out


def maybe_prune(force: bool = False) -> Optional[Dict[str, Any]]:
    """每 `CACHE_PRUNE_EVERY` 次写入跑一次轮换（默认报告模式，不删文件）。

    为什么挂在写路径而不是定时器：缓存目录的增长只由写入驱动，写够 N 次
    再算一次，成本与数据量成正比；定时器反而要为空目录空转。
    """
    global _puts_since_prune
    with _prune_lock:
        _puts_since_prune += 1
        if not force and _puts_since_prune < max(1, CACHE_PRUNE_EVERY):
            return None
        _puts_since_prune = 0
        res = prune_cache()
        _LAST_PRUNE.update({k: res.get(k) for k in
                            ('at', 'applied', 'deleted', 'bytes_freed', 'reason')})
        if res.get('would_delete') or res.get('tmp_files'):
            log.info('[refscout] 缓存轮换计划：%s 个待删 / 可腾 %.1fMB（apply=%s）',
                     res['would_delete'], res['would_free_bytes'] / 1048576.0,
                     res['applied'])
        return res


def cache_stats() -> Dict[str, Any]:
    """缓存体量与轮换状态（供 /api/refscout 与排查用）。

    带上 `cap_bytes` / `over_cap` / `last_prune`：只看 `bytes` 无法判断「现在这
    544MB 是健康水位还是已经该轮换了」，那正是 T-34 要消灭的「读数没有判据」。
    """
    d = _cache_dir()
    cap = int(CACHE_CAP_MB * 1024 * 1024)
    try:
        files = [os.path.join(d, f) for f in os.listdir(d) if f.endswith('.json')]
        size = sum((os.path.getsize(f) for f in files))
        return {'files': len(files), 'bytes': size, 'dir': d,
                'cap_bytes': cap, 'over_cap': size > cap,
                'prune_apply': CACHE_PRUNE_APPLY,
                'max_age_h': CACHE_MAX_AGE_H,
                'last_prune': dict(_LAST_PRUNE)}
    except OSError:
        return {'files': 0, 'bytes': 0, 'dir': d, 'cap_bytes': cap,
                'over_cap': False, 'prune_apply': CACHE_PRUNE_APPLY,
                'max_age_h': CACHE_MAX_AGE_H, 'last_prune': dict(_LAST_PRUNE)}


if __name__ == '__main__':
    # 运维入口：`python src/refscout_base.py [--prune] [--apply]`
    # 不带 --apply 时永远只是报告（与默认值一致，避免手抖删缓存）。
    import argparse
    import json as _json
    ap = argparse.ArgumentParser(description='refscout-cache 体检/轮换（默认报告模式）')
    ap.add_argument('--prune', action='store_true', help='算删除计划（默认报告，不删）')
    ap.add_argument('--apply', action='store_true', help='真的删（不可逆）')
    args = ap.parse_args()
    payload = prune_cache(apply=args.apply) if args.prune else cache_stats()
    print(_json.dumps(payload, ensure_ascii=False, indent=2))
