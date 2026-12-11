# T-12 DAG 创建时拒孤儿/悬挂 — 报告

> **报告来源声明**：本报告由**集成者（主线）依据执行器落盘 diff、测试输出与日志补写**。执行器（codex，wt4/codex）在沙箱内写完全部代码与 18 条测试（全绿），但沙箱 `.git` 只读无法自提交，且进程被服务器重启杀死，报告未落盘。补写只陈述盘上可验证事实。

基线：`bfcbd1c`（wt4/codex）。文件面：`src/tasks_dag.py`、新建 `tests/test_dag_validate_l0.py`。

## FIX

1. 新增 `_is_synth_node`（`role=="synthesize"` 或 id 以 `SYNTH_ID` 前缀，与 `run_summary.pick_synthesis` 同口径）、`_is_leaf_ok`（True/1/"1"/"true"/"yes"）、`_orphan_leaves`、`_assert_no_orphan_leaves`。
2. `_validate_dag` 增三类创建期检查：
   - **悬挂依赖**：报错文案改为「悬挂依赖（deps 指向不存在的节点）: <node> -> <dep>」，两 id 都点名（原为「依赖不存在的任务」）。
   - **容量挤占**：`len(normalized) >= MAX_TASKS` 且叶子 >1 且无汇总节点且叶子未全标 `leaf_ok` ⇒ 400，报文点名叶子 id、`MAX_TASKS`、建议降到 `LEADER_MAXN` 内。
   - **环**：报错追加环上节点 id 列表（原只报「检测到循环依赖」）。
   - `leaf_ok` 通过校验后写入 normalized 项（供下游最终图判定）。
3. `decompose` 路径在 `ensure_synthesis` 之后、落库之前再跑一次 `_assert_no_orphan_leaves`：`_validate_dag` 阶段「多叶子」是合法的（汇总还没补），只有补完汇总才能判定谁被收口、谁是真孤儿。手动/API 直落库（`client_plan`）路径同样经过该校验。

## VERIFY

```
cd /fs/1000/ftp/技术文档/agenthub-wt4-codex
venv/bin/python -m pytest tests/test_dag_validate_l0.py -q
# 18 passed in 2.77s   （集成者复跑）
```
分组：`TestHangingDeps`(2)、`TestCycleIds`(1)、`TestCapacityCrowding`(4)、`TestOrphanLeavesFinal`(4)、`TestLegalGraphsNoFalseReject`(4：单节点/链式/Leader 汇总单叶子/leaf_ok 往返)、`TestDecomposeEntryRejectsOrphan`(3：并行叶子补汇总不被拒、client_plan 孤儿被拒、client_plan 带 leaf_ok 通过)。

全量 hermetic 待合并后统一跑（本单未单独跑完全量，如实声明）。

## ACCEPT

- T12-1 悬挂依赖创建期被拒且定位到两个 id：→ **pass**（`test_dangling_dep_rejected_with_both_ids`）
- T12-2 孤儿叶子创建期被拒（含 client_plan 直落库路径）：→ **pass**（`TestOrphanLeavesFinal` + `test_orphan_leaf_via_client_plan_rejected`）
- T12-3 12 满挤占策略：满员多叶子无汇总 ⇒ 拒单并点名；已有汇总或全 `leaf_ok` ⇒ 放行。→ **pass**（`TestCapacityCrowding`）
- T12-4 合法图零误拒：单节点/链式/Leader 汇总单叶子/leaf_ok 往返全绿；环报错点名环上节点。→ **pass**（`TestLegalGraphsNoFalseReject` + `test_cycle_error_names_ring_nodes`）

## AUDIT

- 反证 1（会不会把「并行叶子 + 自动补汇总」这一正常形态拒掉）：`_assert_no_orphan_leaves` 在 `ensure_synthesis` **之后**跑，`test_parallel_leaves_get_synth_not_rejected` 钉住「补完汇总即非孤儿」；`_validate_dag` 阶段的容量检查单独以「无汇总 + 未全 leaf_ok」为前提，不误伤。
- 反证 2（单叶子场景会不会被误判孤儿）：`_orphan_leaves` 在 `len(leaves) <= 1` 时直接返回空——单叶子就是结论出口（`run_summary` 口径②），`test_single_leaf_not_orphan` 钉住。
- 简化：未新增图算法——`_leaves`、Kahn 环检、`SYNTH_ID`、`MAX_TASKS`、`LEADER_MAXN` 全部复用既有定义；未新增表/列/状态；`leaf_ok` 走既有 items 字段透传。
- 风险 1：`leaf_ok` 是**新增的显式豁免位**，若 Leader 拆解产出多叶但从不标 `leaf_ok`、也不产出汇总，用户会看到 400 而非「跑完再强杀」——语义更正确但报错更早、更显眼，需在文档/前端提示里说明这是**期望行为**。
- 风险 2：`_is_synth_node` 依赖 `SYNTH_ID` 前缀与 `role=="synthesize"` 两形态；若将来新增第三形态汇总标记，会被误判为孤儿叶子。已留痕：新形态须同步 `_is_synth_node`。
- 风险 3：容量检查用 `>= MAX_TASKS`，若 `MAX_TASKS` 与 `LEADER_MAXN` 语义在别处变更（如动态化），此判定需同步复核；两常量当前均为静态。
- 验证：见 VERIFY（18 passed，集成者复跑）。
- 来源：`src/tasks_dag.py:587-730`（`_leaves`/Kahn/`SYNTH_ID`/`MAX_TASKS`）、`src/run_summary.py`（`pick_synthesis` 口径）、`src/tasks_runner.py`（原「无法调度（疑似悬挂）」整批 failed 的成因）。

## CHANGED

- `src/tasks_dag.py`（+55/-2）：`_is_synth_node`/`_is_leaf_ok`/`_orphan_leaves`/`_assert_no_orphan_leaves`、`_validate_dag` 三检 + 环 id、`decompose` 落库前终检
- `tests/test_dag_validate_l0.py`（新建，18 例）
- `work/wave4/T-12-report.md`（本报告，集成者补写）

## NOTES

- 执行器终态：codex 沙箱 `.git` 只读（`index.lock` 只读）⇒ 未能自提交；进程被服务器重启杀死，无 RESULT 行。代码与测试完整在盘，由集成者补报告并提交。
- 与 T-08 同改 `src/tasks_dag.py`：两侧改动点相邻（都在 `_validate_dag` 内），合并需手工调和——保留 T-08 的 `default_verify_kind` 参数与逐项 verify_kind 判定，同时保留 T-12 的三类检查与 `leaf_ok` 透传。
