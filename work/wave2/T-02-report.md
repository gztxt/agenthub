TASK: T-02 判官可观测进 /health + authz 三态接线（T-04 尾）
STATUS: pass（执行器超时被杀，报告由主线验收补写；改动与测试在盘上完整）
CHANGED:
src/healthx.py
src/local_judge.py
src/main.py
tests/test_health_judge_l0.py
work/wave2/T-02-report.md
FIX:
- src/healthx.py 新增纯函数 judge_health(stats, submitted_24h, mode=None)：三态 ok/degraded/insufficient。insufficient=stats 缺失/缺 calls 键/任一已给计数不可判定（bool 不是计数、负数不可判定）；degraded=calls==0 且 submitted_24h>0（有提交却零判定=静默失效）或 consecutive_fail>=3 或 alert=True；ok=calls>0 且无告警。calls=0 且 submitted 为 0/None 归 insufficient（无样本不报 ok）。mode 先显式参数后 stats["mode"]，纯函数不读 env。
- src/local_judge.py 新增 stats() 出口（只加键不改既有键义）：calls/ok/fail/consecutive_fail/alert 纯读内存计数。
- src/main.py /health 增 judge 字段（additive，try/except 兜底不打挂主端点）：mode 读 chain_judge.MODE 常量（不调判定函数）；submitted_24h = tasks.submitted_at 近 24h 行数（取不到传 None 并记 submitted_query_error，不编造）。
- src/main.py /health 同增 authz 字段：枚举 app.routes 的 (method, path) 模板喂 declaration_gaps（Wave-1 纯函数）+ writeauth.enforce_error_count() 过 authz_health；异常给 insufficient。
VERIFY:
- tests/test_health_judge_l0.py → 14 passed（执行器自跑 + 主线复跑一致）
- 主线独立调用：judge_health 三态各命中预期；declaration_gaps 对 POST /api/nothing 正确归 unscoped、GET 不计入
- 执行器日志：changed 子集 71 passed；full hermetic 在沙箱内 HOME=/tmp 触发 admission 扫描挂死、改 HOME 重跑中被总时长上限（1900s）打断（EXIT=124），未跑完——本单以主线合并后全量为准
ACCEPT:
- T02-1 pass：judge_health 三态齐全且纯函数（测试覆盖三态 + calls=0&submitted>0→degraded）
- T02-2 pass：/health judge 字段 additive、mode 只读常量、取不到 submitted 传 None 不编造
- T02-3 pass：/health authz 字段接线（路由枚举 + enforce_error_count），异常兜底 insufficient
- T02-4 pass：健康面异常不打挂 /health（两处 try/except + 兜底三态，与现有字段同口径）
- T02-5 pass：local_judge 新增 stats() 只加键不改既有键义（存量 status() 未动）
AUDIT:
- 反证: ①「calls=0 时报 ok」→ judge_health 对 calls=0 且无 submitted 样本归 insufficient（测试钉住），不拿占位 0 冒充实测 0 ②「health 组装抛异常打挂全端点」→ 两字段各自 try/except，except 分支回三态兜底值并记 warning 日志
- 简化: 未改 deploy unit（判官已是 enforce=1，2026-11-28 转执法，本单补的是可观测不是开关）；submitted_24h 直接查 tasks 已有列，不新加计数表
- 风险: 1) [tasks.submitted_at 列名/口径与预期不符]→[submitted 恒 None]→[低]→[judge 归 insufficient 而非误报 ok，安全降级；合并后主仓实测复核] 2) [app.routes 枚举含挂载子应用的重复路由]→[unscoped 计数虚高]→[低]→[declaration_gaps 保序去重，重复不放大] 3) [stats 并发读]→[计数瞬时不一致]→[低]→[只读快照 dict 拷贝，健康面不需要强一致]
- 验证: 见 VERIFY
- 来源: src/healthx.py judge_health（本单新增）；src/local_judge.py stats()；src/main.py /health judge/authz 两段；deploy/agenthub.service CHAIN_JUDGE=1
NOTES: 执行器在 1900s 总时长上限被杀（EXIT=124），报告缺失由主线依据盘上 diff 与日志补写；full hermetic 未跑完，合并后由主仓全量兜底（若红在此单，revert 本单提交即可）。沙箱 HOME=/tmp 触发 admission 测试挂死是环境形态问题，非本单改动（基线对照实验已做：stash 掉本单改动后该测同样挂）。
COMMIT: 见 RESULT 行
