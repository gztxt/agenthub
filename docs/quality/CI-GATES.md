# CI/CD 与质量闸门（T7-04）

> 入口：`.github/workflows/ci.yml`（远端）+ `scripts/quality_gate.sh`（本地/CI 同口径）。
> 原则：**复用既有闸门，不新写判定标准**；零跳过是强口径，失败就是失败（绝不 `continue-on-error`）。

## 闸门矩阵

| 闸门 | 命令 | 运行位置 | 失败判据 / 备注 |
|---|---|---|---|
| **L0 hermetic**（全量，零跳过） | `bash scripts/run_tests.sh hermetic` | CI `l0-hermetic` job + 本地 `quality_gate.sh` | 任一失败/跳过即红（退出码 2） |
| **收集器对账** | `unittest discover --collect-only` vs `pytest --collect-only` | CI `l0-hermetic` 末步 | 收集数不等 ⇒ 有用例掉出范围 |
| **L1 host（可隔离）** | `bash scripts/run_tests.sh host` | 本地本机；CI 仅 `workflow_dispatch` 的 `l1-isolated` job（self-hosted runner） | 显式 `SKIP(host-dependent)` 允许，**不混入 L0** |
| **影子 L2 探针** | `bash scripts/l2_shadow_smoke.sh 3290` | 本地/自托管（`workflow_dispatch` 的 `l2-shadow-probe` job） | 隔离 `DATA_DIR/LOG_DIR/PORT` 起影子实例，只读探针 `/health` `/api/meta` `/api/contract` `/api/events/timeline`，按 `shadow.pid` 精确停止 |
| **API 契约测试** | `tests/test_api_contract_l0.py`（L0 内） | CI L0 | `src/api_contract.py` + `GET /api/contract`；见 `docs/architecture/API-CONTRACT.md` |
| **DB 迁移测试** | `tests/test_db_migration_l0.py`（L0 内） | CI L0 | 旧 schema 库 → `db.init_db` / `tasks.ensure_schema` / `cost_backfill.ensure_schema` 幂等补列、旧行不丢、不编造回填 |
| **前端 lint** | `python scripts/frontend_lint.py` | CI `quality_gate.sh --fast` + 本地 | `node --check` 全部分片 / `static/hub.js` / `tests/*.js`；缺 node 即红 |
| **安全静态扫描** | `python scripts/security_scan.py` | CI `quality_gate.sh --fast` + 本地 | 凭据模式（与 `prepush.sh` 同组）+ Python AST 危险调用（eval/exec/os.system/subprocess shell=True/pickle.loads）；**不回显凭据值** |
| **依赖锁定** | `python scripts/check_deps_lock.py` | CI `quality_gate.sh --fast` + 本地 | `requirements.txt` 每条必须 `==` 精确版本（容忍 BOM 与注释） |

## 本地快速自检

```bash
bash scripts/quality_gate.sh --fast   # 静态三项：依赖锁定 + 前端 lint + 安全扫描（约 2s）
bash scripts/quality_gate.sh          # 静态三项 + L0 hermetic 全量
bash scripts/run_tests.sh host        # L1（本机真实安装面）
bash scripts/l2_shadow_smoke.sh 3290  # 影子 L2 冒烟（隔离实例，只读探针）
```

## CI 触发

- `push` / `pull_request` → `master`：只跑 `l0-hermetic`（含静态质量闸门与收集器对账）。
- `workflow_dispatch`：可选手动触发 `run_l1` / `run_l2`（需要带 `self-hosted, linux, agenthub` 标签的 runner；未配置时这两个 job 不会进入队列——条件不满足）。

## 维护约定

- 新增路由必须同步 `tests/test_authz_scopes.py` / `tests/test_scope_dryrun.py` / `tests/test_authz_fine_l0.py` / `tests/test_term_embed_split_l0.py` 计数；
- 新增测试文件必须在 `tests/README.md` 计数历史行追加实测值（`tests/test_readme_counts_l0.py` 自动对账）；
- 前端新增分片要登记 `tests/test_ls_guard.py` 两处清单与 `tests/test_frontend_budget.py` 的 `MAX_SHARDS` / 预算（带理由注释）；
- 新依赖必须写 `==` 精确版本到 `requirements.txt`（`check_deps_lock.py` 把关）。
