# T-24 提权面收敛报告（wave6 / wt6/pi）

基线 `51ab274`；取证日期 2026-12-12。只动 `src/users.py`、`src/authz.py`，新建 `tests/test_scope_minimize_l0.py`。

## FIX

1. `src/authz.py:43` 新增用途模板表 `SCOPE_TEMPLATES`（read-only / agent-manage / admin）与三个默认档常量（`:55-57`），作为 scope 默认值的**单一真源**；`scopes_for_template()`（`:60`）对未知档 fail-closed 回落 read-only，绝不回落全量；`basic_scope_map()`（`:65`）/ `basic_scopes_for()`（`:84`）解析 Basic 配置映射，坏 JSON / 非 object 视为无映射。
2. `src/users.py:660` `issue_token` 不传 scopes 时取 `HUB_TOKEN_SCOPE_TEMPLATE`（缺省 `DEFAULT_TOKEN_TEMPLATE=read-only`）；显式 `admin` 档仍落全量（保留历史语义）。仍**绝不写 NULL**（enforce 下签出即死）。
3. `src/users.py:242` `identity_of` 的 Basic 分支不再无条件注入全量，改调 `authz.basic_scopes_for(name)`；无映射 ⇒ 空写 scope + 自有面（`perms` = 该用户 `user_perms`，只控可见性，不转成写 scope）。
4. `src/users.py:691` 新增 `audit_full_scope_accounts()`：筛出未吊销凭据里 `scopes=NULL` 或全量的账号，返回 `username / credential / current_scopes / suggested_template / reason`，**纯读、无 UPDATE/DELETE/REVOKE**，供人逐项裁决。
5. `src/users.py:183` `issue_session` 默认改走 `authz.scopes_for_template(HUB_SESSION_SCOPE_TEMPLATE)`，缺省仍 `admin`（全量）——兼容铁律，见 ACCEPT / 风险 2。

## VERIFY

```
$ venv/bin/python -m pytest tests/test_scope_minimize_l0.py -q
6 passed in 1.03s
$ venv/bin/python -m pytest -q tests/test_users.py tests/test_session_scope_l0.py \
  tests/test_hub_basic_auth.py tests/test_hubmcp_scope.py tests/test_scope_enforce.py \
  tests/test_scope_dryrun.py tests/test_authz_scopes.py tests/test_authz_declaration_l0.py \
  tests/test_scope_list_parity_p2.py tests/test_writeauth.py tests/test_writeauth_actor.py \
  tests/test_embed_proxy_basic_gate.py tests/test_token_expiry_p2.py tests/test_scope_minimize_l0.py
145 passed, 21 warnings in 14.75s
```

改动前同批既有用例基线 = `130 passed in 17.54s`；新增 6 条 + `test_token_expiry_p2.py` 9 条 = 145，无回归、无 SKIP 当 PASS。未跑 `scripts/run_tests.sh hermetic`（用户指定集成者统一跑）。

## ACCEPT

- **T24-1 新 token 默认最小 scope — PASS（token 面）**：`test_01` 断言 `issue_token` 默认 `scopes == []` 且 DB 非 NULL；`test_01b` 断言显式 admin 档仍全量。**会话面保持全量**：`test_05` 钉住 `issue_session` 默认等于 `frozenset(authz.SCOPES)`。原因为兼容铁律——`tests/test_scope_enforce.py:84` `test_issue_session_default_writes_full_scopes` 明确钉死该值，且 T-24 要求 admin 行为不变。收敛开关 `HUB_SESSION_SCOPE_TEMPLATE=read-only` 已提供，**翻默认值须集成者裁决并同步改该用例**。
- **T24-2 Basic 映射 — PASS**：`test_02` 无映射 ⇒ 零写 scope + 自有 perms 保留；`test_03` 模板名映射得 `agent-manage` 两 scope，显式数组映射过滤未知项。env 在 `setUp` 保存 / `tearDown` 还原，模块顶层零副作用。
- **T24-3 盘点清单 — PASS**：`test_04` 夹具造 4 行凭据（全量 / NULL / 最小 / admin 全量），产出 3 行清单（最小集被排除），admin 建议档为 `admin`，普通账号 `read-only`，DB 前后逐字相同，返回项无 update/revoke 动作。未读生产 DB。

## AUDIT

**反证 1（会话默认值不能直接改）**：先按字面实现 `issue_session` 默认 read-only，`test_scope_enforce.py:84` 立刻红——证明「会话默认全量」是既有契约而非可随手改的实现细节，其注释说明该值是防「登录即死锁」的 P6 配套。已回退该路径，改为「保持默认 + env 开关 + 报告标注待裁决」，既守住兼容铁律又不掩盖未闭合面。

**反证 2（pytest 直通档的 `identity_of` 不是生产实现）**：Basic 用例初测拿到全量，怀疑改动未生效；独立脚本（同样 setUp 逻辑）证明真实实现返回空集，于是定位到 `tests/conftest.py:11` 的 `authfix.install()` 全局替换了 `users.identity_of`。证据：`tests/authfix.py:36` 的替身 `USER.scopes` 恒为全量。修正为走 `authfix.real_identity_of()` 后用例通过。**不修正就会测替身并误判 T-24 未生效。**

**简化**：① 模板只有 3 档，不引入 DB 表或配置文件；② Basic 映射复用既有 `.env` 面（`HUB_BASIC_SCOPE_MAP`），零新增凭据、零新增配置文件；③ 盘点函数只读不写，不实现「建议 + 执行」双功能，避免把裁决权下放给代码。

**风险**：
1. `HUB_AUTHZ_ENFORCE=1` 且 Basic 无映射时，机器侧 6 个消费端（hub-dispatch / intake.sh / selfcheck_intake.sh / hubmcp / hublog-cli / agent_sync）写请求会因空 scope 全部 403。当前 enforce 默认关，不即时爆；切换前须按用户配 `HUB_BASIC_SCOPE_MAP`（如 agent-manage）。
2. 会话面未收敛：浏览器会话仍持全量写 scope，T-24「提权面收敛」只覆盖 token 与 Basic。需集成者裁决是否同步更新 `test_scope_enforce.py:84` 后把 `DEFAULT_SESSION_TEMPLATE` 翻为 read-only。
3. 盘点只判 `NULL` 与「全量」两端，不覆盖「子集但仍过宽」（如 9/9 之外的 8/9）；且本次用夹具演示，真实清单须由集成者在生产环境调用 `audit_full_scope_accounts()` 产出，**盘点 ≠ 降级**。

**验证**：全部结论有上述命令输出；既有 14 个鉴权/scope/basic 测试文件逐个 PASS；未使用 `SKIP` 充当 PASS。

**来源**（file:line）：`src/authz.py:43,55-57,60,65,84-95`；`src/users.py:183,242,660,691`；`tests/test_scope_minimize_l0.py:69-190`；`tests/conftest.py:11`；`tests/authfix.py:36`；`tests/test_scope_enforce.py:84`；`tests/test_token_expiry_p2.py:113`；`docs/AGENTHUB-MULTIAGENT-COLLAB-OPTIMIZATION-TASKS-20261211.md:267-271`。

## CHANGED

- `src/authz.py`（+62）
- `src/users.py`（+79 / −18）
- `tests/test_scope_minimize_l0.py`（新建，6 条用例）
- 备份（未纳入 git）：`src/authz.py.bak-20261212_121842-t24scope`、`src/users.py.bak-20261212_121842-t24scope`

## NOTES

- 盘点清单夹具演示结果：`api-full`（全量）→ read-only、`session-null`（NULL）→ read-only、`boss-full`（admin 全量）→ admin；`api-min`（空集）不进清单。全程临时 HOME + `init_db` 到临时文件，未读生产库。
- `menu perms 只控可见性不控写`（`src/users.py:228` 一带证据）本次**未改**：T-24 动作未要求合并 perms 与 scope 两套面，超出三点改动范围，留给集成者另案裁决。
- `HUB_TOKEN_SCOPE_TEMPLATE` / `HUB_SESSION_SCOPE_TEMPLATE` / `HUB_BASIC_SCOPE_MAP` 三个开关均按「不设 ⇒ 上述默认」设计；测试里全部在 `setUp/tearDown` 管理，未重演 Wave-5 的模块顶层 os.environ 副作用。
