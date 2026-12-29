#!/bin/bash
# ============================================================
#  backup-git-repos.sh — 技术文档下所有 git 项目的本地版本库备份
#
#  目的:除 GitHub 远程外,在 NAS(技术文档)再存一份完整 git 历史。
#        系统盘损坏/重装、或 GitHub 不可用时,可从本地 bundle 恢复:
#            git clone <项目>.bundle 恢复目录
#
#  方式:git bundle --all —— 单文件打包全部提交历史+分支+标签,
#        可 git bundle verify 校验完整性,比 tar 正在使用的 .git 更抗损坏。
#        注:bundle 只含已提交历史;未提交改动不在内(脏工作区会记日志提醒)。
#
#  命名(2026-08-30 修订):技术文档下「顶层项目」仍用目录名,保证既有 bundle 目录
#        不断链;「嵌套子仓」改用相对路径转名('/'与空白→'_'),因为 basename 撞名
#        会争写同一个 bundle 文件、最后写入者独占。
#        事故:2026-08-30 排查发现 sr/ticket-system(权威源码仓)、升睿/ticket-system、
#        "sr - 副本"/ticket-system 三者 basename 相同,当晚日志出现两行
#        "OK: ticket-system"(484K 后被 188K 覆盖),存活 bundle 停在旧提交。
#
#  增量去重(2026-10-28):bundle 的字节只由 refs 决定 ⇒ 仓没动的日子逐日重打
#        出来的是完全相同的副本。实测 git-backups 里 32 组 190 个文件字节全同
#        (sha256 复核),白占 10.75 GiB。现改为:先算 refs 指纹,与上一份 bundle
#        的指纹相同且那份仍在盘上 ⇒ 记 SKIP 不重打。指纹存 <DEST>/.refs.sha256
#        (第1行 sha256,第2行对应 bundle 文件名),删除该文件即强制重打。
#        工作区未提交改动本来就不进 bundle,故不参与指纹。
#
#  保留清理修正(2026-10-28):原 `ls "$DEST"/*.bundle` 匹配不到点号开头的文件名,
#        `.hermes_*` 两个仓因此从未被剪枝(实测积到 62 份 / 18 份,占 11G)。
#        改用 find + NUL 分隔,同时兼容仓名里的空格(`sr - 副本`)。
#
#  创建:2026-07-12  风格对齐 backup-security-app-db.sh
# ============================================================
set -uo pipefail

DOCROOT="${AGENTHUB_WORKSPACE:-/fs/1000/ftp/技术文档}"
BKROOT="$DOCROOT/git-backups"
LOG="$DOCROOT/scripts/logs/backup-git-repos.log"
KEEP=2                       # 每个项目保留最近 2 份(2026-11-10 用户裁定；原 14。引用未变不重打 ⇒ 现存都是互不相同的状态)
export GIT_EXEC_PATH=/vol1/@appcenter/git/libexec/git-core   # 见 git-remote-https-fix

mkdir -p "$BKROOT" "$(dirname "$LOG")"
TS=$(date '+%Y-%m-%d %H:%M:%S')
DAY=$(date '+%Y%m%d')

echo "[$TS] ===== git 备份开始 =====" | tee -a "$LOG"

# 保留最近 KEEP 份(见下方调用处的点号/空格说明)
prune_bundles() {
    find "$1" -maxdepth 1 -type f -name '*.bundle' -printf '%T@ %p\0' 2>/dev/null \
        | sort -zrn | tail -z -n +$((KEEP+1)) | cut -z -d' ' -f2- | xargs -0 -r rm -f
}

# 自动发现技术文档下(深度<=3)所有 git 项目
mapfile -t REPOS < <(find "$DOCROOT" -maxdepth 3 -type d -name ".git" 2>/dev/null | sed 's#/.git$##')

# 裸镜像仓(git-backups/*-mirror.git):上面的 find 要求目录名**恰好**是 ".git",
# 而裸仓名是 "*.git" ⇒ 永不命中,镜像只存在于同一块盘上、无二次副本。
# 事故背景与登记:PT-20260925-02「顺带查出的备份链缺口」。
# 刻意只收 *-mirror.git 而不放宽到全部 *.git:git-backups/sst-bundle-check.git(44M)
# 与 work/*.git 是验证用临时仓,固化进每日 bundle 只会喂垃圾。
mapfile -t BARE < <(find "$BKROOT" -maxdepth 1 -type d -name "*-mirror.git" 2>/dev/null)
for B in "${BARE[@]}"; do
    [ -n "$B" ] && REPOS+=("$B")
done

# 技术文档外自研仓(2026-08-23 新增):自动发现只覆盖技术文档下,家目录/vol1仓在此手工列入
EXTRA_REPOS=(
    "${HOME}/bin"                        # 自编工具集(ccr/claude-switch等)
    "${HOME}/code/pi-agent-tdai-memory"   # tdai记忆插件
    "${HOME}/code/TencentDB-Agent-Memory" # 腾讯云记忆SDK(.git 33M,bundle可控)
    "/vol1/@apphome/trim.openclaw/data/workspace"                          # Hermes-working主仓
    "/vol1/@apphome/trim.openclaw/data/workspace/security-maintenance-app" # 安防维保App运行仓
    "/vol1/@apphome/trim.openclaw/data/workspace/proxy-panel"              # 代理面板vol1运行仓
    "${HOME}/.hermes/scripts"            # hermes运维脚本
    "${HOME}/.hermes/hermes-agent"       # hermes-agent主仓(2026-08-24升级v0.20.5后纳入)
    "${AGENTHUB_REPO:-$(cd "$(dirname "$0")/../.." && pwd)}"         # Agent Hub:3102智管Web(2026-09-06纳入；09-30由家目录迁入技术文档，符合代码资产归档军规)
)
for R in "${EXTRA_REPOS[@]}"; do
    [ -d "$R/.git" ] && REPOS+=("$R")
done

if [ ${#REPOS[@]} -eq 0 ]; then
    echo "[$TS] WARN: 未发现任何 git 项目" | tee -a "$LOG"
    exit 0
fi

FAIL=0
SHALLOW_FAIL=0              # shallow 源仓计数:包能 verify 但不可独立 clone,单列不占 FAIL
for REPO in "${REPOS[@]}"; do
    # 技术文档下:顶层用目录名(接续历史),嵌套子仓用相对路径转名避免撞名覆盖;
    # 家目录仓同样用相对路径转名避免撞名(bin等泛名)
    case "$REPO" in
        "$BKROOT"/*.git)
            # 裸镜像:取目录名并**去掉 .git 后缀**。留着后缀的话,bundle 的输出目录
            # 本身就以 .git 结尾,下一轮 find 会把它误认成新的裸仓自我吞吃。
            NAME=$(basename "$REPO" .git)
            ;;
        "$DOCROOT"/*)
            REL="${REPO#"$DOCROOT"/}"
            if [[ "$REL" == */* ]]; then
                # 嵌套:相对路径 '/' 与空白统一转 '_' (sr/ticket-system→sr_ticket-system)
                NAME=$(printf '%s' "$REL" | tr '/' '_' | tr -s '[:space:]' '_')
            else
                NAME="$REL"        # 顶层:与 basename 等价,既有 git-backups/<名>/ 不变
            fi
            ;;
        ${HOME}/*) NAME=$(echo "${REPO#${HOME}/}" | tr '/' '_') ;;
        *)             NAME=$(basename "$REPO") ;;
    esac
    DEST="$BKROOT/$NAME"
    mkdir -p "$DEST"
    BUNDLE="$DEST/$NAME.$DAY.bundle"

    # 打包全部引用(零提交空仓无引用可打,WARN跳过——如openclaw的omniroute-data)
    if ! git -C "$REPO" rev-parse -q --verify HEAD >/dev/null 2>&1; then
        echo "[$TS] WARN: $NAME 空仓(无提交),跳过" | tee -a "$LOG"
        continue
    fi
    # ── shallow 源仓标记(2026-10-28)────────────────────────────────────────
    # `bundle verify` 只查头部与引用可达性,**不遍历完整对象图** ⇒ shallow 仓打出的
    # --all 包一路 verify 通过,真 `git clone` 却因缺父提交失败。实测 2026-10-28:
    # 6 个 shallow 仓的 7 份包全部不可克隆(假备份)。判据只能看源头:shallow 仓
    # 天然打不出可独立恢复的包,不是包本身的问题。
    # 必须放在 SKIP 判断**之前**:引用未变时沿用的是旧包,同样不可克隆。
    IS_SHALLOW=$(git -C "$REPO" rev-parse --is-shallow-repository 2>/dev/null)
    SHALLOW_NOTE=""
    if [ "$IS_SHALLOW" = "true" ]; then
        SHALLOW_NOTE=" ⚠shallow源仓:本包不含完整历史,不可独立clone(根治须 git fetch --unshallow)"
        SHALLOW_FAIL=$((SHALLOW_FAIL+1))
    fi
    # ── 引用未变则跳过重打(2026-10-28)────────────────────────────────────
    # 判据要两条同时成立:① 指纹与上次相同 ② 上次那份 bundle 仍在盘上。
    # 只判①的话,有人手工删了最新 bundle 会永远 SKIP ⇒ 备份停在删掉那天。
    # ⚠ 指纹**必须并入 shallow 状态**:`git fetch --unshallow` 不改变任何 ref 的
    #   objectname(补的是祖先提交)⇒ 只哈希 for-each-ref 时,浅仓变深之后指纹
    #   逐字节不变 ⇒ SKIP 继续沿用那份不可克隆的旧包。实测 2026-10-28 差点踩中。
    REFS_FP=$( { git -C "$REPO" for-each-ref --format='%(objectname) %(refname)' 2>/dev/null \
                 | LC_ALL=C sort; printf 'shallow=%s\n' "${IS_SHALLOW:-unknown}"; } \
               | sha256sum | awk '{print $1}')
    STAMP="$DEST/.refs.sha256"
    LAST_FP=""; LAST_BUNDLE=""
    if [ -s "$STAMP" ]; then
        LAST_FP=$(sed -n '1p' "$STAMP")
        LAST_BUNDLE=$(sed -n '2p' "$STAMP")
    fi
    if [ -n "$LAST_FP" ] && [ "$REFS_FP" = "$LAST_FP" ] \
       && [ -n "$LAST_BUNDLE" ] && [ -f "$DEST/$LAST_BUNDLE" ]; then
        echo "[$TS] SKIP: $NAME 引用未变(沿用 $LAST_BUNDLE,未产生新副本)$SHALLOW_NOTE" | tee -a "$LOG"
        prune_bundles "$DEST"
        continue
    fi

    if git -C "$REPO" bundle create "$BUNDLE" --all >>"$LOG" 2>&1; then
        # 校验完整性,坏了就删掉不留假备份
        if git -C "$REPO" bundle verify "$BUNDLE" >>"$LOG" 2>&1; then
            SIZE=$(du -h "$BUNDLE" | cut -f1)
            # 脏工作区提醒(未提交改动不在 bundle 内)
            DIRTY=$(git -C "$REPO" status --porcelain 2>/dev/null | wc -l)
            NOTE=""
            [ "$DIRTY" -gt 0 ] && NOTE=" ⚠未提交改动${DIRTY}项(不含在bundle内)"
            # 校验通过才记指纹:失败时不留指纹,下一轮必重打
            printf '%s\n%s\n' "$REFS_FP" "$(basename "$BUNDLE")" > "$STAMP"
            echo "[$TS] OK: $NAME → $NAME.$DAY.bundle ($SIZE)$NOTE$SHALLOW_NOTE" | tee -a "$LOG"
        else
            echo "[$TS] ERROR: $NAME bundle 校验失败,已删除" | tee -a "$LOG"
            rm -f "$BUNDLE"; FAIL=1
        fi
    else
        echo "[$TS] ERROR: $NAME bundle 生成失败" | tee -a "$LOG"
        FAIL=1
    fi

    # 保留最近 KEEP 份。
    # ⚠ 必须用 find,不能用 `ls "$DEST"/*.bundle`:bash glob 不匹配**点号开头**的
    #   文件名,而 ${HOME}/.hermes/* 这类仓的 bundle 名本身以 '.' 开头
    #   (.hermes_hermes-agent.*.bundle) ⇒ 旧写法对它们永不生效。
    #   2026-10-28 实测:.hermes_scripts 积到 62 份、.hermes_hermes-agent 18 份(11G)。
    #   仓名里还有点号/空格(`sr - 副本`) ⇒ 全程 NUL 分隔,不能按空白切。
    prune_bundles "$DEST"
done

# ── canary 基线推进（2026-10-09 补）────────────────────────────────────────
# 为什么必须有这一段：`git-safety.sh canary --record` 从v0.13 起就存在，
# 但**全仓没有任何流程调用它** ⇒ 仓外基线只会在人工手动跑时更新。
# 实测后果：技术文档仓 canary 停在 2026-09-30的 a4dd1782，而 09-30 当天做过
# 一次「密钥历史清理」的重写 ⇒ 签名②此后永久判红（编排闸门 C11）。
# 而 canary 的**全部价值**就是「HEAD 倒退时能报出来」——基线陈旧后它只会
# 一直误报、真正倒退时反而与其他真信号混在一起，判据就废了。
#
# 为什么接在这里而不是单独 cron：本链已经在做"所有 git 仓逐个过一遍"，
# 顺手推进基线不额外起进程；且 bundle 与基线同源于一次运行，时间一致可对账。
#
# 口径要点：
#   · 只在 `canary` 检测**通过**时才推进（--record 内建fail-closed，天然满足）；
#   · 陈旧基线导致的 FAIL **不会**在这里被强行重置 —— 那必须走人工裁定
#     （2026-10-09 处置 a4dd1782 时就是人工核证后手工重置的）；
#     否则「自动推进」会把真实的历史倒退一起放过。
#   · 失败只 WARN，绝不因canary 影响备份链的退出码（它是观测面，不是备份面）。
CANARY_SLUG_TECHDOC="fs_1000_ftp_技术文档"
CANARY_REPO="$DOCROOT"
if [ -d "$CANARY_REPO/.git" ]; then
    CAN_OUT=$(bash "$DOCROOT/scripts/git-safety.sh" canary "$CANARY_REPO" --record 2>&1)
    CAN_RC=$?
    CAN_LINE=$(echo "$CAN_OUT" | grep -E "PASS 签名②|FAIL 签名②|FAIL 签名③|已记录仓外 canary|已留档旧基线" | tr '\n' ';')
    if [ "$CAN_RC" = 0 ]; then
        echo "[$TS] canary(技术文档): OK — ${CAN_LINE}" | tee -a "$LOG"
    else
        echo "[$TS] WARN canary(技术文档) 判红，未推进基线（需人工核证后重置）: ${CAN_LINE}" | tee -a "$LOG"
    fi
fi

echo "[$TS] ===== git 备份结束 (共${#REPOS[@]}个项目, FAIL=$FAIL, SHALLOW=$SHALLOW_FAIL) =====" | tee -a "$LOG"
[ "$SHALLOW_FAIL" -gt 0 ] && echo "[$TS] WARN: $SHALLOW_FAIL 份包来自 shallow 源仓,不可独立恢复 —— 见日志中 ⚠shallow源仓 行" | tee -a "$LOG"
exit $FAIL
