#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 · T-12：DAG 创建期拒孤儿/悬挂（不再等 runner 整批强杀）。

四类坏图须在创建期（_validate_dag / decompose 入口）被拒且报错含节点 id：
  1. 悬挂依赖：deps 指向不存在节点；
  2. 孤儿叶子：多叶子图里无下游、非汇总、无 leaf_ok 的叶子（经 decompose
     最终形态校验；_validate_dag 阶段多叶子合法，因为汇总节点还没补）；
  3. 12 满挤占：满员多叶子无汇总收口，无法追加汇总 ⇒ 拒单（不合并、不静默）；
  4. 环：报错须点名环上节点（既有能力，加节点定位）。
合法图零误拒：单叶子收口（含 Leader 自写聚合、仅 role=synthesize 的单叶）、
汇总收口多叶子、leaf_ok 标记叶子、手动计划经 plan/run 入口落库（合法图）。

L0 hermetic：零网络、不 import src.main、不写 data/*.db。
入口清单见 work/wave4/T-12-report.md。
"""
import asyncio
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

from fastapi import HTTPException

import tasks_dag as dag
import tasks_tiers as tiers


KNOWN = {"codex", "claude-code"}
REAL_DEFAULT = "codex"


def _n(tid, deps=None, **kw):
    base = {"id": tid, "task": "做 %s" % tid, "agent_id": "codex",
            "deps": list(deps or [])}
    base.update(kw)
    return base


def _bad(tid, detail):
    return "%s %s" % (detail, tid)


class TestHangingDeps(unittest.TestCase):
    def test_dangling_dep_rejected_with_both_ids(self):
        with self.assertRaises(HTTPException) as ctx:
            dag._validate_dag([_n("t1"), _n("t2", ["ghost"])], KNOWN, REAL_DEFAULT)
        self.assertEqual(400, ctx.exception.status_code)
        self.assertIn("t2", ctx.exception.detail)
        self.assertIn("ghost", ctx.exception.detail)
        self.assertIn("悬挂", ctx.exception.detail)

    def test_self_dep_is_cycle_not_hanging(self):
        with self.assertRaises(HTTPException) as ctx:
            dag._validate_dag([_n("t1", ["t1"])], KNOWN, REAL_DEFAULT)
        self.assertIn("循环", ctx.exception.detail)
        self.assertIn("t1", ctx.exception.detail)


class TestCycleIds(unittest.TestCase):
    def test_cycle_error_names_ring_nodes(self):
        with self.assertRaises(HTTPException) as ctx:
            dag._validate_dag([_n("a", ["b"]), _n("b", ["a"]), _n("c")],
                              KNOWN, REAL_DEFAULT)
        detail = ctx.exception.detail
        self.assertIn("循环", detail)
        self.assertIn("a", detail)
        self.assertIn("b", detail)


class TestCapacityCrowding(unittest.TestCase):
    def test_full_multi_leaf_no_synth_rejected(self):
        items = [_n("t%d" % i) for i in range(1, tiers.MAX_TASKS + 1)]
        with self.assertRaises(HTTPException) as ctx:
            dag._validate_dag(items, KNOWN, REAL_DEFAULT)
        detail = ctx.exception.detail
        self.assertIn("上限", detail)
        for tid in ("t1", "t%d" % tiers.MAX_TASKS):
            self.assertIn(tid, detail)

    def test_full_with_synth_present_passes(self):
        items = [_n("t%d" % i) for i in range(1, tiers.MAX_TASKS)]
        items.append(_n("t12", ["t%d" % i for i in range(1, tiers.MAX_TASKS)],
                        role="synthesize"))
        out = dag._validate_dag(items, KNOWN, REAL_DEFAULT)
        self.assertEqual(tiers.MAX_TASKS, len(out))

    def test_full_all_leaf_ok_passes(self):
        items = [_n("t%d" % i, leaf_ok=True) for i in range(1, tiers.MAX_TASKS + 1)]
        out = dag._validate_dag(items, KNOWN, REAL_DEFAULT)
        self.assertEqual(tiers.MAX_TASKS, len(out))
        self.assertTrue(all(x.get("leaf_ok") for x in out))

    def test_below_capacity_multi_leaf_passes_validate(self):
        """未满时多叶子在校验层合法 —— 汇总由 ensure_synthesis 在后面补。"""
        out = dag._validate_dag([_n("t1"), _n("t2")], KNOWN, REAL_DEFAULT)
        self.assertEqual(2, len(out))


class TestOrphanLeavesFinal(unittest.TestCase):
    """孤儿判定在最终形态（汇总补完之后）；单叶子不算孤儿。"""

    def test_multi_leaf_no_synth_no_leaf_ok_rejected(self):
        items = [_n("t1", leaf_ok=True), _n("t2")]
        with self.assertRaises(HTTPException) as ctx:
            dag._assert_no_orphan_leaves(items)
        self.assertIn("t2", ctx.exception.detail)
        self.assertIn("孤儿", ctx.exception.detail)

    def test_leaf_ok_exempts(self):
        dag._assert_no_orphan_leaves([_n("t1", leaf_ok=True), _n("t2", leaf_ok=True)])

    def test_synth_exempts(self):
        dag._assert_no_orphan_leaves(
            [_n("t1"), _n("t_sum", ["t1"], role="synthesize")])
        dag._assert_no_orphan_leaves(
            [_n("t1"), _n("t2"), _n("t_sum", ["t1", "t2"], role="implement")])

    def test_single_leaf_not_orphan(self):
        dag._assert_no_orphan_leaves([_n("t1")])
        dag._assert_no_orphan_leaves([_n("t1"), _n("t2", ["t1"])])


class TestLegalGraphsNoFalseReject(unittest.TestCase):
    def test_single_task(self):
        self.assertEqual(1, len(dag._validate_dag([_n("t1")], KNOWN, REAL_DEFAULT)))

    def test_chain(self):
        out = dag._validate_dag([_n("t1"), _n("t2", ["t1"]), _n("t3", ["t2"])],
                                KNOWN, REAL_DEFAULT)
        self.assertEqual(3, len(out))

    def test_leader_aggregator_single_leaf(self):
        out = dag._validate_dag(
            [_n("t1"), _n("t2"), _n("t3", ["t1", "t2"])], KNOWN, REAL_DEFAULT)
        self.assertEqual(3, len(out))

    def test_leaf_ok_roundtrip(self):
        out = dag._validate_dag([_n("t1", leaf_ok=True), _n("t2", ["t1"])],
                                KNOWN, REAL_DEFAULT)
        self.assertTrue(out[0].get("leaf_ok"))


class TestDecomposeEntryRejectsOrphan(unittest.TestCase):
    """手动/API 直落库路径（client_plan）与 LLM 路径共用同一校验：
    合法图零误拒、孤儿图创建期被拒且报错含节点 id。"""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0dag-"))
        self._saved_ctx = dict(tiers._ctx)
        tiers._ctx["agent_ids_fn"] = lambda: set(KNOWN)
        self._saved_work = dag._work_root
        dag._work_root = lambda: str(self.tmp)
        self.addCleanup(self._restore)

    def _restore(self):
        tiers._ctx.clear()
        tiers._ctx.update(self._saved_ctx)
        dag._work_root = self._saved_work

    def _decompose(self, tasks, dry_run=True):
        body = dag.DecomposeIn(goal="验证 DAG 创建期校验", tasks=tasks,
                               dry_run=dry_run, plan_review=False)
        return asyncio.run(dag.decompose(body))

    def test_parallel_leaves_get_synth_not_rejected(self):
        doc = self._decompose([_n("t1"), _n("t2")])
        self.assertTrue(doc["synthesis"]["added"], doc.get("synthesis"))

    def test_orphan_leaf_via_client_plan_rejected(self):
        # 真孤儿：两条独立链的叶子都没人收口、又没有任何汇总节点，
        # 且容量已满无法追加（12 节点两链）⇒ 创建期拒。
        tasks = ([_n("a1"), _n("a2", ["a1"])]
                 + [_n("b%d" % i) for i in range(1, 11)])
        with self.assertRaises(HTTPException) as ctx:
            self._decompose(tasks)
        self.assertIn("a2", ctx.exception.detail)
        # 12 满时在 _validate_dag 阶段先以挤占拒单（同样含叶子 id、指明修法），
        # 走不到最终叶子门——断言认这条「上限」文案即可。
        self.assertIn("上限", ctx.exception.detail)

    def test_leaf_ok_via_client_plan_passes(self):
        doc = self._decompose([_n("t1"), _n("t2", leaf_ok=True)])
        self.assertIn("run_id", doc)


if __name__ == "__main__":
    unittest.main()
