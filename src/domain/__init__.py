"""领域层（domain，T7-01）：纯业务规则与判定。

纪律：本包内模块只允许依赖标准库与 `domain` 自身（不 import fastapi / db / 网络 / 子进程），
可被 api / adapters / infrastructure 任一外层引用。依赖方向由 `src/architecture.py` 的
`check_layers()` 静态闸门检查（tests/test_architecture_layers_l0.py）。

增量迁移约定：旧顶层模块（src/<name>.py）迁入本包时，旧路径必须保留
`from domain.<name> import *` 形式的兼容 shim，旧 import 不改也能拿到同一对象。
"""
