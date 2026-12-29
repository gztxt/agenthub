"""memory_consts —— 记忆层标签地基（断环阶段 D）。

MEMORY_LAYERS 从 memory.py 逐字迁入；零依赖。memory 门面 re-export 同一
dict 对象，memory_archive 改指本模块后 memory⇄archive 顶层真环消除。
"""
# docs/CONTRACTS.md §2：M1 短期工作记录 / M2 长期知识经验 / M3 稳定用户与环境画像。
# 这里是层标签的单一真源；存量数据没有标签时读出来为 unknown，不回填、不编造。
MEMORY_LAYERS = {"M1": "短期工作记录", "M2": "长期知识经验", "M3": "稳定用户与环境画像"}
MEMORY_LAYER_UNKNOWN = "unknown"
