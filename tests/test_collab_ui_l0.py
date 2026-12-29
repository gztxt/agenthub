#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：协同工作台的三个「看得见」约束（2026-11-27 T6 收尾）。

都是实测踩出来的：
1. 进页自动打开非终态 run —— 只查 `state=running` 会漏掉刚拆解还没开跑的 `pending`
   （实测 run 5e9a6c2a18：`running=[]` 但页面有活任务）。
2. 汇总页「成本 × 成功率」两块数据来自**两个不同端点**，前端只 join 不重算。
3. 新结构里不许出现 inline onclick（会旁路事件委托，前端硬判据 4.2）。
"""
import pathlib
import re
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
_JS = (_REPO / "static" / "hub" / "18-collab.js").read_text(encoding="utf-8")
_HTML = (_REPO / "templates" / "index.html").read_text(encoding="utf-8") + chr(10) + (_REPO / "static" / "hub.css").read_text(encoding="utf-8")  # 2026-12-29 T3 外提：样式判卷含 hub.css


def _collab_segment() -> str:
    i = _HTML.index('id="page-tasks"')
    j = _HTML.index('id="page-jobs"')
    return _HTML[i:j]


class TestAutoOpen(unittest.TestCase):
    def test_uses_non_terminal_filter_not_only_running(self):
        self.assertIn("cbAutoOpenRunning", _JS)
        self.assertIn("terminal = {", _JS)
        self.assertIn("r.state", _JS)
        # 反向：只按 state=running 取是已知缺陷，不许回退
        self.assertNotIn("runs?state=running&limit=1", _JS)

    def test_does_not_steal_an_open_run(self):
        self.assertIn("if (currentRun) return;", _JS)


class TestCostPerf(unittest.TestCase):
    def test_joins_two_endpoints(self):
        self.assertIn("/api/tasks/stats", _JS)
        self.assertIn("/api/tasks/costs?group_by=model", _JS)

    def test_renders_into_existing_container(self):
        self.assertIn('id="statsCostPerf"', _collab_segment())

    def test_stats_tab_loads_it(self):
        self.assertIn("cbLoadCostPerf()", _JS)


class TestDelegatedInteractions(unittest.TestCase):
    """T6 新加的三类交互必须走事件委托（data-*），不许 inline onclick。

    为什么只测这三类：运行详情那几个按钮（startRun/retryRun/dagZoom）是 2026-11-03
    就有的静态写法，本轮没动它们，一并收紧会逼着重写无关代码（闸门量错对象）。
    新加的东西必须自己守规矩。"""

    def test_tabs_and_chips_use_data_attributes(self):
        seg = _collab_segment()
        self.assertIn('data-ctab="live"', seg)
        self.assertIn('data-cpanel="live"', seg)
        # Agent 芯片由 JS 渲染，源码里应带 data-ag
        self.assertIn("data-ag=", _JS)
        # 这三类元素上不许挂 inline onclick
        for bad in ('<button class="cb-tab on" data-ctab="live" onclick=',
                    "data-ag=\"' + escapeHtml(id) + '\" onclick="):
            self.assertNotIn(bad, seg + _JS)

    def test_tab_switch_binds_once(self):
        self.assertIn("dataset.bound", _JS)


if __name__ == "__main__":
    unittest.main()


class TestHistoryVisible(unittest.TestCase):
    """2026-11-27 用户报「历史页面无历史任务记录」。

    实测根因：flex 链断 ⇒ `.cb-right` 没有确定高度 ⇒ `.cb-view` 算出 0
    ⇒ 20 条历史渲染了但被裁到看不见（桌面 histViewH=0、窄屏 top=928 在视口外）。
    判据：.cb-right 只靠 min-height:0 跟随高度（不能写 height:0，那会算出 0）。
    """

    def test_cb_right_has_min_height_not_fixed_height(self):
        css = _HTML[_HTML.index(".cb-right {"):_HTML.index(".cb-right {") + 600]
        # 只看**声明**，不看注释（注释里会写「加 height:0 反把…」这句教训）
        self.assertIn("min-height: 0", css)
        self.assertIsNone(re.search(r"^\s*height:\s*0(px)?\s*;", css, re.M),
                          "写死 height:0 会让 .cb-view 高度算出 0")

    def test_narrow_tab_scrolls_right_pane_into_view(self):
        self.assertIn("cbScrollToRight", _JS)
        self.assertIn("HUB_NARROW_MQ", _JS, "断点必须复用全站唯一 matchMedia")

    def test_narrow_left_panel_collapses(self):
        seg = _collab_segment()
        self.assertIn('id="cbLeftToggle"', seg)
        self.assertIn("cbBindLeftToggle", _JS)



class TestHeadHintSingleLine(unittest.TestCase):
    """2026-12-21 用户令：协同工作台说明「要单行」。

    首版做法 nowrap + 省略号兜底，实测 900 宽被切在「先预览，」、768 宽切在「才用」——
    半句直接消失。二次修复：宽屏放得下仍是一行（68ch 上限已去掉），放不下时由
    text-wrap:balance 折成两行等长，全宽范围都不再出现省略号。
    """

    def _rule(self):
        i = _HTML.index(".cb-head-t { min-width: 0; }")
        block = _HTML[i:i + 900]
        j = block.index(".cb-head-t p {")
        return block[j:].split("}")[0]

    def test_hint_never_truncated(self):
        line = self._rule()
        self.assertIn("white-space: normal", line)
        self.assertIn("text-wrap: balance", line, "折行时要等长，避免「钱。」孤行")
        for bad in ("text-overflow: ellipsis", "white-space: nowrap", "max-width: 68ch"):
            self.assertNotIn(bad, line, "说明不得截断，也不得再设 68ch 折行上限")

    def test_narrow_breakpoints_do_not_renail_nowrap(self):
        # 窄屏断点只调字号；若再写回 nowrap/省略号，390 宽会横向溢出或截断
        self.assertEqual(
            _HTML.count(".cb-head-t p { font-size: var(--fs-sm); white-space: normal; }"), 0)
        self.assertEqual(_HTML.count(".cb-head-t p { font-size: var(--fs-sm); }"), 2)


class TestOutcomeBar(unittest.TestCase):
    """2026-11-27 用户令：执行情况摘要要显眼；失败项后面直接带「继续执行」。"""

    def test_four_chips_present(self):
        self.assertIn('id="cbOutcome"', _collab_segment())
        for label in ("成功", "失败", "运行中", "待执行"):
            self.assertIn(label, _JS)

    def test_failed_task_has_retry_button(self):
        self.assertIn("data-cb-retry", _JS)
        self.assertIn("/retry", _JS)
        # 单条重试必须带 task_id（整条重试是另一回事）
        self.assertIn("task_id: taskId", _JS)

    def test_history_row_has_retry(self):
        s04 = (_REPO / "static" / "hub" / "24-collab-tasks.js").read_text(encoding="utf-8")  # T-30 第二段：协同分节迁入 24
        self.assertIn('data-run-act="retry"', s04)
        self.assertIn("'retry'", s04)


class TestMainVsSubTask(unittest.TestCase):
    """2026-11-28 用户重申：历史必须分清「主任务（目标框输入的）」与「拆解后的子任务」。

    实测现状（CDP，登录态）：20 行历史、`.run-kicker` 全部为「主任务」、点开第一行后
    `.run-subs-h` = 「共 1 个子任务（拆解结果）」、子任务行含 执行者·模型 与失败原因。
    这里把「结构」钉住，防止下次重构把两级信息压回一行。
    """

    def setUp(self):
        self.s04 = (_REPO / "static" / "hub" / "24-collab-tasks.js").read_text(encoding="utf-8")  # T-30 第二段

    def test_history_row_labels_main_task(self):
        self.assertIn('class="run-kicker"', self.s04)
        self.assertIn(">主任务<", self.s04)
        self.assertIn('id="runsHint"', _HTML, "历史卡头要有「主任务 → 子任务」说明行")

    def test_subtask_rows_carry_who_and_reason(self):
        self.assertIn('class="run-subs-h"', self.s04)
        self.assertIn("个子任务（拆解结果）", self.s04)
        self.assertIn('class="run-sub-who"', self.s04, "子任务行必须显示执行者·模型·耗时")
        self.assertIn('class="run-sub-err"', self.s04, "失败子任务必须就地显示原因")
        for cls in ("run-kicker", "run-subs-h", "run-sub-h", "run-sub-who", "run-sub-err"):
            self.assertIn("." + cls, _HTML, "%s 缺 CSS ⇒ 渲染出来是裸文本" % cls)


class TestSummaryVisible(unittest.TestCase):
    """2026-12-02：总结必须「打开就有」，不能只存在接口里。

    同一份归档值（`task_runs.summary_text`）应在三个地方都看得到：历史行（收起预览）、
    历史展开区（全文，v0.13.232 已有）、「运行」卡（本次新增）。旧状下用「查看」打开详情
    的路径**完全看不到摘要**，用户只能推断为「没总结」。
    """

    def setUp(self):
        self.s04 = (_REPO / "static" / "hub" / "24-collab-tasks.js").read_text(encoding="utf-8")  # T-30 第二段

    def test_history_row_renders_backend_summary(self):
        self.assertIn("r.summary", self.s04, "列表行要用后端已返回的 280 字摘要")
        self.assertIn('class="run-sum1"', self.s04)
        self.assertIn(".run-sum1", _HTML, "缺 CSS ⇒ 行内预览不会被夹成 2 行")

    def test_run_panel_renders_summary_body(self):
        self.assertIn("loadRunDetailSum", self.s04, "「运行」卡必须自己拉一次归档摘要")
        self.assertIn("runDetailSum", self.s04)
        self.assertIn('id="runDetailSum"', _HTML, "容器要写进模板，否则 JS 拿到 null 静默不渲染")
        for cls in ("run-detail-sum", "run-detail-sum-body"):
            self.assertIn("." + cls, _HTML, "%s 缺 CSS ⇒ 结论正文不换行/不滚动" % cls)

    def test_no_inline_onclick_in_new_paths(self):
        self.assertNotIn('onclick="loadRunDetailSum', self.s04)
        self.assertNotIn('id="runDetailSum" onclick', _HTML)


class TestNoProcessAtTop(unittest.TestCase):
    """2026-12-02 用户令：「最上级只显示主任务执行结果，不显示执行过程；
    所有子任务的执行过程与结果都是折叠的；失败的任务没有结果。」

    这里钉住结构（渲染断言在 `tests/probe_run_summary_visible.py` 的 E/F/G）：
    - 行头只留状态 + 成功/失败，过程量进 `runProcCache` → 折叠块 `details.run-proc`；
    - 每条子任务是 `details.run-sub`（默认收起），点开才见指令/结果/失败原因；
    - 结果块只在成功时渲染（`run-sub-out` 由 `st === 'success'` 守卫）。
    """

    def setUp(self):
        self.s04 = (_REPO / "static" / "hub" / "24-collab-tasks.js").read_text(encoding="utf-8")  # T-30 第二段

    def test_process_moved_into_folded_block(self):
        self.assertIn("runProcCache", self.s04, "过程量要单独存放，才能塞进折叠块")
        self.assertIn('details class="run-proc"', self.s04)
        self.assertIn("执行过程与标识", self.s04)

    def test_subtasks_are_collapsed_details(self):
        self.assertIn('details class="run-sub"', self.s04, "子任务必须默认折叠")
        self.assertIn("<summary class=\"run-sub-h\">", self.s04)
        self.assertIn(".run-sub>summary", _HTML, "缺 CSS ⇒ 默认三角标 + 无折叠视觉")

    def test_result_only_when_success(self):
        self.assertIn("st === 'success' ? String(t.output", self.s04,
                      "结果正文必须由成功态守卫（失败的任务没有结果）")
        self.assertIn('run-sub-out', self.s04)

    def test_cached_tasks_still_render(self):
        """实测踩过：先点「查看」（写入 tasks 缓存）再展开行 —— 旧实现直接 return，
        永远停在那句「展开后加载该 run 的拆解任务…」的占位上。"""
        self.assertIn("box0.innerHTML = runSubsHtml(runId)", self.s04)


class TestNoLegacyFallback(unittest.TestCase):
    """T-36 收口（2026-12-14）：404 回落旧接口的两条过渡分支已删除，且不许回来。

    为什么要有反向判据：回落分支的故障形态是**静默换路**——端点真 404 时前端不报错，
    而是改用旧 `/api/tasks/decompose` 重拆一遍（卡片编辑全丢）或自己拼一份「同形」汇总
    （成本口径与后端相反）。删除后若有人为了「兼容旧后端」加回来，本类会红。
    """

    def test_plan_run_has_no_decompose_fallback(self):
        """只钉**回落**那一段：dry_run 预览与「仅重新评审」仍合法地打 decompose。"""
        self.assertIn("/api/tasks/plan/run", _JS, "确认启动必须走 plan/run")
        self.assertNotIn("delete body.dry_run", _JS,
                         "回落时把 dry_run 删掉再打旧接口 —— 这段已按 T-36 删除")
        self.assertNotIn("旧后端：已按当前参数重新拆解启动", _JS,
                         "旧后端回落文案还在 ⇒ 分支没删干净")
        self.assertIn("T-36", _JS, "删除理由要留在代码里（判据+日期），否则下一个人会加回来")

    def test_summary_has_no_client_side_rebuild(self):
        self.assertNotIn("function cbLegacySummary", _JS,
                         "前端自拼汇总＝页面存第二个真相（flash 占比口径与后端相反）")
        self.assertIn("/summary", _JS)

    def test_backend_endpoints_are_live(self):
        """正对照：删回落的前提是这两个端点在源码里真在役。"""
        tasks_py = (_REPO / "src" / "tasks.py").read_text(encoding="utf-8")
        dag_py = (_REPO / "src" / "tasks_dag.py").read_text(encoding="utf-8")
        self.assertIn('/api/tasks/{run_id}/summary', tasks_py)
        self.assertIn('/api/tasks/plan/run', dag_py)


class TestRollbackIsHintOnly(unittest.TestCase):
    """T-09 余项（2026-12-14）：回退格是提示，不是系统回滚保证。

    系统只对「单文件写类」做快照/恢复（src/dispatch_artifacts.py），文案不写清就会被
    读成「失败能自动还原」，于是失败后没人去核文件到底改没改。
    """

    def test_label_states_scope(self):
        self.assertIn("回退提示", _JS, "字段名必须说清这是提示")
        self.assertIn("系统只对单文件写类做快照恢复", _JS, "必须写明系统保证的边界")
