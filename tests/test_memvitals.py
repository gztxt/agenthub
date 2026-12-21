#!/usr/bin/env python3
"""L0 hermetic：记忆中心健康探针（src/memvitals.py，PT-20261018-08 P0）。

★ 本闸门钉的是**判据本身**，不是探测结果：
  1. 每个非 ok 项必须带 reason —— 只返回布尔就是缺陷（「红点没有理由」等于没红）；
  2. 必须能红：造一个必红样本（源不可达）断言 verdict=error 且点名；
  3. 不得把「探针自身失败」渲染成「零命中」；
  4. 只读：模块不得出现 INSERT/UPDATE/DELETE，且投影库必须以 mode=ro 打开。

为什么这么严：本机三次同类事故都是「指标绿而功能死」（claude-mem 静默停更 15 天、
TDAI 单源吃满 200/200、memindex note 截断吃掉 last_build）。探针自己长出恒真判据，
就等于把事故常态化。
"""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

import memvitals  # noqa: E402

NOW = datetime(2026, 10, 18, 21, 0, 0, tzinfo=timezone.utc)


def src(id_, ok=True, enabled=True, status=None, reason="", count=None):
    return {"id": id_, "label": id_, "enabled": enabled, "ok": ok,
            "status": status or ("ok" if ok else "error"), "reason": reason,
            "count": count, "fresh_at": None, "note": ""}


def proj(ok=True, last_build="2026-10-18T10:30:00", chunks=100, by_source=None):
    return {"ok": ok, "files": 10, "chunks": chunks, "last_build": last_build,
            "by_source": by_source if by_source is not None else {"pi_sessions": {"chunks": chunks, "fresh_at": None}},
            "ms": 1.0}


def probe(id_, status="ok", reason="", took=10.0):
    return {"id": id_, "layer": "L2", "name": id_, "status": status,
            "reason": reason, "hard": True, "evidence": {"took_ms": took}}


def good_probes():
    return [probe("probe:disk"), probe("probe:ccr"), probe("probe:backup"),
            probe("probe:reverse"), probe("probe:context")]


class TestRedMustHaveReason(unittest.TestCase):
    def test_every_non_ok_check_has_reason(self):
        """判据：非 ok 必须有理由，且不能是一句空话。"""
        reps = [
            memvitals.build_report([src("amr_memory", ok=False, reason="不可达：路径不存在")],
                                   proj(), good_probes(), None, NOW),
            memvitals.build_report([src("pi_sessions")], proj(last_build="2026-10-15T00:00:00"),
                                   good_probes(), None, NOW),
            memvitals.build_report([src("pi_sessions")], proj(chunks=100, by_source={"pi_sessions": {"chunks": 99}}),
                                   good_probes(), None, NOW),
            memvitals.build_report([src("pi_sessions")], proj(),
                                   good_probes()[:2] + [probe("probe:reverse", "error", "返回 3 条")], None, NOW),
        ]
        for rep in reps:
            for c in rep["checks"]:
                if c["status"] != "ok":
                    self.assertTrue(c["reason"].strip(), f"{c['id']} 红而无理由")
                    self.assertGreater(len(c["reason"]), 4, f"{c['id']} 理由过短")

    def test_anomalies_mirror_checks(self):
        rep = memvitals.build_report([src("amr_memory", ok=False, reason="路径不存在")],
                                     proj(), good_probes(), None, NOW)
        bad = [c["id"] for c in rep["checks"] if c["status"] != "ok"]
        self.assertEqual(sorted(bad), sorted(a["id"] for a in rep["anomalies"]))


class TestMustBeAbleToGoRed(unittest.TestCase):
    def test_unreachable_source_turns_error_and_names_it(self):
        rep = memvitals.build_report([src("amr_memory", ok=False, reason="不可达：路径不存在")],
                                     proj(), good_probes(), None, NOW)
        self.assertEqual(rep["verdict"], "error")
        self.assertIn("amr_memory", json.dumps(rep["anomalies"], ensure_ascii=False))
        self.assertTrue(any(a["id"] == "l0:amr_memory" for a in rep["anomalies"]))

    def test_all_green_is_ok(self):
        """反面：全绿不能是 error —— 否则探针是恒红，同样无效。"""
        rep = memvitals.build_report([src("pi_sessions")], proj(), good_probes(), None, NOW)
        self.assertEqual(rep["verdict"], "ok", rep["anomalies"])

    def test_disabled_source_is_off_not_red(self):
        """停用 ≠ 故障：amr 裁定停用后不许再天天报红。"""
        rep = memvitals.build_report(
            [src("amr_memory", ok=False, enabled=False, status="off", reason="已停用")],
            proj(), good_probes(), None, NOW)
        self.assertEqual(rep["verdict"], "ok")
        self.assertFalse(any(a["id"].startswith("l0:") for a in rep["anomalies"]))

    def test_rows_drift_is_error(self):
        rep = memvitals.build_report([src("pi_sessions")], proj(chunks=100, by_source={"pi_sessions": {"chunks": 90}}),
                                     good_probes(), None, NOW)
        self.assertEqual(rep["verdict"], "error")
        self.assertTrue(any(a["id"] == "l3:rows" for a in rep["anomalies"]))

    def test_reverse_probe_red_on_anything_returned(self):
        p = good_probes()
        p[3] = probe("probe:reverse", "error", "不可能命中的词返回 3 条")
        rep = memvitals.build_report([src("pi_sessions")], proj(), p, None, NOW)
        self.assertEqual(rep["verdict"], "error")

    def test_context_zero_chars_is_error(self):
        p = good_probes()
        p[4] = probe("probe:context", "error", "注入包 0 字符")
        rep = memvitals.build_report([src("pi_sessions")], proj(), p, None, NOW)
        self.assertEqual(rep["verdict"], "error")


class TestFreshness(unittest.TestCase):
    def test_projection_fresh(self):
        rep = memvitals.build_report([src("pi_sessions")], proj(last_build="2026-10-18T10:30:00"),
                                     good_probes(), None, NOW)
        c = next(c for c in rep["checks"] if c["id"] == "l1:projection")
        self.assertEqual(c["status"], "ok")

    def test_projection_warn_at_36h(self):
        lb = (NOW - timedelta(hours=40)).isoformat(timespec="seconds")
        rep = memvitals.build_report([src("pi_sessions")], proj(last_build=lb), good_probes(), None, NOW)
        c = next(c for c in rep["checks"] if c["id"] == "l1:projection")
        self.assertEqual(c["status"], "warn")
        self.assertIn("40", c["reason"])

    def test_projection_error_at_72h(self):
        lb = (NOW - timedelta(hours=80)).isoformat(timespec="seconds")
        rep = memvitals.build_report([src("pi_sessions")], proj(last_build=lb), good_probes(), None, NOW)
        self.assertEqual(rep["verdict"], "error")

    def test_naive_timestamp_is_read_as_local(self):
        """meta 里的 last_build 是本地时间（systemd 写的），不能当 UTC。"""
        local_now = NOW.astimezone()
        lb = (local_now - timedelta(hours=1)).replace(tzinfo=None).isoformat(timespec="seconds")
        age = memvitals._age_hours(lb, NOW)
        self.assertIsNotNone(age)
        self.assertLess(abs(age - 1.0), 0.2, f"age={age}")


class TestLatencyStrikes(unittest.TestCase):
    def test_single_spike_does_not_warn(self):
        """判例 106：单次读数自带不确定度，一次抖动不许报劣化。"""
        prev = {"history": [{"probes": [{"id": "probe:disk", "took_ms": 20}]}],
                "checks": [], "sources": []}
        p = good_probes()
        p[0]["evidence"]["took_ms"] = 200.0
        rep = memvitals.build_report([src("pi_sessions")], proj(), p, prev, NOW)
        self.assertEqual(rep["verdict"], "ok")

    def test_repeated_spike_warns(self):
        """连续 3 次超基线才报 —— 基线取全长中位数（17 次 20ms + 3 次 200ms ⇒ 基线 20ms）。"""
        hist = [{"probes": [{"id": "probe:disk", "took_ms": 20}]} for _ in range(17)]
        hist += [{"probes": [{"id": "probe:disk", "took_ms": 200}]} for _ in range(3)]
        prev = {"history": hist, "checks": [], "sources": []}
        p = good_probes()
        p[0]["evidence"]["took_ms"] = 200.0
        rep = memvitals.build_report([src("pi_sessions")], proj(), p, prev, NOW)
        self.assertEqual(rep["verdict"], "warn")
        self.assertTrue(any(a["id"] == "lat:probe:disk" for a in rep["anomalies"]))


class TestSchemaAndHistory(unittest.TestCase):
    def test_schema_version_is_stable(self):
        """schema 变更必须显式改常量：跨版本比较趋势会失真。"""
        self.assertEqual(memvitals.SCHEMA, 1)

    def test_history_capped(self):
        prev = {"history": [{"as_of": "x", "verdict": "ok", "probes": []}] * (memvitals.HISTORY_MAX + 10)}
        rep = memvitals.build_report([src("pi_sessions")], proj(), good_probes(), prev, NOW)
        self.assertEqual(len(rep["history"]), memvitals.HISTORY_MAX)

    def test_required_keys(self):
        rep = memvitals.build_report([src("pi_sessions")], proj(), good_probes(), None, NOW)
        for k in ("schema", "as_of", "verdict", "summary", "anomalies", "notes",
                  "checks", "sources", "probes"):
            self.assertIn(k, rep)
        self.assertIn(rep["verdict"], ("ok", "warn", "error"))


class TestInfoIsNotWarn(unittest.TestCase):
    """已知的、可接受的陈旧（本地 4 条演示便签）不能把整页永久染黄。

    这是「狼来了」的反面：15 天静默停更的教训要求**可见**，不是要求**报警**。
    """

    def test_stale_local_l1_is_info_and_keeps_verdict_ok(self):
        s = src("local", count=4)
        s["fresh_at"] = "2026-09-06"
        rep = memvitals.build_report([s, src("pi_sessions")], proj(), good_probes(), None, NOW)
        self.assertEqual(rep["verdict"], "ok")
        self.assertTrue(any(n["id"] == "l1:local" for n in rep["notes"]))
        self.assertFalse(any(a["id"] == "l1:local" for a in rep["anomalies"]))
        n = next(n for n in rep["notes"] if n["id"] == "l1:local")
        self.assertIn("TDAI", n["reason"], "理由必须说明为什么不算故障")

    def test_semantic_floor_is_noted_not_red(self):
        p = good_probes()
        p[3]["evidence"]["semantic_floor"] = {"count": 3, "top_score": 0.77}
        rep = memvitals.build_report([src("pi_sessions")], proj(), p, None, NOW)
        self.assertEqual(rep["verdict"], "ok")
        self.assertTrue(any(n["id"] == "note:semantic_floor" for n in rep["notes"]))

    def test_three_info_notes_are_merged_into_one(self):
        """2026-12-21 用户令：记忆知识页 3 条说明精简为 1 条。

        投影退役 + 本地 L1 便签陈旧 + 语义无下限同时出现时，report["notes"] 必须只有
        1 条摘要（summary.notes=1）；原始三条 info 仍留在 checks 里可审计。
        """
        s = src("local", count=4)
        s["fresh_at"] = "2026-09-06"
        p = good_probes()
        p[3]["evidence"]["semantic_floor"] = {"count": 3, "top_score": 0.77}
        pr = proj()
        pr["retired"] = True
        pr["retired_reason"] = "用户裁定退役，检索改由 rg + TDAI 承担。"
        rep = memvitals.build_report([s, src("pi_sessions")], pr, p, None, NOW)
        self.assertEqual(len(rep["notes"]), 1, "3 条 info 说明必须合并成 1 条：%r" % rep["notes"])
        n = rep["notes"][0]
        self.assertEqual(n["id"], "note:summary")
        for kw in ("退役", "TDAI", "语义", "3 条", "0.77"):
            self.assertIn(kw, n["reason"])
        self.assertEqual(rep["summary"]["notes"], 1)
        self.assertEqual(rep["verdict"], "ok")
        info_ids = {c["id"] for c in rep["checks"] if c["status"] == "info"}
        self.assertTrue({"l1:projection", "l1:local"} <= info_ids,
                        "checks 里原始 info 项不得丢失：%r" % info_ids)


class TestProjectionCache(unittest.TestCase):
    """分组计数按 db mtime 缓存：数据没变不得重扫 2.4GB。

    判据要求**双向**：mtime 不变 ⇒ 必须复用；mtime 变了 ⇒ 必须重算。
    只测前者会造出「永远缓存」的恒真判据。
    """

    def _make_db(self, td):
        p = pathlib.Path(td) / "memindex.db"
        con = sqlite3.connect(p)
        con.executescript("""
            CREATE TABLE fed_proj(source TEXT, path TEXT, realpath TEXT, l1 INT, l2 INT,
                                  mtime INT, size INT, chunk_no INT, text TEXT);
            CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
        """)
        con.executemany("INSERT INTO meta VALUES(?,?)",
                        [("files", "2"), ("chunks", "3"), ("last_build", "2026-10-18T10:31:16")])
        con.executemany(
            "INSERT INTO fed_proj VALUES(?,?,?,0,0,?,0,0,'t')",
            [("pi_sessions", "a.md", "a.md", 100), ("pi_sessions", "b.md", "b.md", 200),
             ("codex_sessions", "c.md", "c.md", 300)])
        con.commit()
        con.close()
        return p

    def _with_db(self, p):
        old = memvitals.PROJ_DB
        memvitals.PROJ_DB = p
        self.addCleanup(lambda: setattr(memvitals, "PROJ_DB", old))

    def test_reuse_when_db_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._make_db(td)
            self._with_db(p)
            first = memvitals.collect_projection()
            self.assertFalse(first["cached"])
            self.assertEqual(first["by_source"]["pi_sessions"]["chunks"], 2)
            again = memvitals.collect_projection({"projection": first})
            self.assertTrue(again["cached"], "mtime 未变却重扫全表")
            self.assertEqual(again["by_source"], first["by_source"])
            self.assertEqual(again["db_mtime"], first["db_mtime"])

    def test_recompute_when_db_changes(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._make_db(td)
            self._with_db(p)
            first = memvitals.collect_projection()
            os.utime(p, (first["db_mtime"] + 5, first["db_mtime"] + 5))
            again = memvitals.collect_projection({"projection": first})
            self.assertFalse(again["cached"], "mtime 变了仍用旧分组数")
            self.assertNotEqual(again["db_mtime"], first["db_mtime"])


class TestReadOnly(unittest.TestCase):
    def test_no_write_sql(self):
        text = (pathlib.Path(memvitals.__file__)).read_text(encoding="utf-8")
        for bad in ("INSERT INTO", "UPDATE ", "DELETE FROM", "DROP TABLE", "TRUNCATE"):
            self.assertNotIn(bad, text, f"探针不得出现写 SQL：{bad}")

    def test_projection_opened_readonly(self):
        text = (pathlib.Path(memvitals.__file__)).read_text(encoding="utf-8")
        self.assertIn("mode=ro", text)


class TestHistoryTookMs(unittest.TestCase):
    """L2：took_ms 必须逐轮进 history，否则「稳态 p95<1s」无法事后复核。

    反例（2026-10-18）：只写 summary.took_ms ⇒ 每轮被下一轮覆盖，落盘 history 全 null，
    判据只剩当场单点，换个负载就说不清是否劣化。
    """

    def test_summary_and_history_both_carry_took(self):
        rep = memvitals.build_report([src("pi_sessions")], proj(), good_probes(),
                                     None, NOW, took_ms=123.4)
        self.assertEqual(rep["summary"]["took_ms"], 123.4)
        self.assertEqual(rep["history"][-1]["took_ms"], 123.4, "history 未记录本轮耗时")

    def test_prev_history_kept_and_new_entry_appended(self):
        old = {"history": [{"as_of": "2026-10-18T20:00:00+08:00", "verdict": "ok",
                            "anomalies": 0, "took_ms": 300.0, "probes": []}]}
        rep = memvitals.build_report([src("pi_sessions")], proj(), good_probes(),
                                     old, NOW, took_ms=280.0)
        self.assertEqual(len(rep["history"]), 2)
        self.assertEqual([h["took_ms"] for h in rep["history"]], [300.0, 280.0],
                         "旧条目被覆盖或新条目没追加")

    def test_missing_took_stays_none_not_zero(self):
        """拿不到耗时必须留 null，不得回填 0——0 会被算进 p95 拉低基线。"""
        rep = memvitals.build_report([src("pi_sessions")], proj(), good_probes(), None, NOW)
        self.assertIsNone(rep["history"][-1]["took_ms"])


class TestAtomicWrite(unittest.TestCase):
    def test_write_and_reload(self):
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td) / "memvitals.json"
            rep = memvitals.build_report([src("pi_sessions")], proj(), good_probes(), None, NOW)
            memvitals.write_report(rep, out)
            got = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(got["verdict"], "ok")
            self.assertEqual([p.name for p in out.parent.iterdir()], ["memvitals.json"],
                             "临时文件必须被清理，不能留 .tmp 在目录里")


if __name__ == "__main__":
    unittest.main(verbosity=2)
