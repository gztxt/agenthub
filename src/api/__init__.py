"""API 层（api，T7-01）：HTTP 边界（FastAPI router / 端点 / 请求校验 / 响应契约）。

可依赖 domain / adapters / infrastructure；内层不得反向依赖本包
（由 `src/architecture.py::check_layers()` 检查）。

现状：绝大多数端点仍在 `src/*.py` 顶层（legacy，迁移中）；本包存放
新抽出的 API 契约/门面模块，迁移按「一次一个叶子模块 + 旧路径 shim」推进。
"""
