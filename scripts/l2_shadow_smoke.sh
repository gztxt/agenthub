#!/usr/bin/env bash
# T7-04 影子 L2 冒烟（隔离实例，只读探针）：
#   起隔离影子实例（scripts/shadow_start.sh，默认端口 3290；DATA_DIR/LOG_DIR 在 work/shadow-data）
#   → 等 /health 就绪 → 只读冒烟 /health /api/meta /api/contract /api/events/timeline
#   → 按 work/shadow-data/shadow.pid 精确 PID 停止（禁止 pkill -f）。
# 用法：bash scripts/l2_shadow_smoke.sh [端口]
set -euo pipefail
cd "$(dirname "$0")/.."
PORT="${1:-3290}"
PIDFILE="work/shadow-data/shadow.pid"
bash scripts/shadow_start.sh "$PORT"
cleanup() {
  if [ -f "$PIDFILE" ]; then
    pid=$(cat "$PIDFILE" 2>/dev/null || true)
    if [ -n "${pid:-}" ]; then kill "$pid" 2>/dev/null || true; fi
  fi
}
trap cleanup EXIT
ok=0
for _ in $(seq 1 40); do
  if curl -s --max-time 2 "http://127.0.0.1:$PORT/health" | grep -q '"status"'; then ok=1; break; fi
  sleep 0.5
done
if [ "$ok" != "1" ]; then
  echo "shadow /health 未就绪（端口 $PORT）" >&2
  tail -30 "work/shadow-data/logs/shadow-$PORT.log" 2>/dev/null || true
  exit 1
fi
"${HUB_VENV:-python3}" - "$PORT" <<'PY'
import json, sys, urllib.request
base = "http://127.0.0.1:%d" % int(sys.argv[1])
for path in ("/health", "/api/meta", "/api/contract",
             "/api/events/timeline?trace_id=shadow-smoke"):
    with urllib.request.urlopen(base + path, timeout=10) as r:
        body = json.loads(r.read().decode("utf-8"))
        if r.status != 200 or not isinstance(body, dict):
            raise SystemExit("FAIL %s status=%s" % (path, r.status))
        print("OK", path, sorted(body)[:6])
print("[l2_shadow_smoke] ok port=%d" % int(sys.argv[1]))
PY
