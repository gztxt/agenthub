# T-22 技能正文内联收紧（提示污染治理）— wt5/pi

基线 `28103dc`，分支 `wt5/pi`。只动 `scripts/hub_skill_inject.py`、`src/skill.py`，新建 `tests/test_skill_inject_tighten_l0.py` 与本报告；未碰主 checkout，未重启服务，未跑 `scripts/run_tests.sh hermetic`。

## FIX

1. **默认口径回退**：`HUB_SKILL_INLINE_BODY` 默认 `0`；默认块仍是「名字 + 用途 + 路径 + 命中词」，且不再发 `/api/skill/read`（`hub_skill_inject.py:54,270-278`）。
2. **内联改例外**：新增纯函数 `inline_reason(item)`（`:288`），资格二选一——技能 frontmatter 显式 `inline_ok`，或 `task_type`（`type`/`kind: task`）且 `bm25 ≥ INLINE_HIGH_MIN`（默认 **45**，`:61` 常量+注释依据：强命中实测 55.0、噪声 <10、旧阈值 20 落在灰区）。旧 `INLINE_MIN` 仅留作兼容别名，不再参与判据。
3. **文案与归因**：删掉「直接照做」，改为「参考，须与任务契约核对」（`:339,342`）；默认块带「来源：hub /api/skill/relevant BM25 top-N」（`:277`），内联块带「来源：hub BM25 · 名字 · route=… · 资格理由」（`:323`）便于归因误召回。
4. **read 侧 additive**：`src/skill.py` 新增 `inline_meta()`（`:421`）读 `inline_ok` / `type|kind: task`；扫描条目（`:707-713`）→ `/relevant` 行（`:1846-1848`，含 `path`）→ `/read` 返回（`:1238-1240`）贯通。**既有返回键一个未改**。

## VERIFY

| 命令 | 关键输出 | 判定 |
|---|---|---|
| `venv/bin/python -m pytest tests/test_skill_inject_tighten_l0.py -q` | `13 passed in 0.65s` | PASS |
| `venv/bin/python -m pytest $(ls tests/ \| grep -i skill \| grep '^test_' \| sed 's#^#tests/#') -q` | `572 passed, 4 warnings, 34 subtests passed in 23.29s` | PASS |
| `venv/bin/python scripts/hub_skill_inject.py --self-test` | `45` 行 `PASS`，`rc=0` | PASS |
| `venv/bin/python scripts/eval-skill-retrieval.py`（改前 / 改后各一次） | 两次逐位相同，见下表 | 检索面持平 |

检索 eval 前后对比（D+P+S 为可达上限口径，X 单列不计入）：

| 类别 | n | rank1 前→后 | recall@3 前→后 | mrr 前→后 |
|---|---|---|---|---|
| D | 12 | 50.00% → 50.00% | 91.67% → 91.67% | 0.694 → 0.694 |
| P | 10 | 70.00% → 70.00% | 100.00% → 100.00% | 0.900 → 0.900 |
| S | 6 | 83.33% → 83.33% | 100.00% → 100.00% | 0.889 → 0.889 |
| X | 4 | 0.00% → 0.00% | 50.00% → 50.00% | 0.208 → 0.208 |
| **D+P+S** | **28** | **64.29% → 64.29%** | **96.43% → 96.43%** | **0.810 → 0.810** |

**insufficient（不编数字）**：该脚本只打 GET `/api/skill/relevant` 评检索排序，且指向在役 `:3102`（生产 checkout，非本 worktree）；它**不产出**文档要求的「注入率 / 接受率 / 误召回率」，本轮无法给出这三项前后数字。检索表相同是预期的（T-22 不改排序），不能据此推断注入率未变。要把这三项变成数字，需要另写打 `/api/skill/usage` + 转录注入埋点的评测，超出本次文件面。

## ACCEPT

- **T22-1 PASS**：默认路径无正文（测试 `test_default_has_no_body_and_has_path` 断言既无正文串也无 `/api/skill/read` 请求，且块内有 `path`）；仅 `inline_ok` 或「任务型 + ≥45」才内联（`test_inline_ok_allows_body_even_low_score`、`test_high_score_task_type_allows_body`）；反例「高分非任务型」「任务型低分」「自定义阈值 60」均不内联。
- **T22-2 PASS**：`test_wording_no_direct_do` 同时断言输出块与**脚本源码**不含「直接照做」，且含「参考，须与任务契约核对」；`test_inlined_block_has_source_marker` / `test_default_block_has_source_marker` 断言两种块都带来源标记；`test_truncation_still_marks_source` 钉住截断分支也有标记。
- **T22-3 PASS**：`SkillMetaAdditive` 三项钉住 `inline_meta` 真值解析、frontmatter 原键保留、`_rel_row` 既有键（`bm25`/`name`）语义不变而新增键可用；相关面 572 用例全绿，兼容铁律成立。

## AUDIT（自我审计 5 条 · B 类逻辑改动，全量执行）

- **[反证 1]** 假设「默认仍会偷塞正文」：构造高分（bm25=99）但无资格条目跑 `fetch`，断言无 `/api/skill/read` 请求且块内无正文串 —— 反例失败，方案通过（`test_default_has_no_body_and_has_path`）。
- **[反证 2]** 假设「高分就能绕过资格」：构造 bm25=99 无 `task_type`、以及 `task_type=True` 但 bm25=10 两条，均不发 `/read` —— 反例失败，方案通过（`test_high_score_alone_does_not_allow_body`、`test_task_type_low_score_does_not_allow_body`）。
- **[简化]** 尝试删 `INLINE_MIN`：既有 `tests/test_hub_skill_inject_l0.py:65-72` 会 `inj.INLINE_MIN = 20` 猴补，删除即 `AttributeError` ⇒ 保留为带注释的兼容别名（不再参与判据）。尝试删 `_rel_row.path`：T22-1 的路径断言立刻红，且任务明确要求「路径」⇒ 保留。
- **[风险 1]** `[frontmatter 误写 inline_ok: true]→[噪声正文会话内重复内联，污染回归]→中→[作者显式声明+来源标记可归因；默认开关关；同会话 TTL 去重仍在]`
- **[风险 2]** `[45 阈值无注入率数据支撑]→[真任务召回下降或污染残留]→中→[常量单一出处并写明实测依据；改值须重跑 eval；本次注入率 insufficient 已声明，不当作已验证]`
- **[风险 3]** `[path 新增进 /relevant 注入块]→[本地绝对路径进入转录/日志]→低→[该路径早已在 /list 与 /read 暴露且非凭据；不新增敏感面]`
- **[验证]** 「13 passed」可由 `venv/bin/python -m pytest tests/test_skill_inject_tighten_l0.py -q` 复核；「572 passed」可由上表命令复核；「eval 前后相同」可由 `venv/bin/python scripts/eval-skill-retrieval.py` 复核。
- **[来源]** 代码：`scripts/hub_skill_inject.py:54,61,270-278,288-325,339-342`；`src/skill.py:408-430,707-713,1238-1240,1846-1848`。测试：`tests/test_skill_inject_tighten_l0.py:92,107,114,140,147`。基线/任务：`docs/AGENTHUB-MULTIAGENT-COLLAB-OPTIMIZATION-TASKS-20261211.md:251-257`。

## CHANGED

- `scripts/hub_skill_inject.py`（改）：默认关内联、资格函数、文案、来源标记、路径、self-test 补 5 条（`global INLINE_BODY` 修正——否则 `UnboundLocalError` 被 hook 外层 `except` 吞成静默 0）。
- `src/skill.py`（改）：`inline_meta` 与 3 处 additive 字段贯通（scan / read / relevant）。
- `tests/test_skill_inject_tighten_l0.py`（新）：13 条 L0 纯函数 + 假 HTTP，零联网零生产依赖。
- `work/wave5/T-22-report.md`（新）：本报告。

## NOTES

- 备份（改前）：`scripts/hub_skill_inject.py.bak-20261212_075839-T22-inline-tighten`、`src/skill.py.bak-20261212_075839-T22-inline-meta`；均未纳入 git add。
- `git add -f` 仅显式列上述 4 个路径；未 `git add -A`，未改主 checkout，未重启任何服务，未跑 hermetic 全量。
- 脚本里「来源：hub」是注入块的归因标记，`/api/skill/usage` 的 `via=hook` 埋点未动，二者不冲突。
