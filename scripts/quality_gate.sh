#!/usr/bin/env bash
# T7-04 本地质量闸门（CI 的 quality-gates 步骤同口径调用）。
#   1) 依赖锁定：requirements.txt 每条必须 == 精确版本
#   2) 前端 lint：全部分片 / hub.js / tests/*.js 过 node --check
#   3) 安全静态扫描：凭据模式 + Python 危险调用
#   4) L0 hermetic 零跳过（--fast 时跳过，由单独步骤跑）
# 用法：bash scripts/quality_gate.sh [--fast]
set -euo pipefail
cd "$(dirname "$0")/.."
FAST=0
[ "${1:-}" = "--fast" ] && FAST=1
PY="${HUB_VENV:-venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3)"
echo "== [1/4] 依赖锁定 =="
"$PY" scripts/check_deps_lock.py
echo "== [2/4] 前端 lint（node --check）=="
"$PY" scripts/frontend_lint.py
echo "== [3/4] 安全静态扫描 =="
"$PY" scripts/security_scan.py
if [ "$FAST" = "1" ]; then
  echo "== [--fast] 跳过 L0 hermetic（由单独命令/job 跑：bash scripts/run_tests.sh hermetic）=="
  exit 0
fi
echo "== [4/4] L0 hermetic 零跳过 =="
bash scripts/run_tests.sh hermetic
