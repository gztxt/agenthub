#!/bin/bash
# ============================================================
#  backup-memory-stores.sh — 记忆存储的"崩溃一致"备份（2026-09-19 新增）
#
#  为什么需要它：本机 2026-09-19 记忆/知识库审计发现，被定为主记忆的
#  TencentDB Agent Memory(/vol1/tdai-data) 与 claude-mem(~/.claude-mem)
#  **不在任何备份链内**（backup-all-to-nas / snapshot / git bundle /
#  sync-techdocs-to-vol2 四条链的源都不含它们），只活在 /vol1 单盘；
#  且这些库都是带 WAL 的**活 sqlite**，直接 cp 会得到不可用的半截副本。
#
#  本脚本做什么：
#    1) sqlite 用 `.backup`（在线一致快照，只读源，不 checkpoint/VACUUM 源）
#    2) 文本/目录用 rsync 增量
#    3) 落到 技术文档/.mnt-jishu/全量备份/记忆库快照/<store>/<时间戳>/ + latest 软链
#       （在 技术文档 树内 ⇒ 自动被每日 sync-techdocs-to-vol2.sh 带到 /vol2 异盘）
#    4) 副本跑 PRAGMA integrity_check 并把结果写日志（不 ok 即 FAIL 退出码非 0）
#    5) 每个 store 保留最近 KEEP 份，超出的整目录删除
#    6) 磁盘余量低于 MIN_FREE_GB 直接拒绝运行
#    7) 备份区与**源树**内的孤儿侧车（`-shm`/`-wal`/`-journal` 而主库已不在）
#      一并清掉；`--sweep-only` 可单独跑，`DRY_RUN=1` 只报不删；
#      迁移期在源树根放 `.sweep-paused` 可整轮跳过（见 0c-0 段）
#
#  只读访问所有生产库；不重启/不停止 tdai-memory-core 容器与 claude-mem.service。
#  定时任务：建议 `20 21 * * *`（错开 21:23 git bundle 与 21:37 全量镜像）。
# ============================================================
set -uo pipefail

DEST_ROOT="${AGENTHUB_WORKSPACE:-/fs/1000/ftp/技术文档}/.mnt-jishu/全量备份/记忆库快照"
# LOG 允许被环境变量覆盖：夹具要把日志写进自己的目录，别污染 cron 日志
LOG=${LOG:-${AGENTHUB_WORKSPACE:-/fs/1000/ftp/技术文档}/logs/cron/backup-memory-stores.log}
# 保留份数(2026-11-10 用户裁定：备份/快照一律留最新 2 份；原 7)
KEEP=${KEEP:-2}
MIN_FREE_GB=${MIN_FREE_GB:-5}
H=${HOME}

mkdir -p "$DEST_ROOT" "$(dirname "$LOG")"
log(){ echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }
fail=0

# ---------- 0a. 轮转清理（必须早于闸门）----------
# 2026-10-17 修正：原实现把清理放在每个 store 快照**之后**（第 116~119 行），
# 于是闸门一旦拒绝就一份旧快照也回收不了 —— 各库会卡在 KEEP+1 份并永久触发拒绝，
# 变成「越积越多 → 越触发拒绝」的自我强化死锁。
# 现在先按 KEEP 轮转回收，再判闸门；回收本身不需要额外空间（是删除）。
store_keep(){  # 2026-12-14：按库覆盖保留份数（agent-hub 每日全量 2.5G，降为 1 份）
  case "$1" in
    agent-hub) echo "${KEEP_AGENT_HUB:-1}" ;;
    *) echo "$KEEP" ;;
  esac
}
prune_old(){
  local name=$1
  [ -d "$DEST_ROOT/$name" ] || return 0
  local keep; keep=$(store_keep "$name")
  local olds=()
  mapfile -t olds < <(ls -1 "$DEST_ROOT/$name" 2>/dev/null | grep -E '^[0-9]{8}_[0-9]{6}$' | sort | head -n -"$keep")
  for o in "${olds[@]:-}"; do
    [ -n "$o" ] || continue
    rm -rf "$DEST_ROOT/$name/$o" && log "    🗑 轮转回收旧份 $name/$o"
  done
}
for _s in tdai claude-mem agent-hub workbuddy; do prune_old "$_s"; done

# ---------- 0c. 孤儿侧车清理（2026-10-20）----------
# 现象：备份区里散落 `<db>-shm` / `<db>-wal` / `<db>-journal`，而主库早被轮转或
# 源端删除 ⇒ 侧车成了没有归属的碎片。它们不会被 rsync 增量带走（源端也没了），
# 只会一直占位；更坏的是 restore 时如果只拷主库、侧车留在原地，下次打开会被
# 误当成"未提交事务"重放。
#
# 判据只有一条：**同名主库不存在 ⇒ 该侧车是孤儿**。主库还在的一律不动
# （活动库的 shm/wal 是事务日志，删了会丢数据）。
# 覆盖**备份区整个「全量备份」树 + 源树**：备份区实测孤儿出现在
# `记忆知识库/agent-hub-data/`（rsync 镜像区）而不是快照区；源树实测孤儿出现在
# `work/`（临时只读副本删掉主库后留下的侧车），rsync 只搬现存文件、不会替它清场。
# `--sweep-only` 只跑这一段并退出：既便于人工巡检，也让本规则可被夹具验证
# （否则必须等整轮备份跑完才能测）。
BACKUP_ROOT=${BACKUP_ROOT:-${AGENTHUB_WORKSPACE:-/fs/1000/ftp/技术文档}/.mnt-jishu/全量备份}
# 2026-10-20：源树也扫。孤儿不只生在备份区——`work/` 里 ccr 只读副本删掉主库后
# 留下 `*-shm`/`*-wal`，没有任何链会带走它们（rsync 镜像只搬源端现存文件）。
# 判据不变（同名主库不存在），所以对活动库零影响；源树一轮实测 2.2s / 262 个侧车。
SRC_ROOT=${SRC_ROOT:-${AGENTHUB_WORKSPACE:-/fs/1000/ftp/技术文档}}
# ---------- 0c-0. 迁移保护：暂停清扫 ----------
# 迁移/搬库时主库会被短暂移走，侧车留在原地 —— 那恰好就是「同名主库不存在」的形态，
# 清扫会把它们当孤儿删掉。放一个标记文件即整轮跳过：
#   echo "2026-10-21 06:00" > 技术文档/.sweep-paused   # 带到期时间，过后自动恢复
#   echo "迁移中"            > 技术文档/.sweep-paused   # 无到期时间：一直暂停（每轮告警）
# `SWEEP_PAUSE_ONCE=1` 只跳过一次，适合临时手工跑。
# 标记文件刻意**不**进 .gitignore（已用 `!.sweep-paused` 显式放行）：它会以未跟踪
# 状态出现在 `git status` 里，忘了删天天看见，不至于被静默留成永久空转
# （本仓反复吃过「开关忘了关、日志全是绿的」的亏）。
SWEEP_PAUSE=${SWEEP_PAUSE:-$SRC_ROOT/.sweep-paused}
# 返回 0 = 本轮暂停（调用方应立即跳过）
sweep_paused(){
  [ "${SWEEP_PAUSE_ONCE:-0}" = "1" ] && {
    log "    ⏸ SWEEP_PAUSE_ONCE=1，本轮跳过孤儿侧车清理"; return 0; }
  [ -e "$SWEEP_PAUSE" ] || return 1
  # 只认第一条非空、非 `#` 开头的行，方便在文件里写给人看的注释
  local exp until_s now_s
  exp=$(awk 'NF && $0 !~ /^[[:space:]]*#/ {print; exit}' "$SWEEP_PAUSE" 2>/dev/null | sed 's/[[:space:]]*$//')
  if [ -z "$exp" ]; then
    log "    ⏸ 暂停清扫：$SWEEP_PAUSE（未写到期时间，按无限期处理）——迁移完成后请删除它"
    return 0
  fi
  case "$exp" in
    [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) exp="@$exp" ;;
  esac
  if ! until_s=$(date -d "$exp" +%s 2>/dev/null); then
    log "    ⏸ 暂停清扫：$SWEEP_PAUSE（到期时间无法解析：'$exp'）——按暂停处理"
    return 0
  fi
  now_s=$(date +%s)
  if [ "$now_s" -lt "$until_s" ]; then
    log "    ⏸ 暂停清扫至 $(date -d "@$until_s" '+%F %H:%M')（剩余 $(( (until_s - now_s) / 60 )) 分钟）：$SWEEP_PAUSE"
    return 0
  fi
  log "    ⚠ 暂停已过期（$exp），本轮恢复清扫；确认迁移完成后删除 $SWEEP_PAUSE"
  return 1
}
sweep_orphan_sidecars(){
  sweep_paused && return 0
  local n=0 k f base root
  local roots=("$@") prune=()
  [ ${#roots[@]} -gt 0 ] || roots=("$BACKUP_ROOT")
  for root in "${roots[@]}"; do
    if [ ! -d "$root" ]; then log "    ⚠ 目录不存在，跳过孤儿侧车清理：$root"; continue; fi
    # 源树里嵌着备份区：备份区那一轮单独扫，这里 prune 掉，避免同一文件记两次
    # （删第二次会 rm 失败，日志里出现假异常）。`.git` 两轮都剪掉，没必要进对象库。
    if [ "$root" = "$BACKUP_ROOT" ]; then
      prune=(-name .git -prune -o)
    else
      prune=(\( -path "$BACKUP_ROOT" -o -name .git \) -prune -o)
    fi
    k=0
    while IFS= read -r -d '' f; do
      case "$f" in
        *-shm|*-wal)  base="${f%-shm}"; base="${base%-wal}" ;;
        *-journal)    base="${f%-journal}" ;;
        *)            continue ;;
      esac
      # 只认数据库侧车：源树和备份区都有别的 `-shm` 结尾文件（文档/夹具），
      # 一律按「主库不存在」删掉会误伤。sqlite 库名必然带 .db / .sqlite。
      case "$base" in
        *.db|*.sqlite|*.db.bak-*|*.sqlite.bak-*) ;;
        *) continue ;;
      esac
      [ -e "$base" ] && continue
      if [ "${DRY_RUN:-0}" = "1" ]; then
        log "    [dry-run] 孤儿侧车 $f"
      else
        rm -f -- "$f" && log "    🗑 孤儿侧车 $f（主库 $base 不存在）"
      fi
      n=$((n + 1)); k=$((k + 1))
    done < <(find "$root" "${prune[@]}" -type f \
               \( -name '*-shm' -o -name '*-wal' -o -name '*-journal' \) -print0 2>/dev/null)
    log "    $root → 命中 $k 个"
  done
  local note=""
  [ "${DRY_RUN:-0}" = "1" ] && note="（DRY_RUN=1，未删）"
  log "    孤儿侧车清理合计：命中 $n 个$note"
  return 0
}

if [ "${1:-}" = "--sweep-only" ]; then
  sweep_orphan_sidecars "$BACKUP_ROOT" "$SRC_ROOT"
  exit 0
fi

sweep_orphan_sidecars "$BACKUP_ROOT" "$SRC_ROOT"

# ---------- 0b. 磁盘余量闸门 ----------
# 2026-10-17 修正：原实现探测 dirname×3 得到 ${AGENTHUB_WORKSPACE:-/fs/1000/ftp/技术文档}，
# 那**恰好**是 DEST_ROOT 所在挂载点（trimafs），但依赖「向上三层正好落在挂载点」这个巧合；
# 路径一变就会探测到别的盘。改为直接探测 DEST_ROOT —— 它就是写入目标本身，
# 「还有多少空间」只该问写入目标所在盘。
AVAIL_GB=$(df -BG --output=avail "$DEST_ROOT" 2>/dev/null | tail -1 | tr -dc '0-9')
if [ -z "${AVAIL_GB:-}" ]; then
  AVAIL_GB=$(df -BG --output=avail "$(dirname "$(dirname "$(dirname "$DEST_ROOT")")")" 2>/dev/null | tail -1 | tr -dc '0-9')
fi
if [ -z "${AVAIL_GB:-}" ]; then AVAIL_GB=999; log "  ⚠️ 余量探测失败，跳过闸门"; fi
if [ "$AVAIL_GB" -lt "$MIN_FREE_GB" ]; then
  log "❌ 磁盘余量 ${AVAIL_GB}G < ${MIN_FREE_GB}G（探测点 $(df -h "$DEST_ROOT" 2>/dev/null | tail -1 | awk '{print $1}')），拒绝备份"
  log "   已先按 KEEP=${KEEP} 轮转回收；下一轮 cron 会自动重试"
  exit 1
fi
log "===== 记忆库快照开始（余量 ${AVAIL_GB}G，每库保留 ${KEEP} 份；agent-hub 保留 $(store_keep agent-hub) 份） ====="

# ---------- 1. 单库一致性快照 ----------
py_snapshot(){   # $1=源 $2=目标（sqlite3 CLI 不可用时的兼容兜底）
  python3 - "$1" "$2" <<'PY'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect("file:%s?mode=ro" % src, uri=True)
d = sqlite3.connect(dst)
with d:
    s.backup(d)
d.close(); s.close()
PY
}

snap_db(){   # $1=源db $2=目标目录
  local src="$1" fin="${2}/$(basename "$1")" tmp
  [ -f "$src" ] || { log "    ⚠️ 库不存在，跳过: $src"; return 0; }
  tmp="$fin.part"
  # VACUUM INTO 要求目标**不存在**，已存在会报 "output file already exists"
  rm -f "$tmp" "$tmp-journal"
  # 2026-10-17 修正：原实现用 `.backup`，它在**源库被持续写入**时会反复重启。
  # 实测：agents.db 源 482M / WAL 193M，.backup 跑 15 分钟仍卡在 194M，进程 12 秒写 55MB、
  # 累计写放大 18 倍 ⇒ restart 活锁，不是「慢」；同一库改 VACUUM INTO 仅 25 秒完成。
  # VACUUM INTO 在**单个只读事务内**取一致切面，不重启，故不受在线写入影响。
  # 代价：源库需 sqlite >=3.27（本机 3.40.1 ✅）；产出为压实库（482M→372M），体积更小。
  # 只读源库，实测源 size/mtime 不因它而变。
  if sqlite3 "file:$src?mode=ro" "VACUUM INTO '$tmp';" 2>>"$LOG" && [ -s "$tmp" ]; then
    log "    · $(basename "$src") 经 VACUUM INTO 完成"
  elif py_snapshot "$src" "$tmp"; then
    log "    · $(basename "$src") 经 python3 backup() 完成（VACUUM INTO 不可用）"
  else
    log "    ❌ sqlite 快照失败: $src"; rm -f "$tmp"; fail=1; return 1
  fi
  # 2026-10-17 修正：`PRAGMA integrity_check` 对**空库返回 ok**（sqlite 会现场建 0 字节库），
  # 故原判据 `chk = ok` 恒真 —— 快照静默产出空库也会被判成功。必须补非空校验。
  local chk pages
  chk=$(sqlite3 "$tmp" 'PRAGMA integrity_check;' 2>&1 | head -1)
  pages=$(sqlite3 "$tmp" 'PRAGMA page_count;' 2>&1 | tr -dc '0-9')
  if [ "$chk" = "ok" ] && [ "${pages:-0}" -gt 0 ]; then
    mv -f "$tmp" "$fin"
    log "    ✅ $(basename "$src") ($(du -h "$fin" | cut -f1), ${pages}页) integrity_check=ok"
  else
    # 空库与损坏库不是一回事，失败理由要写出来
    log "    ❌ 副本校验未通过: $(basename "$src") → integrity=$chk pages=${pages:-0}"
    rm -f "$tmp"; fail=1
  fi
}

# ---------- 2. store 定义 ----------
# 格式: name|src_root|dir1,dir2,...(相对 src_root，rsync 文本层)|db1,db2,...(相对 src_root，sqlite 一致快照)
# 体积口径（军规：可重建大件不备）：不取 claude-mem/chroma(11M 向量层，可由 db 重建)、
# 不取 workbuddy/projects(26M 项目工作区，已另在 git 链)、不取 agent-hub/logs。
STORES=(
  "tdai|/vol1/tdai-data|conversations,records,profiles,metadata,scene_blocks|vectors.db"
  "claude-mem|$H/.claude-mem|backups|claude-mem.db"
  "agent-hub|${AGENTHUB_REPO:-$(cd "$(dirname "$0")/../.." && pwd)}/data|backups|hub.db,agents.db,memindex.db"  # 2026-12-14: catalog.db 移出（派生投影，可 100% 重建，见 docs/CATALOG-UNIFIED-DATA-PLAN-与 scripts/hub-catalog-scan.sh）；原 2026-11-05 P2档A 纳入
  "workbuddy|$H/.workbuddy|sessions,memory|workbuddy.db"
)

for spec in "${STORES[@]}"; do
  IFS='|' read -r name root dirs dbs <<< "$spec"
  ts=$(date '+%Y%m%d_%H%M%S')
  out="$DEST_ROOT/$name/$ts"
  [ -d "$root" ] || { log "  ⚠️ $name: 源根不存在 $root，跳过"; continue; }
  mkdir -p "$out"
  log "  ── $name  ($root)"
  # 2a. 文本层
  IFS=',' read -ra D <<< "${dirs:-}"
  for d in "${D[@]}"; do
    [ -n "$d" ] || continue
    if [ -d "$root/$d" ]; then
      mkdir -p "$out/$d"
      rsync -a --quiet "$root/$d/" "$out/$d/" 2>>"$LOG" \
        && log "    ✅ dir $d ($(find "$out/$d" -type f | wc -l) 文件)" \
        || { log "    ❌ dir $d rsync 失败"; fail=1; }
    else
      log "    ⚠️ dir $d 源不存在"
    fi
  done
  # 2b. sqlite 层
  IFS=',' read -ra B <<< "${dbs:-}"
  for b in "${B[@]}"; do
    [ -n "$b" ] || continue
    snap_db "$root/$b" "$out"
  done
  # 2c. latest 软链 + 轮转（复用 0a 的 prune_old，保证只有一套轮转逻辑）
  ln -sfn "$ts" "$DEST_ROOT/$name/latest"
  prune_old "$name"
  log "     → $out ($(du -sh "$out" 2>/dev/null | cut -f1))；本库现有 $(ls -1d "$DEST_ROOT/$name"/2* 2>/dev/null | wc -l) 份"
done

# 凭据脱敏 + 二进制快照权限收口（PT-20260919-08：TDAI 会话记录里带真 key）
REDACT=${AGENTHUB_WORKSPACE:-/fs/1000/ftp/技术文档}/scripts/redact-backups.sh
if [ -f "$REDACT" ]; then
  RB="$(bash "$REDACT" "$DEST_ROOT" 2>&1)"; rrc=$?
  log "  脱敏 rc=$rrc → $(printf '%s' "$RB" | grep -E '引擎 rc|复扫残留|权限收口|二进制' | tr '\n' ' ' | cut -c1-220)"
else
  log "  ⚠️ 未找到 redact-backups.sh，快照未脱敏"
fi

if [ "$fail" -eq 0 ]; then
  log "===== 完成 OK，总大小 $(du -sh "$DEST_ROOT" | cut -f1) ====="
else
  log "===== 完成但存在失败项 (fail=1) ====="
fi
exit "$fail"
