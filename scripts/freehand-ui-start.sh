#!/usr/bin/env bash
# freehand 原生 Web 界面（0.1.5 `freehand web`）按需拉起
#
# 为什么需要脚本（2026-12-22）：
#   `freehand web` 的马戏 token 是进程级随机（server.address() 拼 `/?token=<hub.token>`），
#   只有 `freehand web --daemon` 会把带 token 的完整地址原子写进
#   $FREEHAND_HOME/web.json（0600）。hub 的 ui-start 拉起后，capabilities.url_for()
#   从本脚本的 ui-start/freehand.log 现取该地址，再经 bridge 代理嵌页；
#   同时 embed_proxy.py 对 freehand 的桥请求补 `Authorization: Bearer <token>`，
#   让 auth.js 在浏览器侧拿到一次性 token 后转 Bearer 请求 API/EventSource。
#   不使用 --json/--port：直接 `freehand web` 在前台跑会被 timeout 杀掉，
#   `--daemon` 则是独立 session、空闲 600s 自动退出，符合按需 policy。
set -euo pipefail
export FREEHAND_HOME="${FREEHAND_HOME:-/fs/1000/ftp/技术文档/tools/freehand/home}"
BIN="$(command -v freehand || true)"
[ -n "$BIN" ] || { echo "freehand 不在 PATH" >&2; exit 10; }
mkdir -p "$FREEHAND_HOME"
"$BIN" web --background --json
