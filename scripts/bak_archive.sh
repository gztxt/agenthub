#!/usr/bin/env bash
# 备份件归档并清理（默认 **dry**，只报不动；`--apply` 才真归档+删除）。
#
# 为什么要有出口：军规要求"改前必备份"，但没人管备份的归宿 ⇒ 09-24 实测本仓积压
# **341 份 / 20.5 MB**，单一目标文件最多 73 份（`templates/index.html`）。备份多到
# 分辨不出"哪份是回滚依据"时，它们与垃圾等价 —— 09-24 那次外部 `git clean` 就是把整片
# `*.bak-*` 一起收走的（连带 v0.13.16/17 的未提交工作）。
#
# 选择集与 `bak_inventory.sh` **完全一致**（两个脚本同一判据，不许各写一套）：
#   · 同一目标文件按 mtime 倒序保留最新 KEEP=3 份，超额者为候选；
#   · 文件名含 `rollback` / `pre-` 者**永不入选**（事故回滚依据）；
#   · 只匹配备份件的四种命名形态（`*.bak` / `*.bak-*` / `*.bak[0-9]` / `*.bak[0-9]-*`，
#     与 .gitignore 同源），不碰 venv/，不碰任何非备份文件。
#
# 安全序（任一步不过即中止，绝不"先删后补"）：
#   ① 候选清单 + **逐文件 sha256** 落 manifest
#   ② tar 打包到 /vol1/backups/agent-hub-bakclean-<ts>/
#   ③ **解包到临时目录，对每一个成员逐一 sha256 比对**（全量，不抽检；空壳归档视同无归档）
#   ④ 仅当 ③ 的 OK 数 == 候选数，才按 manifest 逐条 `rm -f --`
#   ⑤ 打印前后份数/字节数、归档落点、校验计数
#
#   bash scripts/bak_archive.sh            # dry：只报候选与将落点
#   bash scripts/bak_archive.sh --apply    # 真做（需用户授权；09-24 已授权 PT-20260924-14②）
#   KEEP=5 bash scripts/bak_archive.sh     # 改保留窗
set -euo pipefail
cd "$(dirname "$0")/.."
REPO=$(pwd)
APPLY=0; [ "${1:-}" = "--apply" ] && APPLY=1
KEEP=${KEEP:-3}
# 备份件命名的四种形态，与 .gitignore 第 6-11 行同源（判据不许各写一套）。
# 09-29 加：原只匹配 `*.bak-*`，漏掉编号命名（`bak2/bak3/bak4-claude-*`）与纯 `.bak`
# 后缀（`data/backups/` 下），实测两类共 26 份永久积压、既不在清点里也不在归档里。
#: 排除项有两类，判据各有出处（2026-10-12 补）：
#:   · `.git/` —— 备份脚本默认**不排除**它（本仓实测 `.git/*.bak` 5 个会被计入，
#:     `git config` 的备份含远端与 credential helper）。归档脚本对每个文件逐字节
#:     打包，把 git 内部件搬进备份区没有意义，且是白拿的暴露面。
#:   · `.env*` —— **凭据面**。`.env.bak-*` 与当前 `.env` 常含同一批凭据
#:     （本仓实测：3 条 key/token 指纹与现役 `.env` 逐条相同）。归档 = 把凭据复制到
#:     第二个位置，而"凭据只应存在于最小必要位置"是本机既有口径（README「凭据仅在
#:     .env(0600)」）。故它们永不入选，要清理请人工处置。
BEXPR=(-name '*.bak' -o -name '*.bak-*' -o -name '*.bak[0-9]' -o -name '*.bak[0-9]-*')
OUTROOT=${OUTROOT:-/vol1/backups}
TS=$(date +%Y%m%d_%H%M%S)
OUT="$OUTROOT/agent-hub-bakclean-$TS"

# ── data 根 DB 备份轮换（T-03，默认 dry-run，零写入）──────────────────
# 扫描 data/ 根下（maxdepth 1，不下探子目录）的 DB 备份件：
#   agents.db.bak-* / agents.db.snap-*，以及同前缀的编号变体
#   agents.db.bak[0-9]* / agents.db.snap[0-9]*（如 .bak2-…）。
# 策略：按 mtime 保留「最近 2 份 ∪ 7 天内全部」，其余列为待归档。
# 只有 HUB_BAK_ROTATE=apply 才真正 mv 到 data/_archive/（移动，不删除）；
# 默认 dry-run 只打印，没有任何写操作（含不创建 data/_archive）。
# 无论哪种模式都打印：保留数 / 待归档数 / 总字节，并对保留集里
# mtime 最新那份跑 PRAGMA integrity_check（sqlite3 不可用就如实打印
# `sqlite3 not available` 并注明未验证，绝不假装通过）。
rotate_data_db_backups() {
  local mode="dry-run" apply=0
  if [ "${HUB_BAK_ROTATE:-}" = "apply" ]; then mode="apply"; apply=1; fi
  local -a files=() pending=()
  if [ -d data ]; then
    while IFS= read -r line; do
      [ -n "$line" ] && files+=("$line")
    done < <(find data -maxdepth 1 -type f \
              \( -name 'agents.db.bak-*' -o -name 'agents.db.snap-*' \
                 -o -name 'agents.db.bak[0-9]*' -o -name 'agents.db.snap[0-9]*' \) \
              -printf '%T@ %p\n' 2>/dev/null | sort -rn | cut -d' ' -f2-)
  fi
  local now cutoff total=0 keep=0 pend=0 keep_bytes=0 pend_bytes=0 idx=0
  local latest="" f mtime sz
  now=$(date +%s); cutoff=$((now - 7 * 86400))
  for f in "${files[@]}"; do
    mtime=$(stat -c %Y "$f" 2>/dev/null || echo 0)
    sz=$(stat -c %s "$f" 2>/dev/null || echo 0)
    total=$((total + sz))
    if [ "$idx" -lt 2 ] || [ "$mtime" -ge "$cutoff" ]; then
      keep=$((keep + 1)); keep_bytes=$((keep_bytes + sz))
      if [ -z "$latest" ]; then latest="$f"; fi
    else
      pend=$((pend + 1)); pend_bytes=$((pend_bytes + sz)); pending+=("$f")
    fi
    idx=$((idx + 1))
  done
  printf 'data 根 DB 备份轮换(%s): 保留=%d 待归档=%d 总字节=%d (保留字节=%d 待归档字节=%d)\n' \
         "$mode" "$keep" "$pend" "$total" "$keep_bytes" "$pend_bytes"
  if [ "$pend" -gt 0 ]; then
    printf '待归档清单:\n'; printf '  %s\n' "${pending[@]}"
  fi
  # 完整性自证：只对保留集最新一份；不可用就明说，不许假装通过。
  if ! command -v sqlite3 >/dev/null 2>&1; then
    echo "PRAGMA integrity_check: sqlite3 not available（未验证，不假装通过）"
  elif [ -z "$latest" ]; then
    echo "PRAGMA integrity_check: 无保留备份，跳过"
  else
    local ic=""
    ic=$(sqlite3 "$latest" "PRAGMA integrity_check;" 2>&1) || ic="sqlite3_failed"
    printf 'PRAGMA integrity_check(%s): %s\n' "$latest" "$ic"
  fi
  if [ "$apply" -eq 1 ]; then
    if [ "$pend" -gt 0 ]; then
      mkdir -p data/_archive
      local pf
      for pf in "${pending[@]}"; do
        mv -- "$pf" data/_archive/
        echo "已归档: $pf -> data/_archive/"
      done
    fi
  else
    echo "data 根 DB 备份轮换: dry-run，未移动任何文件（HUB_BAK_ROTATE=apply 才移动到 data/_archive/）"
  fi
  return 0
}

# ── 选候选（与 bak_inventory.sh 同判据）──────────────────────────────
cands=()
while IFS= read -r stem; do
  # 必须限定在 stem 自己所在目录：无目录限定的 `find . -name` 会让同名 .bak
  # 在 ./data/ 与 ./data/backups/ 各匹配一遍 ⇒ 候选清单出现重复条目（09-24 dry 跑出）。
  # 目标文件的四种备份命名都要算进来（09-29：`bak2/bak3/bak4` 编号命名原先漏匹配）。
  b=$(basename "$stem")
  mapfile -t files < <(find "$(dirname "$stem")" -maxdepth 1 \
                        \( -name "$b.bak" -o -name "$b.bak-*" -o -name "$b.bak[0-9]" -o -name "$b.bak[0-9]-*" \) \
                        -not -path './venv/*' -not -path './.git/*' -not -path './.git' -not -name '.env*' -printf '%T@ %p\n' 2>/dev/null | sort -rn | cut -d' ' -f2-)
  n=${#files[@]}
  [ "$n" -le "$KEEP" ] && continue
  for f in "${files[@]:$KEEP}"; do
    case "$f" in *rollback*|*pre-*) continue ;; esac
    cands+=("$f")
  done
# stem 截取放宽到「从第一个 `.bak` 起全剥」（09-29）：原 `\.bak-[^/]*$` 匹配不到
# `.bak2-`/`.bak` 形态 ⇒ 那类文件的 stem 会退化成整条文件名，永远选不进候选集。
done < <(find . \( "${BEXPR[@]}" \) -not -path './venv/*' -not -path './.git/*' -not -path './.git' -not -name '.env*' 2>/dev/null \
          | sed 's/\.bak.*$//' | sort -u)
# 双保险：去重（保持首次出现顺序）
[ ${#cands[@]} -gt 0 ] && mapfile -t cands < <(printf '%s\n' "${cands[@]}" | awk '!seen[$0]++')

total_all=$(find . \( "${BEXPR[@]}" \) -not -path './venv/*' -not -path './.git/*' -not -path './.git' -not -name '.env*' 2>/dev/null | wc -l)
nc=${#cands[@]}
bytes=0; for f in "${cands[@]}"; do s=$(stat -c %s "$f" 2>/dev/null || echo 0); bytes=$((bytes+s)); done
printf '仓内 .bak 总份数=%s　候选(超出 KEEP=%d 且非 rollback/pre-)=%d　候选字节=%s (%s MB)\n' \
       "$total_all" "$KEEP" "$nc" "$bytes" "$(awk -v b="$bytes" 'BEGIN{printf "%.1f", b/1048576}')"
printf '归档落点=%s\n' "$OUT"
# data 根 DB 备份轮换汇总在「无候选提前退出」之前先打（dry-run 零写入），
# 这样仓内没有 .bak 候选时这段也不会被跳过。
rotate_data_db_backups
if [ "$nc" -eq 0 ]; then echo "无候选，无需动作。"; exit 0; fi
printf '候选样例（前 5）：\n'; printf '  %s\n' "${cands[@]:0:5}"

if [ "$APPLY" -ne 1 ]; then
  echo; echo "dry 模式：未创建目录、未打包、未删除任何文件。加 --apply 才执行。"
  exit 0
fi

# ── ① manifest ───────────────────────────────────────────────────────
mkdir -p "$OUT" || { echo "FAIL 无法创建 $OUT"; exit 1; }
printf '%s\n' "${cands[@]}" > "$OUT/files.txt"
( cd "$REPO" && sha256sum -- "${cands[@]}" ) > "$OUT/SHA256SUMS" || { echo "FAIL sha256 生成失败"; exit 1; }
nsum=$(wc -l < "$OUT/SHA256SUMS")
echo "① manifest: files.txt=$nc 行  SHA256SUMS=$nsum 行"
[ "$nsum" -eq "$nc" ] || { echo "FAIL 清单与校验和条数不符，中止（未删任何文件）"; exit 1; }

# ── ② 打包 ───────────────────────────────────────────────────────────
tar czf "$OUT/bak.tgz" -T "$OUT/files.txt" || { echo "FAIL 打包失败，中止"; exit 1; }
echo "② 打包: $(stat -c %s "$OUT/bak.tgz") 字节 → $OUT/bak.tgz"

# ── ③ 解包 + 全量逐文件校验 ───────────────────────────────────────────
V="$OUT/verify"; mkdir -p "$V"
tar xzf "$OUT/bak.tgz" -C "$V" || { echo "FAIL 解包失败 ⇒ 归档不可用，中止（未删任何文件）"; exit 1; }
ok=$(cd "$V" && sha256sum -c "$OUT/SHA256SUMS" 2>/dev/null | grep -c ': OK$')
echo "③ 校验: 解包后逐文件 sha256 比对 OK=$ok / 候选=$nc"
if [ "$ok" -ne "$nc" ]; then
  echo "FAIL 归档未通过全量校验（$ok/$nc）⇒ **不删除任何原文件**；请人工检查 $OUT"
  exit 1
fi
rm -rf "$V"   # 校验副本清掉，只留 tgz + manifest

# ── ④ 删除（按 manifest 精确路径，逐条）──────────────────────────────
del=0
while IFS= read -r f; do
  case "$f" in *rollback*|*pre-*) continue ;; esac   # 双保险：删除前再过滤一次
  [ -f "$f" ] || continue
  rm -f -- "$f" && del=$((del+1))
done < "$OUT/files.txt"

# ── ⑤ 前后对比 ───────────────────────────────────────────────────────
after=$(find . \( "${BEXPR[@]}" \) -not -path './venv/*' -not -path './.git/*' -not -path './.git' -not -name '.env*' 2>/dev/null | wc -l)
printf '④ 删除=%d 条　⑤ 仓内 .bak 份数 %s → %s　保留窗内(含 rollback/pre-)未动\n' "$del" "$total_all" "$after"
printf '归档=%s （tgz + files.txt + SHA256SUMS）\n' "$OUT"
[ "$del" -eq "$nc" ] && echo "结论: PASS（候选全数已归档并校验通过后才删除）" || \
  { echo "结论: WARN 删除数($del) != 候选数($nc)，请核对"; exit 2; }
