# T-23 模型死 ID 自愈与闸门升格 — 报告

## FIX

全链路同源点共 6 处，一次改完（不缝补）：

1. **共用清单闸** `modelcfg._assert_model_in_catalog`（`src/modelcfg.py:810`）：
   ccr 模式且清单取到时 ID 不在册 ⇒ 按现行口径抛 `ModelCfgError(..., 409)`
   （文案与原 hub 内联块逐字一致）。清单取不到（`checked=False`）⇒ 放行并
   `log.warning` 记错（fail-open 现行口径不变）。
2. **hub 写手**：原内联清单块替换为共用闸调用，位置仍在写手形状校验之后
   （`src/modelcfg.py:848`，形状错仍先于清单错，符合既有注释口径）。
3. **magpie 写手同闸**：`apply_model` 委派 magpie 前先过共用闸
   （`src/modelcfg.py:837`），不在册时 magpie 子进程不被调用。
   另 `_apply_via_magpie` 私有路径入口加登记表死 ID 守卫（`src/modelcfg.py:673`，
   不打网络，死 ID 直接 409）。
4. **兜底不补死 ID**（差集过滤，三处同源点）：
   - `api_models._fallback_catalog` 生产者：登记表死 ID 不进兜底清单（`src/api_models.py:103`）；
   - `api_models._merge_catalog` 消费端：差集补入时过滤死 ID（`src/api_models.py:132`）；
   - `modelcfg._fetch_catalog_ids` 的 sqlite 并集/整份兜底/异常兜底三路：
     统一 `_drop_known_dead` 过滤（`src/modelcfg.py:247`）。
   过滤只作用于 sqlite/兜底来源，网关直返 ID 不动（网关在册即活）。
5. **集中登记表（单一真源）** `src/modelgate.py:71` 起：
   `KNOWN_DEAD_MODELS` / `KNOWN_DEAD_PREFIXES`（`agnes/` 整族）+
   `is_known_dead()`；`HARDCODED_MODEL_LABELS` + tier/agent_probe 模式 +
   `is_registered_hardcoded_label()`。下线换代只改进一张表，三消费点共用。
6. **health 降级纯函数** `modelgate.health_degraded()` / `health_status()`
   （`src/modelgate.py:113`）：`missing` 非空 ⇒ True/`"degraded"`；
   `check()`/`status()` 结果新增 `degraded` 字段同源计算。

`deepseek/deepseek-flash` 不入死表：仓内 fixtures 仍把它当在册 ID
（`tests/test_modelcfg.py` MCatalogGuard），且由 catalog 闸双向判定，进表只会假红。

## VERIFY

- `venv/bin/python -m pytest tests/test_model_gate_hard_l0.py -q` → **19 passed**
  （含：死 ID apply 409 / magpie 同闸 409 且子进程未调 / magpie 私有路径死 ID 409 /
  清单取不到 fail-open / native 不问清单 / health 纯函数 missing 非空⇒degraded /
  unknown 不降级 / 兜底三点不补死 ID 而补截断在册 ID / 网关直返不误杀 /
  登记表外标签比对红的谓词自证）。
- 相关面 `MCatalogGuard + test_modelcfg_writer_l0 + test_modelcfg_lock_l0 +
  test_modelcfg_symlink_p4 + test_modelgate + test_api_models_catalog +
  test_model_gate_hard_l0` → **64 passed**。
- `test_modelcfg.py` 全文件在普通 pytest 下 19 红（115 passed）：
  **基线对照证明与本单无关** —— `git stash` 本单三源文件后同一用例
  （`CApplyWritesWithBackup::test_claude_writes_model_and_env_only`）改前同样红；
  失败面为原子写 inode/JSON 手术/undo HOME 路径，属 hermetic runner 环境口径，
  非 catalog 闸面。不跑 `run_tests.sh hermetic`（按单，全量由集成者统一跑）。
- `py_compile` 三源文件 OK。

## ACCEPT

- **T23-1**（apply 拒写 + magpie 同闸）：✔ 死 ID 注入后 hub/magpie 两路径均 409，
  错误类与文案沿用现行 `ModelCfgError` 口径；清单取不到时两路径均放行记错。
- **T23-2**（health 降级）：✔ 判定已升格为纯函数 `health_degraded` +
  `degraded` 字段，`missing` 非空⇒degraded、unknown⇒不降级，测试钉死。
  ⚠ 接线见 NOTES/BLOCKED（health 组装处不在本单文件面）。
- **T23-3**（兜底不补死 ID + 登记表单一真源）：✔ 三同源点全过滤、只补
  「在册但截断」ID；死名单与写死标签各一张登记表，表外新增标签测试红。

## AUDIT

- **反证 1（在册优先于登记表，不误杀）**：网关直返 `agnes/*` 在 primary 中时
  `_merge_catalog` 保留（测试 `test_gateway_direct_dead_id_not_filtered_from_primary`）；
  精确匹配语义保证 `alibaba/qwen3.8-flash`（在册）不被裸死条目 `qwen3.8-flash` 后缀误杀。
- **反证 2（fail-open 不误拦）**：catalog `checked=False` 时 hub 共用闸与 magpie
  委派均放行（测试各一条）；native 模式（qoder）连清单都不问。登记表死 ID 在
  magpie 私有路径的拦截是「已知死亡」而非「取不到清单」，不与此口径冲突。
- **简化**：hub 内联清单块删除、改为一处共用闸，错误口径单点维护；
  死名单三消费点共用 `is_known_dead`，不再各存一份。
- **风险 1（接线未落地）**：`/health` 的 `status` 在本单合并后仍不会因
  model_gate missing 变 degraded，直到集成者接线（见 BLOCKED）。在此之前
  `degraded` 字段只是 additive 情报。
- **风险 2（登记表手工维护）**：新增写死源若忘记登记，靠
  `test_configured_labels_all_registered` 红来兜；该测试在收集为空时也会红
  （防闸门整体失效假绿）。
- **风险 3（兜底全死变空清单）**：sqlite 兜底全为死 ID 时 catalog 变空 →
  `checked=False` → fail-open 放行（预期口径：取不到≠没有），不会误拦用户改模型；
  代价是此窗口内死 ID 闸暂不生效，与既有降级语义一致。
- **验证**：见 VERIFY 段（新测试 19 + 相关面 64 全绿；test_modelcfg 19 红已基线对照为预存）。
- **来源**：`src/modelgate.py:37`（降级口径）、`:71-125`（登记表与纯函数）；
  `src/modelcfg.py:247`（_drop_known_dead）、`:673`（magpie 死 ID 守卫）、
  `:810`（共用闸）；`src/api_models.py:103/:132`（两过滤点）；
  `src/main.py:1427`（model_gate 组装）、`:1522`（status degraded 点，本单不改）。

## CHANGED

- `src/modelgate.py`：登记表（死 ID + 写死标签）、`is_known_dead`、
  `is_registered_hardcoded_label`、`health_degraded`/`health_status` 纯函数、
  check/status 结果加 `degraded` 字段、口径 docstring 与 log_summary 同步。
- `src/modelcfg.py`：`_assert_model_in_catalog` 共用闸（hub+magpie）、
  `_apply_via_magpie` 死 ID 守卫、`_drop_known_dead` 及 `_fetch_catalog_ids` 三路过滤。
- `src/api_models.py`：`_fallback_catalog` 与 `_merge_catalog` 两点死 ID 过滤。
- `tests/test_model_gate_hard_l0.py`：新增 19 条 L0 用例。
- 本报告 `work/wave5/T-23-report.md`。

## NOTES

- **BLOCKED（需集成者合并时接线，不越界改文件）**：health 组装处不在本单
  文件面（实际在 `src/main.py:1427` 组装 `model_gate`、`:1522` 处定
  `status="degraded"`，任务单猜测的 healthx.py 不是组装点）。本单已在
  modelgate 暴露纯函数与 `degraded` 字段，集成者只需在 `src/main.py`
  的 db_ok 降级判断旁加一行：
  `if modelgate.health_degraded(out["model_gate"]): out["status"] = "degraded"`
  即可完成升格；字段先行 additive，不破既有 /health 消费者。
- 未改清单取不到时的口径：apply 放行 + warning 记错、health unknown 不降级。
- 未跑 `bash scripts/run_tests.sh hermetic`（按单由集成者统一跑全量）。
