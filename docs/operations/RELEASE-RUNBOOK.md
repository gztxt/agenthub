# 发布 / 升级 / 回滚 / 备份恢复演练 Runbook（T7-05）

> 依据：2026-12-21 实测（B0–B6 收口后）。相关脚本：`scripts/backup_verify.py`、`scripts/hub-restart.sh`、
> `scripts/post-restart-verify.sh`、`scripts/quality_gate.sh`、`scripts/shadow_start.sh`、`scripts/l2_shadow_smoke.sh`。
> 配套：`docs/operations/RESTORE-RUNBOOK.md`（备份/校验/还原/影子环境细则）、`docs/quality/CI-GATES.md`（闸门矩阵）。
> 铁律：不 commit/push 不擅自推；不 `pkill -f`/`killall`；`term_sessions > 0` 时不得重启（需用户明确授权）。

## 1. 安装（首次部署）

```bash
cd /fs/1000/ftp/技术文档/agenthub
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt            # 必须全部 == 精确版本（scripts/check_deps_lock.py 把关）
node -v                                    # 前端 lint/构建需要 node（CI 用 actions/setup-node@v4）
python scripts/quality_gate.sh --fast      # 依赖锁定 + 前端 lint + 安全扫描
bash scripts/run_tests.sh hermetic         # L0 零跳过基线
```

- 数据库首次启动由 `db.init_db(data/agents.db)` 自动建表（含 `unified_events`）；`data/tasks.db` 为 0 字节遗留文件，不启用。
- 进程：systemd --user 单元 `agenthub.service`；启停**只走** `bash scripts/hub-restart.sh --reason "..."`（活会话守卫 + 去抖 + 审计）。
- 安装后健康检查：`curl -s http://127.0.0.1:3102/health`、`curl -s http://127.0.0.1:3102/api/alerts`、`curl -s http://127.0.0.1:3102/api/contract`。

## 2. 升级（每次发布）

1. **读发布说明**：`CHANGELOG.md` 顶部条目（`## vX.Y.Z — 一句话`：根因 / 修法 / 验证 / 回滚）；
   改版本号时同步 `src/main.py::VERSION`（`tests/test_changelog_drift.py` 拦漂移）。
2. **备份**（先于任何改动）：
   ```bash
   python3 scripts/backup_verify.py backup --src data --dest work/backups/$(date +%Y%m%d-%H%M%S)
   python3 scripts/backup_verify.py verify --src work/backups/<ts> --dbs agents.db,catalog.db
   ```
   成功会写 `data/backup_state.json`（`status=ok`），失败写 `status=failed` —— `/api/alerts` 的 `backup_failed` 规则读取它。
3. **落改动 + 跑闸门**：
   ```bash
   bash scripts/quality_gate.sh               # 静态三项 + L0 hermetic 零跳过
   bash scripts/run_tests.sh host             # L1（本机真实安装面；显式 SKIP 允许）
   bash scripts/l2_shadow_smoke.sh 3290       # 可选：影子实例只读冒烟（隔离 DATA_DIR/PORT，按 shadow.pid 精确停）
   ```
4. **重启**（需用户授权；`term_sessions=0` 才可直接重启）：
   ```bash
   bash scripts/hub-restart.sh --check
   bash scripts/hub-restart.sh --reason "vX.Y.Z：改了什么"
   ```
5. **重启后核验**：
   ```bash
   bash scripts/post-restart-verify.sh work/post-restart-$(date +%Y%m%d).log
   curl -s http://127.0.0.1:3102/health
   ```
   判据：`code_stale=false`、`needs_restart=false`、`code_fp_boot == code_fp_worktree`；
   `running_matches_head=true` 仅在运行指纹等于 git HEAD（已提交内容）时成立——未提交的工作区改动会让它为 `false`，以 `code_stale/needs_restart` 为准。

## 3. 迁移（DB schema 变更）

- 迁移是**幂等自动**的：启动时 `db.init_db()` 执行 `SCHEMA`（`CREATE TABLE IF NOT EXISTS`）并
  `_add_column_if_missing` 逐列 ALTER；`tasks.ensure_schema()` / `cost_backfill.ensure_schema(db)` 用
  `db.add_missing_columns` 在锁内补列。重复执行安全（第二次返回空新增）。
- 回填诚实原则：`memories.memory_id='mem-<id>'`（主键派生）、`command_receipts.state='dispatched'`（旧语义）、
  旧行 `asset_audit.trace_id` / `telemetry_events.trace_id` 保持 `NULL`、`users.pw_hash=''`、`user_credentials.scopes/expires_at=NULL`、`custom_agents.kind='service'`。
- 验证：`tests/test_db_migration_l0.py` 用旧 schema 库真实执行 `init_db → ensure_schema → 断言列/旧行/幂等/触发器`。
- 迁移前必须已有第 2 步备份；新增表/列向后兼容（旧代码忽略新列），回滚以还原备份为准。

## 4. 回滚

| 对象 | 做法 |
|---|---|
| 单文件改动 | 同目录 `.bak-<ts>-<tag>` 备份逐文件还原（`cp <f>.bak-... <f>`），重启并核验 `/health` |
| 已提交代码 | `git revert <sha>` 或回到上一个 tag；未推送则 `git reset`/checkout 到回滚点 |
| 数据库 | 停服务（`term_sessions==0`）→ `python3 scripts/backup_verify.py restore --src work/backups/<ts> --dest data --dbs agents.db` → `bash scripts/hub-restart.sh --reason "rollback"` → `curl /health` 看 `db_ok=true` |
| 新增文件 | 新建模块/测试可直接删除（如 `src/alerts.py`、`tests/test_alerts_l0.py`），其引用文件按备份还原 |

回滚后用 `bash scripts/post-restart-verify.sh` 复核。

## 5. SQLite 恢复

细则见 `docs/operations/RESTORE-RUNBOOK.md` §1–§3：

1. `backup`：`sqlite3.Connection.backup()` 在线一致性快照（含 WAL），备份后 `PRAGMA integrity_check` 必须 `ok`，否则非零退出；
2. `verify`：`python3 scripts/backup_verify.py verify --src work/backups/<ts> --dbs agents.db,catalog.db`；
3. `restore`：`python3 scripts/backup_verify.py restore --src work/backups/<ts> --dest data --dbs agents.db`
   —— 还原前自动把目标另存 `<name>.bak-<ts>-restore`，经 SQLite 连接写入（不直接覆盖 WAL 残留）；
4. 恢复后：重启服务 → `/health` 的 `db_ok=true` → `/api/alerts` 无 `db_locked` / 无 `backup_failed`。

## 6. 发布说明（CHANGELOG）

- 格式：`## vX.Y.Z — 一句话结论（日期）` + 根因 / 改了什么 / 验证（实测命令与数字）/ 回滚点；
- 版本单一真相源：`src/main.py::VERSION`，`/health.version` 与 `/api/meta.version` 同源；
  `tests/test_changelog_drift.py` 拦「CHANGELOG 顶部版本 ≠ VERSION」；
- 每个任务收尾按任务书 §4 五段式：变更清单（含备份名）/ 验证 / 失败与风险 / 文档 / 回滚。

## 7. 健康检查清单

- `GET /health`：`status`、`version`、`db_ok`、`term_sessions`、`running_matches_head`、`code_stale`、
  `needs_restart`、`code_fp_boot/code_fp_worktree/code_fp_head`、`memory_backend`、`authz`、`model_gate`、`magpie_gateway`。
- `GET /api/alerts`（T6-05）：9 条规则，每条恒返回 `triggered/reason/details` ——
  无进展任务、agent 反复失败、记忆后端不可用、DB 锁、积压、authz 异常、预算超支、备份失败、运行版本≠git HEAD。
- `GET /api/contract`（T7-02）：契约版本/自动文档地址/错误格式/分页/鉴权方式。
- `GET /api/events/timeline?trace_id=`（T6-02）、`GET /api/costs/summary`（T6-03）、`GET /api/quality/metrics`（T6-04）。
- 影子环境：`bash scripts/l2_shadow_smoke.sh 3290`（隔离实例只读冒烟，不碰生产）。

## 8. 备份恢复演练（建议每季度 / 每次大版本前一次）

自动化：`tests/test_release_drill_l0.py` 在**临时目录**每次 L0 全量自动演练（不碰生产 `data/`）：

1. 造 `agents.db` / `catalog.db` 样例库 → `backup_verify.py backup` → 断言 `BACKUP-INFO.txt` 与 `backup_state.json(status=ok)`；
2. `verify` → 输出 `OK <db> (ok)`，退出码 0；
3. 篡改目标库（删行 / 写垃圾字节）→ `restore` → 生成 `<name>.bak-<ts>-restore` 回滚点、目标库行数恢复、`integrity_check=ok`；
4. 损坏的备份 `verify` 必须非零退出（演练闸门不是空转）。

人工演练记录模板（追加到 `work/drills/release-drill-<date>.log`）：

```
date=2026-12-21  operator=<name>  src=data  backup=work/backups/<ts>
backup_rc=0  verify_rc=0  restore_rc=0  integrity=ok  rows_before=NNN  rows_after=NNN
post_restart_verify=PASS  alerts_active=[]  /health.code_stale=false
```

常用命令：

```bash
python3 scripts/backup_verify.py backup --src data --dest work/drills/<ts> --dbs agents.db
python3 scripts/backup_verify.py verify --src work/drills/<ts> --dbs agents.db
# 演练还原到临时目录（不碰生产 data/）：
python3 scripts/backup_verify.py restore --src work/drills/<ts> --dest work/drills/restored-<ts> --dbs agents.db
```

## 9. 关联文档

- `docs/operations/RESTORE-RUNBOOK.md`、`docs/operations/ACCEPTANCE.md`
- `docs/quality/CI-GATES.md`、`docs/quality/FAULT-MATRIX.md`、`docs/quality/BASELINE.md`
- `docs/architecture/LAYERS.md`（T7-01）、`docs/architecture/API-CONTRACT.md`（T7-02）
- 任务书：`docs/AGENTHUB-NEXT-ITERATION-TASKS-20261220.md`
