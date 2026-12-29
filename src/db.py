"""SQLite 数据层（借鉴 Agent_Manager telemetry_store 的账本先行设计）

表：
- telemetry_events  Hook 遥测事件账本（append-only，(source,session_id,event) 覆盖式 upsert）
- memories          L1 可检索记忆（分类 fact/decision/constraint/preference）
- memory_docs       L2 近30天工作记忆 / L3 长期 Profile（整文档存储，用户可手写补充）
- chat_sessions     统一对话会话
- chat_messages     统一对话消息
- custom_agents     动态注册的自定义 Agent
- manager_messages  Manager Agent 指挥官会话（含工具步骤）
- asset_audit       资产变更审计（append-only：谁改了哪个资产；detail 落库前脱敏）
"""
import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None

UNIFIED_EVENTS_DDL = """
-- ── T6-01（2026-12-20）统一事件模型 ─────────────────────────────────────
-- 把 profile_events / task_attempts / tasks / telemetry_events / asset_audit
-- 收敛成 13 字段规范事件，只追加；写入/回填见 src/event_model.py。
CREATE TABLE IF NOT EXISTS unified_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    trace_id TEXT,
    project_id TEXT,
    run_id TEXT,
    task_id TEXT,
    attempt_id TEXT,
    agent_id TEXT,
    event_type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    duration INTEGER,
    status TEXT,
    cost REAL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_ue_trace ON unified_events(trace_id, seq);
CREATE INDEX IF NOT EXISTS idx_ue_run ON unified_events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_ue_task ON unified_events(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_ue_attempt ON unified_events(attempt_id, seq);
CREATE INDEX IF NOT EXISTS idx_ue_type ON unified_events(event_type);
CREATE INDEX IF NOT EXISTS idx_ue_ts ON unified_events(timestamp);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS telemetry_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,            -- codex|claude|qoder|workbuddy|...
    session_id TEXT NOT NULL,
    event TEXT NOT NULL,             -- session_usage|hook|...
    cwd TEXT,
    payload TEXT NOT NULL,           -- 原始 JSON
    usage_scope TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(source, session_id, event)
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    layer TEXT NOT NULL DEFAULT 'L1',
    category TEXT NOT NULL DEFAULT 'fact',  -- fact|decision|constraint|preference
    content TEXT NOT NULL,
    source TEXT,                     -- 来源 agent / manual
    session_id TEXT,
    status TEXT NOT NULL DEFAULT 'active',  -- active|superseded|deleted
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_docs (
    layer TEXT PRIMARY KEY,          -- L2|L3
    content TEXT NOT NULL,
    manual TEXT NOT NULL DEFAULT '', -- 用户手写补充（独立保存，清洗不触碰）
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    title TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,              -- user|assistant|tool|error
    content TEXT NOT NULL,
    meta TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS custom_agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'custom',
    kind TEXT DEFAULT 'service',     -- agent|service：agent 才出「终端/对话」入口（v0.13.155）
    command TEXT,
    args TEXT,                       -- JSON array
    working_dir TEXT,
    env TEXT,                        -- JSON object
    port INTEGER,
    endpoint TEXT,
    description TEXT DEFAULT '',
    source TEXT DEFAULT 'manual',    -- manual|scan:docker|scan:systemd
    auto_restart INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manager_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,              -- user|assistant
    content TEXT NOT NULL,
    steps TEXT,                      -- JSON: thought/toolcall/toolresult/answer
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_session ON chat_messages(session_id);
-- P3 事件统一入库（2026-11-09）：转录解析出的结构化事件 append-only 留存，
-- 供后续核查/引用；event_key 由 转录+轮次+类型+源行号 组成，重复轮询 INSERT OR IGNORE。
CREATE TABLE IF NOT EXISTS session_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    session_id TEXT,
    agent_id TEXT NOT NULL,
    transcript TEXT NOT NULL,
    turn_id TEXT,
    seq INTEGER,
    ts TEXT,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sev_session ON session_events(session_id, id);
CREATE INDEX IF NOT EXISTS idx_sev_transcript ON session_events(agent_id, transcript, ts);
CREATE INDEX IF NOT EXISTS idx_mem_status ON memories(status);
CREATE INDEX IF NOT EXISTS idx_mgr_session ON manager_messages(session_id);
CREATE TABLE IF NOT EXISTS profile_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,        -- hub_chat|manager_tool|task_exec|cron_run
    subject TEXT NOT NULL,       -- agent_id / tool / run:task
    trace_id TEXT,
    status TEXT NOT NULL,        -- success|fail
    duration_ms INTEGER,
    detail TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prof_subject ON profile_events(subject);
-- v0.13.27 runlog：/api/runlog 按 source 过滤 + id 游标分页（id<? 而非 OFFSET——
-- append-only 表 OFFSET 翻页越翻越慢，游标恒定代价）。幂等建索引，存量库启动自动补。
CREATE INDEX IF NOT EXISTS idx_prof_source ON profile_events(source, id);
-- T6-02（2026-12-21）：按 trace_id 定向回填（event_model.sync_trace）走索引。
-- 无此索引时每次全表扫 profile_events（实测 17.7 万行/73MB，冷缓存单次 2.0s），
-- 影子 L2 冒烟首次 10s 超时即由此放大；建索引后按 trace 查询为毫秒级。
CREATE INDEX IF NOT EXISTS idx_prof_trace ON profile_events(trace_id);
CREATE TABLE IF NOT EXISTS asset_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_type TEXT NOT NULL,   -- mcp_server|mcp_acl|memory_l1|memory_doc|agent|session|setting
    asset_slug TEXT NOT NULL,   -- server_id / acl_id / mid / L2|L3|batch / agent_id / session_id
    action TEXT NOT NULL,       -- create|update|delete|bind|unbind|rebuild（见 AUDIT_ACTIONS）
    actor TEXT NOT NULL,        -- user:term-token|user:hub-passcode|user:exempt|agent:<slug>|system
    detail TEXT DEFAULT '{}',   -- JSON；落库前过脱敏，**绝不许含凭据原文**
    created_at TEXT NOT NULL,
    -- ── P0-4（v0.13.105）研判三列 ──────────────────────────────────────
    -- 语义**严格限定**为「本事件记载的变更，在 hub 本地是否确实发生了」：
    -- 每个调用点都在变更落库**之后**才调 log_asset_event ⇒ 「这行存在」本身就是
    -- 「变更执行了」的证据。它**不**声明上游（TDAI / 远端 GitHub）效果 ——
    -- 那需要写后核实；核不了就显式传 insufficient，不许默认成 confirmed。
    -- NULL = **未研判**（迁移前的旧行），与 insufficient（判过了、判不了）**分开计数**，
    -- 但两者都让 decisive=False。
    verdict TEXT,               -- confirmed|dismissed|insufficient，NULL=未研判
    severity TEXT,              -- info|warn|high，NULL=未定级
    confidence REAL,            -- 0..1；不可判定时**不给假刻度**，留 NULL
    -- ── P2 A11（v0.13.120）Trace 因果链 ────────────────────────────────
    -- 让审计事件能沿**同一个 trace_id** 与 `profile_events`/`tasks` 排进一条链
    -- （手册 A11：模型/状态/Action/Artifact/Verifier/Outcome 同一条 trace）。
    -- **NULL 是诚实值**：调用点没带 trace 时留空 ⇒ `traceview` 计入 `orphans` 如实报断链，
    -- **绝不**按时间就近归并（那是凭空造因果）。
    trace_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_asset ON asset_audit(asset_type, asset_slug);
CREATE INDEX IF NOT EXISTS idx_audit_created ON asset_audit(created_at);
-- ⚠ v0.13.120 P2 A11：`trace_id` 的索引**不写在这里** —— 它在 SCHEMA 之后由
-- `_add_column_if_missing` 补列，而 `executescript(SCHEMA)` 在存量库上先跑：
-- 若在此处 `CREATE INDEX ... (trace_id)`，**列还不存在**⇒ 整段迁移抛
-- `OperationalError: no such column`，服务启动即挂。索引一律建在 ALTER 之后（见 init_db）。
""" + UNIFIED_EVENTS_DDL + """
-- v0.13.36 应用级偏好 KV：两项目页收藏/隐藏状态落服务端（此前只在浏览器
-- localStorage，换浏览器/端侧即失效）。键白名单在 prefs.py，不是自由 KV。
CREATE TABLE IF NOT EXISTS app_prefs (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,             -- JSON（形状由 prefs.PrefValue 校验）
    updated_at TEXT NOT NULL
);
-- v0.13.59 终端会话录制（PT-20260927-16）：pty I/O 落盘 + 回放。
-- 独立表（不混 chat_messages），**不进备份链**（运行时库在 agenthub/data 与 /vol1）。
-- data 列是**已脱敏**字节 —— redact_text 在 term_record 里、落盘前跑，库里不会有凭据原文。
-- 单会话/全局双上限与「触顶即停录并可查」在 term_record.py：静默丢帧会让用户事后
-- 分不清「没发生」和「录不下」，所以 capped 是一等状态，经 /api/term/recording/{sid} 报出。
CREATE TABLE IF NOT EXISTS term_recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    seq INTEGER NOT NULL,        -- 单调序号 = 回放顺序
    ts REAL NOT NULL,            -- epoch
    direction TEXT NOT NULL,     -- out(pty→客户端) | in(客户端→pty)
    data BLOB NOT NULL,          -- 已脱敏字节
    bytes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_termrec_sid ON term_recordings(session_id, seq);
-- v0.13.101：给 ts 补索引。保留期清理 `DELETE ... WHERE ts < ?` 原来走
-- SCAN term_recordings（无 ts 索引可用），实测生产库 48万行/160MB 时
-- 单次 77~90ms，且它跑在会话收尾路径上（_cleanup → recorder.close → sweep，
-- 同步调用）⇒ 每关一个会话就独占事件循环近百毫秒。加索引后 EXPLAIN 从
-- SCAN 变 SEARCH USING INDEX idx_termrec_ts，同一查询实测 57.5ms → 0.08ms。
-- 既存库由 init_db 的 executescript(SCHEMA)幂等补建，不需要迁移脚本。
CREATE INDEX IF NOT EXISTS idx_termrec_ts ON term_recordings(ts);
-- v0.13.101：录制预算的**计数表**（单行）+ 两个触发器。彻底消除
-- `SELECT SUM(bytes) FROM term_recordings`——那条查询无索引可用，EXPLAIN 恒为
-- SCAN term_recordings，实测生产库 48 万行 / 160MB 时单次 108~434ms（冷热差异
-- 来自 page cache），而它被同步调在 asyncio 事件循环里 ⇒ 每次建会话
-- （Recorder.__init__ 先 DELETE 同sid 再算预算）都独占事件循环上百毫秒。
--
-- 为什么用触发器而不是「应用层增量维护」：应用层维护必须保证
-- 「每一次 INSERT/DELETE 都恰好更新一次计数」，漏一处就永久偏差，而漏掉的
-- 那一处**不报错**（预算判据只会慢慢失真）。触发器在**数据库侧**做这件事，
-- 写入与计数更新在同一个事务里，不可能各走各的。
-- 实测代价（48 万行库上量）：INSERT+commit p50 0.043ms → 0.063ms，
-- 每帧多 0.02ms，相对 pty 读循环里 5ms 的合并窗口可忽略。
--
-- `CHECK(v >= 0)` 是**故意的**：一旦出现「减得比加得多」就当场报错，
-- 而计数器漂成负数会让预算判据永久失效（每次都以为还有空间）。
-- 宁可炸也不要静默说假话。
CREATE TABLE IF NOT EXISTS term_rec_meta (
    k TEXT PRIMARY KEY,
    v INTEGER NOT NULL
);
-- v0.13.x 用户与按功能授权（2026-11-07 用户裁定新增）。此前全 hub 只有 .env 的
-- 2026-11-07 C 档：两把共享 token（TERM_TOKEN/HUB_PASSCODE）已废弃，全站单一登录态。三张表：
--   users            用户主档（username 唯一、is_admin）
--   user_credentials 每用户多 token；**只存 sha256，绝不存明文/可逆**
--   user_perms       每用户按「菜单节点 id」授权（module=NAV 节点；admin 绕过）
-- 兼容期口径：.env 的旧 token 命中 = 全模块（users.resolve_token 返 compat=True），
-- 保证零行为变化（军规「新能力不换旧默认」）。
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0,
    pw_hash TEXT NOT NULL DEFAULT '',   -- 2026-11-07 密码登录：pbkdf2_sha256$salt$hash；空串=未设密码（只能走 token）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_credentials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    token_hash TEXT NOT NULL,          -- sha256 hex；明文只在签发回包出现一次
    name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    revoked_at TEXT                    -- NULL=有效；非 NULL=已吊销（保留行供审计）
    ,expires_at TEXT                   -- NULL=永不过期；非空=ISO8601 UTC 到期时间
);
CREATE INDEX IF NOT EXISTS idx_usercred_hash ON user_credentials(token_hash);
CREATE TABLE IF NOT EXISTS user_perms (
    user_id INTEGER NOT NULL,
    module TEXT NOT NULL,              -- 菜单节点 id（见 users.py MODULE_TOP/SYS/SET + agent.id）
    PRIMARY KEY (user_id, module)
);
-- 2026-11-07 菜单配置表（借鉴 LangChat AigcMenu 的「菜单=实体」思想，但**不搬**其
-- parentId 递归树/前端组件路径那套中后台路由机制——本机 hub 菜单是「叶子节点 +
-- 固定四组」，不需要递归树）。作用：把「可授权的模块清单」从 users.py 硬编码
-- （MODULE_TOP/SYS/SET + agent.id）升级为 DB 可维护：新增菜单页不用再改代码，
-- 插一行即被授权面自动收录。表空时 users.py 回落硬编码（零行为变化）。
CREATE TABLE IF NOT EXISTS menu_items (
    module TEXT PRIMARY KEY,           -- 与 user_perms.module / 前端 NAV 节点 id 一致
    label TEXT NOT NULL DEFAULT '',    -- 展示名（如「终端口令」）
    icon TEXT NOT NULL DEFAULT '',     -- sprite id（如 'terminal'）
    grp TEXT NOT NULL DEFAULT 'system',-- 组：top|agents|infra|system|settings
    order_no INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,  -- 0=隐藏（不删除，可重新启用）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- P1 命令幂等回执（借鉴 t3code `INSERT … ON CONFLICT(command_id) DO NOTHING
-- RETURNING` + 重放回执思路，只借逻辑不抄代码）。覆盖「对外派发动作」这一层：
-- `command_id` 是稳定去重键（见 tasks_runner._command_id_for），一行 = 一次
-- 「已派发」声明，**写一次不再 UPDATE** ⇒ 重放永远拿到首次回执。
-- 幂等建表：存量库启动自动补，不动任何既有行（SCHEMA 用 CREATE ... IF NOT EXISTS，
-- 与其余表同款；不靠 ALTER，故无「列还不存在就建索引」的迁移陷阱）。
CREATE TABLE IF NOT EXISTS command_receipts (
    command_id TEXT PRIMARY KEY,       -- 稳定去重键：run:task:attempt
    run_id TEXT NOT NULL,
    action TEXT NOT NULL,              -- 外部动作种类，如 dispatch_chat
    result_json TEXT,                  -- 派发声明；写一次不改，保证重放回执一致
    created_at TEXT NOT NULL
);
-- T2-04：重复派发命中记录（重放命中回执时落一行，不改 command_receipts 首行，
-- 保证「重放拿到与首次逐字相同的回执」这一既有契约不被破坏）。
CREATE TABLE IF NOT EXISTS command_receipt_duplicates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    command_id TEXT NOT NULL,
    run_id TEXT,
    action TEXT,
    detected_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipt_dup_cmd ON command_receipt_duplicates(command_id);
CREATE TRIGGER IF NOT EXISTS trg_termrec_ins AFTER INSERT ON term_recordings BEGIN
    INSERT INTO term_rec_meta(k, v) VALUES('total_bytes', NEW.bytes)
    ON CONFLICT(k) DO UPDATE SET v = v + NEW.bytes;
END;
CREATE TRIGGER IF NOT EXISTS trg_termrec_del AFTER DELETE ON term_recordings BEGIN
    UPDATE term_rec_meta SET v = v - OLD.bytes WHERE k = 'total_bytes';
END;
"""


def _add_column_if_missing(conn: sqlite3.Connection, table: str, col: str, decl: str) -> None:
    """上游 telemetry_store.rs 的幂等迁移模式"""
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def add_missing_columns(table: str, columns) -> list:
    """幂等补列：PRAGMA 检查 + 逐列 ALTER 在同一把 `_lock` 内完成。

    2026-12-20（T2-01）：原先 tasks.ensure_schema / cost_backfill.ensure_schema 各自
    「查表 → 循环 ALTER」跨多次加锁，后台 cost-backfill 线程与请求线程并发补列时
    两边都看到缺列，后到者撞 `duplicate column name`。整段持锁后对同连接串行。
    返回本次实际新增的列名列表（已存在则为空 = 幂等）。
    """
    added = []
    with _lock:
        have = {r[1] for r in _conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in columns:
            if col not in have:
                _conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                added.append(col)
        if added:
            _conn.commit()
    return added


def init_db(path: Path, *, migrate: bool = True,
            busy_timeout_ms: int = 5000) -> None:
    """打开主库。migrate=True（默认，hub 主进程）：完整迁移段。

    migrate=False（离线脚本轻打开，2026-12-29 dataset-sync 修复）：只 connect
    + PRAGMA，跳过 wal_checkpoint / executescript(SCHEMA) / 补列 / 回填 UPDATE。
    原因：离线脚本与运行中的 hub 同库，完整 init_db 的无条件写事务抢写锁，
    busy_timeout 内拿不到即 `database is locked` 退出（近 7 天 dataset-sync
    5 次死于此）。轻打开不拿写锁；脚本自身的表由各自 ensure_schema 建。
    前提：库已由 hub 完整 init 过（生产库恒成立）；全新空库轻打开不建表。
    busy_timeout_ms：离线脚本传 60000 止血（等锁而非撞锁退出）。
    """
    global _conn
    path.parent.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(str(path), check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    # ── T05-1（v0.13.16）：把 PRAGMA 从「靠默认值」改成「写死在这一行」───────
    # 0924 方案 v2 提的四个 PRAGMA，**实测后只采纳三个**，因为其中一个本来就有：
    #   busy_timeout：新连接实测已经回 5000 —— 不是本文件设的，是 Python 3.11
    #     `sqlite3.connect(timeout=5.0)` 的默认值。所以“撞锁就 BUSY”的担心不成立；
    #     但把它从「标准库默认」提升为**本仓写死**仍是净收益：换 Python 版本或改
    #     connect() 参数时不会被静默抹掉。
    #   foreign_keys：实测 0（OFF）。SCHEMA 实测 **0 处 REFERENCES/FOREIGN KEY**，
    #     所以打开它今天不会打断任何写入；不打开的代价是「将来加外键时静默不生效」。
    #   synchronous：实测 2=FULL。WAL 下每次 commit 等 fsync，而本机是 NAS；
    #     本库装的是 telemetry/画像/聊天记录（非不可丢数据），NORMAL 是 WAL 的推荐搭配。
    #     ⚠ 这是耐久语义的取舍：断电时可能丢最后几个已提交事务（库不会坏）。
    _conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    _conn.execute("PRAGMA foreign_keys=ON")
    _conn.execute("PRAGMA synchronous=NORMAL")
    if not migrate:
        return
    # WAL 实测长期不回落（生产主库 1.1MB 而 -wal 4.0MB），原因是**没有任何 checkpoint 触发点**。
    # 只在启动时收一次：运行期做 TRUNCATE 会与写者抢锁，而 hub 有 4 个后台循环在写。
    # 失败绝不打断启动 —— checkpoint 是优化，不是正确性前提。
    try:
        _conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError as e:  # noqa: BLE001
        log.warning(f"[db] wal_checkpoint 跳过（不影响启动）：{type(e).__name__}: {e}")
    with _lock:
        _conn.executescript(SCHEMA)
        # S2 画像/追踪列（存量库自动迁移）
        _add_column_if_missing(_conn, "telemetry_events", "trace_id", "TEXT")
        _add_column_if_missing(_conn, "telemetry_events", "duration_ms", "INTEGER")
        _add_column_if_missing(_conn, "telemetry_events", "status", "TEXT")
        # T6-02：trace_id 是 ALTER 补列 ⇒ 索引必须建在补列之后（同 idx_audit_trace）
        _conn.execute("CREATE INDEX IF NOT EXISTS idx_tel_trace ON telemetry_events(trace_id)")
        _add_column_if_missing(_conn, "custom_agents", "source", "TEXT DEFAULT 'manual'")
        # v0.13.155（2026-10-25 用户令「装了新 agent 不许再手动补」）：扫描登记的
        # CLI Agent 与 docker/systemd 扫码项共用一张表，靠 kind 分流。
        # 存量行一律 service（它们原本就按 service 渲染），不回填不改语义。
        _add_column_if_missing(_conn, "custom_agents", "kind", "TEXT DEFAULT 'service'")
        # v0.13.156 能力矩阵：扫描登记时探一次「有没有 Web 原生界面」，结论落这里
        # （JSON: {"ui_state","ui_note"}）。存量的 NULL 表示**还没判过**，由
        # agentscan.backfill_caps() 在扫描轮次补，不在此处编造默认值。
        _add_column_if_missing(_conn, "custom_agents", "caps", "TEXT")
        # P0-4（v0.13.105）：asset_audit 研判三列。存量库交给 ALTER 幂等补，
        # **不动任何既有行**（旧行的 verdict 保持 NULL = 未研判，这是诚实的，
        # 比回填一个 confirmed 强 —— 回填等于替历史编证据）。
        _add_column_if_missing(_conn, "asset_audit", "verdict", "TEXT")
        _add_column_if_missing(_conn, "asset_audit", "severity", "TEXT")
        _add_column_if_missing(_conn, "asset_audit", "confidence", "REAL")
        # P2 A11（v0.13.120）：asset_audit 补 trace_id。存量库交给 ALTER 幂等补，
        # **旧行的 trace_id 保持 NULL** —— 那是「这条旧审计发生过，但当时没记 trace」的
        # 诚实表达；回填成某个值＝替历史编因果。traceview 把 NULL 计 orphans。
        _add_column_if_missing(_conn, "asset_audit", "trace_id", "TEXT")
        _conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_trace ON asset_audit(trace_id)")
        # ── v0.13.161 统一归档层（PT-20261025-11）──────────────────────────
        # memories 表补四列：content_hash（精确去重键）/ simhash（近似去重，64 位）/
        # superseded_by（被谁取代，矛盾链指针；NULL=上限淘汰）/ kind（distilled|manual）。
        # 索引用在质量门的热路径：同 (agent, category) 活跃行里找近似重复，
        # 以及每 agent 活跃计数（上限淘汰）。建在 ALTER 之后（见 137 行注释）。
        for _col, _decl in (("content_hash", "TEXT"), ("simhash", "INTEGER"),
                            ("superseded_by", "INTEGER"), ("kind", "TEXT")):
            _add_column_if_missing(_conn, "memories", _col, _decl)
        # T5-02 记忆字段扩展（2026-12-20）：存量 memories 表幂等补列。
        # memory_id 是稳定外部标识，旧行用 'mem-<id>' 回填（由主键派生，不是
        # 编造事实）；其它新字段无依据时保持 NULL，version 默认 1。
        for _col, _decl in (
            ("memory_id", "TEXT"),
            ("source_ref", "TEXT"),
            ("project_id", "TEXT"),
            ("agent_id", "TEXT"),
            ("confidence", "REAL"),
            ("version", "INTEGER NOT NULL DEFAULT 1"),
            ("expires_at", "TEXT"),
        ):
            _add_column_if_missing(_conn, "memories", _col, _decl)
        # 计数短路：无待回填行时不发 UPDATE —— 即使 0 行命中也要拿写锁，
        # 与离线脚本/后台 loop 撞锁（dataset-sync locked 根因之一）。
        _pending = _conn.execute(
            "SELECT COUNT(*) FROM memories "
            "WHERE memory_id IS NULL OR memory_id=''").fetchone()[0]
        if _pending:
            _conn.execute(
                "UPDATE memories SET memory_id='mem-' || CAST(id AS TEXT) "
                "WHERE memory_id IS NULL OR memory_id=''")
        _conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_memory_id "
                      "ON memories(memory_id) WHERE memory_id IS NOT NULL")
        _conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_arch_dedup "
                      "ON memories(layer, source, category, status)")
        _conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_arch_hash "
                      "ON memories(layer, content_hash)")
        # 2026-11-07 密码登录：存量 users 表补 pw_hash 列（旧库无此列时幂等补建；
        # 旧行 pw_hash='' 表示「未设密码、只能走 token」——诚实表达，不回填假密码。
        _add_column_if_missing(_conn, "users", "pw_hash", "TEXT NOT NULL DEFAULT ''")
        # P0-2（2026-11-09）：会话 scope 白名单。NULL = 沿用现行（admin 全通 /
        # 普通用户按 user_perms），非 NULL = JSON 数组形式的显式 scope 白名单。
        # 存量行一律 NULL，不回填 —— 回填等于替历史编造授权。
        _add_column_if_missing(_conn, "user_credentials", "scopes", "TEXT")
        # P2（2026-12-08）：token 过期时间。NULL = 永不过期（**存量 197 行一律 NULL，
        # 不回填** —— 回填等于替历史编造过期时间）；非空 = ISO8601 UTC，校验时过期即无效。
        # 为什么默认 NULL 而不是给个期限：收紧默认值会当场让所有在用机器 token 失效。
        _add_column_if_missing(_conn, "user_credentials", "expires_at", "TEXT")
        # T2-04 幂等回执状态机（2026-12-20）：存量 command_receipts 只补列不动行。
        # 旧行 state 默认 'dispatched'（当时语义就是「已派发」），不编造更细的状态。
        # 原始 5 列 INSERT 仍然合法（新列均可空或有默认值）。
        for _col, _decl in (
            ("state", "TEXT DEFAULT 'dispatched'"),
            ("state_reason", "TEXT"),
            ("updated_at", "TEXT"),
            ("task_id", "TEXT"),
            ("attempt", "INTEGER"),
            ("attempt_id", "TEXT"),
            ("agent_id", "TEXT"),
            ("model", "TEXT"),
            ("external_op", "TEXT"),
            ("detail_json", "TEXT"),
            ("checked_by", "TEXT"),
            ("checked_note", "TEXT"),
            ("checked_at", "TEXT"),
        ):
            _add_column_if_missing(_conn, "command_receipts", _col, _decl)
        _conn.commit()


def is_open() -> bool:
    """当前是否已有连接。**09-24 新增**：`mcpgw.mcp_call` 以前每次都 `init_db()`，
    而 `init_db` 会把全局连接**重指**到传入路径——生产上看不出来（路径相同），
    但在任何进进程测试里，一发 `/mcp/call` 就会把测试的 tmp 库悄悄换成生产库，
    后续写入全落在真库上（本机 09-24 实际就这么污染过一次 mcp_servers/mcp_acl）。
    另一个代价：P0 往 `init_db` 里加了 `wal_checkpoint(TRUNCATE)`，“只在启动时收一次”；
    按次重进等于每次工具调用抢一次 checkpoint，与本仓自己的注释直接相远。"""
    return _conn is not None


def current_path() -> str:
    """当前连接指向的库文件（给测试做“库指向金丝雀”断言用，拿不到则空串）。"""
    if _conn is None:
        return ""
    try:
        return str(_conn.execute("PRAGMA database_list").fetchone()[2])
    except Exception:  # noqa: BLE001
        return ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def query(sql: str, params: tuple = ()) -> list[dict]:
    with _lock:
        cur = _conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def execute(sql: str, params: tuple = ()) -> int:
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return cur.rowcount


def executemany(sql: str, rows) -> int:
    """批量写 + 单次 commit（事件入库一次可能几百行，逐行 commit 会明显拖慢轮询）。"""
    rows = list(rows)
    if not rows:
        return 0
    with _lock:
        cur = _conn.executemany(sql, rows)
        _conn.commit()
        return cur.rowcount


def execute_insert(sql: str, params: tuple = ()) -> int:
    """INSERT 专用：返回 lastrowid。`execute()` 回的是 **rowcount**（INSERT 恒为 1），
    拿它当新行 id 会把关联数据写到 id=1 名下。
    判例（2026-11-07）：users.create_user 用 execute 的返回值建 user_perms，
    实测新建用户的授权全落到 gztxt(id=1) —— 越权面。"""
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return int(cur.lastrowid or 0)


def checkpoint(mode: str = "PASSIVE") -> None:
    """跑一次 WAL 检查点（2026-10-11）。

    调用方是 main.wal_checkpoint_loop（后台定时、走 to_thread），**不是**逐帧写路径：
    SQLite 的自动检查点每积满 wal_autocheckpoint(默认 1000) 页就在「触发它的那条写
    语句」里同步 checkpoint，而 term_record 的每个按键/每帧输出都是一条 INSERT+commit
    ⇒ 实测每 183 帧一次 ~90ms 尖峰，全落在 asyncio 事件循环里（p99 6.9ms → 关自动后
    0.17ms）。所以 hub 主连接关掉自动检查点，改由本函数定期做。

    mode 默认 PASSIVE：**不阻塞**读/写者，能在写者空闲的间隙把 WAL 回写主库；
    它可能回写不满（有人正写着），但下一轮会继续 —— 比 TRUNCATE 更安全（TRUNCATE
    要独占，正是 09-2x 注释里「运行期做 TRUNCATE 会与写者抢锁」担心的那件事）。
    与 db.init_db 的启动期 wal_checkpoint(TRUNCATE) 分工：启动做一次彻底收口，
    运行期用 PASSIVE 维持。
    """
    with _lock:
        _conn.execute(f"PRAGMA wal_checkpoint({mode})")


def execute_script(sql: str) -> None:
    """executescript 会先隐式 commit 当前事务再执行脚本，末尾不 commit 时
    后续连接看不到已执行语句的效果（读不到 / 关进程丢失）⇒ 显式补 commit。"""
    with _lock:
        _conn.executescript(sql)
        _conn.commit()


def upsert_telemetry(source: str, session_id: str, event: str,
                     cwd: Optional[str], payload: dict, usage_scope: Optional[str],
                     trace_id: Optional[str] = None, duration_ms: Optional[int] = None,
                     status: Optional[str] = None) -> None:
    """同一 (source,session_id,event) 重报覆盖而非叠加（Agent_Manager 口径）"""
    execute(
        """INSERT INTO telemetry_events(source,session_id,event,cwd,payload,usage_scope,
             trace_id,duration_ms,status,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(source,session_id,event) DO UPDATE SET
             cwd=excluded.cwd, payload=excluded.payload,
             usage_scope=excluded.usage_scope, trace_id=excluded.trace_id,
             duration_ms=excluded.duration_ms, status=excluded.status,
             created_at=excluded.created_at""",
        (source, session_id, event, cwd, json.dumps(payload, ensure_ascii=False),
         usage_scope, trace_id, duration_ms, status, _now()))


def log_profile_event(source: str, subject: str, status: str,
                      duration_ms: Optional[int], trace_id: Optional[str] = None,
                      detail: Optional[dict] = None) -> None:
    """S2 画像事件（append-only，统计成功率/耗时的口径源）"""
    row_id = execute_insert(
        "INSERT INTO profile_events(source,subject,trace_id,status,duration_ms,detail,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (source, subject, trace_id, status, duration_ms,
         json.dumps(detail, ensure_ascii=False) if detail else None, _now()))
    # T6-01 实时桥接进统一事件表（best-effort：失败只记日志，不影响业务）
    try:
        import event_model
        event_model.record_profile_event(row_id, source, subject, status, duration_ms,
                                         trace_id=trace_id, detail=detail)
    except Exception as e:  # noqa: BLE001
        log.debug("[unified_events] profile bridge failed: %s: %s",
                   type(e).__name__, e)


#: 审计动作枚举——写死在这里，避免各调用点自由发挥（自由文本 = 查不动）
AUDIT_ACTIONS = ("create", "update", "delete", "bind", "unbind", "rebuild")


def log_asset_event(asset_type: str, asset_slug: str, action: str, actor: str,
                    detail: Optional[dict] = None, verdict: Optional[str] = None,
                    severity: Optional[str] = None,
                    confidence: Optional[float] = None,
                    trace_id: Optional[str] = None) -> None:
    """资产变更审计（**append-only**）。与 log_profile_event 同族但口径不同：
    profile_events 记「调用成不成、多快」，asset_audit 记「哪个资产被谁改了」。

    三条硬约束（都有 L0 闸门钉着，见 tests/test_asset_audit.py）：
      1) **只 INSERT**：审计表一旦可被 UPDATE/DELETE 就不再是审计。
      2) **detail 落库前整体过脱敏**：审计行会成为下一次会话导出的正文，凭据写进去＝二次外流。
         做法是先 json.dumps 再对整串 redact_text ⇒ 嵌套层也覆盖（只扫顶层值会漏 dict 里的 dict）。
      3) **action 不在枚举里 ⇒ 打 action_invalid 标记**，绝不静默丢弃也绝不改写。

    ── P0-4（v0.13.105）第四问：这次变更「证实了吗」──
    `verdict` 的语义**严格限定为 hub 本地效果**：本函数在每个调用点都在变更落库**之后**
    调用（mcpgw 的 INSERT、memory.add_memory、githubprojects 的克隆后 origin 校验均在前），
    所以「审计行存在」本身就是「变更在 hub 侧执行了」的证据 —— 默认 `confirmed` 不是乐观，
    是**这条事实本身**。
    ⚠ 它**不**声明上游效果（TDAI 权威库 / 远端 GitHub）：那需要写后核实，而本仓已知
    `tdai_client` 对 TDAI 的写调用数为 0 ⇒ 对权威库的效果就是 `insufficient`。
    做不到核实的调用点请**显式传** `insufficient`；**不许**用默认值把「不知道」说成「已确认」。
    `verdict` 不在枚举里 ⇒ 原样落库 + detail 打 `verdict_invalid`（与 action 同纪律：
    不静默丢弃、不改写，丢/改比记错更贵）。

    ── P2 A11（v0.13.120）第五参：`trace_id` ──
    带上它，这条审计就能与 `profile_events`/`tasks` 排进**同一条 trace**
    （`traceview.collect()`）。默认 `None` ⇒ 落 NULL ⇒ 计入 `orphans`（**断链如实报**）。
    调用点**能拿得到就传**（`request.headers['x-trace-id']` 或当前任务的 trace），
    拿不到就留空 —— 留空是诚实，编号是造假。
    """
    d = dict(detail or {})
    if action not in AUDIT_ACTIONS:
        d = {**d, "action_invalid": True}
    # 局部 import：db 是最底层，只依赖叶子模块 evidence（它不 import 任何 src 模块）
    from evidence import SEVERITIES, VERDICTS
    if verdict is not None and verdict not in VERDICTS:
        d = {**d, "verdict_invalid": True}
    if severity is not None and severity not in SEVERITIES:
        d = {**d, "severity_invalid": True}
    body = json.dumps(d, ensure_ascii=False)
    try:
        from sessions_export import redact_text   # 局部 import：db 是最底层，不许成环
        body = redact_text(body)[0]
    except Exception:                             # noqa: BLE001
        pass                                      # 脱敏器不可用时仍要留下事件（完整性 > 打码）
    _conf = None if confidence is None else float(confidence)
    execute(
        "INSERT INTO asset_audit(asset_type,asset_slug,action,actor,detail,created_at,"
        "verdict,severity,confidence,trace_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (asset_type, str(asset_slug), action, actor, body, _now(),
         verdict if verdict is not None else "confirmed", severity, _conf,
         (str(trace_id) if trace_id not in (None, "") else None)))


def add_memory(content: str, category: str = "fact", source: str = "manual",
               session_id: Optional[str] = None, layer: str = "L1",
               memory_id: Optional[str] = None, source_ref: Optional[str] = None,
               project_id: Optional[str] = None, agent_id: Optional[str] = None,
               confidence: Optional[float] = None,
               expires_at: Optional[str] = None) -> int:
    now = _now()
    with _lock:
        cur = _conn.execute(
            "INSERT INTO memories(layer,category,content,source,session_id,created_at,"
            "updated_at,version,source_ref,project_id,agent_id,confidence,expires_at)"
            " VALUES(?,?,?,?,?,?,?,1,?,?,?,?,?)",
            (layer, category, content, source, session_id, now, now, source_ref,
             project_id, agent_id, confidence, expires_at))
        mid = int(cur.lastrowid)
        mid_text = memory_id or f"mem-{mid}"
        _conn.execute("UPDATE memories SET memory_id=? WHERE id=?", (mid_text, mid))
        _conn.commit()
        return mid
