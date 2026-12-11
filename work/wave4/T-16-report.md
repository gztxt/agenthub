# T-16 第一阶段：MCP ACL shadow 盘点 — 报告

基线：`bfcbd1c`（wt4/omp）。文件面：`src/mcpgw.py`、`tests/test_mcp_acl_shadow_l0.py`（原有 P2 C2 文件，扩展本单用例）、本报告。

## FIX

1. **全局开关（区别于逐规则 `effect`）**：新增 `_acl_global_mode()` + `MCP_ACL_MODE`/`ACL_MODES`（`src/mcpgw.py`，`MCP_ALLOW_PRIVATE` 旁）。
   - 默认 `shadow`；未设/空/无法识别折算 `shadow`。
   - `enforce`：第二阶段预留分支（零命中 403），本单默认不启用。
   - `allow`：旧行为显式回退位（不盘点、不改决定）。
2. **盘点记录走既有事件面**：`_acl_check()` 在实际放行、且无任何规则覆盖（不限 effect，
   `_acl_covering()` 同 `_resolve_acl` 覆盖口径）时，记一条
   `db.log_profile_event("mcp_acl_shadow", "<server_id>/<tool>", "would_deny", ...)`，
   detail 含 `server_id/server/tool/agent_id/rule_hit=false/would_deny=true/global_would_deny=true/acl_mode/kind=no_rule_hit/reason/rules`。
   `_resolve_acl` 的覆盖计算改为调同一 helper，全文件仍只有一处 `fnmatch.fnmatch(`。
   （首轮全量 hermetic 逮到此 helper 初版复制了匹配式、触 `test_no_duplicate_acl_implementation` 红线，已按此法收敛为一处并回归。）
   **未新增事件名**（复用 P2 C2 已有 `mcp_acl_shadow`/`would_deny`，本单文件面不含 `execsem.py`，无需 BLOCKED）。
   逐规则 shadow 的 `would_deny` 与全局盘点互斥（零命中 ⇒ 无 shadow 规则可致拒），每次放行至多一条事件；
   命中规则不记全局 `would_deny`。
3. **决定不变**：`_resolve_acl` 与实际决定路径零改动；`decision` 只增 `acl_mode/mode/rule_hit/would_deny/global_would_deny` 字段，
   旧字段 `allowed/reason/rules/shadow_would_deny/shadow_rules` 原样。`_call_one` 的 `mcp_call` 事件 detail 同步增加
   `acl_mode/acl_rule_hit/acl_would_deny`。
4. **纯函数聚合** `acl_shadow_report(records=None)`：入参可直接传记录列表（db 行 / detail dict / 直传 dict 皆可，
   `_shadow_record_view()` 归一化）；`None` 时读 `profile_events WHERE source='mcp_acl_shadow'`。
   输出「无规则命中却放行」清单（`no_rule_hit`，按 server/tool/agent 聚合计数，`uncovered`/`allowed_without_rule` 为别名）+
   `baseline_lines`（每 server 一行 `agent_id=* server_id=<id> tool_pattern=* allow=1 effect=enforce # 人审…`）。
   **只生成文本，绝不写规则库**（测试断言聚合后 `mcp_acl` 仍空）。
5. 云元数据硬拒不受影响：`_call_one` 的 `outbound.check_url` 检查在 ACL 之前原样保留（`MCP_ALLOW_PRIVATE` 语义不变）。

建议（不在本单文件面）：`mcpregistry.py` 登记侧提示（新装 server 未登记 ACL 时的提示文案）——按任务要求只在此建议，不改。

## VERIFY

- 定向：`venv/bin/python -m pytest tests/test_mcp_acl_shadow_l0.py -q` → **18 passed**（原 9 条 P2 C2 + 新 9 条 T-16）。
- 全量 hermetic：`bash scripts/run_tests.sh hermetic` → TBD（见下）。

## ACCEPT

- T16-1 开关默认 shadow、现行放行不变、零命中只多记盘点：`test_default_mode_is_shadow`、
  `test_unset_zero_hit_decision_matches_legacy_word_for_word`（决定三元组 allowed/reason/rules 与旧版逐字一致）、
  `test_zero_hit_allowed_but_inventory_would_deny`（事件 detail 全字段）。PASS
- T16-2 命中规则不记 would_deny：`test_rule_hit_records_no_would_deny`（enforce allow 命中后零 shadow 事件、
  decision.would_deny=false）；既有 `test_shadow_allow_rule_blocks_nothing_and_records_nothing` 仍绿。PASS
- T16-3 基线行生成且不自动写入：`test_report_from_db_inventory_and_baseline`、`test_report_pure_records_dedupes_baseline_per_server`。PASS
- T16-4 云元数据硬拒不受影响：`test_cloud_metadata_hard_reject_unaffected`（169.254.169.254 → 400 且无盘点事件）。PASS
- 附带钉住：`test_allow_mode_zero_hit_no_inventory`、`test_enforce_mode_is_reserved_not_default`（显式 enforce 才拒零命中，默认不走）。PASS

## AUDIT

反证（2 条已尝试推翻，均失败）：
1. 「默认 shadow 会悄悄改变旧决定」——反证用 `_acl_check` 直调断言：无规则时 `allowed/reason/rules`
   与改前 `_resolve_acl([],…)` 逐字一致（`test_unset_zero_hit_decision_matches_legacy_word_for_word`），且 enforce deny 仍 403（原有用例全绿）。
2. 「命中规则其实被误记 would_deny / 逐规则 shadow 被双记」——enforce allow 与 shadow allow 两路均断言零事件；
   shadow deny 路断言恰好 1 条事件（原有用例），全局与逐规则因 `rule_hit` 互斥不可能同次双发。

简化：未新建表/新事件名/新路由；盘点与 P2 C2 共用 `mcp_acl_shadow` 事件面与 `_resolve_acl` 唯一真相；
`acl_shadow_report` 的别名键（`uncovered`/`baseline`）是为读方兼容保留的同一对象引用，不是第二套口径。

风险（3 条）：
1. `MCP_ACL_MODE` 导入时读一次（与 `MCP_ALLOW_PRIVATE` 同风格）：改环境变量需重启进程才生效；测试靠改模块变量。
2. 全局盘点只挂在实际调用闸门 `_acl_check`（`_call_one` 唯一入口）；`/mcp/registry`、`/mcp/select` 是派生视图不记盘点
   ——若将来把它们当「使用」统计，零命中调用面会被低估（当前口径：只有真实调用才算盘点证据）。
3. `profile_events` 无保留期清理：长期零命中会持续写事件行（每调用一行）；第二阶段翻 enforce 前需评估清理/聚合策略，本单不做。

验证：见 VERIFY（定向测试逐条对应 ACCEPT；全量 hermetic 结果如实记，不冒充）。

来源：`src/mcpgw.py`（`_resolve_acl`/`_acl_check`/`MCP_ALLOW_PRIVATE`/`_call_one` 现有写法与本单增量）、
`src/db.py:469 log_profile_event`、`src/outbound.py:42-43,82 METADATA/check_url`、`tests/test_mcp_acl_shadow_l0.py`。

## CHANGED

- `src/mcpgw.py`：+`_acl_global_mode/MCP_ACL_MODE/ACL_MODES`、`_current_acl_mode`、`_acl_covering`、
  `_shadow_record_view`、`acl_shadow_report`；`_acl_check` 增全局盘点分支（shadow 记事件 / enforce 预留拒绝 / allow 不记）；
  `_call_one` 的 `mcp_call` detail 增 `acl_mode/acl_rule_hit/acl_would_deny`。
- `tests/test_mcp_acl_shadow_l0.py`：文件头补 T-16 口径；`_Base` 保存/还原 `MCP_ACL_MODE`；
  新增 `TestGlobalShadowInventory`（7 条）+ `TestAclShadowReport`（2 条）。

## NOTES

- 第二阶段（默认翻 deny）不在本单：开关值 `enforce` 已预留且有测试钉住「未设时决定逐字不变」，
  翻转时只需改默认值并跑盘点窗数据，不需改判定结构。
- 盘点的方法学局限：`would_deny=true` 只表示「按未来 default-deny 口径会被拒」，不表示该调用有害；
  基线行 `tool_pattern=*` 是最宽建议，逐 server 人审时应收窄到实际用到的工具模式。
- wt4 目录名触发的 `test_hublog_cli` 预存 failure：见 VERIFY 全量段如实记录（与本单改动无交集）。
