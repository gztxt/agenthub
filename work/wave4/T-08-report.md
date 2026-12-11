# T-08 写类任务默认验收升级 + 同模型自审标注 — 报告

> **报告来源声明**：本报告由**集成者（主线）依据执行器落盘 diff、测试输出与日志补写**。执行器（claude，wt4/claude）在 2400s 上限内已写完全部代码与 22 条测试（全绿），但服务器重启杀掉了进程，报告未落盘、未提交。补写口径：只陈述盘上可验证的事实，未做执行器自述式推断。

基线：`bfcbd1c`（wt4/claude）。文件面：`src/tasks_dag.py`、`src/verifier.py`、新建 `tests/test_write_verify_l0.py`。**`src/artifact_verify.py` 未改**（复用其既有 `check`）。

## FIX

1. `src/verifier.py`：新增 `artifacts` 验收 kind —— 先过 nonempty 文本门，再委托 `artifact_verify.check` 判产物落地（存在/非空/任务开始后被改）；`files` 显式给出（含空表）时落地结论为准（缺文件⇒fail、无从判定⇒insufficient），`files=None` 时只做文本门并在 detail 明示「未判落地」，兼容 runner 既有「文本 PASS → artifact overlay」链路，不冒充已验产物。
2. `src/verifier.py`：新增纯函数 `reviewer_same_model(leader_model, judge_model, executor_model)` 与 `_norm_model_name`：已知 ≥2 且全等⇒True，任一相异⇒False，已知 <2⇒None（不编造）；只做去空白+小写归一，不做别名/前缀推断。`_verdict` 增 `reviewer_same_model` 键（三态 verdict 本身不受影响）。
3. `src/tasks_dag.py::_validate_dag`：新参 `default_verify_kind`；逐项判定优先级「单项显式合法值 > run 级显式非默认值 > 机械默认」：含 `deliverable` ⇒ `artifacts`；无 `deliverable` ⇒ `nonempty` 且写 `verify_note=weak_verify(...)` 显式留痕；run 级传 `"nonempty"` 视为未显式指定（`DecomposeIn` 默认值不可分辨）。
4. `src/tasks_dag.py::ensure_synthesis`：汇总节点补 `verify_kind=nonempty` + `weak_verify` 注记。
5. `src/tasks_dag.py::_create_run`：逐项 `verify_kind` 落既有列；单项无合法值回落 run 级（replan 存量行兼容）。
6. `src/tasks_dag.py::_annotate_reviewer_models`：逐项写 `reviewer_same_model` + `reviewer_models{leader,judge,executor}`；Leader 拆解调用不回传实际模型 ⇒ 传 None。

## VERIFY

```
cd /fs/1000/ftp/技术文档/agenthub-wt4-claude
venv/bin/python -m pytest tests/test_write_verify_l0.py -q
# 22 passed in 0.11s   （集成者复跑，2026-12-12 01:2x）
```
用例分组：`TestFalseGreenSample`（5 例：nonempty 长文照旧 pass；artifacts 缺文件 fail；真落地 pass；空文件 insufficient；无 files 上下文如实声明未判落地）、`TestReviewerSameModel`（6 例含「不做别名推断」「模型不改变三态结论」「标注可见」）、`TestValidateDagVerifyDefaults`（10 例含显式值保留、run 级默认视为未指定、未知 kind 回落）、`TestSynthesisWeakVerifyNote`（1 例）。

全量 hermetic 待集成者在合并后统一跑（本单未单独跑完全量，如实声明）。

## ACCEPT

- T08-1 写类假绿变非 pass：只回长文不落文件的 `artifacts` 任务 ⇒ `fail`；空文件 ⇒ `insufficient`；真落地 ⇒ `pass`。→ **pass**（`TestFalseGreenSample`）
- T08-2 同模型自审标注可见：三方同名 ⇒ True、相异 ⇒ False、不足两方已知 ⇒ None（不编造）、不做别名推断、不改变三态 verdict。→ **pass**（`TestReviewerSameModel`）
- T08-3 默认升级不误伤显式配置：显式 `nonempty`/`json_array` 保留原值；无 deliverable 降 nonempty 且带 `weak_verify` 注记；run 级默认 nonempty 视为未指定。→ **pass**（`TestValidateDagVerifyDefaults`）

## AUDIT

- 反证 1（会不会把「runner 的 artifact overlay 链路」误伤成 fail）：`files=None` 时只做文本门并在 detail 明示未判落地，overlay 仍可判——这是刻意设计的兼容面，`test_artifacts_without_files_context_admits_not_judging_landing` 钉住。
- 反证 2（run 级默认值会不会被当成显式意图，导致所有任务被钉成 nonempty）：`"nonempty"` 被显式视为「未指定」，`test_run_level_default_nonempty_is_treated_as_unspecified` 钉住；非默认 kind 才生效。
- 简化：未新增 `artifact_verify` 判据（复用既有 `check`）；未新增表/列（`verify_note`、`reviewer_same_model`、`reviewer_models` 走既有 items→任务行/meta 面）；复用 `verifier.known_kinds()` 做合法性判定，未新造枚举。
- 风险 1：`verify_kind=artifacts` 默认生效后，**没写 deliverable 但实际写了文件**的旧任务不受影响（降 nonempty + weak_verify 注记），但**写了 deliverable 却产出别处路径**的任务会 fail——这是本项要的效果，但上线初期可能出现「本来能过现在过不了」的观感，`weak_verify` 注记可供排查。
- 风险 2：`reviewer_same_model=None` 在 Leader 模型不可得时恒为 None，标注价值受限（拆解调用不回传实际模型是既有缺口，本单不开新链）。
- 风险 3：`_annotate_reviewer_models` 需在 decompose 路径接线；若某条创建入口未调用，该行 `reviewer_same_model` 缺省为 NULL，前端需容忍缺失（Nil 即「未知」，不得显示成 False）。
- 验证：见 VERIFY（22 passed，集成者复跑）。
- 来源：`src/verifier.py`（模块头注「kind 与各自判据」段、`_verdict`、`artifact_verify.check` 既有签名）、`src/tasks_dag.py:588-820`（`_validate_dag`/`ensure_synthesis`/`_create_run`）、`tests/test_write_verify_l0.py` 22 例。

## CHANGED

- `src/verifier.py`（+84/-14）：`artifacts` kind、`reviewer_same_model` 纯函数、`_verdict` 增键、头注订正
- `src/tasks_dag.py`（+80/-4）：`_validate_dag` 默认 verify_kind 判定、`ensure_synthesis` 注记、`_create_run` 逐项落值、`_annotate_reviewer_models`
- `tests/test_write_verify_l0.py`（新建，22 例）
- `work/wave4/T-08-report.md`（本报告，集成者补写）

## NOTES

- 前端展示位（`static/hub/18-collab.js`）**未做**：需要集成者重建 `hub.js` 并同步 `?v=`，本批不动前端产物，留作后续单。
- 执行器终态：claude 进程被服务器重启杀死，无 RESULT 行；代码与测试完整在盘，由集成者补报告并提交。
- `docs` 未同步：本单语义变化（写类默认 artifacts）建议在 P1 文档批一并回填。
