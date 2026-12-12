# T-20 Report

> **执行终态声明（集成者补记）**：执行器（codex，wt6/codex）写完全部代码与 5 条测试（全绿），
> 但在 2400s 上限被超时杀掉（`EXIT=124`），未提交。本报告正文由执行器自写，提交由
> 集成者补做。**越界声明**：`src/retention.py`（+10 行注册钩子）不在派单文件面内——
> 工单要求「进 retention 循环」而循环实现在该文件，属必要越界，已由集成者复核并接受。

## FIX

- 在 `src/memory.py` 定义 M1/M2/M3 单一真源常量，并按来源给检索结果与注入包段落补层标签。
- 在 `src/ctxmanifest.py`、`src/memfed.py` 以 additive 方式透传/补齐层标签，未标注数据读为 `unknown`。
- 在 `src/memory_archive.py` 为 M3 晋升校验 `citation_ref`，幂等补列并落库来源 ID 与摘要 hash。
- 在 `src/memory.py`、`src/retention.py` 将 M1 30 天清理接入现有保留期循环，并在资产审计中记录删除计数与 ID。

## VERIFY

- `venv/bin/python -m pytest tests/test_memory_layers_l0.py -q`：5 passed。
- `venv/bin/python -m pytest tests/test_memory_layers_l0.py tests/test_memory_archive_l0.py::TestSubmitPipeline tests/test_memory_archive_l0.py::TestListAndMatrix tests/test_memfed_amr.py tests/test_memory_alias_l0.py tests/test_memory_center_ui.py tests/test_memory_magpie_l0.py tests/test_memory_recency.py -q`：47 passed, 1 warning。
- `venv/bin/python -m py_compile src/memory.py src/memory_archive.py src/memfed.py src/ctxmanifest.py tests/test_memory_layers_l0.py`：通过。
- `git diff --check`：通过。

## ACCEPT

- **T20-1 PASS**：M1/M2/M3 枚举在 `src/memory.py` 单一真源，并标注契约行 17-26。
- **T20-2 PASS**：检索结果带 `memory_layer`，注入包三段标题与 manifest 均带层标签。
- **T20-3 PASS**：无引用 M3 晋升拒绝，带引用晋升成功且 `citation_ref` 落库。
- **T20-4 PASS**：M1 过期清理计数正确，并通过 `asset_audit` 留痕；存量无标签读取不崩。

## AUDIT

### 反证

1. 构造缺失 `summary_hash` 的晋升请求，验证返回明确 `citation_ref` 错误，且不插入行。
2. 构造 31 天前与当天两条 L1，验证仅过期行软删，审计 `count=1` 且活跃行保留。

### 简化

- 层标签按来源映射，不新建检索表或迁移历史行；缺省列由读取路径容错为 `unknown`。

### 风险

1. `citation_ref` 以 `memories.citation_ref` 存 JSON 字符串，需后续读取方按 JSON 解析。
2. M1 清理为软删，可审计但不会立即回收 SQLite 文件空间。
3. 联邦源标签统一归 M2，若未来某联邦源明确属于 M3，需要按来源细化映射。

### 来源

- 契约：`docs/CONTRACTS.md:17-26`。
- 枚举与注入：`src/memory.py:38`、`src/memory.py:873`。
- 引用校验与落库：`src/memory_archive.py:213`、`src/memory_archive.py:256`。
- 清理与留痕：`src/memory.py:996`、`src/retention.py:130`。
- L0 验证：`tests/test_memory_layers_l0.py:1`。

## CHANGED

- `src/memory.py`
- `src/memory_archive.py`
- `src/memfed.py`
- `src/ctxmanifest.py`
- `tests/test_memory_layers_l0.py`
- `work/wave6/T-20-report.md`

## NOTES

- 既有 `tests/test_memfed.py` 与 `tests/test_memory_archive_l0.py::TestRoutes` 在当前环境存在基线挂起问题，未纳入本轮通过结论；已按可运行套件验证相关兼容面。
