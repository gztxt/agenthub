"""基础设施层（infrastructure，T7-01）：SQLite / 文件 / 子进程 / 配置 / 自证等 IO 设施。

可依赖 domain；不得依赖 api / adapters（由 `src/architecture.py::check_layers()` 检查）。
"""
