#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：run 级总结摘要的**归档**（src/run_summary.py）。

用户令（2026-11-30）：「协同任务全部完成后存档到历史任务的总结摘要」——即
「总结」不再只是现算，而要落库、历史列表可直接读。

守的判据：
1. 收敛时写一次 ⇒ `stored()` 能读回，且 `summary_task_id` 是结论出口；
2. 存量 run（未归档）首次 `ensure()` ⇒ 现算并补写（lazy backfill），**只写一次**；
3. 摘要过长 ⇒ 截断且带显式标记（不静默丢内容）；
4. 归档失败不抛（增强层不许带倒 run 收尾）。
"""
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import db            # noqa: E402
import tasks         # noqa: E402
import run_summary as rs   # noqa: E402
import tasks_runner as runner  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0sum-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        runner.ensure_run_columns()
        runner.ensure_task_columns()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved

    def _run(self, run_id, rows):
        now = tasks._now()
        db.execute("INSERT INTO task_runs(run_id,goal,origin,created_at,desired_state)"
                   " VALUES(?,?,?,?,?)", (run_id, "g", "test", now, "running"))
        for tid, deps, status, out, role in rows:
            db.execute(
                "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
                "verify_kind,output,role,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,'nonempty',?,?,?,?)",
                (run_id, tid, run_id, "g", "p", "claude", tasks.json.dumps(deps),
                 status, out, role, now, now))


class TestPersist(_Base):
    def test_converged_run_is_archived(self):
        self._run("r1", [("t1", [], "success", "a", "implement"),
                         ("t7", ["t1"], "success", "汇总正文", "implement")])
        out = rs.persist("r1")
        self.assertTrue(out["persisted"])
        self.assertEqual(out["summary_task_id"], "t7")
        got = rs.stored("r1")
        self.assertEqual(got["summary_text"], "汇总正文")
        self.assertTrue(got["summary_at"])

    def test_lazy_backfill_writes_once(self):
        self._run("r2", [("t1", [], "success", "a", "implement"),
                         ("t7", ["t1"], "success", "结论", "implement")])
        self.assertIsNone(rs.stored("r2"), "未归档前应为空 ⇒ 由 ensure 补写")
        first = rs.ensure("r2")
        self.assertTrue(first["persisted"])
        # 第二次读：命中归档，不再走现算路径（把任务行改掉也不影响归档值）
        db.execute("UPDATE tasks SET output='被改动' WHERE run_id='r2' AND task_id='t7'")
        second = rs.ensure("r2")
        self.assertEqual(second["summary_text"], "结论")

    def test_overlong_summary_is_truncated_with_marker(self):
        big = "x" * (rs.MAX_CHARS + 100)
        self._run("r3", [("t1", [], "success", "a", "implement"),
                         ("t2", ["t1"], "success", big, "implement")])
        out = rs.persist("r3")
        self.assertEqual(out["summary_task_id"], "t2")
        self.assertLessEqual(len(out["summary_text"]), rs.MAX_CHARS + 80)
        self.assertIn("已截断", out["summary_text"])

    def test_persist_never_raises(self):
        out = rs.persist("no-such-run")
        self.assertIn("persisted", out)   # 不抛就是契约；空 run 也应有明确返回


class TestEmptyIsNotArchived(_Base):
    """2026-12-02：空正文不能算「已归档」。

    实测 run `acfcc06995`：`summary_text` 长度 0、`summary_at=2026-11-30T16:16:42` 已设
    ⇒ `stored()` 把它当归档值返回，`ensure()` 直接复用，run 之后真跑出结论也**永不补写**。
    守三条：① 空正文不盖 summary_at；② 旧库里的「空归档」行被识别成未归档并补写；
    ③ 有正文的归档行为不变（不被这次修正带坏）。
    """

    def _stamp(self, run_id, text, at):
        db.execute("UPDATE task_runs SET summary_text=?,summary_task_id='t1',summary_at=?"
                   " WHERE run_id=?", (text, at, run_id))

    def test_empty_summary_does_not_stamp(self):
        self._run("r4", [("t1", [], "pending", "", "implement")])
        out = rs.persist("r4")
        self.assertFalse(out["persisted"], "没有结论时不该宣称已归档")
        self.assertEqual(out.get("summary_at"), "")
        got = db.query("SELECT summary_text,summary_at FROM task_runs WHERE run_id='r4'")[0]
        self.assertEqual(got["summary_text"] or "", "")
        self.assertIsNone(got["summary_at"], "空正文时 summary_at 必须留空（否则永久锁死）")
        # 后来跑出结论 ⇒ 能补写
        db.execute("UPDATE tasks SET status='success', output='迟到的结论' WHERE run_id='r4'")
        late = rs.ensure("r4")
        self.assertTrue(late["persisted"])
        self.assertEqual(late["summary_text"], "迟到的结论")

    def test_legacy_empty_archive_is_repaired(self):
        self._run("r5", [("t1", [], "success", "结论正文", "implement")])
        self._stamp("r5", "", "2026-11-30T16:16:42.954507+00:00")
        self.assertIsNone(rs.stored("r5"), "有时间戳、没正文 ≠ 已归档")
        out = rs.ensure("r5")
        self.assertEqual(out["summary_text"], "结论正文")
        self.assertTrue(out["persisted"])
        self.assertTrue(out["summary_at"], "补写成功后应有新的归档时间戳")

    def test_nonempty_archive_still_wins(self):
        self._run("r6", [("t1", [], "success", "归档值", "implement")])
        self._stamp("r6", "归档值", "2026-11-30T15:59:18.000000+00:00")
        out = rs.ensure("r6")
        self.assertEqual(out["summary_text"], "归档值")
        self.assertEqual(out["summary_at"], "2026-11-30T15:59:18.000000+00:00",
                         "已有归档值不能被重算覆盖（只读归档，不刷时间戳）")


if __name__ == "__main__":
    unittest.main()
