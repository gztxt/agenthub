# 借鉴台（BorrowWorks）设计与施工记录 · 2026-12-13

> 版本：v0.13.247　模块：`src/borrow.py`　页面：系统 · 借鉴台　API：`/api/borrow/*`

## 1. 为什么做它

用户令：在 agenthub 里加一个工作流功能模块，**分析/理解/评估目标项目、提炼并对比指定项目**，
高度自动化、智能化；借鉴 Claude Code「Explore 只读探索 → Artifacts 变体评估 → 主代理落地」这条链，
并接入 2026-12-10 上线的 Claude Explore。

本仓已有的三件相邻工具都不做这件事：

| 模块 | 回答的问题 | 与本模块的关系 |
|---|---|---|
| `refscout` | 本仓某个功能，**还能去看谁**（GitHub 检索 + 三轴打分） | 反方向：它找候选，本模块拆候选 |
| `intake` | 开工**前**要过哪四查（记忆/知识库/技能/情报） | 只给线索，不产出结构 |
| `admission` | 外来包**能不能进生产**（六阶段准入） | 合规判断，不做理解 |

缺的那一环是：手上已经有一个具体项目，**看懂它的模块地图与接口契约，提炼可移植逻辑，再和另一个项目对齐**。

## 2. 先核实，再施工：Explore 到底能不能接

2026-12-13 检索公开报道后的结论（多家媒体一致）：

- Claude Explore 于 **2026-12-10** 上线，定位是 **Artifacts 的发现 / 分享 / 二创**
  （Team/Enterprise 有企业内页，另设公开精选页；Web + 桌面 Beta）；
- 入口是页面上「Make your own」（生成私有副本再让 Claude 改），**没有公开 API**；
- 它管理的是 **Artifact 作品**，不是代码仓库。

因此本模块对 Explore 的处理是**三件诚实的事**，而不是伪造一个客户端：

1. 能力探测里 `explore` 固定 `ok=false`，`why` 写明「Web/桌面 Beta，无公开 API」；
2. 只做**导入式**：粘贴作品页 HTML/Markdown（或给公开可读地址做一次 HTTP 取页，取到的可能是前端壳，
   此时 `degraded` 自报 `page_shell_only`）；
3. 产出是**词法解构 + Make your own 指令草稿**（可直接粘进 Claude），不假装能自动 fork。

## 3. 四阶段（顺序即约束）

| # | 阶段 | 做什么 | 不做什么 |
|---|---|---|---|
| 1 | `survey` 测绘 | 文件/语言/角色分布、模块地图、入口候选、依赖清单、许可证判定、最近提交 | 不读全文、不解析 AST、不写目标 |
| 2 | `digest` 精读 | 对体量最大的 ≤8 个模块抽**契约**（导出/外部依赖/跨边界调用/异常密度），再由 LLM 归纳职责与可借鉴点 | 不把整仓塞进模型（`prompt_chars` 自报） |
| 3 | `compare` 对标 | ≥2 目标时按模块名词元对齐，出「更强/等价/互补/**不可比**」矩阵 | 词面无重合不写「对方缺失」 |
| 4 | `adopt` 落地 | 每行给「接口契约 / 最小改动面 / 验收判据 / 风险」 | **不改任何代码**，只出方案 |

阶段三态：`pass` / `fail` / `skip`。整单结论：`ready` / `partial` / `failed`。

**两条最容易做错的口径**：

- `skip ≠ pass`：单目标时 `compare` 记 `skip: need_two_targets`，整单是 `partial`。
  把「没对比」写成「通过了」是本仓反复禁的「空即无」。
- LLM 补不上不算阶段失败：`digest` 的词法契约先落库（`basis=lexical`），
  LLM 成功才置 `enriched=true`；失败记 `llm_error` 并让整单降为 `partial`。

## 4. 只读铁律（三重护栏 + 一条闸门）

1. 目标根先 `realpath`，必须是已存在目录；
2. 相对路径一律 `safe_child()`：拒绝绝对路径、拒绝 `..`、拒绝**软链指到根外**（realpath 后比对前缀）；
3. 只 `open(mode='rb')` 读；模块内**没有任何写目标路径的代码**（写入只落 hub 自己的 SQLite）；
4. `tests/test_borrow_l0.py` 在扫描/整条流水线前后比对目标目录 `(路径, 大小, mtime_ns)` 快照，
   并要求逐字相等 —— 用机器判据代替「我记得没写」。

GitHub 引擎走 REST（`/repos`、`/git/trees?recursive=1`、`/contents`），**从不 clone**；
无 token 时 `degraded` 自报 `no_token`，不把 403 说成「仓库不存在」。

## 5. 数据表

```sql
borrow_jobs(id, engine, title, status, stage, note, meta, error, created_at, updated_at)
borrow_targets(id, job_id, kind, ref, name, root, status, stage, stages,
               survey, digest, adopt, error, created_at, updated_at)
```

- **DB 行是唯一真相**：阶段完成即落库，前端在 `running` 期间就能读到已完成阶段；
- `stages` 每次**从库里读、合并、写回**（不吃调用方局部字典）：
  实测踩过——第一版用 `{}` 起手，第二阶段写回把 `survey` 整条覆盖掉，而 `stage` 列还停在 `survey`，
  阅读侧完全看不出丢过。

## 6. API

```
GET    /api/borrow/engines                     引擎能力探测（explore 恒 ok=false + 原因）
GET    /api/borrow/jobs?limit=                 任务列表（含 inflight）
POST   /api/borrow/jobs                        {engine,targets[{ref,name,text}],title,note}
GET    /api/borrow/jobs/{id}                   任务详情（含每目标四阶段与结果）
GET    /api/borrow/jobs/{id}/report.md          渲染 Markdown（含 as-of 与只读声明）
POST   /api/borrow/jobs/{id}/retry             按原参数重跑（**新 id**，旧行保留作对照）
DELETE /api/borrow/jobs/{id}                   删记录（只删 hub 自己的账）
POST   /api/borrow/import                      导入解析预览（不落库）
GET    /api/borrow/health                      计数与依赖可用性自报
```

写端点全部落在全局 `writeauth` 闸门下（fail-closed），scope 声明为 `hub.catalog.write`；
副作用集合登记 3 条（建任务/重跑/删记录）——`/import` 只做一次出站取页、不写状态，故不列。

## 7. 前端

- 布局：**左栏「入口 + 任务」/ 右栏「结果工作区」**，由 `.sp-grid` 的 auto-fit 轨道在窄屏自动塌成单列。
- 右侧五个 tab：`概览 / 测绘 / 精读 / 对标 / 落地`，各回答一个问题；多目标时第二排芯片切换目标。
- 交互只用 `data-bact` + 事件委托（禁 inline onclick）；进行中任务 2.5s 轮询、离页即停；
  `skip.reason` / `llm_error` / `salvaged` / `degraded` 全部上屏。
- **零新 CSS**：内联 `<style>` 预算只剩 54 字符，全部复用既有骨架类，不新写 `@media`。
- **高度策略**：页级不滚（`#page-borrow { overflow: hidden }`），左右两栏都吃掉剩余高度
  （右栏整卡撑满；左栏由任务卡撑满、其列表盒内滚），任务 <4 条时列表底部补一句说明。
  ≤767px 整页退回页级滚动，且窄屏选择器与桌面规则同特异性（否则卡片被压成 2px）。
  实测 1280/1440 两档两栏 `top_gap = bottom_gap = 0`（只剩 main 的 5px）；
  被否掉的两版（只右栏撑满 / space-between）量到的空档数字见 CHANGELOG。
- 分片 `static/hub/19-borrow.js`（31.7KB）；模块级只用 `var` 与函数声明

  （`const/let` 会被 `tests/test_tdz_order.py` 按调用图判「声明前被读」；
  模块内声明重名会被 `tests/test_hubjs_split.py` 判红 —— `bwTarget` 变量与同名函数撞过一次）。

## 8. 验收

```
venv/bin/python -m pytest tests/test_borrow_l0.py -q                      # 27 例
venv/bin/python -m pytest tests/test_authz_scopes.py tests/test_ls_guard.py \
    tests/test_hubjs_split.py tests/test_sys_pages_layout.py -q           # 闸门同步
bash scripts/build_hubjs.sh                                               # 产物与 ?v= 提手
```

实测（2026-12-13，NAS 本仓）：
- `test_borrow_l0.py` 27 passed；
- 相关闸门 125 passed（含 `test_users` / `test_writeauth` / `test_inline_onclick_shards`）；
- `build_hubjs.sh` 产物 13457 行，`?v=` 提手按内容 md5 同步 1 处。

- L2 真渲染探针（一次性，`/tmp/probe_borrow_ui.py`，headless chromium + CDP）：
  任务行/引擎芯片/五个 tab/四档宽度无横向溢出全部 PASS。
  **探针必须手动注入 hub.js**（页面有登录闸门，未登录不注入工作台脚本），旁路只读、不动服务端鉴权。

## 9. 已知边界

1. **GitHub 代码行是估算**（tree 只给字节数，按 40 字节/行），结果里带 `loc_estimated: true`；
2. **契约是词法的**（无 AST、无依赖库），只到「有哪些导出名/哪些边界」，语义靠 LLM 归纳；
3. LLM 与 token 都可能不在：两者失败都只降级，结论仍是 `partial` 而不是失败；
4. Explore 导入依赖人工粘贴质量，公开页取页可能只拿到前端壳；
5. 目前不产出 diff/patch，也不提供「直接改本仓」的按钮 —— 落地由主代理执行，
   设计上就不让分析模块拥有写权限。

## 10. 后续（未做，明确留白）

- 按 `sha` 固定 GitHub 快照并把 as-of 写进卡（现在只记 `head_sha` 与 `ref`）；
- 契约层升级为 tree-sitter/AST（会引入依赖，需单独立项）；
- 与技能中心联动：把 `adopt` 的验收判据直接登记成 skill 的 `verification` 段。