#!/usr/bin/env bash
# post-restart-verify.sh — 重启后自动复验（2026-12-05 优化批）
#
# 为什么单独一个脚本 + 独立瞬态单元：本次改动需要重启 agenthub 才生效，而发起
# 重启的会话本身就在 agenthub.service 的 cgroup 里（KillMode=control-group）⇒
# 它会跟服务一起被停掉，**没有机会跑任何复验**。所以把复验放进一个不随服务
# 存活的 systemd 瞬态单元（cgroup 挂在 user@.service 下），重启完自己醒来取数。
#
# 用法：post-restart-verify.sh <out_file>
# 输出：逐条 OK/FAIL 行 + 末尾 SUMMARY，退出码 0=全绿、1=有失败。
# 判据全部是**实测读数**，不读任何自述字段。
#
# ⚠ 实现纪律：**绝不把 JSON/大段文本当 argv 传**（实测 `Argument list too long`：
#   /health 有 4KB、vitals 有几十 KB，超过 argv 限额）。一律落临时文件再读。
set -uo pipefail

OUT="${1:-/fs/1000/ftp/技术文档/agenthub/work/post-restart-20261205.log}"
HUB="http://127.0.0.1:3102"
TMP=$(mktemp -d /tmp/ah-verify.XXXXXX)
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$(dirname "$OUT")"
: > "$OUT"

say() { printf '%s\n' "$*" | tee -a "$OUT"; }
fail=0
ok()  { say "OK   $*"; }
bad() { say "FAIL $*"; fail=$((fail+1)); }

say "== post-restart verify @ $(date '+%F %T%z') =="

# ── 0. 等服务真的回来（最多 90s）────────────────────────────────────
code=000
for i in $(seq 1 90); do
  code=$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$HUB/health" 2>/dev/null || echo 000)
  [ "$code" = "200" ] && break
  sleep 1
done
if [ "$code" != "200" ]; then
  bad "health=$code（90s 未起）"; say "== SUMMARY: hub 未就绪，其余检查跳过 =="; exit 1
fi
ok "health 200（等待 ${i}s）"

curl -s -m 5 "$HUB/health" -o "$TMP/health.json"

jget() {  # jget <file> <python-expr-on-d>
  python3 - "$1" "$2" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception as e:
    print(""); raise SystemExit(0)
try:
    v = eval(sys.argv[2], {"__builtins__": {}}, {"d": d})
except Exception:
    v = ""
print("" if v is None else v)
PY
}

# ── 1. 版本 / 代码新鲜度 ─────────────────────────────────────────────
say "--- 版本与自证 ---"
ver=$(jget "$TMP/health.json" "d.get('version')")
stale=$(jget "$TMP/health.json" "d.get('code_stale')")
say "info version=$ver pid=$(jget "$TMP/health.json" "d.get('pid')") boot=$(jget "$TMP/health.json" "d.get('git_sha_boot')")"
say "info code_stale=$stale needs_restart=$(jget "$TMP/health.json" "d.get('needs_restart')") reason=$(jget "$TMP/health.json" "d.get('code_stale_reason')")"
say "info term_sessions=$(jget "$TMP/health.json" "d.get('term_sessions')")"
[ "$ver" = "0.13.245" ] && ok "版本 0.13.245" || bad "版本=$ver（期望 0.13.245）"
[ "$stale" = "False" ] && ok "code_stale=False（跑的就是磁盘代码）" || bad "code_stale=$stale"

# ── 2. memindex 退役：三层都要一致 ───────────────────────────────────
say "--- memindex 退役 ---"
if [ -e /fs/1000/ftp/技术文档/agenthub/data/memindex.db ]; then
  bad "data/memindex.db 仍在（退役未完成，5.78G 未释放）"
else
  ok "data/memindex.db 已移出（5.78G 已释放）"
fi
if [ -f /fs/1000/ftp/技术文档/agenthub/data/memindex.db.retired ]; then
  ok "退役标记在（memindex.db.retired）"
else
  bad "退役标记缺失 ⇒ 检索会报 no_index 而不是 retired"
fi

curl -s -m 25 "$HUB/api/memory/vitals" -o "$TMP/vitals.json"
ret=$(jget "$TMP/vitals.json" "(d.get('projection') or {}).get('retired')")
cst=$(jget "$TMP/vitals.json" "[c.get('status') for c in (d.get('checks') or []) if c.get('id')=='l1:projection'][0]")
asof=$(jget "$TMP/vitals.json" "d.get('as_of')")
say "info projection.retired=$ret  l1:projection.status=$cst  as_of=$asof  stale=$(jget "$TMP/vitals.json" "d.get('stale')")"
say "info check.reason=$(jget "$TMP/vitals.json" "([c.get('reason') or '' for c in (d.get('checks') or []) if c.get('id')=='l1:projection']+[''])[0][:120]")"
[ "$ret" = "True" ] && ok "projection.retired=True（页面读到的是退役，不是故障）" || bad "projection.retired=$ret"
[ "$cst" = "info" ] && ok "l1:projection status=info（不染红、也不假绿）" || bad "l1:projection status=$cst"

# ── 3. memvitals 定时器已恢复且真的在跑 ───────────────────────────────
say "--- memvitals timer ---"
en=$(systemctl --user is-enabled agenthub-memvitals.timer 2>/dev/null)
ac=$(systemctl --user is-active agenthub-memvitals.timer 2>/dev/null)
[ "$en" = "enabled" ] && ok "timer enabled" || bad "timer is-enabled=$en"
[ "$ac" = "active" ] && ok "timer active" || bad "timer is-active=$ac"
age=$(python3 -c "
import sys
from datetime import datetime, timezone
try:
    t = datetime.fromisoformat('$asof')
    print(int((datetime.now(timezone.utc) - t.astimezone(timezone.utc)).total_seconds()))
except Exception:
    print(-1)")
if [ "$age" -ge 0 ] && [ "$age" -lt 1200 ]; then
  ok "vitals as_of 在 20 分钟内（age=${age}s）"
else
  bad "vitals as_of age=${age}s（>20min ⇒ 定时器没在跑）"
fi

# ── 4. 前端去重：产物里必须是 bits=tasks ─────────────────────────────
say "--- 前端去重 ---"
JS=/fs/1000/ftp/技术文档/agenthub/static/hub.js
grep -q "wb-summary?bits=tasks" "$JS" \
  && ok "hub.js 用 bits=tasks（不再重复跑 discover_all）" \
  || bad "hub.js 仍是完整 wb-summary"
grep -q "'/api/agents/wb-summary'" "$JS" \
  && bad "hub.js 里还有不带参数的 wb-summary 调用" \
  || ok "hub.js 无裸 wb-summary 调用"

# 服务端切面：必须 (a) 真的不返回 agents (b) 真的更便宜
curl -s -o /dev/null -m 15 -w '%{time_total}' "$HUB/api/agents/wb-summary" > "$TMP/t_all"
curl -s -o /dev/null -m 15 -w '%{time_total}' "$HUB/api/agents/wb-summary?bits=tasks" > "$TMP/t_tasks"
curl -s -m 15 "$HUB/api/agents/wb-summary?bits=tasks" -o "$TMP/wbt.json"
T_ALL=$(cat "$TMP/t_all"); T_TASKS=$(cat "$TMP/t_tasks")
say "info wb-summary full=${T_ALL}s  bits=tasks=${T_TASKS}s"
if python3 -c "import sys;raise SystemExit(0 if float('$T_TASKS') < float('$T_ALL') else 1)"; then
  ok "bits=tasks 更快（${T_TASKS}s vs ${T_ALL}s）"
else
  bad "bits=tasks 不比 full 快（${T_TASKS}s vs ${T_ALL}s）"
fi
tonly=$(jget "$TMP/wbt.json" "d.get('tasks_only')")
hasag=$(jget "$TMP/wbt.json" "'agents' in d")
say "info tasks_only=$tonly has_agents=$hasag submitted=$(jget "$TMP/wbt.json" "d.get('submitted')") failed_24h=$(jget "$TMP/wbt.json" "d.get('failed_24h')")"
[ "$tonly" = "True" ] && [ "$hasag" = "False" ] \
  && ok "bits=tasks 真的不返回 agents（切面生效）" \
  || bad "bits=tasks 切面异常（tasks_only=$tonly has_agents=$hasag）"

# ── 5. 日志降噪（重启后按新口径统计）────────────────────────────────
say "--- 日志构成（改前近 1h 基线：2451/2463 行 = 99.5% 是 dryrun）---"
journalctl --user -u agenthub --since '-10 min' -o cat 2>/dev/null > "$TMP/log.txt"
now_gate=$(grep -c '\[writegate\]\[dryrun\]' "$TMP/log.txt" || true)
now_all=$(wc -l < "$TMP/log.txt")
say "info 近 10min: writegate/dryrun=${now_gate} 行 / 总 ${now_all} 行"
if [ "$now_all" -gt 50 ]; then
  pct=$(( now_gate * 100 / now_all ))
  [ "$pct" -lt 20 ] && ok "dryrun 占比 ${pct}%（<20%）" \
                     || bad "dryrun 占比 ${pct}%（仍 ≥20%，降噪未生效）"
else
  say "info 样本不足（${now_all} 行），跳过占比判定（不拿小样本下结论）"
fi
grep -q 'HUB_WRITEGATE_DRYRUN_LOG=writes' /fs/1000/ftp/技术文档/agenthub/.env \
  && ok ".env 已设 HUB_WRITEGATE_DRYRUN_LOG=writes" || bad ".env 缺写闸门降噪开关"

# ── 6. 其他开关 ───────────────────────────────────────────────────────
say "--- 其他开关 ---"
grep -q '^HUB_PI_SYNC=0' /fs/1000/ftp/技术文档/agenthub/.env && ok "HUB_PI_SYNC=0" || bad "HUB_PI_SYNC 未关"
grep -q '^HUB_HEALTH_CATALOG_TTL_S=60' /fs/1000/ftp/技术文档/agenthub/.env && ok "health catalog 缓存 60s" || bad "health catalog 缓存未设"
err=$(grep -c 'providers.ccr-free' "$TMP/log.txt" || true)
[ "$err" = "0" ] && ok "pi 同步报错归零（改前 24h 113 次）" || bad "pi 同步仍报错 ${err} 次"
say "info catalog_lag_s=$(jget "$TMP/health.json" "d.get('catalog_lag_s')")（缓存 60s，读到的是 ≤60s 内的值）"

# ── 7. magpie 更新策略 + 网关活着 ────────────────────────────────────
say "--- magpie ---"
GW=$(curl -s -o /dev/null -m 6 -w '%{http_code}' http://127.0.0.1:3425/v1/models)
[ "$GW" = "200" ] && ok "网关 :3425 /v1/models 200" || bad "网关 HTTP=$GW"
/vol1/magpie-bin/magpie settings 2>/dev/null > "$TMP/mp.txt" || true
grep -q 'updateChannel       stable' "$TMP/mp.txt" && ok "updateChannel=stable" || bad "updateChannel 非 stable"
grep -q 'noAutoUpdate        off' "$TMP/mp.txt" && ok "自动更新=notify（noAutoUpdate=off）" || say "info $(grep noAutoUpdate "$TMP/mp.txt" || echo 'noAutoUpdate 未读到')"
mact=$(systemctl --user is-active magpie)
[ "$mact" = "active" ] && ok "magpie.service active" || bad "magpie.service=$mact"

# ── 8. 磁盘 ───────────────────────────────────────────────────────────
say "--- 磁盘 ---"
say "info $(df -h /fs | tail -1)"
say "info data/ = $(du -sh /fs/1000/ftp/技术文档/agenthub/data | awk '{print $1}')"

say "== SUMMARY: fail=${fail} =="
[ "$fail" -eq 0 ] && say "== 全绿 ==" || say "== 有 ${fail} 项失败，见上方 FAIL 行 =="
exit $([ "$fail" -eq 0 ] && echo 0 || echo 1)
