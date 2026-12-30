#!/usr/bin/env bash
# AgentHub 智能安装器（可移植性 C，2026-12-29）
# 用法:
#   bash scripts/install.sh [--dry-run] [--enable-timers] [--non-interactive]
#                           [--superadmin NAME] [--workspace PATH] [--port N]
# 幂等：venv/.env/unit 已存在不覆盖（.env 永不覆盖；unit 渲染前备份 .bak-<ts>）。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DRY=0; ENABLE_TIMERS=0; NONINT=0
SUPERADMIN="${AGENTHUB_SUPERADMIN:-$(id -un)}"
WORKSPACE="${AGENTHUB_WORKSPACE:-$HOME}"
PORT="${PORT:-3102}"
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --enable-timers) ENABLE_TIMERS=1 ;;
    --non-interactive) NONINT=1 ;;
    --superadmin) SUPERADMIN="$2"; shift ;;
    --workspace) WORKSPACE="$2"; shift ;;
    --port) PORT="$2"; shift ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
  shift
done
[ -t 0 ] || NONINT=1
run() { if [ "$DRY" = 1 ]; then echo "[dry-run] $*"; else echo "+ $*"; "$@"; fi; }
say() { echo "== $*"; }

say "探测环境 (repo=$REPO user=$(id -un) home=$HOME)"
PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "缺 python3（需 >=3.11）" >&2; exit 1; }
"$PY" - <<'PYEOF'
import sys
assert sys.version_info >= (3, 11), f"python {sys.version} < 3.11"
print(f"python {sys.version.split()[0]} ok")
PYEOF
"$PY" -c "import venv" 2>/dev/null || { echo "缺 python3-venv 模块" >&2; exit 1; }
SYSTEMD_USER_OK=0
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  SYSTEMD_USER_OK=1
  echo "systemd user ok"
else
  echo "警告: systemd user 不可用，unit 将只渲染不启用，可手动前台运行" >&2
fi
command -v node >/dev/null && echo "node $(node --version)（仅改前端时需要）" || echo "node 未装（可运行，改前端才需要）"

say "venv + 钉版依赖"
if [ -x "$REPO/venv/bin/python3" ]; then
  echo "venv 已存在，跳过创建"
else
  run "$PY" -m venv "$REPO/venv"
fi
run "$REPO/venv/bin/pip" install -q -r "$REPO/requirements.txt"

say ".env"
if [ -f "$REPO/.env" ]; then
  echo ".env 已存在，不覆盖"
else
  if [ "$NONINT" = 0 ]; then
    read -r -p "超管用户名 [$SUPERADMIN]: " v; SUPERADMIN="${v:-$SUPERADMIN}"
    read -r -p "工作区根 [$WORKSPACE]: " v; WORKSPACE="${v:-$WORKSPACE}"
    read -r -p "端口 [$PORT]: " v; PORT="${v:-$PORT}"
  fi
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] 生成 .env: AGENTHUB_SUPERADMIN=$SUPERADMIN AGENTHUB_WORKSPACE=$WORKSPACE PORT=$PORT（其余键见 .env.example，待填项已明示）"
  else
    {
      echo "# 由 scripts/install.sh 生成；全部键分级见 .env.example"
      echo "AGENTHUB_SUPERADMIN=$SUPERADMIN"
      echo "AGENTHUB_WORKSPACE=$WORKSPACE"
      echo "PORT=$PORT"
      echo "# HUB_SUPERADMIN_PW 未设：首登强制设密"
      echo "# 可选外部服务（缺失自动降级）：HUB_GATEWAY_URL / TDAI_URL 见 .env.example"
    } > "$REPO/.env"
    chmod 600 "$REPO/.env"
    echo ".env 已生成（0600）。待确认：超管密码首登设置；可选服务按需填 .env.example 对应键"
  fi
fi

say "渲染 systemd unit 模板"
UNIT_DIR="$HOME/.config/systemd/user"
run mkdir -p "$UNIT_DIR" "$HOME/.local/state"
for tpl in "$REPO"/deploy/systemd/*.template; do
  name="$(basename "$tpl" .template)"
  dst="$UNIT_DIR/$name"
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] 渲染 $name -> $dst (__REPO__=$REPO __HOME__=$HOME __USER__=$(id -un))"
    continue
  fi
  [ -f "$dst" ] && cp -a "$dst" "$dst.bak-$(date +%Y%m%d_%H%M%S)-install"
  sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__USER__|$(id -un)|g" -e "s|__WORKSPACE__|$(dirname "$REPO")|g" "$tpl" > "$dst"
  echo "已渲染 $dst"
done
if [ "$SYSTEMD_USER_OK" = 1 ]; then
  run systemctl --user daemon-reload
else
  echo "跳过 systemctl --user daemon-reload（systemd user 不可用；unit 已渲染，恢复后手动执行）" >&2
fi
if [ "$ENABLE_TIMERS" = 1 ] && [ "$SYSTEMD_USER_OK" = 1 ]; then
  run systemctl --user enable --now agenthub-db-backup.timer agenthub-memvitals.timer agenthub-watchdog.timer agenthub-wip-snapshot.timer agenthub-dataset-sync.timer agenthub-memindex.timer
elif [ "$ENABLE_TIMERS" = 1 ]; then
  echo "timers 未启用：systemd user 不可用，恢复后手动 systemctl --user enable --now 各 timer" >&2
else
  echo "timers 未启用（加 --enable-timers 启用备份/探针/watchdog/wip/数据集/记忆索引；dsh-compat 为可选外部件不自动启用）"
fi

say "完成。启动与自证："
if [ "$SYSTEMD_USER_OK" = 1 ]; then
  echo "  systemctl --user enable --now agenthub.service"
else
  echo "  前台启动: cd $REPO && venv/bin/python3 run_dualstack.py"
fi
echo "  curl -s http://127.0.0.1:$PORT/health"
echo "  浏览器打开 http://127.0.0.1:$PORT 首登设超管密码（用户 $SUPERADMIN）"
echo "  前台调试: cd $REPO && venv/bin/python3 run_dualstack.py"
