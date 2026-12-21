#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容入口（T7-01）：/health 纯函数层的实现已迁到 `src/domain/healthx.py`。

旧路径 `import healthx` 保持**同一对象引用**（不是复制实现）：
    >>> import healthx, domain.healthx
    >>> healthx.authz_health is domain.healthx.authz_health
    True

新代码请写 `from domain import healthx` / `import domain.healthx`。
"""
from domain.healthx import *  # noqa: F401,F403
from domain.healthx import STALE_ROUNDS  # noqa: F401
