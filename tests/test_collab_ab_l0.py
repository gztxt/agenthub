#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：协同 A/B 批修复的契约闸门（2026-12-17）。

覆盖（每条对应一个已实测缺陷，不是“补覆盖率”）：

A1 心跳：模块级全局名必须都有定义（`_hb_prev` 未定义被 except 吞掉 → 死代码 5 天）。
A2 预算：`_create_run` 必须落 `task_run_budgets`，run 级闸门才可能生效。
A3 交付：`submitted` 依赖必须进下游 prompt（调度与拼 prompt 同口径）。
A4 验收：API 不得自报 `by=auto`，人工接受必须举证。
A5 截止：纯函数 `deadline_from/deadline_passed` 的方向与边界。
B1 预检：reads 缺失（非可选）阻断；可选输入/新建目录只提示。
B2 契约：`files` 回推 reads/writes；写类不再把输入当产物。
B3 摘要：结论类型可区分；纯路径会被物化成「路径 + 正文开头」。
B6 前端：计划卡有 reads/writes；结果页不再用 “flash” 子串 KPI。
"""
import ast
import asyncio
import builtins
import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

import os  # noqa: E402

os.environ["HUB_MODEL_CATALOG"] = "off"
os.environ.setdefault("HUB_TEST_MODE", "1")

import db                    # noqa: E402
import run_summary as rs     # noqa: E402
import tasks                 # noqa: E402
import tasks_dag as dag      # noqa: E402
import tasks_runner as runner  # noqa: E402
import tasks_tiers as tiers  # noqa: E402
from fastapi import HTTPException  # noqa: E402


class _DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0collabab-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        tasks.ensure_schema()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved

    def _mk(self, goal="做", items=None, budget_tokens=None, budget_ms=None):
        items = items or [{"id": "t1", "task": "做", "agent_id": "claude-code",
                           "deps": [], "difficulty": 1, "model": None}]
        return dag._create_run(goal, items, verify_kind="nonempty",
                               budget_ms=budget_ms, budget_tokens=budget_tokens)


class TestNoUndefinedGlobals(unittest.TestCase):
    """A1 的根因是「引用未定义变量 + 异常被吞」。静态扫描防止同类再犯。"""

    def test_runner_has_no_undefined_module_names(self):
        # 拆分阶段5/6：派发/恢复/孤儿簇迁出，同防线扩扫新文件
        for fname in ("tasks_runner.py", "tasks_dispatch.py",
                      "tasks_recovery.py", "tasks_orphan.py",
                      "tasks_status.py", "profiles_data.py",
                      "profiles_registry.py", "memory_consts.py",
                      "modelcfg_core.py", "skill_scan.py"):  # 断环 B/C/D/E/F 新地基同防线
            with self.subTest(file=fname):
                self._assert_no_undefined(fname)

    def _assert_no_undefined(self, fname):
        tree = ast.parse((_REPO / "src" / fname).read_text(encoding="utf-8"))
        stores, imports = set(), set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                stores.add(n.id)
            if isinstance(n, ast.arg):
                stores.add(n.arg)
            if isinstance(n, ast.ExceptHandler) and n.name:
                # except ... as e 的绑定名是字符串不是 Name 节点；
                # 阶段5 dispatch 里 e 只来自 except，旧扫描靠门面别处
                # 的 e 赋值掩盖，扩扫后须正确计入绑定（非未定义）。
                stores.add(n.name)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                stores.add(n.name)
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                for a in n.names:
                    imports.add((a.asname or a.name).split(".")[0])
        bad = []
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)):
                continue
            nm = n.id
            # __file__ 等模块 dunder 由解释器注入（skill_scan 扩扫后首现），非未定义
            if nm in stores or nm in imports or hasattr(builtins, nm) or nm == "__file__":
                continue
            if nm.isupper():
                continue
            bad.append((n.lineno, nm))
        self.assertEqual([], sorted(set(bad)),
                         "存在未定义的模块级名字（会被 except 吞成静默死代码）")

    def test_heartbeat_state_is_local_and_defined(self):
        src = (_REPO / "src" / "tasks_runner.py").read_text(encoding="utf-8")
        self.assertNotIn("_hb_prev", src, "A1：心跳状态不得再指向未定义的模块级变量")
        self.assertIn("hb_prev: Dict[str, tuple] = {}", src)
        self.assertIn("hb_prev[tid] = (ticks, now_ts, io_bytes)", src)


class TestRunBudget(_DbCase):
    """A2：run 级预算必须落 `task_run_budgets`，否则前端预算与重试余量闸都是装饰。"""

    def test_budget_row_is_written(self):
        rid = self._mk(budget_tokens=1000, budget_ms=60000)
        rows = db.query("SELECT * FROM task_run_budgets WHERE run_id=?", (rid,))
        self.assertEqual(1, len(rows))
        self.assertEqual(1000, rows[0]["budget_tokens"])
        self.assertEqual(60000, rows[0]["budget_ms"])

    def test_no_budget_means_no_row(self):
        rid = self._mk()
        self.assertEqual([], db.query("SELECT * FROM task_run_budgets WHERE run_id=?", (rid,)))

    def test_run_gate_uses_spent_total(self):
        rid = self._mk(budget_tokens=1000)
        db.execute("UPDATE tasks SET spent_tokens=1200 WHERE run_id=?", (rid,))
        self.assertIn("token", tiers.run_budget_exceeded(rid) or "")
        allow, why = tiers.run_budget_allows(rid, next_tokens=100)
        self.assertFalse(allow)
        self.assertIn("预算", why)


class TestSubmittedHandoff(_DbCase):
    """A3：`submitted` 是已交付（调度口径），prompt 必须拿得到它的产物。"""

    def test_submitted_upstream_reaches_prompt(self):
        rid = self._mk(items=[
            {"id": "t1", "task": "写报告", "agent_id": "claude-code", "deps": [],
             "difficulty": 2, "writes": ["work/a.md"], "deliverable": "work/a.md"},
            {"id": "t2", "task": "汇总", "agent_id": "claude-code", "deps": ["t1"],
             "difficulty": 2},
        ])
        db.execute("UPDATE tasks SET status='submitted',output=?,verify_reason=?,"
                   "deliverable=? WHERE run_id=? AND task_id='t1'",
                   ("上游正文-ABC", "judge off_topic（未摘到证据）", "work/a.md", rid))
        row = db.query("SELECT * FROM tasks WHERE run_id=? AND task_id='t2'", (rid,))[0]
        prompt = asyncio.run(runner._prepare_prompt(rid, dict(row)))
        self.assertIn("上游正文-ABC", prompt)
        self.assertIn("尚未被接受", prompt)
        self.assertIn("work/a.md", prompt)


class TestAcceptGuard(_DbCase):
    """A4：`by=auto` 是系统保留词，API 入口不得自报；人工接受必须举证。"""

    def test_auto_is_rejected(self):
        rid = self._mk()
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(tasks.accept_run(rid, tasks.AcceptIn(by="auto")))
        self.assertEqual(400, cm.exception.status_code)

    def test_proof_required(self):
        rid = self._mk()
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(tasks.accept_run(rid, tasks.AcceptIn(by="user")))
        self.assertEqual(400, cm.exception.status_code)


class TestDeadlinePure(unittest.TestCase):
    def test_deadline_from_and_passed(self):
        base = "2026-12-17T00:00:00+00:00"
        dl = tiers.deadline_from(base, seconds=7200)
        self.assertEqual("2026-12-17T02:00:00+00:00", dl)
        self.assertFalse(tiers.deadline_passed(dl, "2026-12-17T01:59:59+00:00"))
        self.assertTrue(tiers.deadline_passed(dl, "2026-12-17T02:00:00+00:00"))
        self.assertTrue(tiers.deadline_passed(dl, "2026-12-17T02:00:01+00:00"))

    def test_empty_or_bad_deadline_never_kills(self):
        self.assertFalse(tiers.deadline_passed(None))
        self.assertFalse(tiers.deadline_passed(""))
        self.assertFalse(tiers.deadline_passed("not-a-time"))

    def test_zero_disables(self):
        self.assertEqual("", tiers.deadline_from("2026-12-17T00:00:00+00:00", seconds=0))


class TestPlanPaths(unittest.TestCase):
    """B1/B2：输入/产物分开；缺失输入阻断（可选输入只提示）。"""

    def test_preflight_blocks_missing_read(self):
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "exists.txt").write_text("x", encoding="utf-8")
            pre = dag.path_preflight([
                {"id": "t1", "task": "读两个文件",
                 "reads": ["exists.txt", "missing.txt"], "writes": []},
            ], root=d)
        self.assertTrue(any("missing.txt" in w for w in pre["warnings"]))
        self.assertFalse(any("exists.txt" in w for w in pre["warnings"]))

    def test_optional_read_is_advisory(self):
        with tempfile.TemporaryDirectory() as d:
            pre = dag.path_preflight([
                {"id": "t1", "task": "读取 optional 配置（若存在）",
                 "reads": ["missing.yaml"], "writes": []},
            ], root=d)
        self.assertEqual([], pre["warnings"])
        self.assertTrue(any("missing.yaml" in a for a in pre["advisories"]))

    def test_escape_is_warning(self):
        with tempfile.TemporaryDirectory() as d:
            pre = dag.path_preflight([
                {"id": "t1", "task": "读", "reads": ["../etc/passwd"], "writes": []},
            ], root=d)
        self.assertTrue(any("越出仓库根" in w for w in pre["warnings"]))

    def test_validate_dag_derives_reads_and_writes(self):
        items = dag._validate_dag([
            {"id": "t1", "task": "修改 agenthub/src/a.py 并写报告",
             "files": ["agenthub/src/a.py", "work/out.md"],
             "deliverable": "work/out.md", "deps": []},
        ], known_agents={"claude-code"}, default_agent="claude-code")
        t = items[0]
        self.assertEqual(["work/out.md"], t["writes"])
        self.assertEqual(["agenthub/src/a.py"], t["reads"])
        self.assertEqual("work/out.md", t["deliverable"])

    def test_readonly_task_keeps_files_as_reads(self):
        items = dag._validate_dag([
            {"id": "t1", "task": "阅读 agenthub/src/a.py 并总结",
             "files": ["agenthub/src/a.py"], "deps": []},
        ], known_agents={"claude-code"}, default_agent="claude-code")
        self.assertEqual([], items[0]["writes"])
        self.assertEqual(["agenthub/src/a.py"], items[0]["reads"])
        self.assertEqual("", items[0]["deliverable"])


class TestSummaryKind(unittest.TestCase):
    def _row(self, tid, status="success", role="implement", output="正文", deps=None):
        return {"task_id": tid, "status": status, "role": role, "output": output,
                "deps": deps or "[]", "finished_at": "2026-12-17T00:00:00+00:00",
                "updated_at": "2026-12-17T00:00:00+00:00"}

    def test_synthesis_kind(self):
        rows = [self._row("t_sum", role="synthesize", output="统一结论")]
        tid, text, kind = rs.pick_synthesis_ex(rows)
        self.assertEqual(("t_sum", "统一结论", "synthesis"), (tid, text, kind))

    def test_digest_kind(self):
        rows = [self._row("t_sum", status="failed", role="synthesize", output=""),
                self._row("t1", output="子结论")]
        _tid, text, kind = rs.pick_synthesis_ex(rows)
        self.assertEqual("digest", kind)
        self.assertIn("未经二次综合", text)

    def test_fallback_kind(self):
        rows = [self._row("t1"), self._row("t2", output="末条")]
        _tid, text, kind = rs.pick_synthesis_ex(rows)
        self.assertEqual("fallback", kind)
        self.assertEqual("末条", text)

    def test_two_tuple_api_still_works(self):
        rows = [self._row("t_sum", role="synthesize", output="结论")]
        self.assertEqual(("t_sum", "结论"), rs.pick_synthesis(rows))

    def test_bare_path_is_materialized(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                         encoding="utf-8") as fh:
            fh.write("文件正文-123")
            p = fh.name
        try:
            got = rs._artifact_text(p)
        finally:
            os.unlink(p)
        self.assertIsNotNone(got)
        self.assertIn("产物：", got)
        self.assertIn("文件正文-123", got)

    def test_normal_text_is_not_mistaken_for_path(self):
        self.assertIsNone(rs._artifact_text("这是一段正常结论，不是路径"))
        self.assertIsNone(rs._artifact_text("line1\nline2"))


class TestLegacySummaryUpgrade(_DbCase):
    """B3 收尾：存量归档只有正文、没有类型时，路径型正文首次访问即物化。"""

    def test_path_summary_is_materialized_on_access(self):
        runner.ensure_run_columns()
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                         encoding="utf-8") as fh:
            fh.write("旧产物正文-XYZ")
            p = fh.name
        try:
            db.execute(
                "INSERT INTO task_runs(run_id,round,goal,origin,auto_rounds,created_at,"
                "summary_text,summary_task_id) VALUES('rlegacy',1,'g','api',0,?,?,?)",
                (tiers._now(), p, "t9"))
            out = rs.ensure("rlegacy")
            self.assertEqual("artifact_pointer", out["summary_kind"])
            self.assertIn("旧产物正文-XYZ", out["summary_text"])
            row = db.query("SELECT summary_kind FROM task_runs WHERE run_id='rlegacy'")[0]
            self.assertEqual("artifact_pointer", row["summary_kind"], "升级必须落库")
        finally:
            os.unlink(p)

    def test_plain_text_legacy_summary_is_not_rewritten(self):
        runner.ensure_run_columns()
        db.execute(
            "INSERT INTO task_runs(run_id,round,goal,origin,auto_rounds,created_at,"
            "summary_text,summary_task_id) VALUES('rplain',1,'g','api',0,?,?,?)",
            (tiers._now(), "这是一段正常结论，不是路径", "t9"))
        out = rs.ensure("rplain")
        self.assertEqual("synthesis", out["summary_kind"])
        self.assertEqual("这是一段正常结论，不是路径", out["summary_text"])


class TestFrontendContract(unittest.TestCase):
    def test_plan_editor_has_reads_and_writes(self):
        src = (_REPO / "static" / "hub" / "18-collab.js").read_text(encoding="utf-8")
        self.assertIn('data-field="reads"', src)
        self.assertIn('data-field="writes"', src)

    def test_no_flash_substring_kpi(self):
        src = (_REPO / "static" / "hub" / "18-collab.js").read_text(encoding="utf-8")
        self.assertNotIn("flash 实测占比", src)


if __name__ == "__main__":
    unittest.main()
