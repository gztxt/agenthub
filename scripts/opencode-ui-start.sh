#!/usr/bin/env bash
# opencode 原生界面（v2 `serve`，:4096）按需拉起
#
# 为什么需要脚本（2026-12-14 修 PT 报告发现项）：
#   ① `opencode web` 在 v2.5.0 已不存在（实测 `Unrecognized flag: --hostname`，
#      因为 `web` 不是子命令、整串被当成顶层参数）⇒ 卡片「启动原生界面」必报错。
#      正确子命令是 `serve`，它**接受** `--hostname/--port`（实测 banner
#      `server listening on http://0.0.0.0:4120`，`/` = 200、`/api/info` = 401）。
#   ② v2 的 `serve` 强制要有服务端口令，且**默认每次启动随机生成**、只印在启动横幅
#      （2026-12-10 快照已实测 `OPENCODE_SERVER_PASSWORD=` 空值无效）。随机口令的后果是
#      嵌进 hub 的页面稳定 401，重启一次就失效。
#      ⇒ 这里从固定文件读口令并显式导出。文件中立、0600、跨重启不变。
#      口令**不进代码、不进 git**（本脚本只写「读哪个文件」）。
#   ③ 桥侧配对见 profiles.py 的 opencode 卡：`bridge_secret` 指向同一文件、
#      `bridge_basic_user=opencode`（v2 的 Basic 用户名固定是 opencode，实测
#      `opencode:<pw>` = 200、`hub:<pw>` = 401）。
#
# 落点：
#   ~/.config/opencode-ui.secret        服务端口令（0600，首次运行生成，不落 git）
#   /vol1/opt/opencode2/…               v2 运行时（由 ~/.local/bin/opencode wrapper 指定）
#
# 自证：首页 200 且 `/api/info` 用该口令返 200（走 Basic）；失败非零退出，
#       不把「起不来的界面」留给用户点空的覆盖层。
set -uo pipefail

PORT="${OPENCODE_UI_PORT:-4096}"
HOST="${OPENCODE_UI_HOST:-0.0.0.0}"
SECRET_FILE="${OPENCODE_UI_SECRET:-$HOME/.config/opencode-ui.secret}"
LOG_DIR="${OPENCODE_UI_LOG_DIR:-$HOME/.opencode-ui}"
LOG="$LOG_DIR/serve.log"

BIN="$(command -v opencode || true)"
[ -n "$BIN" ] || { echo "opencode 不在 PATH（~/.local/bin 是否缺失？）" >&2; exit 10; }

port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

if ! port_open "$PORT"; then
  mkdir -p "$LOG_DIR"
  if [ ! -s "$SECRET_FILE" ]; then
    umask 077
    mkdir -p "$(dirname "$SECRET_FILE")"
    python3 -c 'import secrets;print(secrets.token_urlsafe(32))' > "$SECRET_FILE"
    chmod 600 "$SECRET_FILE"
  fi
  PW="$(tr -d '\r\n' < "$SECRET_FILE")"
  [ -n "$PW" ] || { echo "口令文件为空：$SECRET_FILE" >&2; exit 11; }

  # `serve` 不接受 --standalone（那是 `opencode --standalone` 顶层旗标）；
  # serve 本身就是一个独立服务进程。
  setsid env OPENCODE_SERVER_PASSWORD="$PW" \
    "$BIN" serve --hostname "$HOST" --port "$PORT" >>"$LOG" 2>&1 </dev/null &
  for _ in $(seq 1 40); do
    port_open "$PORT" && break
    sleep 0.5
  done
  port_open "$PORT" || { echo "opencode serve 未在 ${PORT} 起来，见 $LOG" >&2; exit 12; }
fi

PW="$(tr -d '\r\n' < "$SECRET_FILE" 2>/dev/null)"
[ -n "$PW" ] || { echo "口令文件缺失（端口已开但拿不到口令）：$SECRET_FILE" >&2; exit 13; }

CODE="$(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 8 \
        "http://127.0.0.1:${PORT}/")"
[ "$CODE" = "200" ] || { echo "自证失败：首页返回 ${CODE}" >&2; exit 14; }

API="$(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 8 \
       -u "opencode:${PW}" "http://127.0.0.1:${PORT}/api/info")"
[ "$API" = "200" ] || { echo "自证失败：/api/info 用口令返 ${API}（口令与进程不符？）" >&2; exit 15; }

echo "opencode Web UI ready on http://127.0.0.1:${PORT} (auth: basic opencode:<secret file>)"
