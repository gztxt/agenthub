#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-14 cron 三件套（并发帽 + 去重键 / tick 异常隔离 / 失败升级）。

钉四件事：
1. 长任务 job 不重入：已有 running 实例时第二次 _fire 直接 skipped，
   只记事件不执行第二次（chat_fn 只被调一次），且 _running_jobs 收尾清空；
2. tick 异常不中断其它 job：单 job 到期判定抛错只跳过该 job 并留 warning，
   同轮其余到期 job 照常执行；_tick_loop 主循环异常不再静默 pass（log.exception
   留痕后继续下一轮）；
3. 连续失败计数可见：fail_streak 落库（成功清零），≥3 时事件 detail.escalated=True
   且留 warning 日志；存量库（无该列）ensure_schema 幂等补列且可重复调用；
4. agent_prompt 预算计量：适配器回真实 usage 时经现成 modelcalls.record 落账；
   无 usage 时不造假行。

分层口径：临时 db + 替身 chat_fn，不起服务、不连网、零 SKIP。
"""
import asyncio
import json
import os
import pathlib
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import cronjobs   # noqa: E402
import db         # noqa: E402
import execsem    # noqa: E402


def _insert_job(jid, name, kind="shell", payload="echo hi", cron="* * * * *",
                agent_id=None, last_run=None):
    now = cronjobs._now_iso()
    db.execute(
        "INSERT INTO jobs(id,name,cron,kind,payload,agent_id,enabled,last_run,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (jid, name, cron, kind, payload, agent_id, 1, last_run, now, now))
    return db.query("SELECT * FROM jobs WHERE id=?", (jid,))[0]


def _due_last_run():
    return (datetime.now() - timedelta(minutes=2)).replace(second=0, microsecond=0).isoformat()


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="cron-t14-"))
        db.init_db(self.tmp / "t.db")
        cronjobs.ensure_schema()
        cronjobs._running_jobs.clear()

    def tearDown(self):
        cronjobs._running_jobs.clear()
        cronjobs._ctx.pop("chat_fn", None)


class TestReentryGuard(_Base):
    async def test_long_job_not_reentered(self):
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()

        async def chat_fn(agent, payload, _trace=None, **_kw):
            calls.append(payload)
            entered.set()
            await release.wait()
            return {"success": True, "response": "done"}

        cronjobs.set_context(chat_fn=chat_fn)
        job = _insert_job("j-long", "long", kind="agent_prompt", payload="slow")
        first = asyncio.create_task(cronjobs._fire(job))
        await entered.wait()

        second = await cronjobs._fire(job)
        self.assertEqual(cronjobs._CRON_SKIPPED, second)
        self.assertEqual(1, len(calls), "重入必须被拒绝，chat 不许调第二次")

        release.set()
        self.assertEqual(cronjobs._CRON_OK, await first)
        self.assertEqual(1, len(calls))
        self.assertNotIn("j-long", cronjobs._running_jobs, "收尾必须清运行集")
        row = db.query("SELECT last_status FROM jobs WHERE id='j-long'")[0]
        self.assertEqual(cronjobs._CRON_OK, row["last_status"],
                         "被跳过的一轮不许覆盖真实执行结果")

        events = db.query(
            "SELECT status, detail FROM profile_events WHERE source='cron_run' AND subject='j-long'")
        skipped = [e for e in events if e["status"] == cronjobs._CRON_SKIPPED]
        self.assertEqual(1, len(skipped))
        self.assertEqual("already_running", json.loads(skipped[0]["detail"])["reason"])

    def test_skipped_word_derived_from_execsem(self):
        self.assertEqual("skipped", execsem.STATUS_MAP["cron_run"]["skipped"])
        self.assertEqual(execsem.STATUS_MAP["cron_run"]["skipped"], cronjobs._CRON_SKIPPED)


class TestTickIsolation(_Base):
    async def test_per_job_judge_error_does_not_block_others(self):
        _insert_job("j-bad", "badcron", cron="not-a-cron", last_run=_due_last_run())
        _insert_job("j-good", "good", cron="* * * * *", last_run=_due_last_run())
        with self.assertLogs("cronjobs", level="WARNING") as logs:
            await cronjobs._tick_once()
        joined = "\n".join(str(m) for m in logs.output)
        self.assertIn("到期判定失败", joined)
        self.assertIn("badcron", joined)
        row = db.query("SELECT last_status FROM jobs WHERE id='j-good'")[0]
        self.assertEqual(cronjobs._CRON_OK, row["last_status"],
                         "坏 job 的判定异常不许拖住同轮其余到期 job")

    async def test_tick_loop_exception_logged_not_silent(self):
        boom = RuntimeError("tick boom")
        stop = asyncio.CancelledError()
        with mock.patch.object(cronjobs, "_tick_once",
                               new=mock.AsyncMock(side_effect=[boom, stop])) as _t, \
             mock.patch.object(asyncio, "sleep", new=mock.AsyncMock(return_value=None)):
            with self.assertLogs("cronjobs", level="WARNING") as logs:
                with self.assertRaises(asyncio.CancelledError):
                    await cronjobs._tick_loop()
        joined = "\n".join(str(m) for m in logs.output)
        self.assertIn("tick 异常", joined)
        self.assertIn("tick boom", joined)


class TestFailStreak(_Base):
    async def test_streak_counts_escalates_and_resets(self):
        state = {"ok": False}

        async def chat_fn(agent, payload, _trace=None, **_kw):
            if state["ok"]:
                return {"success": True, "response": "fine"}
            return {"success": False, "response": "", "error": "boom"}

        cronjobs.set_context(chat_fn=chat_fn)
        job = _insert_job("j-fail", "flaky", kind="agent_prompt", payload="x")

        for expect in (1, 2):
            self.assertEqual(cronjobs._CRON_FAIL, await cronjobs._fire(job))
            row = db.query("SELECT fail_streak, last_status FROM jobs WHERE id='j-fail'")[0]
            self.assertEqual(expect, row["fail_streak"])
            self.assertEqual(cronjobs._CRON_FAIL, row["last_status"])

        with self.assertLogs("cronjobs", level="WARNING") as logs:
            await cronjobs._fire(job)
        self.assertIn("连续失败 3 次", "\n".join(logs.output))
        row = db.query("SELECT fail_streak FROM jobs WHERE id='j-fail'")[0]
        self.assertEqual(3, row["fail_streak"])

        events = db.query(
            "SELECT detail FROM profile_events WHERE source='cron_run' AND subject='j-fail'"
            " ORDER BY id DESC LIMIT 1")
        detail = json.loads(events[0]["detail"])
        self.assertEqual(3, detail["fail_streak"])
        self.assertTrue(detail.get("escalated"), "≥3 必须在 cron 层升级可见")

        job = db.query("SELECT * FROM jobs WHERE id='j-fail'")[0]
        state["ok"] = True
        await cronjobs._fire(job)
        row = db.query("SELECT fail_streak, last_status FROM jobs WHERE id='j-fail'")[0]
        self.assertEqual(0, row["fail_streak"], "成功必须清零")
        self.assertEqual(cronjobs._CRON_OK, row["last_status"])

    def test_ensure_schema_idempotent_on_legacy_table(self):
        db.init_db(self.tmp / "legacy.db")
        db.execute_script(
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, name TEXT NOT NULL, cron TEXT NOT NULL,"
            " kind TEXT NOT NULL, payload TEXT NOT NULL, agent_id TEXT,"
            " enabled INTEGER DEFAULT 1, last_run TEXT, last_status TEXT, last_result TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL);")
        job = _insert_job("j-old", "old")
        cronjobs.ensure_schema()
        cronjobs.ensure_schema()  # 第二次必须幂等（不抛 duplicate column）
        cols = {r["name"] for r in db.query("PRAGMA table_info(jobs)")}
        self.assertIn("fail_streak", cols)
        row = db.query("SELECT fail_streak FROM jobs WHERE id='j-old'")[0]
        self.assertEqual(0, row["fail_streak"])
        self.assertEqual("old", job["name"])


class TestAgentPromptMetering(_Base):
    async def test_usage_recorded_via_modelcalls_and_no_fake_row_without_usage(self):
        async def chat_with_usage(agent, payload, _trace=None, **_kw):
            return {"success": True, "response": "ok", "model": "test-model",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}

        cronjobs.set_context(chat_fn=chat_with_usage)
        job = _insert_job("j-meter", "metered", kind="agent_prompt", payload="x")
        await cronjobs._fire(job)
        rows = db.query("SELECT model, total_tokens, request_id, status FROM model_call_logs")
        self.assertEqual(1, len(rows))
        self.assertEqual("test-model", rows[0]["model"])
        self.assertEqual(15, rows[0]["total_tokens"])
        self.assertTrue(str(rows[0]["request_id"]).startswith("cron-j-meter-"))

        async def chat_no_usage(agent, payload, _trace=None, **_kw):
            return {"success": True, "response": "ok", "model": "native"}

        cronjobs.set_context(chat_fn=chat_no_usage)
        job = db.query("SELECT * FROM jobs WHERE id='j-meter'")[0]
        await cronjobs._fire(job)
        rows = db.query("SELECT id FROM model_call_logs")
        self.assertEqual(1, len(rows), "无真实 usage 不许造 0 token 假行")


if __name__ == "__main__":
    unittest.main()
