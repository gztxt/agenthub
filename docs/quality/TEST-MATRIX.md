# 测试矩阵（三层口径）

真相源：`tests/tiers.py` 与 `scripts/run_tier.py`。任何计数以 `[tier] ran=` 行为准，不沿用旧文档。

| 层 | 判据 | CI | 本机入口 | 2026-12-21 实测 |
|---|---|---|---|---|
| L0 hermetic | 纯函数 / `tempfile` / AST 读源码；不读真盘、不起服务、不打网络、不 fork pty、不 import `src.main`；禁止 SKIP | `.github/workflows/ci.yml` job `l0-hermetic`：`scripts/quality_gate.sh --fast`（依赖锁定/前端 lint/安全扫描）+ `scripts/run_tests.sh hermetic-clean` | `bash scripts/run_tests.sh hermetic` | `ran=5566 skipped=0 failures=0 errors=0`（`Ran 5566 tests in 282.332s`；unittest=5646 = pytest=5646） |
| L1 host | 断言本机真实仓库形态，缺依赖显式 SKIP 并说明 | 不进默认 CI；仅 `workflow_dispatch` 的 `l1-isolated` job（自托管 runner，`scripts/run_tests.sh host`） | `bash scripts/run_tests.sh host` | `ran=79 skipped=1 failures=0 errors=0`（收集 80，`Ran 80 tests in 34.065s`；unittest=5646 = pytest=5646） |
| L2 live | 需服务在跑：`verify_*.py` / `probe_*.py` | 不进默认 CI；影子冒烟 `scripts/l2_shadow_smoke.sh 3290`（`workflow_dispatch` 的 `l2-shadow-probe` 可选） | `bash scripts/run_tests.sh probe <file>` | 69 个文件（`verify_*.py` 53 + `probe_*.py` 16；未纳入 unittest 计数） |

## 收集器对账

每次 `hermetic` / `host` / `all` 结束时会比较 unittest 与 pytest 收集数；2026-12-21 两者均为 **5646**，一致（L0 5566 + L1 收集 80 = 5646）。

## 已知缺口

- `tests/README.md` 计数已由 `tests/test_readme_counts_l0.py` 自动对账（T0-05 新增）：表内 L0/L1 收集数 / L2 文件数与实测不符即 L0 红；2026-12-21 复核为 **5566 / 79(+1 skip) / 69**，与 `tests/README.md`、`docs/quality/BASELINE.md` 三处一致。
- L2 探针「需服务/不需服务」的二分待重测（`tests/README.md` 已注明）。
- 2026-12-21 新增的 CI 手动 job（`l1-isolated` / `l2-shadow-probe`）需自托管 runner 触发，尚未在 runner 上实跑（脚本已过 `bash -n` 与 `tests/test_ci_gates_l0.py` 静态校验）。
