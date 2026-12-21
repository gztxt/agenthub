# 分层架构（T7-01，增量迁移中）

## 四层与依赖方向

```
api             HTTP 边界（FastAPI router / 端点 / 契约）  → 可依赖 adapters / domain / infrastructure
adapters        外部系统适配（LLM / CLI / 网关）            → 可依赖 domain / infrastructure
domain          纯规则与判定（无 IO / 无框架依赖）          → 只依赖 stdlib 与 domain 自身
infrastructure  基础设施（SQLite / 文件 / 子进程 / 配置）   → 可依赖 domain
legacy          尚未迁移的 src/*.py 顶层模块（只登记，不新增跨层禁令）
```

- 依赖只能**由外向内**；内层反向依赖由 `src/architecture.py::check_layers()` 静态检查
  （AST 读 import，不执行模块），闸门见 `tests/test_architecture_layers_l0.py`。
- `domain` 层最严：只允许 Python 标准库与 `domain` 自身，禁止 fastapi / db / 网络 / 子进程。
- 目录：
  - `src/api/` —— 新 API 契约/门面（如 `api_contract.py` 可后续迁入）
  - `src/adapters/` —— 既有适配器包（`base.py` / `cli_agent.py` / `openai_compat.py` / `tdai.py` / `manifest.py`）
  - `src/domain/` —— 领域纯函数（当前：`healthx.py`）
  - `src/infrastructure/` —— 基础设施（预留包；旧顶层 `db.py`/`config.py` 等在迁移清单内）

## 增量迁移规则（一次一个叶子模块）

1. 先备份原文件：`cp src/<name>.py src/<name>.py.bak-$(date +%Y%m%d_%H%M%S)-t701-move`；
2. 把实现移入目标层包（如 `src/domain/<name>.py`），保持函数/常量名不变；
3. 原路径 `src/<name>.py` 改为兼容 shim（`from domain.<name> import *`），
   旧调用方与测试**不改一行**也拿到同一对象（`healthx.authz_health is domain.healthx.authz_health`）；
4. 跑 `check_layers()`（必须 `ok=true`）+ 定向测试 + 全量 `bash scripts/run_tests.sh hermetic`；
5. 同步 `docs/architecture/MODULE-MAP.md` 与任务书台账；不在同一步搬多个模块。

## 已完成示例

| 模块 | 原路径 | 新路径 | 兼容入口 |
|---|---|---|---|
| `healthx`（/health 纯函数层，stdlib-only） | `src/healthx.py` | `src/domain/healthx.py` | `src/healthx.py` → `from domain.healthx import *` |

## 迁移候选（按叶子度，未排期）

- `ledgernorm.py`、`staticguard.py`、`healthx` 已迁 → `event_model.py` 纯函数部分 → `architecture.py` 自身（本就是 stdlib-only）
- 路由模块留在 `legacy` 顶层，直到 API 层门面/契约稳定后再分批搬迁；搬迁时 authz 表中的模块名键需同步。
