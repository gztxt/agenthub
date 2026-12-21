#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T7-04 DB 迁移测试（旧 schema → db.init_db / ensure_schema 幂等补列）。

守的不变量：
1. 旧库（缺新列/新表）经 `db.init_db` + `tasks.ensure_schema` + `cost_backfill.ensure_schema`
   自动补齐列与新表，**旧行一条不丢、内容不改**；
2. 回填诚实：`memories.memory_id='mem-<id>'`（主键派生）；`command_receipts.state='dispatched'`；
   `asset_audit.trace_id` / `verdict` / `telemetry_events.trace_id` 旧行保持 NULL（不编造证据）；
   `users.pw_hash=''`（未设密码）、`user_credentials.scopes/expires_at=NULL`（不改授权语义）、
   `custom_agents.kind='service'`/`source='manual'`（存量行原本就是服务）；
3. 幂等：重复 init/ensure 不报错、不重复加列（`add_missing_columns` 返回 []）、行数不变；
4. 新表 `unified_events` + 6 个 idx_ue_* 索引在旧库上被 SCHEMA 建出；
5. `tasks.version` 乐观锁触发器 `trg_tasks_version` 安装并在 UPDATE 时自增。

零宿主依赖：临时目录里的 sqlite 文件，不起服务、不 import src.main。**不允许 SKIP**。
"""
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

import cost_backfill  # noqa: E402
import db              # noqa: E402
import tasks           # noqa: E402

_LEGACY_SQL = """
CREATE TABLE memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT, layer TEXT NOT NULL DEFAULT 'L1',
    category TEXT NOT NULL DEFAULT 'fact', content TEXT NOT NULL, source TEXT,
    status TEXT DEFAULT 'active', created_at TEXT);
CREATE TABLE command_receipts (
    command_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, action TEXT NOT NULL,
    result_json TEXT, created_at TEXT NOT NULL);
CREATE TABLE tasks (
    run_id TEXT NOT NULL, task_id TEXT NOT NULL, trace_id TEXT, goal TEXT,
    prompt TEXT NOT NULL, agent_id TEXT, deps TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending', output TEXT, error TEXT,
    verify_kind TEXT NOT NULL DEFAULT 'nonempty', started_at TEXT, finished_at TEXT,
    duration_ms INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, task_id));
CREATE TABLE task_attempts (
    attempt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, task_id TEXT NOT NULL,
    agent_id TEXT, model TEXT, prompt_hash TEXT, started_at TEXT, finished_at TEXT,
    status TEXT, execution_result TEXT, verification_result TEXT, tokens INTEGER,
    cost REAL, artifact_refs TEXT, error TEXT);
CREATE TABLE asset_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, asset_type TEXT NOT NULL, asset_slug TEXT NOT NULL,
    action TEXT NOT NULL, actor TEXT, detail TEXT, created_at TEXT NOT NULL);
CREATE TABLE telemetry_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, session_id TEXT NOT NULL,
    event TEXT NOT NULL, cwd TEXT, payload TEXT NOT NULL, usage_scope TEXT,
    created_at TEXT NOT NULL, UNIQUE(source, session_id, event));
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
    role TEXT NOT NULL DEFAULT 'user', created_at TEXT);
CREATE TABLE user_credentials (
    id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, token_hash TEXT NOT NULL,
    created_at TEXT);
CREATE TABLE custom_agents (id TEXT PRIMARY KEY, name TEXT, created_at TEXT);

INSERT INTO memories(layer,category,content,source,status,created_at)
  VALUES('L1','fact','旧便签内容','manual','active','2026-01-01T00:00:00+00:00');
INSERT INTO command_receipts(command_id,run_id,action,result_json,created_at)
  VALUES('cmd-old-1','run-old','dispatch_chat','{"declared":true}','2026-01-01T00:00:00+00:00');
INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,status,created_at,updated_at)
  VALUES('run-old','t1','trace-old','旧目标','旧提示','claude','pending',
         '2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00');
INSERT INTO task_attempts(attempt_id,run_id,task_id,agent_id,model,started_at,status,tokens)
  VALUES('run-old:t1:1','run-old','t1','claude','m','2026-01-01T00:00:00+00:00','success',42);
INSERT INTO asset_audit(asset_type,asset_slug,action,actor,detail,created_at)
  VALUES('memory_l1','m1','create','agent:claude','{}','2026-01-01T00:00:00+00:00');
INSERT INTO telemetry_events(source,session_id,event,cwd,payload,usage_scope,created_at)
  VALUES('claude','s1','session_usage','/w','{}','local','2026-01-01T00:00:00+00:00');
INSERT INTO users(username,role,created_at) VALUES('olduser','user','2026-01-01T00:00:00+00:00');
INSERT INTO user_credentials(username,token_hash,created_at)
  VALUES('olduser','hash-old','2026-01-01T00:00:00+00:00');
INSERT INTO custom_agents(id,name,created_at)
  VALUES('old-svc','旧服务','2026-01-01T00:00:00+00:00');
"""


class _MigrationCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0mig-"))
        self.db_path = self.tmp / "legacy.db"
        c = sqlite3.connect(str(self.db_path))
        c.executescript(_LEGACY_SQL)
        c.commit()
        c.close()
        self._prev_conn = db._conn
        db.init_db(self.db_path)
        tasks.ensure_schema()
        cost_backfill.ensure_schema(db)
        self.addCleanup(self._restore)

    def _restore(self):
        try:
            if db._conn is not None and db._conn is not self._prev_conn:
                db._conn.close()
        finally:
            db._conn = self._prev_conn
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _cols(self, table):
        return {r["name"] for r in db.query("PRAGMA table_info(%s)" % table)}

    def test_memories_columns_and_backfill(self):
        cols = self._cols("memories")
        for c in ("memory_id", "source_ref", "project_id", "agent_id", "confidence",
                  "version", "expires_at", "content_hash", "simhash", "superseded_by", "kind"):
            self.assertIn(c, cols, "memories 缺迁移列 %s" % c)
        row = db.query("SELECT * FROM memories")[0]
        self.assertEqual(row["content"], "旧便签内容")
        self.assertEqual(row["memory_id"], "mem-%d" % row["id"])
        self.assertEqual(row["version"], 1)
        self.assertIsNone(row["confidence"], "无依据的置信度保持 NULL，不编造")
        self.assertIsNone(row["source_ref"])

    def test_command_receipts_old_row_preserved_and_state_default(self):
        cols = self._cols("command_receipts")
        for c in ("state", "state_reason", "updated_at", "task_id", "attempt", "attempt_id",
                  "agent_id", "model", "external_op", "detail_json", "checked_by",
                  "checked_note", "checked_at"):
            self.assertIn(c, cols)
        row = db.query("SELECT * FROM command_receipts WHERE command_id='cmd-old-1'")[0]
        self.assertEqual(row["run_id"], "run-old")
        self.assertEqual(row["result_json"], '{"declared":true}')
        self.assertEqual(row["state"], "dispatched", "旧行沿用当时语义：已派发")

    def test_tasks_and_attempts_columns_backfilled(self):
        tcols = self._cols("tasks")
        for c in ("attempts", "budget_tokens", "budget_ms", "spent_tokens", "spent_ms",
                  "accepted_by", "version", "tokens_source", "tokens_estimated",
                  "credits", "cost_usd", "cost_confidence", "caller_key_name"):
            self.assertIn(c, tcols, "tasks 缺迁移列 %s" % c)
        arows = {r["name"] for r in db.query("PRAGMA table_info(task_attempts)")}
        self.assertIn("retry_reason", arows)
        self.assertIn("external_run_id", arows)
        t = db.query("SELECT * FROM tasks WHERE run_id='run-old' AND task_id='t1'")[0]
        self.assertEqual(t["status"], "pending")
        self.assertEqual(t["goal"], "旧目标")
        a = db.query("SELECT * FROM task_attempts WHERE attempt_id='run-old:t1:1'")[0]
        self.assertEqual(a["tokens"], 42)
        self.assertIsNone(a["retry_reason"])

    def test_audit_and_telemetry_columns_not_fabricated(self):
        acols = self._cols("asset_audit")
        for c in ("verdict", "severity", "confidence", "trace_id"):
            self.assertIn(c, acols)
        a = db.query("SELECT * FROM asset_audit")[0]
        self.assertIsNone(a["verdict"])
        self.assertIsNone(a["trace_id"], "旧审计没有 trace 是事实，不得回填编造")
        tcols = self._cols("telemetry_events")
        for c in ("trace_id", "duration_ms", "status"):
            self.assertIn(c, tcols)
        te = db.query("SELECT * FROM telemetry_events")[0]
        self.assertIsNone(te["trace_id"])
        self.assertIsNone(te["duration_ms"])

    def test_users_and_custom_agents_columns(self):
        u = db.query("SELECT * FROM users WHERE username='olduser'")[0]
        self.assertEqual(u["pw_hash"], "", "旧用户未设密码保持空串")
        uc = db.query("SELECT * FROM user_credentials WHERE username='olduser'")[0]
        self.assertIsNone(uc["scopes"])
        self.assertIsNone(uc["expires_at"])
        ca = db.query("SELECT * FROM custom_agents WHERE id='old-svc'")[0]
        self.assertEqual(ca["kind"], "service")
        self.assertEqual(ca["source"], "manual")
        self.assertIsNone(ca["caps"])

    def test_unified_events_table_and_indexes_created(self):
        names = {r["name"] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("unified_events", names)
        self.assertIn("command_receipt_duplicates", names)
        idx = {r["name"] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_ue_%'")}
        self.assertEqual(len(idx), 6, "unified_events 应有 6 个 idx_ue_* 索引：%r" % idx)
        cols = self._cols("unified_events")
        self.assertTrue({"event_id", "trace_id", "project_id", "run_id", "task_id",
                         "attempt_id", "agent_id", "event_type", "timestamp",
                         "duration", "status", "cost", "detail"} <= cols)

    def test_reinit_is_idempotent_and_preserves_rows(self):
        before = {t: db.query("SELECT COUNT(*) AS n FROM %s" % t)[0]["n"]
                  for t in ("memories", "command_receipts", "tasks", "task_attempts",
                            "asset_audit", "telemetry_events", "users")}
        mid = db.query("SELECT memory_id FROM memories")[0]["memory_id"]
        self.assertEqual(db.add_missing_columns("memories", [("memory_id", "TEXT")]), [])
        db.init_db(self.db_path)
        tasks.ensure_schema()
        cost_backfill.ensure_schema(db)
        after = {t: db.query("SELECT COUNT(*) AS n FROM %s" % t)[0]["n"] for t in before}
        self.assertEqual(before, after)
        self.assertEqual(db.query("SELECT memory_id FROM memories")[0]["memory_id"], mid)
        self.assertEqual(db.query("SELECT COUNT(*) AS n FROM unified_events")[0]["n"], 0)

    def test_tasks_version_trigger_increments(self):
        trg = {r["name"] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='trigger'")}
        self.assertIn("trg_tasks_version", trg)
        db.execute("UPDATE tasks SET status='success' WHERE run_id='run-old' AND task_id='t1'")
        row = db.query("SELECT version,status FROM tasks WHERE run_id='run-old' AND task_id='t1'")[0]
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["version"], 2, "UPDATE 未显式改 version ⇒ 触发器自增 1")


if __name__ == "__main__":
    unittest.main()
