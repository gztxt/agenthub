# 备份 / 还原 / 影子环境 Runbook（T0-03）

> 依据：2026-12-20 实测。脚本：`scripts/backup_verify.py`、`scripts/shadow_start.sh`。
> 规则：不改生产 data/ 原位文件，不在 term_sessions>0 时停生产；影子实例仅绑 127.0.0.1。

## 1. 备份（SQLite 一致性快照，正确含 WAL）

```bash
cd /fs/1000/ftp/技术文档/agenthub
python3 scripts/backup_verify.py backup --src data --dest work/backups/$(date +%Y%m%d-%H%M%S)
# 只备小库：
python3 scripts/backup_verify.py backup --src data --dest work/backups/xxx --dbs agents.db
```

- 机制：`sqlite3.Connection.backup()` 在线拷贝，自动处理 `-wal` 未落盘页；备份后 `PRAGMA integrity_check` 必须为 `ok`，否则非零退出。
- 默认库：`agents.db`（任务/会话/记忆主库，实测 993M）、`catalog.db`（2.7G）。`data/tasks.db` 为 0 字节陈旧文件，不在默认列表。
- 产出目录含 `BACKUP-INFO.txt`（时间/源/库名）。

## 2. 校验

```bash
python3 scripts/backup_verify.py verify --src work/backups/<ts> --dbs agents.db,catalog.db
# 实测样例：OK data/agents.db (ok)
```

## 3. 还原

```bash
# 先停服务（只走 hub-restart.sh 或精确 PID；确认 term_sessions==0）
python3 scripts/backup_verify.py restore --src work/backups/<ts> --dest data --dbs agents.db
```

- 还原前自动把现有目标文件另存为 `<name>.bak-<时间戳>-restore`。
- 还原会用 SQLite 连接写入目标，不直接覆盖 WAL；还原后重启服务并查 `curl -s localhost:3102/health` 的 `db_ok=true`。

## 4. 影子环境（隔离验证）

```bash
bash scripts/shadow_start.sh 3290
curl -s http://127.0.0.1:3290/health
# 停止（精确 PID）：
kill $(cat work/shadow-data/shadow.pid)
```

- 目录隔离：`DATA_DIR=work/shadow-data`、`LOG_DIR=work/shadow-data/logs`、`AGENTHUB_NATIVE_DB=work/shadow-data/agents.db`、`HOST=127.0.0.1`、默认端口 3290（实测 3200-3212 常被其它实例占用，避开 3102/3199）。启动用 `env -i` 清空继承环境，凭据仍由 .env 加载。
- 首次启动若 `work/shadow-data/agents.db` 不存在，会用 backup 脚本从 `data/agents.db` 复制一致快照；不复制 `catalog.db`，影子库会自行初始化空目录。
- 禁止 `pkill -f` / `killall`；脚本不写 crontab。
