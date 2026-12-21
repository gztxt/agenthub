#!/usr/bin/env bash
# 影子环境启动器（T0-03）：隔离 DATA_DIR / LOG_DIR / PORT，不碰生产实例、不写 crontab。
# 用法：bash scripts/shadow_start.sh [端口，默认 3290]
# 停止：kill $(cat work/shadow-data/shadow.pid)   （精确 PID，禁止 pkill -f）
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
PORT="${1:-3290}"
SHADOW_DIR="$REPO/work/shadow-data"
LOG_DIR="$SHADOW_DIR/logs"
mkdir -p "$SHADOW_DIR" "$LOG_DIR"

# 用一致性备份把生产 agents.db 复制进影子目录（已有则保留）
if [ ! -f "$SHADOW_DIR/agents.db" ] && [ -f "$REPO/data/agents.db" ]; then
  python3 "$REPO/scripts/backup_verify.py" backup \
    --src "$REPO/data" --dest "$SHADOW_DIR" --dbs agents.db
fi

PY="$REPO/venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

setsid env -i HOME="$HOME" PATH=/usr/bin:/bin \
  PYTHONPATH="$REPO/src" \
  DATA_DIR="$SHADOW_DIR" LOG_DIR="$LOG_DIR" \
  AGENTHUB_NATIVE_DB="$SHADOW_DIR/agents.db" \
  PORT="$PORT" HOST=127.0.0.1 \
  EMBED_UNIFY=0 REF_AUTO_REFRESH=0 HUB_MODEL_DRIFT_REPAIR=0 \
  "$PY" -m src.main > "$LOG_DIR/shadow-$PORT.log" 2>&1 < /dev/null &
echo $! > "$SHADOW_DIR/shadow.pid"
echo "shadow started pid=$(cat "$SHADOW_DIR/shadow.pid") port=$PORT dir=$SHADOW_DIR"
echo "health: curl -s http://127.0.0.1:$PORT/health"
