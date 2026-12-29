"""技能扫描地基（断环阶段 F 自 skill.py 逐字迁入，只搬运不改行为）。

目录白名单/路由根/frontmatter 解析/整包摘要/按路由扫描缓存/dedup/按名解析
的单一出处。skill 门面、skill_store、skill_assets、catalog skills 适配器
都依赖本模块；本模块不依赖它们（只依赖 tdai_client 脱敏、skill_triggers、
tooldesc 三个叶子），skill⇄skill_store、skill⇄skill_assets 双环由此消除。
skill 门面 re-export 本模块符号为同一对象；可变全局（SKILL_DIRS/
_scan_cache/_STATUS_CACHE 等）禁止在门面侧 rebinding——赋值 patch 必须
打在本模块上才传导（tests 已同步改指）。
"""
import asyncio
import glob
import hashlib
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException

import skill_triggers
import tdai_client
import tooldesc       # P2 C17：描述质量（模板归一 + 完备性三态）

log = logging.getLogger("hub.skill")

# 2026-12-29 可移植性A：家目录用 pwd 取真实值（不随 HOME 环境漂移，hermetic 假 HOME 下仍指本机真实目录；换用户自动跟随）
import pwd as _pwd
_HOME_DIR = _pwd.getpwuid(os.getuid()).pw_dir

# ── 技能目录白名单（可用 SKILL_DIRS_JSON 整体覆盖；测试靠猴补本字典把根指到 tmp）──
_DEFAULT_DIRS: Dict[str, str] = {
    "claude": _HOME_DIR + "/.claude/skills",
    "pi": _HOME_DIR + "/.pi/agent/skills",
    "techdocs": "/fs/1000/ftp/技术文档/skills",
    "superpowers": _HOME_DIR + "/.pi/agent/git/github.com/obra/superpowers/skills",
    # v0.13.26 批2：56 号文档实测的另外三个技能发现点。~/.agents/skills 是
    # codex 等共享发现点（39 项，含与 claude/superpowers 重名的软链）；
    # ~/.codex/skills 与 ~/.workbuddy/skills 是各自工具链的私有发现点。
    # _dedup 按 realpath 合并同源条目（软链只当别名列），不会重复计数。
    "agents": _HOME_DIR + "/.agents/skills",
    "codex": _HOME_DIR + "/.codex/skills",
    "workbuddy": _HOME_DIR + "/.workbuddy/skills",
    # v0.13.127 PT-20261019-01：codebuddy 只读路由。该目录是
    # `scripts/skill_visibility_sync.py` 明写的禁改面目标——禁的是**写**，
    # 加只读路由不触线。不登记的理由曾「省一个 empty 行」，但真代价是：
    # codebuddy 哪天装了技能，hub 列表**静默看不见**（比空目录难发现得多）。
    # 2026-10-19 实测：1 条（crawl4ai 软链 → 技术文档/crawl4ai，经 ARCHIVE_ROOTS
    # 进白名单）——内容只经软链到达，本地副本形态由 L1 用例钉住。
    "codebuddy": _HOME_DIR + "/.codebuddy/skills",
    # 2026-10-19 补登：`~/.qwenpaw/config.json:1074` 的 skillPaths 明写
    # _HOME_DIR + "/.qwenpaw/skills" ⇒ **真发现点**，此前漏登记导致 qwenpaw 那一路
    # 完全不可见（aidev 四件套在该路建了软链，agent 自己读得到、hub 却数不到）。
    # 该路条目全是软链指回 techdocs，`_dedup` 按 realpath 合并后只作 routes 别名，
    # 不增加 total；补这一路的意义是「可见性归属正确」，不是「技能变多」。
    "qwenpaw": _HOME_DIR + "/.qwenpaw/skills",

    # ── v0.13.66 D1：补齐 13 路实测发现点。条数是 2026-10-03 `find -maxdepth 3` 实测，
    # 登记时**不猜**：「目录在但 0 条」与「目录不存在」由 /status 的 state 四态分开说，
    # 两者都是事实，不允许代码把空目录当正常路、把缺目录当正常路。
    "hermes": _HOME_DIR + "/.hermes/skills",                      # 110 · config.yaml 声明的是 skills-hot（实测 0 条），实际消费这一路
    "hermes-agent": _HOME_DIR + "/.hermes/hermes-agent/skills",  # 58 · 上游内置仓，与 hermes 重叠由 _dedup 按 realpath 归一
    "hermes-web": _HOME_DIR + "/.hermes-web-ui/.ekko/skills",    # 22
    "jcode": _HOME_DIR + "/.jcode/skills",                        # 56
    "grok": _HOME_DIR + "/.grok/skills",                          # 1
    "grok-bundled": _HOME_DIR + "/.grok/bundled/skills",          # 9
    "picoclaw": _HOME_DIR + "/.picoclaw/workspace/skills",        # 8
    "qoder": _HOME_DIR + "/.qoder/security/skills",               # 1
    "qoderwake": _HOME_DIR + "/.qoderwake/resources/builtin-skills",        # 11
    "qoderwake-shadow": _HOME_DIR + "/.qoderwake/run/shadow-skills",       # 1
    "qoderwake-cli": _HOME_DIR + "/.qoderwake/qodercli/security-resources/security-scan/skills",  # 1
    # qoder-alpha 的扩展目录名是**内容哈希**（42d23c0fa380），升级即变 ⇒ 写死必然有一天
    # 变成 missing。登记 glob 让它跟着升级走。
    "qoder-alpha": _HOME_DIR + "/.qoder-alpha/extensions/*/skills",         # 2 · glob，命中随版本变
    # ⚠ opencode 是**已证伪的假发现点**（B3，2026-10-03）：opencode 1.18.34 二进制字面量
    # GA="skills/**/SKILL.md" / SA="{skill,skills}/**/SKILL.md" 配 bA=".claude"、xA=".agents"，
    # 且 opencode.json 无 skills 键 ⇒ opencode 自己扫的是**项目本地** .claude/skills 与
    # .agents/skills（见 _LOCAL_ROOTS_REL），本目录不被它读取。hub 侧仍能扫到 3 条
    # （全是软链指回 techdocs，dedup 后不重复计数）——那是 hub 的可见性，不是 opencode 的。
    # 保留占位只为「将来真装了技能」可见；详见 ROUTE_NOTES 与 /status 每路 note。
    "opencode": _HOME_DIR + "/.config/opencode/skill",             # 3 · 假发现点（B3 证伪），hub 可见 ≠ opencode 读
}

# ── v0.13.66 D1：明确排除的目录。**排除是结论，必须能被面板读到理由**——
# 军规「禁把 SKIP 当 PASS」在目录层的形态就是：不能悄悄少收，得说清少收了什么、为什么。
# 桶只有五类：marketplace 缓存 / 安装暂存 / 备份 / 快照 / 厂商同源副本。
EXCLUDED_DIRS: Dict[str, str] = {
    _HOME_DIR + "/.codex/.tmp/plugins": "marketplace 缓存：按需安装的来源，不是自动加载发现点（504 项）",
    _HOME_DIR + "/.workbuddy/connectors-marketplace": "marketplace 缓存（716 项）",
    _HOME_DIR + "/.codebuddy/plugins/marketplaces": "marketplace 缓存（171 项）",
    _HOME_DIR + "/.grok/marketplace-cache": "marketplace 缓存（72 项）",
    _HOME_DIR + "/.claude/plugins/marketplaces": "marketplace 缓存（41 项）",
    _HOME_DIR + "/.qoderwake/.tmp": "安装暂存（install.* 0700），装完即弃的中间态",
    _HOME_DIR + "/.qoderwake/runtime-resources": "厂商同源副本：与 resources/builtin-skills 同为 11 条但 realpath 不同，软链去重压不下去，收进来等于把 11 条报成 22 条",
    _HOME_DIR + "/.qoderwake/runtime-generations": "厂商同源副本：generation 槽 A/B 各 11 条，与 resources/builtin-skills 同源",
    _HOME_DIR + "/.qoder-alpha/extensions/*/*/_/skills": "扩展内 mcp/sdk 隔离副本（6 份 × 2 条），与同扩展的 skills/ 同源副本，但 realpath 不同",
    _HOME_DIR + "/.hermes/hermes-agent/optional-skills": "上游可选仓（150 项），默认不自动加载",
    _HOME_DIR + "/.claude/projects": "会话工程目录，非技能（946 项）",
    "/fs/1000/ftp/技术文档/snapshots": "快照（664 项）",
    "/fs/1000/ftp/技术文档/全量备份": "备份（247 项）",
    _HOME_DIR + "/Hermes-backup": "备份（125 项）",
    _HOME_DIR + "/.pi-upgrade-backup": "升级备份（2 项）",
}


# ── v0.13.71：**归档根**。发现点（`_DEFAULT_DIRS`）是「各 CLI 自己会读哪」，
# 归档根是「我们自研/已评估过的技能，其权威副本落在哪」——两者是**不同的问题**，
# 所以必须是两张表而不是一张：发现点决定「从哪读」，归档根只决定「软链的 realpath 落在哪算合法」。
#
# 为什么必须放宽（2026-10-03 实测，PT-20261002-13 的「62 条」缺口由此定案）：
# `_inside()` 按 realpath 判，而 09-25 装的三仓（hallmark / mattpocock-skills / Agent-Reach）
# 加既有的 crawl4ai，其 `SKILL.md` 都在 `技术文档/<仓>/…` 下；从各发现点软链过去时
# realpath 落在 `_DEFAULT_DIRS` 的任何一根之外 ⇒ 被当成「软链越界」拒读。
# 实测**现网真被拒 62 条**（路由级）/ 28 个不同 realpath，与 PT-13 记的数字逐条对上。
#
# **口径依据是归档军规**：「源码唯一权威副本必须落在 `/fs/1000/ftp/技术文档/<项目名>/`」。
# 承认 `技术文档/` 为权威归档根 = 这些仓的副本位置本身就是合法的，不该被自己的防越界闸门拒掉。
#
# 【为什么不直接把 `技术文档/` 整个当白名单根】那会把 `snapshots/`（664 项）、
# `全量备份/`（247 项）、`.orca-audit/`、`Hermes/`（88 项）一并放进来，
# 而这四类在 `EXCLUDED_DIRS` 里**都是已定的排除结论** ⇒ 放宽必须**逐仓枚举**，
# 不能用「整个归档根」一刀切，否则等于用一条 FAIL 换掉另一条已定的结论。
ARCHIVE_ROOTS: Dict[str, str] = {
    "/fs/1000/ftp/技术文档/mattpocock-skills": "25 条 · 09-25 用户点名评估并安装的技能仓",
    "/fs/1000/ftp/技术文档/crawl4ai": "1 条 · 自研抓页技能（c4ai），早于本表已装，软链长期被拒",
    "/fs/1000/ftp/技术文档/hallmark": "1 条 · 09-25 用户点名评估并安装的技能仓",
    "/fs/1000/ftp/技术文档/Agent-Reach": "1 条 · 09-25 用户点名评估并安装的技能仓",
    "/fs/1000/ftp/技术文档/i-have-adhd": "1 条 · i-have-adhd 输出风格技能（ADHD Mode），软链在 ~/.claude/skills 但 realpath 落在本归档根，此前未登记导致被越界闸门拒读",
    # 2026-10-29 用户点名装：show-me（MIT，charlie947/show-me）+ frontend-design（Apache-2.0，
    # anthropics/skills）。两者都是**完整上游 clone**（show-me 全量 / anthropic-skills 稀疏到
    # skills/frontend-design），按归档军规落 技术文档/<仓>/，所以必须逐仓登记，否则四个发现点的
    # 软链会被越界闸门静默拒读（与 i-have-adhd 同一种失败形态）。
    "/fs/1000/ftp/技术文档/show-me": "1 条 · show-me：把方案/对比渲染成自包含 HTML 并打开",
    "/fs/1000/ftp/技术文档/anthropic-skills": "1 条 · frontend-design 官方版（稀疏 checkout，仅 skills/frontend-design）",
}

# ── v0.13.127 PT-20261019-01：路由级注记（B3 证伪事实的落点）────────────────
# 为什么单独一张表而不写进 _DEFAULT_DIRS 的 value：value 是**路径**（要被 glob 展开、
# 要被 install 当源目录用），注记是**给面板看的事实」。混在一个字段里，路径校验
# （startswith("/")）会误伤注记文本。面板与 /list 的 note 都从这里取，单一出处。
ROUTE_NOTES: Dict[str, str] = {
    "opencode": ("已证伪非发现点（B3，2026-10-03）：opencode 1.18.34 字面量 "
                 "GA=\"skills/**/SKILL.md\" / SA=\"{skill,skills}/**/SKILL.md\" 配 "
                 "bA=\".claude\"、xA=\".agents\"，opencode.json 无 skills 键 ⇒ 本目录不被 "
                 "opencode 读取（它扫项目本地根，见 local 路）。hub 侧扫到的 3 条全是软链指回 "
                 "techdocs 的别名（dedup 后不重复计数）——那是 hub 的可见性，不是 opencode 的。"
                 "保留占位只为将来真装时可见。"),
}

# ── v0.13.127 PT-20261019-01：项目本地技能根（PT-20261002-14 候选 2）─────────
# 证据（B3 / PT-20261002-14 侦察，非发明）：
#   · opencode 1.18.34：GA="skills/**/SKILL.md"、SA="{skill,skills}/**/SKILL.md"
#     配 bA=".claude"、xA=".agents" ⇒ 扫 <base>/skills/**、<base>/.claude/skills/**、
#     <base>/.agents/skills/**；
#   · jcode 0.89.3 用户可见帮助串：~/.jcode/skills（global）+ ./.jcode/skills +
#     ./.claude/skills（compatibility）。
# ⇒ 「仓内放 skills/ 所有 agent 都扫得到」是本机既有约定；hub 看不见它是模型缺口
#   （PT-20261002-14：「同一条技能放全局看得见、放项目里看不见」）。
#
# 【为什么 base 取仓根而非 os.getcwd()】测试与运维可能从任意 cwd 起进程，cwd 里
# 碰巧有没有 skills/ 会改变路由名单与 _allowed_roots() 白名单 ⇒ **同码两态**
# （本仓反复禁的形态）。生产 unit 的 WorkingDirectory 恰为仓根（实测 /proc/PID/cwd），
# 两者同值；要换基座有 SKILL_LOCAL_ROOTS_BASE 显式覆盖，不靠猜。
_LOCAL_ROUTE = "local"
_LOCAL_ROOTS_REL = ("skills", ".claude/skills", ".agents/skills", ".jcode/skills")


def _local_roots_base() -> str:
    """项目本地根的基准目录（默认仓根，见上面的同码两态注释）。"""
    return os.path.realpath(os.getenv("SKILL_LOCAL_ROOTS_BASE")
                            or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def local_roots() -> List[str]:
    """仓内项目本地技能根，**只回存在的目录**（一个都没有 ⇒ local 路不出现，
    不制造一条永久 missing 的噪声行）。

    `SKILL_LOCAL_ROOTS_JSON` 可整体覆盖（字符串数组；相对路径按 base 解析）。
    给它两个使用者：① L0 hermetic 钉空集（`"[]"`）保持与宿主无关；
    ② 运维显式加/换基座下的本地根。非法 JSON / 形状不对 ⇒ 警告 + 回退默认，
    **不静默**（与 `_load_dirs` 同口径）。
    """
    raw = os.getenv("SKILL_LOCAL_ROOTS_JSON")
    if raw:
        items: Optional[List[str]] = None
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
                items = parsed
            else:
                log.warning("SKILL_LOCAL_ROOTS_JSON 形状不对（要字符串数组），已忽略，用默认本地根")
        except ValueError as e:
            log.warning("SKILL_LOCAL_ROOTS_JSON 不是合法 JSON（%s），已忽略，用默认本地根", e)
        if items is not None:
            base = _local_roots_base()
            return [p if os.path.isabs(p) else os.path.join(base, p) for p in items
                    if os.path.isdir(p if os.path.isabs(p) else os.path.join(base, p))]
    base = _local_roots_base()
    return [os.path.join(base, rel) for rel in _LOCAL_ROOTS_REL
            if os.path.isdir(os.path.join(base, rel))]


def expand_roots(pattern: str) -> List[str]:
    """把可能含 `*` 的路径展开成真实存在的根列表。**非 glob 原样返回**（含不存在的路径）。

    为什么需要：厂商把技能目录放在**内容哈希**或**运行期槽位**里（qoder-alpha 的
    extensions/42d23c0fa380、qoderwake 的 runtime-generations/A|B），写死路径必然过期。
    一个都不命中时退回原 pattern，让 state 如实报 missing，而不是整路凭空消失。
    """
    if not pattern or "*" not in pattern:
        return [pattern]
    return sorted(glob.glob(pattern)) or [pattern]


def route_roots(route: str) -> List[str]:
    """一路对应的真实根（已展开 glob）。白名单与扫描共用它，避免两处口径。"""
    if route == _LOCAL_ROUTE:                 # v0.13.127：项目本地路（多根，动态）
        return local_roots()
    pat = SKILL_DIRS.get(route, "")
    roots = [r for r in expand_roots(pat) if r and os.path.isdir(r)]
    return roots or ([pat] if pat else [""])


def _load_dirs() -> Dict[str, str]:
    raw = os.getenv("SKILL_DIRS_JSON")
    if not raw:
        return dict(_DEFAULT_DIRS)
    try:
        d = json.loads(raw)
    except ValueError as e:
        # 不静默回退：日志里必须留下"我忽略了你的覆盖"，否则运维会以为覆盖生效了
        log.warning("SKILL_DIRS_JSON 不是合法 JSON（%s），已忽略，用内置默认目录", e)
        return dict(_DEFAULT_DIRS)
    if not (isinstance(d, dict) and d
            and all(isinstance(k, str) and isinstance(v, str) for k, v in d.items())):
        log.warning("SKILL_DIRS_JSON 形状不对（要 {route: path} 且全字符串），已忽略")
        return dict(_DEFAULT_DIRS)
    return d


def _load_archive_roots() -> Dict[str, str]:
    """归档根，可用 `ARCHIVE_ROOTS_JSON` 覆盖（形状同 `SKILL_DIRS_JSON`）。

    【为什么要注入口】L0 hermetic 层的定义是「干净机器/CI 上可跑、无宿主依赖」。
    `ARCHIVE_ROOTS` 里的路径是**本机绝对路径**，若写死不可覆盖，则：
    ① 现有 L0 用例 `test_allowed_roots_follows_monkeypatched_dirs_and_drops_missing`
    猴补 `SKILL_DIRS` 后断言白名单**恰好**等于那个临时目录，而本机存在的 4 个归档根
    会一并混进来 ⇒ 该用例在开发机必红、在干净 runner 上必绿 = **同码两态**；
    ② 更坏的是反向：换个跑测环境，归档根在不在会改变白名单内容，测试跟着漂。
    给了注入口，L0 既能钉成空集保持与宿主无关，生产又不受影响。
    """
    raw = os.getenv("ARCHIVE_ROOTS_JSON")
    if not raw:
        return dict(ARCHIVE_ROOTS)
    try:
        d = json.loads(raw)
    except ValueError as e:
        log.warning("ARCHIVE_ROOTS_JSON 不是合法 JSON（%s），已忽略，用内置归档根", e)
        return dict(ARCHIVE_ROOTS)
    if not (isinstance(d, dict) and d
            and all(isinstance(k, str) and isinstance(v, str) for k, v in d.items())):
        log.warning("ARCHIVE_ROOTS_JSON 形状不对（要 {path: 理由} 且全字符串），已忽略")
        return dict(ARCHIVE_ROOTS)
    return d


SKILL_DIRS: Dict[str, str] = _load_dirs()
#: 生效中的归档根（可能被 `ARCHIVE_ROOTS_JSON` 覆盖；**现算**，不固化）
ARCHIVE_ROOTS_ACTIVE: Dict[str, str] = _load_archive_roots()

TDAI_ROUTE = "tdai"
SCAN_TIMEOUT_S = float(os.getenv("SKILL_SCAN_TIMEOUT", "2.0"))     # 38 个文件实测毫秒级，2s 已极宽
READ_MAX_BYTES = int(os.getenv("SKILL_READ_MAX_BYTES", str(256 * 1024)))  # 实测最大 28077B
SKIP_DIR_NAMES = frozenset({".git", "node_modules", "__pycache__", ".venv"})
_INFO_TTL_S = float(os.getenv("SKILL_STATUS_TTL", "60"))
_STATUS_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}

# ── 按路由的扫描缓存 + single-flight（2026-10-05，v0.13.79）────────────────
# 为什么加（实测，生产 :3102）：`/api/skill/list` 177ms、`/api/skill/budget` 159ms，
# 而**每一次**都重跑 4 路全盘 `os.walk(followlinks=True)`（`/status` 早有 60s TTL，
# `:212-213`，只是没被这四条路由复用）。技能文件是人工编辑的低频变更 ⇒ 短 TTL 足够。
#
# 为什么还要 single-flight（第二层，不加就等于没加）：
# `_STATUS_CACHE` 是**裸 dict 的「读-判-写」**。N 个并发首请求会**全部 miss**，
# 各自启动 20 路 os.walk 打进 `asyncio.to_thread`（`asyncio` 默认线程池
# `min(32, cpu+4)`）—— 而「打爆线程池」与「多个请求各自重扫」是同一件事的两面。
# 加按路由的锁后，第二个调用方 await 第一个的扫描结果，而不是自己开一份。
#
# 缓存放在 `_scan_async`（`:428`）而不是各端点：它是**全部 5 处调用的唯一收口**
# （:644 / :803 / :975 / :1003 / :1080）⇒ 改一处即覆盖所有路由，不会漏。
# 2026-12-08 用户裁定 30→600：30s 让每次空闲后的首条提示都撞扫描冷启动，
# 实测 hook 预算内拿不到候选（冷查 >500ms）⇒「hook 跑了却零注入」。
# 技能文件是人工低频变更，600s 内的过期可见性代价可忽略（改动走 _invalidate_scan_cache 主动失效）。
_SCAN_TTL_S = float(os.getenv("SKILL_SCAN_TTL", "600"))
_scan_cache: Dict[str, Dict[str, Any]] = {}
_scan_locks: Dict[str, "asyncio.Lock"] = {}
# ⚠ 模块级构造 asyncio.Lock 在 Python 3.10+ 是安全的（不再绑 loop），
# 本机 3.11.2 实测。若哪天降到 3.8/3.9，这两行要改成惰性创建。


def disk_routes() -> Tuple[str, ...]:
    """磁盘路名单。**每次调用时现算**，不在 import 期固化成常量——
    否则闸门/测试猴补 `SKILL_DIRS` 之后，白名单还是旧的，400 断言会假绿。
    （`kb.py` 的 `ROUTES` 是静态的因为它那三路不含可变目录；这里含。）

    v0.13.127：末尾附条件挂上 `local` 路（项目本地根一个都没有就不出现——
    不制造永久 missing 噪声行）。它不在 `SKILL_DIRS` 里，故 400 报错的
    「可用值」与 install/remove 的目标校验都天然不含它：本地根是**只读**发现面，
    不经 hub 写（写侧军规：软链铺设走 `skill_visibility_sync.py`，不走 HTTP）。
    """
    return tuple(SKILL_DIRS) + ((_LOCAL_ROUTE,) if local_roots() else ())


def all_routes() -> Tuple[str, ...]:
    return disk_routes() + (TDAI_ROUTE,)

# ── frontmatter 解析（容错，见模块 docstring 事实③④）──────────────────────
_FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):[ \t]*(.*)$")
_FOLDED = {"|", ">", "|-", ">-", "|+", ">+", "|-", ">-"}


def parse_frontmatter(text: str) -> Tuple[Optional[Dict[str, str]], str]:
    """返回 (frontmatter 字典 或 None, 正文)。

    刻意容错而不是抛异常：37 个文件里有 3 个根本没有 frontmatter，解析失败的正确表态是
    `fm=false` + 名字回退目录名，**不是把这条技能从清单里抹掉**（那就是门面自己造静默）。
    支持：CRLF、引号包裹的值、`|`/`>` 折叠块标量（收后续更深缩进的行）、前导 BOM。
    """
    # BOM 必须先剥：utf-8 解码会把 BOM 留成正文首字符，于是首行不再是 `---`，
    # frontmatter 就被判成「没有」—— 元数据静默丢失，正是本项目最禁的那种失败形态。
    # 本机今天 0/38 带 BOM（实测），所以这是潜伏面而非活故障；修它是为了不给未来留静默。
    text = text.lstrip("\ufeff")
    m = _FM_RE.match(text)
    if not m:
        return None, text
    block, body = m.group(1), text[m.end():]
    fm: Dict[str, str] = {}
    lines = block.split("\n")
    i = 0
    while i < len(lines):
        ln = lines[i].rstrip("\r")
        km = _KEY_RE.match(ln)
        if not km:
            i += 1
            continue
        key, val = km.group(1), km.group(2).strip()
        i += 1
        if val in _FOLDED:                      # 折叠/字面块标量：正文在后续缩进行里
            buf: List[str] = []
            while i < len(lines):
                nxt = lines[i].rstrip("\r")
                if nxt.strip() and not nxt.startswith((" ", "\t")):
                    break
                buf.append(nxt.strip())
                i += 1
            val = " ".join(x for x in buf if x).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]                     # 实测存在 name: "caveman" 这种写法
        fm[key] = val
    return (fm or None), body


# ── T-22：正文内联资格（frontmatter 派生，additive）──────────────────────
# 注入钩子默认只拿「名字 + 用途 + 路径」，正文内联必须有作者声明或高分任务型资格。
# 这里只把资格从 frontmatter 读成布尔字段，跟随扫描条目走；不在 hub 里另建技能表。
_INLINE_OK_KEY = "inline_ok"
_TASK_KIND_KEYS = ("type", "kind")
_TASK_KIND_VALUES = frozenset({"task", "task-type", "tasktype", "任务型"})
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})


def _fm_truthy(value: Any) -> bool:
    """frontmatter 值是字符串（见 `parse_frontmatter`），统一判真，不把 "false" 当真。"""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in _TRUE_WORDS


def inline_meta(fm: Optional[Dict[str, str]]) -> Dict[str, Any]:
    """派生两个**新增**字段：作者显式 `inline_ok`，以及 `type`/`kind: task` 任务型。

    纯函数、无副作用；返回键不覆盖任何既有扫描字段（调用方显式写入两个新键）。
    """
    d = fm or {}
    kind = next((str(d.get(k) or "").strip().lower() for k in _TASK_KIND_KEYS
                 if str(d.get(k) or "").strip()), "")
    return {"inline_ok": _fm_truthy(d.get(_INLINE_OK_KEY)),
            "task_type": kind in _TASK_KIND_VALUES}


def _read_text(path: str) -> Tuple[str, str]:
    """读文件；返回 (文本, 编码说明)。非 UTF-8 不抛、不丢，用 replace 兜住并**如实标注**——
    口径同 `sessions_store.py`：只读、errors 兜底、绝不写/删/chmod。"""
    with open(path, "rb") as f:                 # 显式关闭：`open().read()` 这种写法在 unittest 下
        raw = f.read()                          # 会刷 ResourceWarning（实测一次跑刷 45 条）；
                                                # noqa 只压得住 linter，压不住解释器
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace"), "utf-8(replace：含非 UTF-8 字节)"


def _allowed_roots() -> List[str]:
    """白名单根的 realpath。**每次调用现算**（与 disk_routes() 同理：猴补 SKILL_DIRS 后必须跟着变）。

    白名单 = 发现点根 ∪ 归档根。前者是「从哪读」，后者是「realpath 落哪算合法」
    （见 `ARCHIVE_ROOTS` 注释：62 条拒读的来龙去脉）。

    【放宽不等于撤防】这仍是防「软链 SKILL.md 指向 `/etc/passwd`」的唯一闸门，
    所以任何不在发现点也不在归档根里的 realpath —— `/etc/passwd`、`~/.ssh`、快照与备份子树 ——
    依然拒读。`tests/test_archive_roots.py` 的负向用例是这个判据的守卫。

    v0.13.127：项目本地根（`local` 路）也过同一道闸门——它同样是「从哪读」的答案，
     realpath 解析后必须落在这些根之内。测试猴补 `SKILL_DIRS` 时若仓内恰好有
    `skills/` 等目录，白名单会多出本地根；L0 hermetic 用 `SKILL_LOCAL_ROOTS_JSON="[]"`
    钉空集（`tests/test_skill_invoke.py` 的用法即样板）。
    """
    roots = [r for route in SKILL_DIRS for r in route_roots(route) if r and os.path.isdir(r)]
    roots += local_roots()
    roots += [r for r in ARCHIVE_ROOTS_ACTIVE if os.path.isdir(r)]
    return [os.path.realpath(r) for r in roots]


def _inside(rp: str, allowed: List[str]) -> bool:
    """realpath 是否落在白名单根之内。用 realpath 而不是 normpath：
    技能目录里本来就允许软链（事实②，pi 路经软链指到 techdocs），
    所以判据必须是「解完软链后还在白名单里」，而不是「字面路径看着像」。"""
    return any(rp == a or rp.startswith(a + os.sep) for a in allowed)


#: 整包摘要（C8）的上限：超限就**停止扫**并标 `truncated`，不让一个怪异目录把 /list 拖死。
PKG_MAX_FILES = int(os.getenv("SKILL_PKG_MAX_FILES", "400"))
PKG_MAX_BYTES = int(os.getenv("SKILL_PKG_MAX_BYTES", str(8 * 1024 * 1024)))


def package_digest(root: str) -> Dict[str, Any]:
    """**整包**摘要（手册 C8）：对技能目录下**所有**文件（SKILL.md + scripts/ +
    templates/ + references/ …）算一个 sha256，并给出文件数与总字节。

    为何不能只算 SKILL.md —— C8 的原话是「只算说明文件会漏脚本变化」：技能的**行为**
    等价性由整包决定。改一个 `scripts/foo.py` 而不动 SKILL.md 时，只比说明文件会判
    「没变」，于是「资产变更准入」那道闸门形同虚设。同族教训：**判据量错了对象 ⇒ 门永
    远不开**（判例 185）。

    确定性口径：按**相对路径排序**后逐行拼 `relpath\\0sha256`，再对整串算一次 sha256
    ⇒ 与 `os.walk` 的遍历顺序无关（否则同一份包会算出抖动哈希，无法当判据）。
    **不含** mtime / 权限：改时间不算改能力，改内容才算。

    任何失败都不抛：返回 `digest=""` + `error`。摘要失败不得把 /list 打挂。
    返回 `{digest, files, bytes, truncated, manifest, error}`；manifest 只给前 200 条。
    """
    out: Dict[str, Any] = {"digest": "", "files": 0, "bytes": 0, "truncated": False,
                           "manifest": [], "error": None}
    if not os.path.isdir(root):
        # 显式表态：空摘要 + error，**不**把「目录不在」伪装成「空包」（那是两种事）。
        out["error"] = "not_a_dir"
        return out
    files: List[tuple] = []
    total = 0
    hit_cap = False
    try:
        for cur, dirs, fnames in os.walk(root, followlinks=True):
            dirs[:] = [d for d in dirs if d not in SKIP_DIR_NAMES]
            for fn in sorted(fnames):
                p = os.path.join(cur, fn)
                try:
                    if not os.path.isfile(p):
                        continue
                    st = os.stat(p)
                    h = hashlib.sha256()
                    with open(p, "rb") as f:
                        for chunk in iter(lambda: f.read(65536), b""):
                            h.update(chunk)
                except OSError:
                    continue
                files.append((os.path.relpath(p, root), st.st_size, h.hexdigest()))
                total += st.st_size
                if len(files) >= PKG_MAX_FILES or total >= PKG_MAX_BYTES:
                    hit_cap = True
                    break
            if hit_cap:
                break
    except OSError as e:  # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, tdai_client.scrub(str(e))[:120])
    files.sort(key=lambda t: t[0])
    acc = hashlib.sha256()
    for rel, _sz, hx in files:
        acc.update(rel.encode("utf-8", "surrogateescape"))
        acc.update(b"\0")
        acc.update(hx.encode())
        acc.update(b"\n")
    out.update({"digest": acc.hexdigest(), "files": len(files), "bytes": total,
                "truncated": hit_cap,
                "manifest": [{"path": r, "bytes": s, "sha256": h} for r, s, h in files[:200]]})
    return out


def skill_state(scan: Dict[str, Any], n_entries: int) -> str:
    """一路的**四态**。ok=有条目 / empty=目录在但 0 条 / missing=目录不在 / error=配错或读不动。

    为什么要四态而不是 ok 布尔：`available=False` 把「这家没装」和「我们配错了」混成一句话，
    面板上只能显示成灰色，前者无罪后者是 bug。D1 把它们拆开，`opencode` 那种「目录在、内容空」
    才不会被误报成故障（PT-20261002-11 记 1 项、本轮 0 条就是这么混的）。
    """
    if scan.get("ok"):
        return "empty" if not n_entries else "ok"
    return {"no_dir": "missing", "no_path": "error"}.get(scan.get("reason"), "error")


def _scan_many(route: str, roots: List[str]) -> Dict[str, Any]:
    """一路多根（glob 展开）。**部分根失败不算整路失败**——只要有一根读得出条目就报 ok，
    读不出的根逐条进 error。与 `_scan_one` 里「部分文件读不了 ≠ 整路失败」同一条纪律。"""
    t0 = time.perf_counter()
    items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errs: List[str] = []
    ok_count = 0
    for one in roots:
        r = _scan_one(route, one)
        items.extend(r.get("items") or [])
        skipped.extend(r.get("skipped_outside") or [])
        if r.get("ok"):
            ok_count += 1
            if r.get("error"):
                errs.append(str(r["error"]))
        else:
            errs.append("%s: %s" % (one, r.get("error")))
    if not roots:
        # 空根列表 = 这一路一个根都没有，但**这不等于扫描失败**：
        # ok=True / 0 条 / reason=None，交给 skill_state 报成 empty。
        return {"ok": True, "items": [], "skipped_outside": [], "reason": None,
                "ms": round((time.perf_counter() - t0) * 1000, 1), "error": None}
    if not ok_count:
        reason = "no_dir" if all(e.startswith("/") for e in errs) else "read_error"
        return {"ok": False, "items": items, "skipped_outside": skipped, "reason": reason,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": tdai_client.scrub("; ".join(errs))[:400]}
    return {"ok": True, "items": items, "skipped_outside": skipped, "reason": None,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "error": tdai_client.scrub("; ".join(errs))[:400] or None}


def _is_nested_doc(cur: str, root) -> bool:
    """本条 `SKILL.md` 是否只是**父技能的子章节文档**，而非独立技能。

    实测样本（2026-10-19）：`~/.jcode/skills/ima-skills/{notes,knowledge-base}/SKILL.md`
    —— 父目录 `ima-skills/SKILL.md` 的 frontmatter 是 `name: ima-skill`，正文用
    `⛔ Before ANY write ... validate ALL string fields` 这类 **MANDATORY RULES** 统管子文档，
    子目录只是接口分册（`openapi/note/v1`、`openapi/wiki/v1`）。

    为什么必须识别、而不是「补个 frontmatter 让它可选」：补了之后清单里会多出两个
    名字像技能、正文只有 API 片段的条目，模型完全可能选中 notes 而**跳过父级的
    写前校验强制规则** —— 那不是修好，是把一条会写坏用户数据（IMA 笔记乱码）的捷径
    塞进名录。正确做法是让它们不参与「可选技能」这件事，同时在清单里如实标出
    `nested=true`，不静默消失。
    """
    root_rp = os.path.realpath(str(root))
    p = os.path.dirname(os.path.realpath(cur))
    while len(p) > len(root_rp) and p != root_rp:
        if os.path.isfile(os.path.join(p, "SKILL.md")):
            return True
        p = os.path.dirname(p)
    return False

def _scan_one(route: str, root) -> Dict[str, Any]:
    """扫一个技能目录（`root` 可为 str 或 list[str] —— glob 路会展开成多根）。同步。任何失败都变成结构化 error，不抛。"""
    if isinstance(root, (list, tuple)):
        return _scan_many(route, list(root))
    t0 = time.perf_counter()

    def ms() -> float:
        return round((time.perf_counter() - t0) * 1000, 1)

    # reason 三态（D1）：no_path=没配目录 / no_dir=目录不在或读不了 / read_error=目录在但走不下去。
    # 三者都报 ok=False，但**必须有机器可判的 reason**——否则 /status 只能靠解析中文错误串，
    # 那是把「事实」写进「文案」，改一次文案就改一次事实。
    if not root:
        return {"ok": False, "items": [], "ms": ms(), "reason": "no_path",
                "error": "该路未配置目录（SKILL_DIRS 里是空串）"}
    if not os.path.isdir(root):
        return {"ok": False, "items": [], "ms": ms(), "reason": "no_dir",
                "error": tdai_client.scrub(f"目录不存在或不可读：{root}")[:200]}

    items: List[Dict[str, Any]] = []
    errs: List[str] = []
    skipped: List[Dict[str, Any]] = []
    allowed = _allowed_roots()
    try:
        for cur, dirs, files in os.walk(root, followlinks=True):   # ← followlinks 是关键，见事实①
            dirs[:] = [d for d in dirs if d not in SKIP_DIR_NAMES]
            if "SKILL.md" not in files:
                continue
            p = os.path.join(cur, "SKILL.md")
            rp = os.path.realpath(p)
            # 越界判定必须在**读之前**：解析 frontmatter 需要读文件内容，一个指向
            # /etc/passwd 的软链 SKILL.md 会让门面读到白名单外的文件（/list 虽不回正文，
            # 但「读」这个动作已经发生）。拒读的条目如实列出，不静默丢——
            # 「没看见」与「看见但拒读」是两件必须能区分的事。
            if not _inside(rp, allowed):
                skipped.append({"dir": os.path.basename(cur), "path": tdai_client.scrub(p),
                                "realpath": tdai_client.scrub(rp),
                                "why": "realpath 落在技能目录白名单外，拒读（防软链越界）"})
                continue
            try:
                text, enc = _read_text(p)
                st = os.stat(p)
            except OSError as e:
                errs.append(f"{tdai_client.scrub(p)}: {type(e).__name__}")
                continue
            fm, _body = parse_frontmatter(text)
            dirname = os.path.basename(cur)
            # C8：**整包**摘要。只算 SKILL.md 会漏脚本变化 ⇒ 资产变更准入那道闸门虚设。
            pkg = package_digest(cur)
            _desc = tdai_client.scrub((fm or {}).get("description") or "")
            _name = tdai_client.scrub((fm or {}).get("name") or dirname)
            # A1（2026-10-22）：触发词作为 BM25F 第三字段。技能自述优先（frontmatter
            # `triggers:`），没写才用 `skill_triggers` 的策展表兜底。
            # 为什么在扫描层统一注入而不是打分时临时查：**条目形状必须一致**——
            # 否则 `/list` 回的对象没有 triggers、`/relevant` 却算进去了，
            # 「同一技能两个字段集」正是本仓反复禁的第二真相。
            _trig = tdai_client.scrub(skill_triggers.merge(
                _name, str((fm or {}).get("triggers") or "")))
            # T-22：/relevant 与 /read 共用这一条扫描条目取内联资格，不建第二份真相。
            _imeta = inline_meta(fm)
            items.append({
                "name": _name,
                "description": _desc,
                "triggers": _trig,
                "inline_ok": _imeta["inline_ok"],
                "task_type": _imeta["task_type"],
                # C17：描述质量三态（判据量的是描述文本本身，不是本条有多少键）。
                "description_quality": tooldesc.quality(_desc),
                "route": route,
                "path": p,
                "realpath": rp,
                # path != realpath ⇒ 这一份是经软链到达的（事实②的去重依据）
                "via_symlink": p != rp,
                "fm": fm is not None,            # false 也要出现在清单里（事实③）
                "fm_keys": sorted(fm) if fm else [],
                # T-32（2026-12-13）：对账面要用的两个治理字段。frontmatter 是**内容**
                # 权威，owner/version/scope 的**治理**权威在 skill_assets 表；这里只把
                # 盘上声明读出来供对账，任何写操作都不许落到扫描结果上。
                "fm_version": tdai_client.scrub(str((fm or {}).get("version") or ""))[:40],
                "fm_scope": tdai_client.scrub(str((fm or {}).get("scope") or ""))[:60],
                # true ⇒ 本条只是父技能的子章节（如 ima-skills/notes），不进可选名录。
                # 与 `fm=false` 是**两件事**：前者「本来就该归父级管」，后者「元数据缺失、待补」。
                "nested": _is_nested_doc(cur, root),
                "encoding": enc,
                "bytes": st.st_size,
                "mtime": round(st.st_mtime, 1),
                "source": "disk",
                # 2026-11-27（S3）：magpie 是技能分发者，它知道「这条被哪些 agent 启用」。
                # 由 `/api/skill/list` 统一补（见 `_attach_magpie_managed`），单条扫描时留空。
                "magpie": None,
                "pkg_digest": pkg["digest"],
                "pkg_files": pkg["files"],
                "pkg_bytes": pkg["bytes"],
                "pkg_truncated": pkg["truncated"],
                "pkg_error": pkg["error"],
            })
    except OSError as e:                          # 整个根走不下去（权限/断链）
        return {"ok": False, "items": items, "ms": ms(), "skipped_outside": skipped,
                "reason": "read_error",
                "error": tdai_client.scrub(f"{type(e).__name__}: {e}")[:200]}

    err = None
    if errs:
        # 部分文件读不了 ≠ 整路失败：路仍报 ok，但把读不了的文件逐条说出来（不许静默少条目）
        err = tdai_client.scrub("部分文件读取失败：" + "; ".join(errs))[:400]
    return {"ok": True, "items": items, "ms": ms(), "error": err, "reason": None,
            "skipped_outside": skipped}


async def _scan_one_uncached(route: str, root) -> Dict[str, Any]:
    """磁盘 IO 放子线程 + 超时闸门。超时按"该路本次弃用"表态，不拖垮整个请求。"""
    t0 = time.perf_counter()
    try:
        return await asyncio.wait_for(asyncio.to_thread(_scan_one, route, root),
                                      timeout=SCAN_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "items": [], "reason": "read_error",
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": f"扫描超时 {SCAN_TIMEOUT_S}s（该路本次弃用）"}
    except Exception as e:  # noqa: BLE001 — 兜底也要表态，绝不静默
        return {"ok": False, "items": [],
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": tdai_client.scrub(f"{type(e).__name__}: {e}")[:200]}


def _invalidate_scan_cache(route: str = None) -> None:
    """清扫描缓存。**装/删技能后必须调** —— 否则新技能最多 30s 才出现在列表里。

    与 ttl 等 30s 相比，主动失效更好：用户装完技能立刻去刷新列表是常态，
    让他看到「还没出现」再去排查，是本仓反复强调的「静默形态」之一。
    调用点：`skill_install` / `skill_remove`（见下）。
    """
    if route is None:
        _scan_cache.clear()
    else:
        _scan_cache.pop(route, None)


async def _scan_async(route: str, root) -> Dict[str, Any]:
    """按路由的 TTL 缓存 + single-flight；未命中才真扫。

    ⚠ **缓存命中时 `ms` 必须重算、`cached` 置 True**（2026-10-05）：
    缓存里的 `ms` 是**上次扫描**的耗时。若原样返回，面板会显示「这一路 177ms」
    而请求实际只花了 0.1ms —— 那是**误导性诊断数据**，正是本仓「全指标绿而
    功能层已死」同族的静默形态。改成「本次命中缓存的耗时 + cached 标记」后，
    面板仍能看出「这次没重扫」，且 ms 始终代表本次请求的真实成本。
    """
    now = time.monotonic()
    hit = _scan_cache.get(route)
    if hit is not None and (now - hit["ts"]) < _SCAN_TTL_S:
        return {**hit["data"], "ms": round((time.perf_counter() - now) * 1000, 2),
                "cached": True}

    # single-flight：同路由的并发首请求，第二个起 await 第一个的结果，
    # 而不是自己再开一份 os.walk（那正是「打爆线程池」的成因）。
    lock = _scan_locks.get(route)
    if lock is None:
        lock = _scan_locks[route] = asyncio.Lock()
    async with lock:
        # 等锁期间可能已被别人扫完 ⇒ 再查一次（double-check）
        now = time.monotonic()
        hit = _scan_cache.get(route)
        if hit is not None and (now - hit["ts"]) < _SCAN_TTL_S:
            return {**hit["data"], "ms": round((time.perf_counter() - now) * 1000, 2),
                    "cached": True}
        data = await _scan_one_uncached(route, root)
        # ⚠ 只缓存成功结果：失败/超时**不写缓存**，否则一次磁盘抖动会被
        # 缓存成「这一路没有技能」并持续 30s —— 把瞬时故障固化成稳定错误。
        if data.get("ok"):
            _scan_cache[route] = {"ts": time.monotonic(), "data": data}
        return data

def _dedup(items: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """按 realpath 去重，返回 (去重后清单, 别名表)。见模块 docstring 事实②。

    `links` 是 v0.13.165 新增的**逐路事实**：同一条技能在哪几路存在、哪几路是软链。
    以前只有 `routes`（路名）与规范条目的 `via_symlink`（**只描述规范那一路**），
    前端因此没有「这一路可不可以卸载」的判据 —— `DELETE /remove` 就没有入口。
    """
    by_rp: Dict[str, Dict[str, Any]] = {}
    links_by_rp: Dict[str, List[Dict[str, Any]]] = {}
    for it in items:
        rp = it.get("realpath") or it.get("path") or f"__nopath__{it.get('name')}"
        links_by_rp.setdefault(rp, []).append({
            "route": it.get("route"), "path": it.get("path"), "realpath": rp,
            "via_symlink": bool(it.get("via_symlink")),
        })
        cur = by_rp.get(rp)
        if cur is None:
            by_rp[rp] = dict(it, routes=[it["route"]])
            continue
        if it["route"] not in cur["routes"]:
            cur["routes"].append(it["route"])
        # 规范条目优先取「真实文件那一路」（path == realpath），软链路只当别名
        if it.get("path") == rp and cur.get("path") != rp:
            by_rp[rp] = dict(it, routes=cur["routes"])
    for rp, x in by_rp.items():
        x["links"] = sorted(links_by_rp.get(rp) or [],
                            key=lambda l: (str(l.get("route") or ""), str(l.get("path") or "")))
    out = sorted(by_rp.values(), key=lambda x: (x.get("route") or "", x.get("name") or ""))
    aliases = [{"name": x["name"], "canonical_route": x["route"], "routes": x["routes"],
                "realpath": x.get("realpath"),
                "why": "同一 realpath 经软链在多个技能目录出现，只列一次，别名如实保留"}
               for x in out if len(x.get("routes") or []) > 1]
    return out, aliases

def _find_disk(name: str, route: Optional[str]) -> List[Dict[str, Any]]:
    """在磁盘路上按技能名找候选（同步；调用方负责放子线程）。

    v0.13.127 两处修正（都不是新功能，是让 /read 与 /invoke 的口径和 /list 对齐）：
    ① 走 `route_roots()` 而不是裸 `SKILL_DIRS[r]` —— glob 路（qoder-alpha 的
       extensions/*/skills）的 value 含 `*`，`os.path.isdir(pattern)` 恒 False
       ⇒ 旧实现把这些路的技能全部漏掉（/list 列得出、/read 按名找不到）；
    ② 含 `local` 项目本地路 —— 它不在 SKILL_DIRS 里，但不含它则「仓内技能
       列表可见、正文读不到」。

    2026-10-22 批 C4：**改走缓存**。旧实现直接调 `_scan_one`，绕过了 `_scan_async` 的
    30s TTL 与 single-flight ⇒ 每次 /read、/invoke 都全盘重走 22 路。实测代价：
    `?route=` 命中 14.7ms，而**未命中（404）537ms**；并发时还与列表请求各开一份
    `os.walk`（正是 `_scan_async` 注释里「打爆线程池」的成因）。
    改法：把该路的 `roots` 整组交给 `_scan_one`（它已支持 list ⇒ `_scan_many`），
    缓存键与 `_scan_async` 同为 route ⇒ 两条链路共享同一份扫描结果。
    """
    cands: List[Dict[str, Any]] = []
    if route:
        # 未知 route 的回空由调用方（/read、/invoke）先做 400 校验，这里不重复拒
        targets = [(route, route_roots(route))] if (route in SKILL_DIRS or route == _LOCAL_ROUTE) else []
    else:
        targets = [(r, route_roots(r)) for r in SKILL_DIRS]
        targets.append((_LOCAL_ROUTE, local_roots()))
    for r, roots in targets:
        roots_list = [roots] if isinstance(roots, str) else list(roots or [])
        if not any(x and os.path.isdir(x) for x in roots_list):
            continue
        scan = _scan_sync_cached(r, roots)
        for it in scan.get("items") or []:
            if (it.get("name") or "").lower() == name.strip().lower():
                cands.append(it)
    return cands


def _roots_sig(roots: Any) -> tuple:
    """根目录的**廉价指纹**：`(路径, mtime_ns)`。目录下增删条目会变更 mtime。

    为什么需要：缓存键只写 route 时，「根目录里的内容变了」不可见 ⇒ 新建的技能
    最长 30s 内 `/read` 报 404（`/list` 已有的 TTL 语义，但查询类端点一旦沾上
    就会变成「刚装的怎么找不到」）。实测触发场景就写在
    `tests/test_skill_weights.py::test_limit_truncation_is_attributed_not_silent`：
    它逐个创建 aa/bb/cc 并立即 invoke ⇒ 无指纹时第二个起全 404。

    局限（说清楚，不假装完备）：只 stat **根**目录。修改子目录里的 SKILL.md 正文
    不会变更根 mtime ⇒ 正文变更仍受 TTL 约束（与 `/list` 一致）。
    判据是「代价与收益对齐」：一次 stat 换掉 22 路 os.walk，而「新增技能立即可见」
    是 `_invalidate_scan_cache` 已显式处理的主路径。
    """
    out = []
    for r in ([roots] if isinstance(roots, str) else list(roots or [])):
        try:
            out.append((r, os.stat(r).st_mtime_ns))
        except OSError:
            out.append((r, -1))
    return tuple(out)


def _scan_sync_cached(route: str, roots: Any) -> Dict[str, Any]:
    """同步版扫描缓存（与 `_scan_async` 共用 `_scan_cache` / `_SCAN_TTL_S`）。

    ⚠ 只缓存**成功**结果：失败/超时不写缓存，否则一次磁盘抖动会被缓存成
    「这一路没有技能」并持续 30s（与 `_scan_async` 同一条纪律）。
    ⚠ 命中前比 `_roots_sig`：根目录增删条目会让指纹变 ⇒ 重扫（见 `_roots_sig`）。
    `_scan_async` 写入的条目没有 sig（它自己就是全量扫），按 TTL 信任。
    并发安全：dict 的 get/set 在 GIL 下是原子的，最坏是多个线程各扫一次并互相覆盖同值。
    """
    sig = _roots_sig(roots)
    hit = _scan_cache.get(route)
    if hit is not None and (time.monotonic() - hit["ts"]) < _SCAN_TTL_S:
        old = hit.get("sig")
        if old is None or old == sig:
            return hit["data"]
    data = _scan_one(route, roots)
    if data.get("ok"):
        _scan_cache[route] = {"ts": time.monotonic(), "data": data, "sig": sig}
    return data


def _guard_inside_whitelist(path: str) -> str:
    """路径穿越闸门：realpath 必须落在白名单目录之内，否则 400。

    为什么必须有：`/api/skill/read` 会把**文件全文**回出去，比 kb 的 preview 截断危险得多；
    而技能目录里本来就允许软链（事实②），软链是可以指向任何地方的。
    判据用 realpath（不是 normpath），这样"软链指向白名单内"合法、"软链指向 /etc"被拒。
    """
    rp = os.path.realpath(path)
    if not _inside(rp, _allowed_roots()):
        raise HTTPException(400, "路径越界：realpath 不在任何技能目录内（拒绝读取）")
    return rp


async def _resolve_skill(name: str, route: Optional[str], with_body: bool) -> Dict[str, Any]:
    """找技能 → 越界闸门 → 读正文（截断/脱敏）。`/read` 与 `/invoke` 共用。

    v0.13.127 从 `/read` 原样提取（行为逐字不变）：409 带 candidates、404 带可用名提示、
    截断显式标注、正文过 scrub。抽出的理由：invoke 与 read 的差别只在「记不记账、
    带不带 caller/task」，**找路与读文件的口径必须单一出处**——各写一份必然漂移，
    而漂移的形态是「同一个技能两条链路读出不同正文」。
    """
    t0 = time.monotonic()
    try:
        cands = await asyncio.wait_for(asyncio.to_thread(_find_disk, name, route),
                                       timeout=SCAN_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise HTTPException(504, f"扫描超时 {SCAN_TIMEOUT_S}s，请重试或缩小 route")

    uniq = {}
    for c in cands:
        uniq.setdefault(c["realpath"], c)
    if not uniq:
        raise HTTPException(404, f"未找到技能 {name!r}（route={route or '全部'}）；可用名见 /api/skill/list")
    if len(uniq) > 1:
        raise HTTPException(409, {
            "error": f"技能名 {name!r} 在多个路下指向不同文件，必须带 route 指明",
            "candidates": [{"route": c["route"], "path": c["path"], "realpath": c["realpath"],
                            "via_symlink": c["via_symlink"], "bytes": c["bytes"]}
                           for c in uniq.values()]})

    it = next(iter(uniq.values()))
    rp = _guard_inside_whitelist(it["path"])
    out: Dict[str, Any] = {k: v for k, v in it.items()}
    out["realpath"] = rp
    # T-22（additive）：read 侧显式回内联资格，注入钩子取回正文后据此标注来源；
    # 既有返回键一个不改（默认 with_body=False 也照样能读资格）。
    out["inline_ok"] = bool(it.get("inline_ok"))
    out["task_type"] = bool(it.get("task_type"))
    if with_body:
        try:
            text, enc = await asyncio.to_thread(_read_text, rp)
        except OSError as e:
            raise HTTPException(500, tdai_client.scrub(f"读取失败：{type(e).__name__}: {e}")[:200])
        raw = text.encode("utf-8")
        truncated = len(raw) > READ_MAX_BYTES
        body = raw[:READ_MAX_BYTES].decode("utf-8", "replace") if truncated else text
        out["content"] = tdai_client.scrub(body)
        out["encoding"] = enc
        out["truncated"] = truncated
        if truncated:
            # 截断必须显式说出来（bytes_total 给全量大小），否则就是又一次静默少内容
            out["bytes_total"] = len(raw)
            out["note"] = (f"正文 {len(raw)}B 超过读取上限 {READ_MAX_BYTES}B，已截断；"
                           "需要全文请直接读磁盘路径")
    out["took_ms"] = round((time.monotonic() - t0) * 1000, 1)
    return out
