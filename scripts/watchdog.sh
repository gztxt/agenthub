#!/bin/bash
# agent-hub-watchdog.sh — 看护 gztxt 用户级核心服务（agenthub / pi-web / pi-web-relay）
# ⚠️ 文件名是旧名，**故意不改**（改它要连带写 crontab，军规禁写）—— 详见下方 2026-10-08 段。
# 背景：2026-09-22 12:50 user@1000.service 被外部 SIGKILL，挂在其下的 user 级服务
#       全部下线；Linger=yes 只保证开机拉起，被杀后不会自动重启 → 服务停了 2.5h。
# 本脚本由 gztxt crontab 每 5 分钟执行：
#   1) user@1000 死掉（inactive/failed）→ sudo systemctl reset-failed + start 救活
#   2) 逐个检查 user 服务与端口，掉线则重启（连续 3 次失败写告警日志，不再轰炸）
# 幂等：服务正常时只读检查，不做任何变更。
#
# 2026-10-08：看护对象 agent-hub → agenthub（随 unit 改名同步）。
# **这里的 svc 名就是 systemctl --user <svc> 的单元名**，不是显示别名 ——
# 漏改的症状极隐蔽：脚本仍跑、仍写日志，但 `svc_alive agent-hub` 恒 false
# ⇒ 每 5 分钟误判一次「掉线」并 `restart agent-hub`（旧单元名）⇒ 真服务无人看护，
# 而日志里全是「已恢复」（因为它重启的那个单元恰好还能起来）。
#
# ⚠️ **本文件名仍是旧名 `agent-hub-watchdog.sh`，这是刻意的，不是漏改。**
#   唯一活引用是 crontab 第 49 行，改名必须连带改 crontab，而工作区军规明写
#   「禁写 crontab」。实测该路径全机只有 1 处活引用（其余命中都是文档叙述），
#   改名收益（观感统一）远小于违反军规的代价 ⇒ 维持现状。
#   判据：脚本**内容**里的看护对象是 agenthub（已对），文件名不是判据。
#   若将来用户批准改 crontab，改名时须同批核对：① crontab 第 49 行路径；
#   ② 本文件第 2 行与下面第 10 行的自述；③ 文档/判例里的引用（叙述性，可不改）。

set -u
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
export XDG_RUNTIME_DIR=/run/user/1000
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus

LOG=${HOME}/.local/state/service-health/watchdog.log
STATE=${HOME}/.local/state/service-health/watchdog-fail
mkdir -p "$(dirname "$LOG")"
touch "$STATE"

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

bump() { # key -> 连续失败计数
  local key=$1 n
  n=$(( $(grep -s "^$key " "$STATE" | awk '{print $2}' || echo 0) + 1 ))
  grep -v "^$key " "$STATE" > "$STATE.tmp" 2>/dev/null || true
  echo "$key $n" >> "$STATE.tmp"
  mv "$STATE.tmp" "$STATE"
  echo "$n"
}

reset_key() {
  grep -v "^$1 " "$STATE" > "$STATE.tmp" 2>/dev/null || true
  mv "$STATE.tmp" "$STATE"
}

svc_alive() { systemctl --user is-active --quiet "$1" 2>/dev/null; }
port_up()   { ss -tln 2>/dev/null | grep -qE "[:.]$1[[:space:]]"; }

# ---------- 1. 救活 user@1000 ----------
u=$(systemctl is-active user@1000.service 2>/dev/null || true)
if [ "$u" != "active" ]; then
  log "user@1000 状态=${u:-unknown}，尝试 sudo systemctl reset-failed + start"
  sudo -n systemctl reset-failed user@1000.service 2>>"$LOG" || true
  sudo -n systemctl start user@1000.service 2>>"$LOG" || true
  sleep 8
  u=$(systemctl is-active user@1000.service 2>/dev/null || true)
  if [ "$u" = "active" ]; then log "user@1000 已救活"; else log "user@1000 救活失败（状态=${u:-unknown}）"; fi
fi

if systemctl --user is-active --quiet default.target 2>/dev/null || [ "$u" = "active" ]; then
  # ---------- 2. 逐服务看护 ----------
  # 格式: 服务名|描述|端口
  # 2026-10-28 用户令恢复 pi-web 看护（撤销 2026-10-24「不长驻」对 pi 的适用）：
  # 判据是「不依赖 agenthub 也能打开 IP:30141」。按需模式下 pi 每 15 分钟被下面
  # idle 段杀掉，唯一拉起入口是 hub 的 agent 卡片 ⇒ **hub 一挂＝pi 彻底不可用**
  # （用户 10-28 原话报告的故障形态）。看护由 crontab 触发，与 hub 进程无关，
  # 因此 hub 死掉时本段仍能把 pi 拉回来。agenthub 是管理面板，照旧看护。
  # 2026-11-19：两个模型网关纳入看护（用户报「网关停了无法自动拉起＝所有 agent 不可用」）。
  # magpie 用 3425 API 端口判活（3430 web UI 与它同进程，API 活即 web 活）；agent2api 用 3065。
  for spec in "agenthub|agenthub :3102|3102" \
              "pi-web|Pi Web :30141|30141" \
              "pi-web-relay|Pi LAN relay :8084|8084" \
              "magpie|magpie 网关 :3425|3425" \
              "agent2api|Agent2API 网关 :3065|3065"; do
    svc=${spec%%|*}; rest=${spec#*|}; desc=${rest%%|*}; port=${rest##*|}
    if svc_alive "$svc" && port_up "$port"; then
      reset_key "$svc"
      continue
    fi
    # 2026-10-28：svc 活着只是端口还没 LISTEN ⇒ 多半是冷启窗口（pi-web 实测约 15s），
    # cron 恰好落进来就 restart 会杀掉用户正在打开的页面。先给 8s 宽限再判。
    if svc_alive "$svc" && ! port_up "$port"; then
      sleep 8
      if port_up "$port"; then reset_key "$svc"; continue; fi
    fi
    n=$(bump "$svc")
    log "❌ $desc 掉线（svc=$(svc_alive "$svc" && echo up || echo down), port=$(port_up "$port" && echo up || echo down)）；第 $n 次，尝试重启"
    # 2026-10-25：~/.local/bin/systemctl 已装「活会话守卫」shim —— 有会话时拒绝
    # restart/stop agenthub。看护是**恢复路径**（只在 svc/port 已 down 时走到这里），
    # 必须签字放行，否则服务假死时 watchdog 也会被自己的守卫挡住。
    # 2026-11-19：网关 failed 是「撞 StartLimitBurst=5 后永久 failed」，restart 不自动清计数；
    # 先 reset-failed 才能真正拉起。对正常服务 reset-failed 是 no-op，安全。
    HUB_RESTART_FORCE=1 systemctl --user reset-failed "$svc" 2>>"$LOG" || true
    HUB_RESTART_FORCE=1 systemctl --user restart "$svc" 2>>"$LOG" || true
    sleep 10
    if svc_alive "$svc" && port_up "$port"; then
      log "✅ $desc 已恢复"
      reset_key "$svc"
    elif [ "$n" -ge 3 ] && [ $((n % 12)) -eq 0 ]; then
      log "🚨 告警：$desc 连续 $n 次重启失败，需人工介入"
    fi
  done
fi

# ---------- 3. 无会话即杀（2026-10-24 用户令：所有 agent 无会话即杀掉进程，codebuddy 例外） ----------
# 判据：agent 单元 active 且其服务端口零 ESTABLISHED 连接，连续 IDLE_ROUNDS 轮
#       （cron 每 5 分钟一轮 ⇒ 3 轮 ≈ 15 分钟无会话）⇒ systemctl --user stop。
# 防误杀：连接短暂断开（切页/iframe 重连/网络抖动）不计，必须连续多轮零连接；
#         CLI 型 agent（omp/pi/codebuddy CLI）交互进程退出即消失，天然符合，不进本清单；
#         codebuddy 的 workbuddy 两单元经用户批准豁免常驻（小程序通道+桌面 Electron），不进本清单。
# 会话判据说明：hub 页面 embed 打开 Web UI 时浏览器与该端口保持 TCP/WS 连接 ⇒ 有连接即
#         视为在用；关掉页面连接断开才开始计轮。qoderwake 判据同型（Qoder IDE 客户端连 :19820）。
# 调宽/窄：IDLE_ROUNDS 改大更保守（如 6=30 分钟）；只杀单元不动数据目录。
# 格式: 单元名|描述|端口
IDLE_ROUNDS=${IDLE_ROUNDS:-3}
# 2026-10-28：pi-web 已移出本清单（用户令：IP:30141 必须随时可用）。
# 留在清单里 = 浏览器关掉 15 分钟后必被 stop，下次直接开 URL 必然 connection refused，
# 只能回 hub 点卡片拉起 —— 这正是用户报告的「hub 故障即全故障」链条的第一环。
for spec in "cloudcli|CloudCLI :3010|3010" \
            "dsh|dsh Web :3080|3080" \
            "qwenpaw|QwenPaw :8088|8088" \
            "penguin-server|PenguinHarness :40157|40157" \
            "QoderWake|QoderWake daemon :19820|19820"; do
  svc=${spec%%|*}; rest=${spec#*|}; desc=${rest%%|*}; port=${rest##*|}
  if ! svc_alive "$svc"; then
    reset_key "idle-$svc"
    continue
  fi
  # ss 判据（2026-10-24 实测修正）：`ss -tn state established '( sport = :P )'` 会**去掉 State 列**
  # （输出行无 ESTAB 字样 ⇒ grep -q ESTAB 恒假 ⇒ 有会话也误杀）。正确写法只用过滤器
  # `ss -tn '( sport = :P )'`：保留 State 列、-tn 不含 LISTEN、表头不含 ESTAB。
  if ss -tn "( sport = :$port )" 2>/dev/null | grep -q ESTAB; then
    reset_key "idle-$svc"
    continue
  fi
  n=$(bump "idle-$svc")
  if [ "$n" -ge "$IDLE_ROUNDS" ]; then
    systemctl --user stop "$svc" 2>>"$LOG" || true
    sleep 2
    if svc_alive "$svc"; then
      log "⚠️ $desc 无会话连续 $n 轮，stop 未生效需人工"
    else
      log "🧹 $desc 无会话连续 $n 轮 ⇒ 已杀（按需拉起，无会话即杀）"
    fi
    reset_key "idle-$svc"
  elif [ "$n" -eq 1 ]; then
    log "⏳ $desc 无会话第 1/$IDLE_ROUNDS 轮（连续 $IDLE_ROUNDS 轮即杀）"
  fi
done

# ---------- 3b. 无单元 agent 的孤儿 daemon 回收（2026-10-24 补） ----------
# 背景：codex 没有 user 单元，它的 app-server-daemon 由 hub 终端会话按需带起；宿主 TUI
#       退出后 daemon 不退（pty 孙进程，hub kill_all 管不到）⇒ 挂尸占内存。实测案例：
#       85MB / 26 分钟 CPU=0 / 无监听无连接 / 父进程死后被 user-PID1 收养。
# 判据：daemon 进程存在 且 无任何同类交互进程（宿主不在 = 无会话）连续 IDLE_ROUNDS 轮
#       ⇒ kill 精确 PID。禁 pkill -f/killall ⇒ pgrep 只读取证，kill 只打精确 PID。
# 防误杀：宿主交互进程在（TUI/CLI 还开着）立即 reset；模式只匹配 daemon 特征串，
#         不匹配 watchdog 自身（其命令行是脚本路径，不含模式串）。
# 格式: agent名|daemon特征串
for dspec in "codex|app-server-daemon"; do
  aname=${dspec%%|*}; dpat=${dspec##*|}
  dpids=$(pgrep -f "$dpat" 2>/dev/null | tr '\n' ' ')
  if [ -z "$dpids" ]; then
    reset_key "orphan-$aname"
    continue
  fi
  host_alive=0
  for p in $(pgrep -f "$aname" 2>/dev/null); do
    case " $dpids " in *" $p "*) : ;; *) host_alive=1 ;; esac
  done
  if [ "$host_alive" -eq 1 ]; then
    reset_key "orphan-$aname"
    continue
  fi
  n=$(bump "orphan-$aname")
  if [ "$n" -ge "$IDLE_ROUNDS" ]; then
    for p in $dpids; do kill "$p" 2>>"$LOG" || true; done
    sleep 2
    if pgrep -f "$dpat" >/dev/null 2>&1; then
      log "⚠️ $aname daemon 无宿主连续 $n 轮，kill 未生效需人工"
    else
      log "🧹 $aname daemon 无宿主连续 $n 轮 ⇒ 已杀（孤儿回收，无会话即杀）"
    fi
    reset_key "orphan-$aname"
  elif [ "$n" -eq 1 ]; then
    log "⏳ $aname daemon 无宿主第 1/$IDLE_ROUNDS 轮（宿主 TUI 不在=无会话，连续 $IDLE_ROUNDS 轮即杀）"
  fi
done
