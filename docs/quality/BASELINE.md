# 测试基线（实测）

- 日期：2026-12-21
- 仓库：`/fs/1000/ftp/技术文档/agenthub`
- HEAD：`ad9225b`（v0.13.253，master 未动）；B0–B7 迭代改动提交在 `backup/wave7-20261221`（见 `git log`）
- 运行服务版本：`0.13.255`（`/health`：`status=ok`、`db_ok=true`、`code_stale=false`、`needs_restart=false`）

## 实测结果

| 层 | 命令 | ran | skipped | failures | errors | 对账 |
|---|---|---|---|---|---|---|
| L0 hermetic | `bash scripts/run_tests.sh hermetic` | 5570 | 0 | 0 | 0 | unittest=5650 = pytest=5650 |
| L1 host | `bash scripts/run_tests.sh host` | 79 | 1 | 0 | 0 | unittest=5650 = pytest=5650 |

- L0 实测耗时：320.2s（2026-12-21 晚 20:25 复测；`Ran 5570 tests in 320.158s`，`ran=5570 skipped=0 failures=0 errors=0`，闸门 `validity=pass`；首跑遇一次 bash 段错误 RC=139，重跑通过）。
- L1 实测耗时：24.6s（2026-12-21 晚复测；收集 80 = ran 79 + 显式 `SKIP(host-dependent)` 1；`Ran 80 tests in 24.574s`，`ran=79 skipped=1 failures=0 errors=0`）。
- L2 影子冒烟：`bash scripts/l2_shadow_smoke.sh 3290` 连续 2 次通过（隔离实例，只读探针 `/health` `/api/meta` `/api/contract` `/api/events/timeline` 均 200，按 `shadow.pid` 精确停止）。
- 轨迹查询索引（T6-02 补）：影子库实测 `SELECT count(*) FROM profile_events WHERE trace_id=?` 冷缓存（`posix_fadvise(DONTNEED)`）2.023s → 0.0001s；查询计划 `SEARCH profile_events USING COVERING INDEX idx_prof_trace (trace_id=?)`。
- 静态质量闸门：`bash scripts/quality_gate.sh --fast` → `[check_deps_lock] pinned=9 bad=0`、`[frontend_lint] checked=24 failed=0`、`[security_scan] scanned=281 findings=0`（退出码 0）。

## 与旧文档的漂移（已修复）

- `tests/README.md` 正文表格原写「数量（2026-10-12 实测）」L0 1502 / L1 65 / L2 60，2026-12-20 T0-05 已按实测更新并新增 `tests/test_readme_counts_l0.py` 自动对账（L0 收集数 / L1 收集数 / L2 文件数；故意改错计数已验证会拦红）。
- `docs/quality/TEST-MATRIX.md` 与 `docs/quality/BASELINE.md` 曾停留在 2026-12-20 T0-04 的初版数字（TEST-MATRIX 记 5063/5143，BASELINE 记 5065/5145；之后 B1–B7 新增大量用例未回写）——**2026-12-21 已按实测定稿**：L0 **5570** / L1 **79(+1 skip)** / L2 **69 文件** / 收集器对账 **5650 = 5650**。旧数字只作留痕，不作依据。
- `docs/architecture/CODEBASE-INVENTORY.md` 引用的基线数字同步为 5570/79+1 skip/69。

## 单层文件计数（2026-12-21）

- `tests/` 顶层条目（排除 `__pycache__` 与 `.bak-*` 备份）：461
- 文件名含 l0/l1/l2（同口径）：172
- `tests/` 顶层 `.py`（排除 `.bak-*`）：455
- L2 探针文件（`verify_*.py` + `probe_*.py`）：69（verify 53 + probe 16）

## 复现

```bash
cd /fs/1000/ftp/技术文档/agenthub
bash scripts/quality_gate.sh --fast   # 依赖锁定 + 前端 lint + 安全扫描（约 2s）
bash scripts/run_tests.sh hermetic    # L0 零跳过（实测 5570 / 0 skip / 320s）
bash scripts/run_tests.sh host        # L1 本机（实测 ran=79 skip=1 / 25s）
```
