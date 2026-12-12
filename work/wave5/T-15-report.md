# T-15 成本三账归一口径（面板可信）— 报告

> **报告来源声明**：本报告由**集成者（主线）依据执行器落盘 diff 与测试输出补写**。执行器（codex，wt5/codex）已写完全部代码与 4 条测试（全绿），但在 2400s 上限被超时杀掉（`EXIT=124`），报告未落盘、未提交。补写只陈述盘上可验证事实。

基线：`28103dc`（wt5/codex）。文件面：`src/tasks.py`、`src/tasks_tiers.py`（**实际未改**，见 NOTES）、新建 `tests/test_cost_normalize_l0.py`。

## FIX

1. **删除「模型名含 flash 子串」的档位统计法**：原 `_flash(v)` 用 `"flash" in v.lower()` 判定，现改为 `planned_members = {m for ids in parse_tiers().values() for m in ids}`，以 `tiercfg` 的 tier 成员定义为准——**成员关系替代子串匹配**，模型改名（名里没有 flash 的 flash 档模型）不再失真。
2. **观测侧同口径**：`obs_flash = sum(... if r["m"] in planned_members)`，不再按名字正则。
3. **去重**：`planned` 由 list 改 set（原实现同一模型在多个 tier 重复会重复计数）。
4. **新增 `_cost_confidence_ratios(exact, approx, unmatched)` 纯函数**：总和为 0 时三栏全 `None`（不编造），否则三栏各为占比（3 位小数）。
5. **概览响应 additive 加键**：`cost` 段增 `approx`（`cost_confidence='approx'` 计数，SQL 增一列 `approx_n`）与 `ratios`（`{exact, approx, unmatched}`）；既有键 `exact/costed/unmatched/total` 全部保留未改。

## VERIFY

```
cd /fs/1000/ftp/技术文档/agenthub-wt5-codex
venv/bin/python -m pytest tests/test_cost_normalize_l0.py -q
# 4 passed in 0.55s   （集成者复跑 2026-12-12 09:1x）
```

用例：`test_overview_flash_ratio_uses_tier_membership_not_name`（核心：改名后 ratio 仍正确）、`test_overview_cost_ratios_sum_to_one`、`test_summary_cost_ratios_sum_to_one_or_all_none`、`test_costs_response_has_overall_cost_ratios`。

全量闸门由集成者合并后统一跑（本单未单独跑，如实声明）。

## ACCEPT

- T15-1 档位成员关系以 tiercfg 为准、删子串统计：→ **pass**（`test_overview_flash_ratio_uses_tier_membership_not_name`）
- T15-2 exact/approx/unmatched 三栏占比可见：→ **pass**（`test_overview_cost_ratios_sum_to_one`、`test_costs_response_has_overall_cost_ratios`）
- T15-3 取不到数据时不编造：→ **pass**（`test_summary_cost_ratios_sum_to_one_or_all_none` 覆盖全 None 分支）

## AUDIT

- 反证 1（改名会不会让 ratio 反而失真）：正是本项要修的缺陷——原实现用名字子串，改名即失效；新实现用 tier 成员集合，改名不影响。用例用「改名后仍正确」正向钉住。
- 反证 2（新增列会不会让存量库报错）：`try/except` 包住整段 SQL（原实现已有此兜底），存量库缺列时 `cost_row={}`，三栏落 `None` 而非抛错——`ratio_sum_to_one_or_all_none` 覆盖该形态。
- 简化：未新建统计模块，纯函数就地加在 `tasks.py`；未改 SQL 表结构（`cost_confidence` 列已存在）；`ratios` 与既有 `exact/costed/unmatched` 并存不替换，前端可渐进迁移。
- 风险 1：`rotios` 与既有 `exact/total` 口径可能被前端**同时**使用，若两者算法漂移会出现「面板两个占比不一致」——已用同一函数生成，单一真源。
- 风险 2：`approx_n` 依赖 `cost_confidence='approx'` 这一既有枚举值；若上游新增第三置信度（如 `estimated`），需同步扩 SQL 与函数签名。
- 风险 3：`planned_members` 为空（tiercfg 未配置）时 `ratio=None`，前端需容忍 `None` 而非当 0 显示。
- 验证：见 VERIFY（4 passed，集成者复跑）。
- 来源：`src/tasks.py:339-405`（`tasks_overview` SQL 与 `_cost_confidence_ratios`）、`tiercfg.parse_tiers()`、既有 `cost_confidence` 列。

## CHANGED

- `src/tasks.py`（+30/-10）：删 `_flash`、改 tier 成员口径、去重、新增 `_cost_confidence_ratios`、`cost` 段增 `approx`/`ratios`
- `tests/test_cost_normalize_l0.py`（新建，4 例）
- `work/wave5/T-15-report.md`（本报告，集成者补写）

## NOTES

- **`src/tasks_tiers.py` 未改**：工单文件面列了它，但实际改动全在 `tasks.py`（统计逻辑所在）。如实声明，不算越界——只是该文件没被需要。
- **对 magpie 的需求工单（文本备查，不落代码）**：网关未透传 `X-Request-Id`，hub 侧只能按「发起时刻 + 模型名」近似归因（`llm.py` 侧无 request-id 回传）。建议 magpie 在响应头回传 `X-Request-Id`，使 hub 能把「请求—响应—计费」三者精确对齐；未透传前 `approx` 栏必然含误差，面板已明确分栏而非混算。
- 执行器终态：codex 被 2400s 超时杀掉（`EXIT=124`），无 RESULT 行；代码与测试完整在盘，由集成者补报告并提交。
- 前端展示（`static/hub/*.js` 分栏渲染）未做：需集成者重建 `hub.js`，留作后续单。

- **既有缺陷留痕（非本单引入，2026-12-12 集成期实测）**：hermetic 全量出现
  `3 failures + 1 error`，失败簇为 `test_modelcfg.QJsonSurgical.*` /
  `test_modelcfg.RUndo.*` / `test_timeout_tier_l0.TestPrevTier.*` /
  `test_token_model_l0.TestResolveExecTargetDowngrade.*`（断言「不该走升档」）。
  归因实验（四步，全部实测）：
  1. 上述失败类**带本单改动单跑** → `23 passed / 50 passed` 全绿；
  2. 本单 4 例在真 HOME 与 mktemp 假 HOME 下均 `4 passed`；
  3. `test_token_model_l0.py` 单文件跑 `30 passed`；
  4. 基线（`git stash` 掉本单改动）跑同一批 → 同样红。
  ⇒ 结论：这些失败是**既有测试隔离缺陷**——`test_modelcfg` 的
  `RUndo`/`QJsonSurgical` 会写**真实** `~/.claude/settings.json` 等落点，
  在 hermetic 全量里先跑并留下痕迹，随后拖累依赖同一落点的降档断言。
  与本单（只改 `tasks.py` 的统计出口 + 新增 4 例）零交集。
  按工单纪律不越界修它（`src/modelcfg*` 属 T-06 面），建议另立工单收口。
