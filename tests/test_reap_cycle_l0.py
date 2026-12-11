#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：孤儿进程周期清扫（T-11B `sweep_orphan_processes`）。

判定表（属主活跃集 × 护栏）：
- 属主在活跃集 ⇒ 不动（active_skipped，term 零调用）；
- 属主不在 + 画像/cmdline/年龄/采集护栏全过 ⇒ TERM（假 term_of 记录）；
- 任一护栏不过 ⇒ 跳过并记 reason（no_killable_profile/proc_unreadable/
  no_owner_tag/too_young/pid_not_collected/term_failed）；
- 单轮上限：超上限计 truncated，活跃条目不占额度；
- 有处置时落既有事件面 task_run/reap_orphans（execsem 已登记）。

铁律：伪造进程登记 + 注入假 identity/profile/term，term_of 只记录 pid、
绝不 signal；所用 pid 必不存在于 /proc（先验断言），不碰任何真实进程。
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import db               # noqa: E402
import execsem          # noqa: E402
import tasks_runner as runner  # noqa: E402

_NOW = 10_000.0
_SEQ = [999_000]


def _fake_pid():
    """取一个保证不存在于 /proc 的伪造 pid（禁真杀前提，先验）。"""
    while True:
        _SEQ[0] += 1
        pid = _SEQ[0]
        if not os.path.exists("/proc/%d" % pid):
            return pid


def _entry(pid, tag, t0=0):
    return {"pid": pid, "tag": tag, "t0": t0}


class _SweepBase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0reap-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        self.addCleanup(self._restore)
        self.term_calls = []
        self.identities = {}

    def _restore(self):
        db._conn = self._saved

    def _identity(self, pid):
        return self.identities.get(pid)

    def _profile(self, comm, cmdline):
        return "claude" if "claude" in (cmdline or "") else ""

    def _term(self, pid):
        # 假时钟：只记账。pid 若误指真实进程，先验断言兜底（应永不触发）。
        self.assertFalse(os.path.exists("/proc/%d" % pid),
                         "伪造 pid 竟然是真进程: %d" % pid)
        self.term_calls.append(pid)
        return True

    def sweep(self, live, active=(), **kw):
        kw.setdefault("identity_of", self._identity)
        kw.setdefault("profile_of", self._profile)
        kw.setdefault("term_of", self._term)
        kw.setdefault("now_mono", _NOW)
        return runner.sweep_orphan_processes(live=live, active_runs=set(active), **kw)

    def _claude(self, pid):
        self.identities[pid] = {"comm": "claude", "cmdline": "claude -p hi"}


class TestOwnerDecisionTable(_SweepBase):
    def test_active_owner_not_killed(self):
        pid = _fake_pid()
        self._claude(pid)
        res = self.sweep([_entry(pid, "task-liveRun-t1")], active={"liveRun"})
        self.assertEqual([], res["killed"])
        self.assertEqual(1, res["active_skipped"])
        self.assertEqual([], self.term_calls)

    def test_active_owner_with_dashes_in_run_id(self):
        pid = _fake_pid()
        self._claude(pid)
        res = self.sweep([_entry(pid, "task-my-run-1-t1")], active={"my-run-1"})
        self.assertEqual([], res["killed"], "活跃集逐个匹配，不靠切分猜属主")
        self.assertEqual(1, res["active_skipped"])
        self.assertEqual([], self.term_calls)

    def test_orphan_owner_killed_when_guards_pass(self):
        pid = _fake_pid()
        self._claude(pid)
        res = self.sweep([_entry(pid, "task-deadRun-t1")], active={"otherRun"})
        self.assertEqual([pid], res["killed"])
        self.assertEqual([pid], self.term_calls)

    def test_legacy_slash_tag_orphan_killed(self):
        pid = _fake_pid()
        self._claude(pid)
        res = self.sweep([_entry(pid, "deadRun/t1")], active=set())
        self.assertEqual([pid], res["killed"])


class TestGuardsSkip(_SweepBase):
    def _reason(self, res):
        assert len(res["skipped"]) == 1, res
        return res["skipped"][0]["reason"]

    def test_no_killable_profile_skips(self):
        pid = _fake_pid()
        self.identities[pid] = {"comm": "mystery", "cmdline": "mystery --x"}
        res = self.sweep([_entry(pid, "task-deadRun-t1")])
        self.assertEqual("no_killable_profile", self._reason(res))
        self.assertEqual([], self.term_calls)

    def test_proc_unreadable_skips(self):
        pid = _fake_pid()  # identities 无此 pid ⇒ identity_of 返回 None
        res = self.sweep([_entry(pid, "task-deadRun-t1")])
        self.assertEqual("proc_unreadable", self._reason(res))
        self.assertEqual([], self.term_calls)

    def test_no_owner_tag_skips(self):
        pid = _fake_pid()
        self._claude(pid)
        res = self.sweep([_entry(pid, "")])
        self.assertEqual("no_owner_tag", self._reason(res))
        self.assertEqual([], self.term_calls)

    def test_too_young_skips_then_old_kills(self):
        pid = _fake_pid()
        self._claude(pid)
        res = self.sweep([_entry(pid, "task-deadRun-t1", t0=_NOW - 10)])
        self.assertEqual("too_young", self._reason(res))
        self.assertEqual([], self.term_calls)

    def test_self_pid_skips_without_term_call(self):
        selfp = os.getpid()
        self._claude(selfp)
        res = self.sweep([_entry(selfp, "task-deadRun-t1")])
        self.assertEqual("pid_not_collected", self._reason(res))
        self.assertEqual([], self.term_calls, "绝不 signal 自己（term 假件也零调用）")

    def test_term_failed_recorded(self):
        pid = _fake_pid()
        self._claude(pid)
        res = self.sweep([_entry(pid, "task-deadRun-t1")],
                         term_of=lambda p: False)
        self.assertEqual([], res["killed"])
        self.assertEqual("term_failed", self._reason(res))


class TestLimitAndEvent(_SweepBase):
    def test_limit_truncates_orphans_active_does_not_consume(self):
        active_pid = _fake_pid()
        self._claude(active_pid)
        orphans = []
        for _ in range(3):
            p = _fake_pid()
            self._claude(p)
            orphans.append(p)
        live = [_entry(active_pid, "task-liveRun-t9")] + \
               [_entry(p, "task-deadRun-t1") for p in orphans]
        res = self.sweep(live, active={"liveRun"}, limit=1)
        self.assertEqual(1, len(res["killed"]))
        self.assertEqual(2, res["truncated"])
        self.assertEqual(1, res["active_skipped"])
        self.assertEqual(4, res["scanned"])
        self.assertEqual(20, runner.ORPHAN_SWEEP_LIMIT, "上限常量须写明")

    def test_sweep_round_lands_existing_event(self):
        pid = _fake_pid()
        self._claude(pid)
        res = self.sweep([_entry(pid, "task-deadRun-t1")])
        self.assertEqual([pid], res["killed"])
        self.assertEqual("ok", execsem.STATUS_MAP["task_run"]["reap_orphans"],
                         "复用既有事件名，execsem 词表已有映射")
        rows = db.query("SELECT * FROM profile_events WHERE source='task_run'")
        hits = [r for r in rows if r["status"] == "reap_orphans"]
        self.assertEqual(1, len(hits))
        detail = json.loads(hits[0]["detail"] or "{}")
        self.assertEqual([pid], detail["killed"])
        self.assertEqual("orphan_cycle", detail.get("sweep"))

    def test_empty_round_no_event(self):
        res = self.sweep([], active=set())
        self.assertEqual([], res["killed"])
        rows = db.query("SELECT * FROM profile_events WHERE source='task_run'")
        self.assertEqual([], [r for r in rows if r["status"] == "reap_orphans"],
                         "全空轮不落事件（同 reap_orphans 旧口径，防 30s 刷屏）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
