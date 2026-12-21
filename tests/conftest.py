"""pytest 直通档的身份替身（2026-11-07）。

真实 `users.identity_of` 只认会话 Cookie 与真实 Basic 密码；L0 夹具的语义是
「带凭据头 = 已登录」。替身实现与约束见 `tests/authfix.py`，生产代码零改动。

run_tests.sh 的 hermetic/host/all 档走 scripts/run_tier.py（在那里 install），
pytest 直通档靠本文件。
"""
import os
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "tests"))

# 2026-12-14：**摘掉调用者环境里的写者开关**（与 run_tier.py:477 同一口径）。
#
# 病根：生产 unit 用 `Environment=MODELCFG_WRITER=magpie` 指定唯一写者（用户令 B1），
# 而 hub 拉起的一切 shell / 终端会话都跑在该 unit 的 cgroup 里 ⇒ 从这里敲
# `venv/bin/python -m pytest tests/` 时子进程继承到 magpie。
# 后果：`tests/test_modelcfg.py` 的 134 条用例断言的是 **hub 写手**的行为
# （备份、原子写、surgical JSON、undo），在 magpie 模式下成批红。
# 2026-12-14 实测：裸跑 → 19 failed / 4987 passed；pop 后 → 134/134 全过。
#
# 为什么写在 conftest 而不是只留在 run_tier.py：run_tier 只覆盖脚本档，
# 而人（和 agent）最常直接用 pytest —— 那条路以前没有任何闸门，
# 于是同一批假红被反复记成「既存红灯」（历史台账里至少两次）。
# 测试是**进程内**跑的，pop 后不还原也不影响调用者（与 run_tier 同一取舍）。
os.environ.pop("MODELCFG_WRITER", None)

# T1-03：高危类别审批默认开；存量 L0 假定写路由直接 200（不先走 202 审批）。
# 测试进程统一关掉，专测（test_approvals_highrisk_l0）里显式开/临时 unset。
os.environ["HUB_ASK_HIGH_RISK"] = "0"

import authfix  # noqa: E402

authfix.install()
