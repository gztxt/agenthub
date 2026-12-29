#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-09A 单文件写类任务快照/恢复（窄版）。

钉住（DISPATCH-PACK 工单 #3 验收 C1..C5）：
- C1 0/≥2/glob/目录/仓外/相对/缺失/软链 ⇒ snapshot_skipped_out_of_scope 且任务照常执行
- C2 失败后文件字节级还原（sha256 断言，不是 mtime）
- C3 success 时文件**未被回滚**（只记 snapshot=kept，无 restore 事件）
- C4 快照不在 /tmp；run 收尾按 mtime 只留最近 20 个快照 run 目录
- C5 新事件全部在 execsem 词表内（canonical_outcome mapped=True）
另钉：快照失败只记 snapshot_failed 不阻断任务（与 T-11 回执准入闸相反）。

全部落临时目录（tmp 下的假仓根），不碰生产库、不起服务、零网络。
"""
import asyncio
import hashlib
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db          # noqa: E402
import dispatch_artifacts as dart  # noqa: E402
import execsem     # noqa: E402
import tasks       # noqa: E402
import tasks_runner as runner  # noqa: E402
import tasks_settle as settle_mod  # noqa: E402  拆分阶段4 patch 点
import tasks_tiers as tiers    # noqa: E402


def _sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class TestPureFunctions(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0snap-"))
        self.root = self.tmp / "repo"
        (self.root / "work").mkdir(parents=True)
        self.snap_root = self.tmp / "snaps"
        self.target = self.root / "work" / "demo.txt"
        self.target.write_text("original-bytes\n", encoding="utf-8")

    def test_resolve_ok(self):
        path, reason = dart.resolve_single_deliverable(str(self.target), root=str(self.root))
        self.assertEqual(reason, "ok")
        self.assertEqual(path, str(self.target))

    def test_resolve_out_of_scope_cases(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("x", encoding="utf-8")
        a_dir = self.root / "work" / "adir"
        a_dir.mkdir()
        link = self.root / "work" / "link.txt"
        os.symlink(self.target, link)
        cases = {
            "": "empty",
            "%s %s" % (self.target, self.target): "multiple_paths",
            '["%s", "%s"]' % (self.target, self.target): "multiple_paths",
            str(self.root / "work" / "*.txt"): "glob",
            str(a_dir): "not_regular_file",
            str(outside): "outside_root",
            "work/demo.txt": "relative_path",
            str(self.root / "work" / "nope.txt"): "missing",
            str(link): "symlink",
        }
        for deliverable, expected in cases.items():
            with self.subTest(deliverable=deliverable):
                path, reason = dart.resolve_single_deliverable(deliverable, root=str(self.root))
                self.assertEqual(reason, expected)
                if expected != "missing":
                    self.assertEqual(path, "")

    def test_snapshot_and_restore_roundtrip(self):
        snap = dart.snapshot_one_file(str(self.target), "run1", "t1",
                                      snapshots_dir=str(self.snap_root))
        self.assertTrue(snap["ok"], snap)
        self.assertEqual(snap["sha256"], _sha(self.target))
        self.assertEqual(snap["size"], self.target.stat().st_size)
        self.assertTrue(snap["snap_path"].startswith(str(self.snap_root)))
        self.assertNotIn("/tmp/", snap["snap_path"].replace(str(self.tmp), ""))
        self.assertTrue(pathlib.Path(snap["snap_path"]).is_file())
        self.target.write_text("corrupted\n", encoding="utf-8")
        res = dart.restore_one_file(snap["snap_path"], str(self.target))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["sha256_before"], _sha_hash("corrupted\n"))
        self.assertEqual(res["sha256_after"], _sha_hash("original-bytes\n"))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "original-bytes\n")
        self.assertTrue(pathlib.Path(snap["snap_path"]).is_file(), "恢复不搬动快照")

    def test_snapshot_missing_file_not_ok(self):
        snap = dart.snapshot_one_file(str(self.root / "nope.txt"), "r", "t",
                                      snapshots_dir=str(self.snap_root))
        self.assertFalse(snap["ok"])
        self.assertEqual(snap["snap_path"], "")

    def test_prune_keeps_latest_20_by_mtime(self):
        base = self.snap_root
        for i in range(25):
            d = base / ("run%02d" % i) / "t1"
            d.mkdir(parents=True)
            (d / "f.txt").write_text("x", encoding="utf-8")
            ts = 1_700_000_000 + i * 100
            os.utime(base / ("run%02d" % i), (ts, ts))
        removed = dart.prune_snapshot_runs(keep=20, snapshots_dir=str(base))
        self.assertEqual(len(removed), 5)
        remaining = sorted(p.name for p in base.iterdir())
        self.assertEqual(remaining, ["run%02d" % i for i in range(5, 25)])


def _sha_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0snaprun-"))
        self.repo = self.tmp / "repo"
        (self.repo / "work" / "tmpdemo").mkdir(parents=True)
        self.target = self.repo / "work" / "tmpdemo" / "target.txt"
        self.target.write_text("before-task\n", encoding="utf-8")
        self._saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_task_columns()
        self._saved = (tiers.MAX_CONCURRENCY, tiers.LOOP_SLEEP_S, tiers.AUTO_ACCEPT)
        tiers.MAX_CONCURRENCY = 1
        tiers.LOOP_SLEEP_S = 0.01
        self._saved_start = runner._start_runner
        runner._start_runner = lambda rid: None
        self._saved_root = dart.ROOT
        self._saved_work = dart.WORK
        dart.ROOT = str(self.repo)
        dart.WORK = str(self.repo / "work")
        self._saved_cwd = settle_mod._artifact_cwd
        settle_mod._artifact_cwd = lambda: str(self.repo)
        self.calls = []
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved_conn
        tiers.MAX_CONCURRENCY, tiers.LOOP_SLEEP_S, tiers.AUTO_ACCEPT = self._saved
        runner._start_runner = self._saved_start
        settle_mod._artifact_cwd = self._saved_cwd
        dart.ROOT = self._saved_root
        dart.WORK = self._saved_work
        tasks.set_context(chat_fn=None)

    def _insert(self, run_id, tid, deliverable):
        now = tasks._now()
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,deliverable,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,'pending','nonempty',?,?,?)",
            (run_id, tid, run_id, "g", "write " + tid, "claude",
             tasks.json.dumps([]), deliverable, now, now))

    def _row(self, run_id, tid):
        return db.query("SELECT * FROM tasks WHERE run_id=? AND task_id=?",
                        (run_id, tid))[0]

    def _events(self, source, status, task_id=None):
        rows = db.query("SELECT * FROM profile_events WHERE source=? AND status=?",
                        (source, status))
        out = []
        for r in rows:
            try:
                detail = json.loads(r["detail"] or "{}")
            except (TypeError, ValueError):
                detail = {}
            if task_id is None or detail.get("task") == task_id:
                out.append(detail)
        return out

    def _set_chat(self, fn):
        async def chat(agent_id, message, trace_id=None):
            self.calls.append(agent_id)
            return fn()
        tasks.set_context(chat_fn=chat)

    def _run_once(self, run_id, tid):
        asyncio.run(runner._run_task(run_id, self._row(run_id, tid)))


class TestRunnerSnapshot(_Base):
    def test_failed_restores_bytes(self):
        def corrupt():
            self.target.write_text("evil-overwrite\n", encoding="utf-8")
            return {"success": False, "response": "", "error": "boom"}
        self._set_chat(corrupt)
        self._insert("runfail", "t1", str(self.target))
        self._run_once("runfail", "t1")
        row = self._row("runfail", "t1")
        self.assertEqual(row["status"], "failed", row["error"])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "before-task\n")
        self.assertEqual(_sha(self.target), _sha_hash("before-task\n"))
        oks = self._events("task_exec", "snapshot_ok", "t1")
        self.assertEqual(len(oks), 1, oks)
        self.assertEqual(oks[0]["sha256"], _sha_hash("before-task\n"))
        restores = self._events("task_exec", "restore_ok", "t1")
        self.assertEqual(len(restores), 1, restores)
        self.assertEqual(restores[0]["sha256_before"], _sha_hash("evil-overwrite\n"))
        self.assertEqual(restores[0]["sha256_after"], _sha_hash("before-task\n"))

    def test_success_never_rolled_back(self):
        def good():
            self.target.write_text("new-good-product\n", encoding="utf-8")
            return {"success": True, "response": "real answer done"}
        self._set_chat(good)
        self._insert("runok", "t1", str(self.target))
        self._run_once("runok", "t1")
        row = self._row("runok", "t1")
        self.assertEqual(row["status"], "success", row["error"])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "new-good-product\n")
        kept = self._events("task_exec", "snapshot_kept", "t1")
        self.assertEqual(len(kept), 1, kept)
        self.assertEqual(self._events("task_exec", "restore_ok", "t1"), [])

    def test_snapshot_failure_does_not_block_task(self):
        def good():
            self.target.write_text("written-anyway\n", encoding="utf-8")
            return {"success": True, "response": "real answer done"}
        self._set_chat(good)
        self._insert("runblocked-snap", "t1", str(self.target))
        fake = {"ok": False, "snap_path": "", "sha256": "", "size": 0,
                "reason": "OSError: disk full"}
        with mock.patch.object(dart, "snapshot_one_file", return_value=fake):
            self._run_once("runblocked-snap", "t1")
        row = self._row("runblocked-snap", "t1")
        self.assertEqual(row["status"], "success", row["error"])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "written-anyway\n")
        failed = self._events("task_exec", "snapshot_failed", "t1")
        self.assertEqual(len(failed), 1, failed)

    def test_out_of_scope_skipped_but_task_runs(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        a_dir = self.repo / "work" / "tmpdemo"
        link = self.repo / "work" / "tmpdemo" / "link.txt"
        os.symlink(self.target, link)
        cases = [
            ("", "empty"),
            ("%s %s" % (self.target, self.target), "multiple_paths"),
            (str(a_dir / "*.txt"), "glob"),
            (str(a_dir), "not_regular_file"),
            (str(outside), "outside_root"),
            ("work/tmpdemo/target.txt", "relative_path"),
            (str(self.repo / "work" / "tmpdemo" / "missing.txt"), "missing"),
            (str(link), "symlink"),
        ]

        def ok_chat():
            return {"success": True, "response": "real answer done"}
        self._set_chat(ok_chat)
        for i, (deliverable, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                run_id, tid = "runskip%d" % i, "t1"
                self._insert(run_id, tid, deliverable)
                before_calls = len(self.calls)
                self._run_once(run_id, tid)
                self.assertEqual(len(self.calls), before_calls + 1, "任务须照常执行")
                skipped = self._events("task_exec", "snapshot_skipped", tid)
                mine = [d for d in skipped if d.get("reason") == reason]
                self.assertEqual(len(mine), 1, (reason, skipped))
                self.assertEqual(mine[0].get("snapshot"), "skipped_out_of_scope")
                self.assertEqual(self._events("task_exec", "restore_ok", tid), [])
                snap_dir = self.repo / "work" / "artifacts" / "snapshots" / run_id
                self.assertFalse(snap_dir.exists(), "越界情形不许落快照")

    def test_exception_in_chat_restores(self):
        def boom_chat():
            self.target.write_text("partial-junk\n", encoding="utf-8")
            raise RuntimeError("agent exploded")
        self._set_chat(boom_chat)
        self._insert("runexc", "t1", str(self.target))
        self._run_once("runexc", "t1")
        self.assertEqual(self._row("runexc", "t1")["status"], "failed")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "before-task\n")

    def test_run_prune_event_and_cap(self):
        snap_root = self.repo / "work" / "artifacts" / "snapshots"
        for i in range(24):
            d = snap_root / ("oldrun%02d" % i) / "t1"
            d.mkdir(parents=True)
            (d / "target.txt").write_text("x", encoding="utf-8")
            ts = 1_700_000_000 + i * 100
            os.utime(snap_root / ("oldrun%02d" % i), (ts, ts))
        runner._prune_file_snapshots("runok")
        remaining = sorted(p.name for p in snap_root.iterdir())
        self.assertEqual(len(remaining), 20)
        events = self._events("task_run", "snapshot_pruned")
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["count"], 4)


class TestExecsemVocab(unittest.TestCase):
    def test_new_events_all_mapped(self):
        pairs = [("task_exec", "snapshot_skipped"), ("task_exec", "snapshot_ok"),
                 ("task_exec", "snapshot_failed"), ("task_exec", "snapshot_kept"),
                 ("task_exec", "restore_ok"), ("task_exec", "restore_failed"),
                 ("task_run", "snapshot_pruned")]
        for source, status in pairs:
            with self.subTest(source=source, status=status):
                outcome, mapped = execsem.canonical_outcome(source, status)
                self.assertTrue(mapped, (source, status))
                self.assertNotEqual(outcome, "unknown")


if __name__ == "__main__":
    unittest.main()
