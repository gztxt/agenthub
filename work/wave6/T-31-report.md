# T-31 终端与 embed 桥拆分（纯函数先行）

- worktree：`/fs/1000/ftp/技术文档/agenthub-wt6-omp`（分支 `wt6/omp`，基线 `51ab274`）
- 变更面：`src/term.py`、`src/embed_proxy.py`、新建 `src/term_rules.py`、`src/embed_rules.py`、新建 `tests/test_term_embed_split_l0.py`、本报告。未碰 `static/hub.js`，未改其他文件，未跑 hermetic 全量。

## FIX

1. **term URL 扫描纯函数块抽出**（原 `src/term.py:136-411` → `src/term_rules.py`，逐字搬移）
   - 常量：`URL_SCAN_MAX/URL_MIN_LEN/AUTH_CUES_PRE/AUTH_CUES_POST/DEFAULT_AUTH_CUES/AUTH_CUE_BACK_LINES/AUTH_CUE_FWD_LINES/AUTH_CHUNK_MAX` 及私有正则/字符集。
   - 函数：`strip_ansi/_normalize_url/_url_lines/_join_wrapped_urls/url_has_auth_cue/auth_cue_for/_scan_login_urls/_scan_page_urls/_scan_urls/describe_exit`（含 `_MEM_SUSPECT_SIGNALS`）。
   - `src/term.py:136-146` 以 `from term_rules import (...)` re-export 全部名字，`term.X` 导入面不变（新测以 `is` 同一性钉住）。
   - **不动**：`LINK_BYPASS_ENABLED`（`src/term.py:135`，理由见 AUDIT 反证 2）、`auth_cues()`（读 DB/env）、`Session` 与 `_scan_auth_urls` 会话泵、尺寸/reap 有状态部分。
2. **embed 纯函数抽出**（原 `src/embed_proxy.py:618-728` CSS 块 + `1226-1389` listen 块 → `src/embed_rules.py`）
   - CSS：`_LAYER_TOKEN/_CSS_HREF/_CHROME_UA/_needs_layer_flatten/_bust_css_urls/_css_skip_string/_css_skip_comment/_css_match_brace/_flatten_layers/_is_compat_stylesheet`，及必要依赖 `_is_upgrade`（纯函数，原 `embed_proxy.py:536-537`，`_is_compat_stylesheet/_is_document` 共用）。
   - listen：`_LOOPBACK_HOSTS/_BIND_FLAGS/_host_is_wide/_start_binds_wide/_lan_ip/_listen_addrs/_upstream_binds_wide/_upstream_lan_reachable/listen_host_for`。
   - `src/embed_proxy.py:44-51` re-export 全部名字；`listen_host_for` 例外保留同名包装（`src/embed_proxy.py:1123-1134`），把模块全局探测函数以参数传给 `embed_rules.listen_host_for`，保持既有打桩口径；`listen_host_for_browser` 留 `embed_proxy.py:1137`（经包装调 `listen_host_for`）。`EmbedProxy` 类、泵、隧道、文档注入等有状态部分不动。
3. **auth_url 旁路死代码不删**：`LINK_BYPASS_ENABLED=False` 与 `_scan_auth_urls` 原样留存，仅 grep 留证（见 NOTES），删除另立工单。

AST 对照（抽取前后函数体 `ast.dump` 比对，报告时实跑）：除 `listen_host_for`（有意的探测注入改造）外，term 10 函数 + 15 常量赋值、embed 14 函数 + 5 常量赋值全部 `OK` 逐字一致。

## VERIFY

```
$ venv/bin/python -m pytest tests/test_term_embed_split_l0.py -q
23 passed in 0.31s   # re-export 同一性 / 纯函数对照表 / 245 端点计数 / LINK_BYPASS 无置 True 点

$ venv/bin/python -m pytest tests/test_term_touch_authurl.py tests/test_term_exit_reason.py \
    tests/test_embed_css_layers.py tests/test_embed_keys_bridge.py \
    tests/test_embed_authority_rewrite.py tests/test_embed_proxy_basic_gate.py \
    tests/test_profiles_ui_sso.py -q
160 passed, 12 subtests passed

$ venv/bin/python -m pytest tests/test_term_*.py tests/test_embed_*.py tests/test_terminal_ui.py -q
394 passed, 182 subtests passed

$ grep -rnE "@(router|app)\.(get|post|put|patch|delete|websocket)\(" src --include='*.py' | grep -v '\.bak-' | wc -l
245
```

未跑 `bash scripts/run_tests.sh hermetic`（按要求留集成者统一跑）。新测无模块顶层 env 修改；模块全局打桩在 `setUp/tearDown` 还原（`TestListenHostWrapper`）。

## ACCEPT

- **T31-1 term 纯函数抽取 + 导入面不变**：`src/term_rules.py` 建成；`src/term.py:139-146` re-export；新测 `TestReexportIdentity.test_term_reexport_is_same_object` 以 `is` 钉 18 个名字同一；`term.strip_ansi/_scan_urls/_scan_login_urls/_normalize_url/describe_exit` 对照表全绿；既有 `test_term_touch_authurl/test_term_exit_reason` 全绿。
- **T31-2 embed 纯函数抽取 + 导入面不变**：`src/embed_rules.py` 建成；`src/embed_proxy.py:45-51` re-export；新测钉 19 个名字同一（`listen_host_for` 为包装，行为与打桩口径由 `TestListenHostWrapper` 钉）；CSS 压平/UA 判定/`_bust_css_urls`/`_is_compat_stylesheet` 对照表、`_host_is_wide/_start_binds_wide/listen_host_for` 判定表全绿；既有 `test_embed_css_layers/test_embed_keys_bridge/test_embed_authority_rewrite/test_embed_proxy_basic_gate/test_profiles_ui_sso` 全绿。
- **T31-3 auth_url 旁路不删 + grep 留证**：代码未删（`LINK_BYPASS_ENABLED` 仍在 `src/term.py:135`，守卫在现 `:1325`）；全仓 grep 证据见 NOTES；新测断言全 `src/` 无 `LINK_BYPASS_ENABLED = True`。

## AUDIT

**反证 1（listen_host_for 不能纯 re-export 代替包装）**：既有 `tests/test_embed_keys_bridge.py:315-331,394-401` 在 `setUp` 给 `embed_proxy._upstream_binds_wide/_upstream_lan_reachable` 赋值打桩再调 `embed_proxy.listen_host_for`，并断言探测调用次数。若判定体只看 `embed_rules` 全局，打桩失效、`test_loopback_declared_but_alive_on_lan_binds_wide` 等必红。故留包装传参——实测该组用例全绿（160 passed 批次含之）。
**反证 2（LINK_BYPASS_ENABLED 不能搬进 term_rules）**：`tests/test_term_touch_authurl.py:382-402`（test_g3）按源码文本要求 `src/term.py` 含 `^LINK_BYPASS_ENABLED = ` 且其上方连续注释含「改成 True/重启/v0.13.89」；搬走即红。故常量与注释块留 `term.py`，仅其后纯函数块外移。

**简化**：只做第一步纯函数抽取，不迁 `Session/_scan_auth_urls/EmbedProxy/_handle/_document/_stylesheet` 等有状态部分；不顺手改 `_is_document/_dechunk/_inject` 等相邻纯函数（除 `_is_upgrade` 作为 `_is_compat_stylesheet` 的必要依赖一并迁移并 re-export）；`listen_host_for_browser` 留在 `embed_proxy` 使其经包装路径走探测。

**风险 1**：直接调 `embed_rules.listen_host_for` 时，以 `embed_proxy._upstream_*` 赋值打桩不生效，必须经 `embed_proxy.listen_host_for` 包装或显式传 `binds_wide_probe/lan_reachable_probe`。新测已钉两条路径一致，但后续新代码若绕过包装打桩会踩。
**风险 2**：源码文本钉（test_g3/test_d1 等读 `term.py` 文本）仍指向 `term.py`；今后若把 `_scan_auth_urls` 或开关注释再迁子模块，必须同步改这些既有测试的读取路径，否则假红。
**风险 3**：`_is_upgrade` 迁移超出工单给定的 623-730 字面范围，属依赖闭包必需；其原定义已删、单源在 `embed_rules.py:146-147`，`embed_proxy` 经 re-export 使用，同一性新测已钉（`embed_proxy._is_upgrade is embed_rules._is_upgrade`）。

**验证**：见 VERIFY（新测 23、相邻批次 160、term/embed 全集 394、端点 245、AST 逐字对照）。
**来源**：调用点对照表（NOTES）、`grep LINK_BYPASS` 全仓输出（NOTES）、各既有测试文件（见上）。

## CHANGED

- `src/term_rules.py`（新建，299 行）：URL 扫描常量/纯函数 + `describe_exit`。
- `src/term.py`（1787→1522 行）：删原 136-411 块，换 11 行 re-export + 说明注释；其余不动。
- `src/embed_rules.py`（新建，311 行）：CSS 压平纯函数 + listen_host 判定与无状态探测叶子。
- `src/embed_proxy.py`（1647→1410 行）：顶部 re-export（`44-51`）；删 CSS 块换 2 行指针注释；删原 `_is_upgrade` 定义（依赖闭包进 embed_rules）；listen 块换 `listen_host_for` 包装 + 原样 `listen_host_for_browser`。
- `tests/test_term_embed_split_l0.py`（新建，23 测）：同一性、对照表、打桩口径、245 计数、LINK_BYPASS 无置 True。
- `work/wave6/T-31-report.md`（本报告）。

## NOTES

### grep 留证：LINK_BYPASS 全仓（`grep -rn LINK_BYPASS .` 排除 `.git/venv/node_modules/data`）

赋值点仅一处生产代码：

```
src/term.py:135:LINK_BYPASS_ENABLED = False
src/term.py:1325:        if not LINK_BYPASS_ENABLED:        # 唯一消费守卫（_scan_auth_urls 内）
```

其余命中均为文档/测试：`CHANGELOG.md:8267,11035`、`docs/AGENTHUB-MULTIAGENT-COLLAB-OPTIMIZATION-TASKS-20261211.md:283`、`tests/test_term_touch_authurl.py:359,374,390`（断言默认 False / 守卫位置）、`tests/test_term_scroll_sensitivity.py:174`（版本钉关键词），及本单新增 `src/term_rules.py:5`（说明文字）与新测的无置 True 断言。
置 True/setattr/env 三路定向 grep **零命中**：

```
grep -rn "LINK_BYPASS_ENABLED.*True|setattr.*LINK_BYPASS|environ.*LINK_BYPASS|getenv.*LINK_BYPASS" .
(none)
```

结论：无在用 LINK_BYPASS 调用方，通道默认关且无运行时开启点；但 `_scan_auth_urls` 仍被泵调用（关时首行早退）、E/F/G 组闸门钉其结构，故按工单**不删**，删除另立工单（含闸门口径迁移）。

### 调用点对照表（函数 → 既有调用点，行号为抽取后）

term（`src/term_rules.py` 定义 → 调用点）：
| 函数 | 调用点 |
|---|---|
| `strip_ansi` (`term_rules.py:75`) | `src/term.py:1328`（泵内 `_scan_auth_urls`）；`tests/test_term_touch_authurl.py:82,88-89` |
| `_normalize_url` (`term_rules.py:84`) | `term_rules.py:216,237,252,256`（三扫描函数内）；`tests/test_term_touch_authurl.py:102-112,121,126` |
| `_url_lines` (`term_rules.py:126`) | `term_rules.py:212,233,251`；`tests/test_term_touch_authurl.py` 间接经 `_scan_*` |
| `_join_wrapped_urls` (`term_rules.py:140`) | `term_rules.py:213,255`；`tests/test_term_touch_authurl.py:261-262` |
| `url_has_auth_cue` (`term_rules.py:165`) | `tests/test_term_touch_authurl.py:203-205`（诊断/测试面，docstring 明示） |
| `auth_cue_for` (`term_rules.py:177`) | `term_rules.py:219`；新测直查 |
| `_scan_login_urls` (`term_rules.py:201`) | `src/term.py:1335`（`_scan_auth_urls` 登录路）；`tests/test_term_touch_authurl.py:172,180,187,217,232,251,285` |
| `_scan_page_urls` (`term_rules.py:225`) | `src/term.py:1342`（页面路）；`tests/test_term_touch_authurl.py:186,191-192` |
| `_scan_urls` (`term_rules.py:243`) | `tests/test_term_touch_authurl.py:95,121,126`（诊断/单测面，docstring 明示） |
| `describe_exit` (`term_rules.py:271`) | `src/term.py:371`（`to_dict`）、`:1221`、`:1428`（pump 收尾）；`tests/test_term_exit_reason.py:45-117` |

embed（`src/embed_rules.py` 定义 → 调用点）：

| 函数 | 调用点 |
|---|---|
| `_needs_layer_flatten` (`embed_rules.py:49`) | `src/embed_proxy.py:846`（`_document`）；`tests/test_embed_css_layers.py:66-72` |
| `_bust_css_urls` (`embed_rules.py:60`) | `src/embed_proxy.py:847`；`tests/test_embed_css_layers.py:77` |
| `_css_skip_string/_css_skip_comment/_css_match_brace` (`embed_rules.py:65,79,84`) | `embed_rules.py:89,93,117,123,134`（压平/配对内）；新测直查 |
| `_flatten_layers` (`embed_rules.py:105`) | `src/embed_proxy.py:954`（`_stylesheet`）；`tests/test_embed_css_layers.py:36-61` |
| `_is_upgrade` (`embed_rules.py:146`) | `src/embed_proxy.py:550`（`_is_document`）、`:1279,1288`；`embed_rules.py:152` |
| `_is_compat_stylesheet` (`embed_rules.py:150`) | `src/embed_proxy.py:1112`（`_handle` 路由）；`tests/test_embed_css_layers.py:83-85` |
| `_lan_ip` (`embed_rules.py:161`) | `src/api_agents.py:290`（经 `embed_proxy._lan_ip`）；`embed_rules.py:299` 内 |
| `_host_is_wide` (`embed_rules.py:209`) | `embed_rules.py:193,204`（`_start_binds_wide` 内）；新测直查 |
| `_start_binds_wide` (`embed_rules.py:181`) | `embed_rules.py:249`（`listen_host_for` 内）；`tests/test_embed_keys_bridge.py:421-432` |
| `listen_host_for` (`embed_rules.py:221`) | `src/embed_proxy.py:1131`（包装）；间接 `src/main.py:1991` 经 `listen_host_for_browser` |
| `_listen_addrs` (`embed_rules.py:264`) | `embed_rules.py:294`（`_upstream_binds_wide` 内） |
| `_upstream_binds_wide` (`embed_rules.py:288`) | `embed_rules.py:252-253` 默认探测；`src/embed_proxy.py:1133` 包装传参；`tests/test_embed_keys_bridge.py:317-325,397,413-415` |
| `_upstream_lan_reachable` (`embed_rules.py:297`) | `embed_rules.py:262` 默认探测；`src/embed_proxy.py:1134` 包装传参；`tests/test_embed_keys_bridge.py:316-324,331` |

### 其他 NOTES

- 行号漂移提示：本报告行号已按抽取后文件核对；集成复测时以 `grep -n` 为准。
- 未重建 `static/hub.js`，未触主 checkout；`git add` 仅显式路径（含 `-f` 加新文件/报告）。
