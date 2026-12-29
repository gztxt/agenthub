# AgentHub 外部调度登记（2026-12-29 整合）

原则：调度定义与脚本本体全部入仓模板化；现行 cron/systemd 运行状态不切换，避免双跑。新机由 `scripts/install.sh --enable-timers` 渲染启用。

## systemd timers（模板在 deploy/systemd/）
| 名称 | 频率 | 用途 | 仓内副本 |
|---|---|---|---|
| agenthub-db-backup | 每日 | DB 备份+完整性探针 | scripts/db_backup.py |
| agenthub-memvitals | 10min | 记忆健康判据 | src/memvitals |
| agenthub-watchdog | 5min | 掉线看护自愈（原 cron） | scripts/watchdog.sh |
| agenthub-wip-snapshot | 5min | WIP 快照 | scripts/wip_snapshot.sh |
| agenthub-dataset-sync | 日04:40 | 数据集/经验同步 | scripts/dataset_pipeline.py |
| agenthub-memindex | 日05:10 | 记忆索引（现 disabled） | src/memindex |
| agenthub-dsh-compat | 周日03:30 | dsh 兼容（仓外项目，可选） | 外部 dsh-toolkit |

## systemd services
| 名称 | 用途 | 仓内副本 |
|---|---|---|
| agenthub | 主服务 :3102 | deploy/systemd/agenthub.service.template |
| agenthub-restart-sentinel | 重启审计哨兵 | scripts/agenthub_restart_sentinel.py |
| agenthub-tools.slice | 资源切片 | deploy/systemd/ |

## 入仓脚本
- `scripts/watchdog.sh`（原 ~/bin/agent-hub-watchdog.sh，AGENTHUB_REPO 可覆盖）
- `scripts/hub-dispatch`、`scripts/hublog`（原 ~/bin）
- `scripts/backup/backup-memory-stores.sh`（记忆库一致性快照，含 TDAI/claude-mem 外部段）
- `scripts/backup/backup-git-repos.sh`（git bundle 备份）

## 纯个人备份（只登记，不入仓）
backup-all-to-nas.sh、backup-to-aliyunpan.sh、sync-techdocs-to-vol2.sh、snapshot.sh、backup-security-app-db.sh、update-session-archive.sh——位于技术文档/scripts/，cron 21:00–22:30 串行，与 AgentHub 无直接耦合。

## 可选外部服务（不入仓本体）
magpie 网关 :3425、tm-agent/tm-hub（tokenmon 数据源）、tailcat 隧道——缺失时 hub 降级运行，见 .env.example 可选段。
