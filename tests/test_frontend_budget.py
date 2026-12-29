"""L0 · 前端预算闸门（T7，2026-11-12）。

为什么要有：P0→P3 的目标是「首屏减重」，但方向很容易被后续提交悄悄抵消 ——
多一个 `<script src>`、内联一段 CSS、加一个 `setInterval`、直接写 `onclick=`，
每一条都只增几百字节或几毫秒，单看都不刺眼，合起来就把首屏又推回去。

判据分两类，上限都钉在 2026-11-12 实测值：
  · **字节类**留 5% 余量（压缩产物/模板的正常波动不该误报）；
  · **计数类钉死**（script 数 / onclick / setInterval / 分片数）——计数增长才是
    结构性劣化，必须走显式评审：改上限要在同一提交里写清理由并同步改本文件。

反向判据：调高任何上限都必须同时解释「为什么这次的增量是必要的」，
否则本闸门就退化成「记录当前值」的空转（本仓判例：清单类断言最容易这样烂掉）。
"""
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _js_min import strip_comments  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[1]
TPL = REPO / "templates" / "index.html"
BUNDLE = REPO / "static" / "hub.js"
SHARDS = sorted((REPO / "static" / "hub").glob("[0-9][0-9]-*.js"))

# 2026-11-12 实测：722,877 B / 317,829 B / 113,566 B
# 2026-12-14 合并裁定：T-36 tasks SSE 前端净增 160B（实测 780160B），预算 780000→781000
# 2026-12-14（T-30 第二段）：04 按分节拆为 21-24 四分片，仅新增分片头注释，产物实测 781,906 B；预算随之上调并留 ~1KB 余量（纯注释增量，非功能膨胀）。
# 2026-12-16（协同收益评估 907）：协同页新增执行模式（默认单 Agent）、成本闸门二次确认、
# 结果页 tokens 估算/未知标注 —— 净增约 1.2KB（实测 784,203 B），属产品功能增量非顺手加样式。
# 783,000 → 785,500（留 ~1.3KB 余量）。
# 2026-12-16（协同 v3 重写，用户令）：协同页 18-collab.js 重写为「模式建议 + 单次预览 +
# 预算/进度条 + 结果指标」；实测 bundle 788,940 B。产品功能结构增量，非顺手加样式。
# 2026-12-19（v0.13.253 资源页 Argus 式增强，用户令方案 A）：11-resources.js 新增进程树/
# 搜索排序/详情（ppid/线程/FD/IO/exe/cwd）/批量结束/自动刷新并入 pollPageBits；实测 bundle
# 807,117 B（+13,994 B）。这是完整的用户点名功能增量，非顺手加样式；在按页懒加载落地前
# 同步抬预算到 810,000（留 ~2.9KB 余量）；下一次增长应优先把资源页拆成按页懒加载而不是再抬。
# 2026-12-21（T7-03 工作流导航，用户确认推进 B7）：新增分片 25-workflow-nav.js（工作流快捷条 项目/任务/
# Agent/记忆知识/自动化/治理，additive 不改原有四组手风琴），实测 bundle 812,716 B（+2,934 B）。
# 属产品结构增量（用户点名的导航工作流整理）；这是预算的又一次上调，下一次增长必须先把资源页拆成
# 按页懒加载而不是继续抬。810,000 → 813,500（留 ~0.8KB 余量）。
# 2026-12-21（v0.13.256 Token 监控）：新增分片 26-tokenmon.js（13,865 B：五视图只读桥）+
# 页面/导航改动，实测 bundle 827,387 B（+14,671 B）。这是用户点名的完整功能页（系统菜单子菜单），
# 非顺手加样式；813,500 → 829,000（留 ~1.6KB 余量）。
# 2026-12-22（Token 监控看板重排，用户令「重新设计优化完善 token 监控前端页面 UI / 加入排序」+
# 「结合 magpie 用量账本做两源对比、注意数据重复性」）：26-tokenmon.js 13,865→21,048 B，
# 新增 5 时段范围、4 排序维度、表头排序、Agent 视图与 magpie 并列对比说明；
# 实测 bundle 834,686 B（+7,183 B）。属用户点名的看板功能增量，非顺手加样式；
# 829,000 → 836,000（留 ~1.3KB 余量）。下一次增长应先按页懒加载而非继续抬预算。
MAX_BUNDLE = 836_000
#: 2026-12-17（协同 B2/B6）：+1.9KB —— 计划卡 reads/writes 双输入、结果页 5s 刷新、
#: 墙钟/状态与逐任务耗时。已逼近 0.8MB；下一次增长应先拆分片而不是再抬预算。
# 同期：协同页结构重排（工作台头部/模式卡片/建议框/预算档/运行指标/统计 KPI），
# 模板 HTML 与内联样式同步增长（含窄屏断点后置覆盖：实测 index 348,198 B、style 139,251 chars）。
# 下一步仍应按 T3 把协同样式外提到 static/*.css（独立专项，需同步断点/预算测试）。
# 2026-12-19（v0.13.253）：资源页工具栏新增搜索/排序/自动刷新控件（实测 index 350,054 B，
# +849 B），功能增量 ⇒ 预算 349,500 → 351,000（留 ~0.9KB 余量）；内联样式未增长。
# 2026-12-21（T7-03）：index.html 加 #wfNav 容器与 .wf-* 9 条紧凑样式（实测 351,232 B，+1,157 B）⇒
# 预算 351,000 → 352,000（留 ~0.7KB 余量）。
# 2026-12-21（协同工作台说明单行，用户点名）：.cb-head-t p 去掉 max-width:68ch、改 nowrap +
# 省略号兜底，两个窄屏断点恢复 white-space:normal（实测 352,174 B，+200 B；旧实测 351,974 已只剩
# 26 B 余量）⇒ 预算 352,000 → 352,400（留 ~225 B 余量）。属用户点名的可读性修复，非顺手加样式。
# 2026-12-21（v0.13.256）：#page-tokenmon 页面骨架（两栏：数据源/概览 + 五视图），
# 实测 index 355,398 B（+3,224 B）⇒ 352,400 → 356,500（留 ~1.1KB 余量）。
# 2026-12-29 同上：还原缩进后 index.html 实测 360,511 B ⇒ 356,500 → 361,000。
# 2026-12-29 T3 外提 CSS 后 index 实测 186,504 B ⇒ 361,000 → 195,000（留 ~8.5KB）
MAX_INDEX = 195_000
# 2026-12-13（借鉴台）：新增分片 static/hub/19-borrow.js（16,648 B，四阶段工作流 + 列表/详情渲染），
# 实测 762,877 B。这是**产品结构增量**（一个完整功能页），不是顺手加样式；766,000 仍留 ~3.1KB 余量。
# 2026-12-13（UI 重排）：按功能模块重写该分片（入口/任务列表/五 tab 工作区 + 目标切换），
# 19-borrow.js 由 16.8KB → 30.0KB，产物实测约 776KB。780,000 留 ~4KB。
# **这条预算已经为同一功能抬过两次**，真正该做的是把该页脚本改成按页懒加载
#（动态插 <script>，需先核 CSP 与 ?v= 缓存键，另立专项）；在懒加载落地前不再为它继续抬高。
# 2026-11-29（协同 v2）：计划卡片/证据表/结果页新增约 2.0KB 内联样式。
# 预算从 119,000 调到 122,000（仍留 ~1KB 余量）；这是**产品结构变化**，不是顺手加样式。
# 2026-12-06（agent 自报进度）：侧栏新增 4 个状态档的配色（blocked/failed/finished），
# 实测 +260 字符（122,046）。已压到极限：working 复用 .busy、合并选择器、不外提单个色值；
# 这是**功能增量**（能区分「在等我」和「在跑」），不是调参。122,000 → 122,100（留 54）。
# 2026-12-13（借鉴台撑满视口）：新增 9 条 #page-borrow 作用域规则 + 1 个窄屏退回块，
# 实测 +约 1,050 字符（用户令「底部留空要与顶部留空一致」，内容不足时卡片吃掉剩余高度）。
# 这是**布局缺陷修复**，不是加装饰。（实测风格块 126404 字符 + 余量 ⇒ 126_800）
# 2026-12-21（修复「点击主菜单后下拉被遮挡」）：工作流条紧凑化为 2 行（去掉标题行、芯片 24px），
# 并给 #navTree 加 min-height: 380px 保底 + 收起态回 0（矮视口展开组不再被压扁裁切）。
# 实测内联样式 140,781 字符（+281）⇒ 预算 140,500 → 141,000（留 ~200 字符余量）。
# 2026-12-29（v0.13.262 提交时）：index.html <style> 曾整块去缩进以守本预算，
# 经核验判定为以可读性/blame 换体积的错误取舍，还原正常缩进后实测 142,356 字符
# ⇒ 141,000 → 142,500（留 ~150 字符余量）。外提 CSS（T3）仍是正解，届时应大幅下调。
# 2026-12-29 T3 外提完成：内联 <style> 已清零搬至 static/hub.css，
# 本预算改守「不得回潮」：只允许极小内联块（首屏几何类），142,500 → 2,000。
MAX_INLINE_STYLE = 2_000
# hub.css 体积预算防膨胀：外提实测 174,166 B，留 ~6KB 余量
MAX_STYLESHEET_BYTES = 180_000
# 2026-11-12 实测：script src=7、stylesheet=1、onclick=86、setInterval=17
MAX_SCRIPT_SRC = 7
MAX_STYLESHEET = 2   # 2026-12-29 T3：xterm.css + hub.css
MAX_INLINE_ONCLICK = 86
MAX_SETINTERVAL = 11   # 剥注释后的真实调用数（2026-11-12 实测 11；注释里的字样不算）
# 2026-12-14（T-30 第二段）：分片 17 → 21（新增 21-chat/22-skill/23-kb/24-collab 四分片；ls_guard 清单与 DESIGN 同步）。
MAX_SHARDS = 23   # 2026-12-21（v0.13.256）：+26-tokenmon.js（22 → 23）


class TestFrontendBudget(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = TPL.read_text(encoding="utf-8")
        i = cls.html.find("<style")
        j = cls.html.find("</style>", i)
        cls.inline_style = j - i if i >= 0 and j > i else 0

    def test_bundle_size_budget(self):
        n = BUNDLE.stat().st_size
        self.assertLessEqual(n, MAX_BUNDLE,
                             "static/hub.js %d B 超出预算 %d B —— 首屏体积回归（先看是否漏了按页拆分）"
                             % (n, MAX_BUNDLE))

    def test_index_size_budget(self):
        n = len(self.html.encode("utf-8"))
        self.assertLessEqual(n, MAX_INDEX,
                             "templates/index.html %d B 超出预算 %d B —— 先看能否外提 CSS/片段"
                             % (n, MAX_INDEX))

    def test_inline_style_budget(self):
        self.assertLessEqual(self.inline_style, MAX_INLINE_STYLE,
                             "内联 <style> %d 字符超出预算 %d —— T3 已把外提写进计划"
                             % (self.inline_style, MAX_INLINE_STYLE))

    def test_stylesheet_size_budget(self):
        n = (REPO / "static" / "hub.css").stat().st_size
        self.assertLessEqual(n, MAX_STYLESHEET_BYTES,
                             "static/hub.css %d B 超出预算 %d B" % (n, MAX_STYLESHEET_BYTES))

    def test_first_paint_request_budget(self):
        scripts = len(re.findall(r"<script[^>]+src=", self.html))
        sheets = len(re.findall(r"<link[^>]+stylesheet", self.html))
        self.assertLessEqual(scripts, MAX_SCRIPT_SRC,
                             "首屏 <script src> %d 个 > 预算 %d —— 多一个请求就多一个 RTT"
                             % (scripts, MAX_SCRIPT_SRC))
        self.assertLessEqual(sheets, MAX_STYLESHEET,
                             "首屏 stylesheet %d 个 > 预算 %d" % (sheets, MAX_STYLESHEET))

    def test_inline_onclick_budget(self):
        n = len(re.findall(r"onclick=", self.html))
        self.assertLessEqual(n, MAX_INLINE_ONCLICK,
                             "内联 onclick %d 处 > 预算 %d —— 新交互一律 data-* + 事件委托"
                             "（AGENTS §4.2：inline onclick 会旁路委托）" % (n, MAX_INLINE_ONCLICK))

    def test_polling_budget(self):
        n = sum(strip_comments(p.read_text(encoding="utf-8")).count("setInterval") for p in SHARDS)
        self.assertLessEqual(n, MAX_SETINTERVAL,
                             "setInterval 出现 %d 次 > 预算 %d —— 先并进统一调度器（T6）"
                             % (n, MAX_SETINTERVAL))

    def test_shard_count_budget(self):
        self.assertLessEqual(len(SHARDS), MAX_SHARDS,
                             "分片数 %d > 预算 %d —— 加分片前先确认拼接顺序与闸门清单同步"
                             % (len(SHARDS), MAX_SHARDS))
