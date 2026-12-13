# -*- coding: utf-8 -*-
"""借鉴台（BorrowWorks）：把一个外部项目**只读地**解构成可借鉴的逻辑与契约。

【它解决什么】本机已有三件相邻工具，但都不做这件事：
  · `refscout` 是**反方向**：给定本仓一个功能模块，去 GitHub 找可借鉴的源；
  · `intake` 是**开工前的四查**：记忆/知识库/技能/情报各过一遍，只给线索；
  · `admission` 是**准入检查**：外来包能不能进生产。
缺的那一环是「手上已经有一个项目（本机目录、GitHub 仓、或别人分享的 Artifact），
我想看懂它的控制流与模块边界，提炼出**可移植的逻辑**，再和另一个项目对比」。
本模块就是这一环：`survey → digest → compare → adopt` 四阶段，全程只读。

【三引擎，能力不同，不许假装一样】
| 引擎 | 取数方式 | 能力边界 |
|---|---|---|
| `local`  | 只读遍历本机目录（`os.walk`，不跟随符号链接） | 四阶段全支持 |
| `github` | GitHub REST 只读（tree + contents），**不克隆** | 四阶段全支持；无 token 时降级并如实标注 |
| `explore`| 粘贴 Claude Explore / Artifacts 作品页或导出件 | **只有导入**：Anthropic 于 2026-12-10 上线的 Explore 是 Web/桌面 Beta，定位是 Artifacts 的发现/分享/二创，**没有公开 API**（也无仓库可读）。因此本引擎只做「导入 → 解构 → Make your own 改造指令草稿」，能力探测里固定 `ok=false` 且写明原因，而不是伪造一个接口 |

【四阶段与状态口径】
1. `survey` 只读测绘：文件/语言/角色分布、模块地图、入口候选、依赖清单、许可证判定、活跃度。
2. `digest` 结构化精读：对体量最大的若干模块抽**接口契约**（导出符号/外部依赖/边界调用/异常密度），
   再由 LLM 归纳成「职责 + 契约 + 可借鉴点」。LLM 只吃摘要（`prompt_chars` 自报），不吃全文。
3. `compare` 对标：≥2 个目标时按模块名与能力词对齐，出可比矩阵（更强/等价/互补/**不可比**）。
4. `adopt` 落地建议：每行给出「接口契约 / 最小改动面 / 验收判据 / 风险」，只产出方案，**不改任何代码**。

阶段状态记 `pass|fail|skip` 三态，`skip` 必须带原因（`need_two_targets` 之类）。
整单结论：`ready`（全 pass）/ `partial`（有 skip 或 LLM 未补全）/ `failed`（任一阶段 fail）。

【只读铁律，三重护栏】
① 目标路径先 `realpath`，再判必须在根内（挡 `../` 与符号链接逃逸）；
② 只 `open(mode='rb')` 读，本模块**没有任何写目标路径的代码**（写入只落 hub 自己的 SQLite）；
③ 有闸门用例真的去比对扫描前后目标目录的 `stat` 快照（`tests/test_borrow_l0.py`），
   不靠"我记得没写"。

【为什么先出词法版、LLM 再异步补】
与 `refscout` 同一条实测教训：免费/低价档经常 only-thinking 或超时。
所以 `digest` 的词法结果**立刻可读**（`enriched=false` 也照样给契约），
LLM 成功后在原行上补 `summary`，失败记 `llm_error` 并保留 `lexical` —— 不把"模型没回"
读成"没东西可借鉴"。

【与其它域的边界，刻意不合并】
`refscout` 的卡是「候选源清单 + 三轴分」；本模块的卡是「一个具体项目的模块地图 + 契约 + 迁移方案」。
两者都能落到技能中心，但一个回答"还能看谁"，一个回答"这个怎么拆"。共用 `llm`/`db`/`ghsettings`
三处基础设施，其余状态表各管各的（`borrow_jobs` / `borrow_targets`）。
"""
from __future__ import annotations

import base64
import concurrent.futures as futures
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import db
import ghsettings
import gwurl
import llm
import outbound
from config import config

log = logging.getLogger("agenthub.borrow")
#: 路由表刻意**不用 prefix**：`tests/test_authz_scopes.py` 用 AST 读装饰器里的字面量路径
#: 去和 `authz.WRITE_ROUTE_SCOPES` 对账，prefix 拼出来的短路径在那里对不上真实路由
#: （会报「声明对不上任何真实路由」）。与 `admission.py` 同写法。
router = APIRouter(tags=["borrow"])

#: 三引擎。顺序即前端下拉顺序；**能力差异见模块 docstring 的表**。
ENGINES: Tuple[str, ...] = ("local", "github", "explore")

#: 四阶段，顺序即约束。
STAGES: Tuple[str, ...] = ("survey", "digest", "compare", "adopt")

#: 阶段三态。`skip` 是「不该跑/跑不了」，不是通过，也不是失败。
STAGE_STATES: Tuple[str, ...] = ("pass", "fail", "skip")

#: 整单结论。`partial` 专指「跑完了但有阶段 skip 或 LLM 未补全」。
VERDICTS: Tuple[str, ...] = ("ready", "partial", "failed")

SCHEMA = "borrow/1"

#: 单次提交的目标数上限（对齐可比矩阵的可读性，不是性能限制）。
MAX_TARGETS = 5

#: 扫描硬上限：防止一次误指 `/` 把进程拖死。**超限必须自报**，不能静默截断。
LIMITS: Dict[str, int] = {
    "max_files": 6000,          # 参与统计的文件数
    "max_depth": 10,
    "max_read_bytes": 96 * 1024,   # 单文件读取上限（读头）
    "max_modules": 60,             # 模块地图保留的模块数
    "max_digest_modules": 8,       # 精读的模块数
    "max_files_per_module": 6,
    "max_gh_tree": 4000,           # GitHub tree 条目上限
    "max_gh_files": 12,            # GitHub 精读取文件数
}

#: 扫描时整目录跳过的名字（体积大且与"逻辑"无关；跳过要计数并自报）。
EXCLUDE_DIRS = frozenset({
    "node_modules", "venv", ".venv", "__pycache__", "dist", "build",
    "target", ".git", ".cache", ".next", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".tox", "coverage", "vendor", ".idea", ".vscode",
    "site-packages", ".gradle", ".terraform",
})

#: 扩展名 → 语言。
EXT_LANG: Dict[str, str] = {
    ".py": "python", ".pyi": "python", ".js": "js", ".mjs": "js", ".cjs": "js",
    ".ts": "ts", ".tsx": "ts", ".jsx": "js", ".vue": "vue", ".svelte": "svelte",
    ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin", ".rb": "ruby",
    ".php": "php", ".cs": "csharp", ".c": "c", ".h": "c", ".cc": "cpp",
    ".cpp": "cpp", ".hpp": "cpp", ".sh": "sh", ".bash": "sh", ".zsh": "sh",
    ".sql": "sql", ".css": "css", ".scss": "css", ".html": "html", ".htm": "html",
    ".yml": "yaml", ".yaml": "yaml", ".toml": "toml", ".json": "json",
    ".md": "md", ".rst": "rst", ".txt": "text",
}

#: 语言 → 代码行（用于"代码体量"而不是"文件体量"）。
CODE_LANGS = frozenset({
    "python", "js", "ts", "vue", "svelte", "go", "rust", "java", "kotlin",
    "ruby", "php", "csharp", "c", "cpp", "sh", "sql", "css", "html",
})

#: 入口候选文件名（大小写不敏感）。
ENTRY_NAMES = frozenset({
    "main.py", "__main__.py", "app.py", "server.py", "manage.py", "cli.py",
    "index.js", "index.ts", "main.js", "main.ts", "server.js", "server.ts",
    "app.js", "app.ts", "main.go", "main.rs", "program.cs", "index.html",
})

#: 许可证判定词表。**顺序有意义**：先判 copyleft，再判宽松。
_LICENSE_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("agpl", ("GNU AFFERO GENERAL PUBLIC LICENSE", "AGPL-3.0", "AGPL-3")),
    ("gpl", ("GNU GENERAL PUBLIC LICENSE", "GPL-3.0", "GPL-2.0", "GPLV3", "GPLV2")),
    ("lgpl", ("LESSER GENERAL PUBLIC LICENSE", "LGPL")),
    ("mpl", ("MOZILLA PUBLIC LICENSE", "MPL-2.0")),
    ("apache", ("APACHE LICENSE", "APACHE-2.0")),
    ("mit", ("MIT LICENSE", "PERMISSION IS HEREBY GRANTED, FREE OF CHARGE")),
    ("bsd", ("BSD 3-CLAUSE", "BSD 2-CLAUSE", "REDISTRIBUTION AND USE IN SOURCE AND BINARY")),
    ("isc", ("ISC LICENSE",)),
    ("unlicense", ("THE UNLICENSE", "UNLICENSE")),
)

_PERMISSIVE = frozenset({"apache", "mit", "bsd", "isc", "unlicense"})
_WEAK_COPYLEFT = frozenset({"lgpl", "mpl"})
_STRONG_COPYLEFT = frozenset({"gpl", "agpl"})

_PY_EXPORT_RE = re.compile(r"^(?:async\s+)?def\s+([A-Za-z_]\w*)|^class\s+([A-Za-z_]\w*)", re.M)
_PY_IMPORT_RE = re.compile(r"^(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))", re.M)
_JS_EXPORT_RE = re.compile(
    r"export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)", re.M)
_JS_FUNC_RE = re.compile(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.M)
_JS_REQUIRE_RE = re.compile(r"""(?:require\(\s*['"]([^'"]+)['"]|from\s+['"]([^'"]+)['"])""", re.M)
_GO_EXPORT_RE = re.compile(r"^(?:func|type)\s+(?:\([^)]*\)\s*)?([A-Z]\w*)", re.M)
_GO_IMPORT_RE = re.compile(r'^\s*(?:import\s+)?"([\w./-]+)"', re.M)

_BOUNDARY_RE = re.compile(
    r"\b(subprocess|Popen|os\.system|os\.popen|child_process|execSync|spawnSync|"
    r"socket|urlopen|urllib|requests\.|httpx\.|aiohttp|fetch\(|axios|"
    r"connect\(|Listen\(|accept\(|shutil\.rmtree|os\.remove|unlink|rmtree)\b")
_WRITE_IO_RE = re.compile(
    r"(open\([^)]*['\"][wa]\+?b?['\"]|write_text|write_bytes|fs\.write|writeFile|"
    r"\.to_csv\(|savefig\()")

#: 能力词切分：按非字母数字/CJK 断词，CJK 连续段整体保留（不做分词，避免引入依赖）。
_WORD_SPLIT_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


# ── 表结构（懒建：import 本模块不触碰数据库）───────────────────────────────

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS borrow_jobs (
    id TEXT PRIMARY KEY,
    engine TEXT NOT NULL,
    title TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    stage TEXT NOT NULL DEFAULT 'survey',
    note TEXT DEFAULT '',
    meta TEXT DEFAULT '',
    error TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS borrow_targets (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    name TEXT DEFAULT '',
    root TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    stage TEXT NOT NULL DEFAULT 'survey',
    stages TEXT DEFAULT '',
    survey TEXT DEFAULT '',
    digest TEXT DEFAULT '',
    adopt TEXT DEFAULT '',
    error TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_borrow_targets_job ON borrow_targets(job_id);
"""

_ensured = False
_ensure_lock = threading.Lock()


def ensure_schema() -> None:
    """幂等建表（首次调用才执行）。L0 用例不调它，故无数据库也能测纯函数。"""
    global _ensured
    if _ensured:
        return
    with _ensure_lock:
        if _ensured:
            return
        db.execute_script(_SCHEMA_SQL)
        _ensured = True


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _j(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _p(s: str, default: Any) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return default


# ── 纯函数层：状态机 ──────────────────────────────────────────────────────

def stage_index(stage: str) -> int:
    """阶段序号；未知阶段返回 -1（调用方据此判非法，不静默当第 0 阶段）。"""
    return STAGES.index(stage) if stage in STAGES else -1


def next_stage(reached: Dict[str, str]) -> Optional[str]:
    """下一个该做的阶段（纯函数）。全 pass/skip ⇒ None。

    `skip` 也算「这一站结束」——但**不许**把 skip 当 pass 写进结论，
    整单结论由 `verdict_of()` 单独算。
    """
    for name in STAGES:
        if (reached.get(name) or "pending") not in ("pass", "skip"):
            return name
    return None


def skipped_stage(reason: str) -> Dict[str, Any]:
    """构造一条 skip 记录。**reason 必填**：没有原因的 skip 与"忘了跑"无法区分。"""
    if not (reason or "").strip():
        raise ValueError("skip 必须带原因")
    return {"state": "skip", "reason": reason.strip(), "at": _now()}


def verdict_of(stages: Dict[str, Dict[str, Any]], enriched: bool = True) -> str:
    """整单结论（纯函数）。

    - 任一阶段 `fail` ⇒ `failed`（跑过且不合格）；
    - 有 `skip` 或 `enriched=false` ⇒ `partial`（有话没说完，不许读成"没问题"）；
    - 否则 `ready`。
    """
    states = [(stages.get(s) or {}).get("state", "pending") for s in STAGES]
    if "fail" in states:
        return "failed"
    if any(s != "pass" for s in states) or not enriched:
        return "partial"
    return "ready"


def stage_progress(stages: Dict[str, Dict[str, Any]]) -> int:
    """已完成阶段数（pass 或 skip），用于前端进度点。"""
    return sum(1 for s in STAGES
               if (stages.get(s) or {}).get("state") in ("pass", "skip"))


# ── 纯函数层：只读路径护栏 ────────────────────────────────────────────────

class PathGuardError(ValueError):
    """目标路径越界/不可读。**故意不继承 OSError**：这不是"读失败"，是拒绝执行。"""


def safe_target(root: str) -> str:
    """校验目标根目录：必须是已存在的目录，且 realpath 后仍在自身（挡符号链接根）。

    这里不设"白名单根"是有意的：agenthub 的定位是**本机**控制台，
    使用者就是机器主人，硬编码根目录会把 /fs/1000/ftp 之外的工作区挡在外面。
    真正的护栏在读取侧（`safe_child`）与「从不写」这两条上。
    """
    if not root or not isinstance(root, str):
        raise PathGuardError("目标为空")
    p = os.path.realpath(os.path.expanduser(root.strip()))
    if not os.path.isdir(p):
        raise PathGuardError("目标不是目录或不存在：%s" % root)
    return p


def safe_child(root: str, rel: str) -> str:
    """把相对路径拼到根上，并拒绝逃逸（`..` / 绝对路径 / 符号链接指到根外）。

    `realpath` 会把符号链接解开，所以「根内的软链指向根外」也会被这条挡住。
    """
    if not rel or rel.startswith("/") or rel.startswith("\\"):
        raise PathGuardError("只接受相对路径：%r" % rel)
    target = os.path.realpath(os.path.join(root, rel))
    prefix = root.rstrip(os.sep) + os.sep
    if target != root and not target.startswith(prefix):
        raise PathGuardError("路径逃逸：%r" % rel)
    return target


def _is_link_outside(root: str, path: str) -> bool:
    try:
        return os.path.islink(path) and not os.path.realpath(path).startswith(
            root.rstrip(os.sep) + os.sep)
    except OSError:
        return True


# ── 纯函数层：文件分类与模块地图 ──────────────────────────────────────────

def lang_of(rel: str) -> str:
    ext = os.path.splitext(rel)[1].lower()
    return EXT_LANG.get(ext, "")


def role_of(rel: str) -> str:
    """文件角色：code/test/doc/config/asset/other。

    测试与文档要单独算：它们的密度本身就是"这个项目值不值得借鉴"的信号，
    混进代码体量会把一个只有 fixtures 的仓库读成很有料。
    """
    low = rel.lower()
    base = os.path.basename(low)
    parts = low.split("/")
    if any(p in ("test", "tests", "spec", "specs", "__tests__") for p in parts[:-1]):
        return "test"
    if base.startswith("test_") or base.endswith(("_test.py", "_test.go", ".test.js",
                                                  ".test.ts", ".spec.js", ".spec.ts",
                                                  "_test.rs")):
        return "test"
    if any(p in ("doc", "docs", "documentation") for p in parts[:-1]):
        return "doc"
    if base.endswith((".md", ".rst", ".txt", ".adoc")) or base.startswith(("readme", "changelog", "license")):
        return "doc"
    if base in ("dockerfile", "makefile", ".env", "requirements.txt", "package.json",
                "pyproject.toml", "go.mod", "cargo.toml", "setup.py", "setup.cfg",
                "tsconfig.json", ".gitignore", ".dockerignore") or lang_of(rel) in ("yaml", "toml", "json"):
        return "config"
    if lang_of(rel) in CODE_LANGS:
        return "code"
    if lang_of(rel):
        return "asset"
    return "other"


def module_key(rel: str) -> str:
    """模块键：剥掉 `src/lib/app/source` 后的**一层**目录；散文件归 `(root)`。

    刻意只取一层：多一层就会把 `src/a/b/c.py` 拆成十几个只有 1 个文件的"模块"，
    对比时全是噪声；跨项目对齐也主要发生在第一层（`auth/`、`billing/`、`cli/`）。
    `pkg/`、`internal/` **刻意不剥**：它们是真实模块名（Go 的 internal 还是作用域标记），
    剥掉会把一个包的全部文件并进 `(root)`——实测踩过（`pkg/x.py` 全落 root）。
    """
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if parts and parts[0] in ("src", "lib", "app", "source") and len(parts) > 1:
        parts = parts[1:]
    if len(parts) <= 1:
        return "(root)"
    return parts[0]


def capability_tokens(key: str) -> List[str]:
    """模块键 → 归一化词元（去前后缀、拆 -_、CJK 段保留）。

    `user-service` / `UserService` / `user_service` ⇒ `{user, service}`；
    `认证` ⇒ `{认证}`（CJK 不切，避免引入分词依赖；宁可少配也不假配）。
    """
    k = re.sub(r"\.(py|js|ts|go|rs|java)$", "", key or "")
    k = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", k)
    out: List[str] = []
    for w in _WORD_SPLIT_RE.split(k):
        if not w:
            continue
        w = w.lower()
        if len(w) < 2:
            continue
        if _CJK_RUN_RE.fullmatch(w):
            out.append(w)
            continue
        for suf in ("_service", "service", "s"):
            if w.endswith(suf) and len(w) > len(suf) + 1:
                w = w[:-len(suf)]
                break
        if len(w) >= 2:
            out.append(w)
    seen, uniq = set(), []
    for w in out:
        if w not in seen:
            seen.add(w)
            uniq.append(w)
    return uniq


def license_verdict(name: str, text: str) -> Dict[str, Any]:
    """许可证判定：`permissive` / `copyleft` / `copyleft-weak` / `proprietary` / `unknown`。

    **未知必须叫 unknown**：没有 LICENSE 不等于"随便用"，也不等于"不能用"。
    这条与准入模块的立场一致——判不了就明说，不给默认值。
    """
    blob = ((name or "") + "\n" + (text or "")[:6000]).upper()
    if not blob.strip():
        return {"kind": "unknown", "spdx": "", "why": "未找到许可证文件"}
    for kind, needles in _LICENSE_RULES:
        for n in needles:
            if n.upper() in blob:
                kv = "permissive" if kind in _PERMISSIVE else (
                    "copyleft" if kind in _STRONG_COPYLEFT else (
                        "copyleft-weak" if kind in _WEAK_COPYLEFT else kind))
                return {"kind": kv, "spdx": kind.upper(), "why": "命中 %s" % n}
    if "ALL RIGHTS RESERVED" in blob or "PROPRIETARY" in blob:
        return {"kind": "proprietary", "spdx": "", "why": "声明保留所有权利"}
    return {"kind": "unknown", "spdx": "", "why": "有文件但无可识别许可条款"}


# ── 纯函数层：契约抽取 ────────────────────────────────────────────────────

def extract_contracts(text: str, lang: str) -> Dict[str, Any]:
    """从单个文件文本抽**词法契约**。纯函数、零 IO、不调模型。

    抽的是"调用方必须知道的东西"：导出符号、外部依赖、跨边界调用、异常处理密度。
    不抽语法树（不引依赖是本仓硬约束），因此结论只到"有哪些名字/哪些边界"，
    语义归 `digest` 的 LLM 部分。这一点必须写在结果里，避免下游把它当 AST。
    """
    text = text or ""
    lines = text.splitlines()
    loc = len(lines)
    exports: List[str] = []
    imports: List[str] = []
    if lang == "python":
        for m in _PY_EXPORT_RE.finditer(text):
            exports.append(m.group(1) or m.group(2))
        for m in _PY_IMPORT_RE.finditer(text):
            imports.append(m.group(1) or m.group(2))
        err = len(re.findall(r"^\s*except\b", text, re.M))
    elif lang in ("js", "ts", "vue", "svelte"):
        exports = [m.group(1) for m in _JS_EXPORT_RE.finditer(text)]
        if not exports:
            exports = [m.group(1) for m in _JS_FUNC_RE.finditer(text)][:20]
        for m in _JS_REQUIRE_RE.finditer(text):
            imports.append(m.group(1) or m.group(2))
        err = len(re.findall(r"\bcatch\b", text))
    elif lang == "go":
        exports = [m.group(1) for m in _GO_EXPORT_RE.finditer(text)]
        imports = _GO_IMPORT_RE.findall(text)
        err = len(re.findall(r"\berr\s*!=\s*nil\b", text))
    else:
        err = len(re.findall(r"\bcatch\b|\bexcept\b|\brescue\b", text))
    boundary = sorted(set(m.group(1) for m in _BOUNDARY_RE.finditer(text)))
    writes = len(_WRITE_IO_RE.findall(text))
    comment = sum(1 for ln in lines if ln.lstrip().startswith(("#", "//", "*", "/*")))
    return {
        "loc": loc,
        "exports": exports[:24],
        "imports": sorted({i.split(".")[0] for i in imports if i})[:24],
        "boundary": boundary[:12],
        "error_handlers": err,
        "write_calls": writes,
        "comment_ratio": round(comment / loc, 3) if loc else 0.0,
        "basis": "lexical",   # 明确：词法，不是 AST
    }


def merge_contracts(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """把同模块多文件的契约合并成模块级契约（去重保序）。"""
    out: Dict[str, Any] = {"files": len(items), "loc": 0, "exports": [], "imports": [],
                           "boundary": [], "error_handlers": 0, "write_calls": 0}
    for it in items:
        out["loc"] += int(it.get("loc") or 0)
        out["error_handlers"] += int(it.get("error_handlers") or 0)
        out["write_calls"] += int(it.get("write_calls") or 0)
        for f in ("exports", "imports", "boundary"):
            for v in it.get(f) or []:
                if v not in out[f]:
                    out[f].append(v)
    for f in ("exports", "imports", "boundary"):
        out[f] = out[f][:32]
    return out


def score_module(mod: Dict[str, Any]) -> Dict[str, Any]:
    """借鉴价值分（0~100）+ 理由。**分只是排序辅助，不代替判断。**

    权重刻意偏向"能不能搬"而不是"写得好不好"：契约清楚 + 依赖少 + 有测试 + 许可宽松。
    """
    score = 0
    why: List[str] = []
    loc = int(mod.get("loc") or 0)
    if 80 <= loc <= 4000:
        score += 25
        why.append("体量适中(%d 行)" % loc)
    elif loc > 4000:
        score += 10
        why.append("体量大(%d 行)，移植面宽" % loc)
    else:
        score += 15
        why.append("体量小(%d 行)" % loc)
    exports = len((mod.get("contract") or {}).get("exports") or [])
    imports = len(((mod.get("contract") or {}).get("imports")) or [])
    boundary = len(((mod.get("contract") or {}).get("boundary")) or [])
    if exports >= 3:
        score += 25
        why.append("导出面清晰(%d)" % exports)
    elif exports:
        score += 12
        why.append("导出面较少(%d)" % exports)
    else:
        why.append("无显式导出")
    if imports <= 5:
        score += 20
        why.append("外部依赖少(%d)" % imports)
    elif imports <= 12:
        score += 10
        why.append("外部依赖中等(%d)" % imports)
    else:
        why.append("外部依赖多(%d)" % imports)
    if int(mod.get("tests") or 0) > 0:
        score += 15
        why.append("有测试(%d)" % int(mod.get("tests") or 0))
    if boundary:
        score -= min(10, 2 * boundary)
        why.append("跨边界调用 %d 类(移植需替换)" % boundary)
    lic = (mod.get("license") or {}).get("kind")
    if lic == "permissive":
        score += 15
        why.append("许可宽松")
    elif lic in ("copyleft", "copyleft-weak"):
        score -= 10
        why.append("copyleft，搬运需评估")
    elif lic == "unknown":
        why.append("许可未知，不可默认可用")
    score = max(0, min(100, score))
    return {"score": score, "why": why[:6]}


# ── 纯函数层：对标矩阵 ────────────────────────────────────────────────────

def _match_kind(tokens: List[str], other: List[str]) -> str:
    if not tokens or not other:
        return "absent"
    if tokens == other:
        return "exact"
    inter = set(tokens) & set(other)
    if not inter:
        return "absent"
    return "token" if len(inter) >= min(len(tokens), len(other)) / 2 else "weak"


def compare_targets(targets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """多目标对齐（纯函数）。

    返回 `{"rows": [...], "notes": [...], "comparable": bool}`。
    **不可比必须显式**：`match=absent` 的行写「不可比」，不写「对方缺失」——
    词面无重合完全可能只是命名不同。
    """
    if len(targets) < 2:
        return {"rows": [], "notes": ["少于两个目标：无从对比"],
                "comparable": False, "reason": "need_two_targets"}
    idx = []
    for t in targets:
        mods = (t.get("survey") or {}).get("modules") or []
        idx.append({m.get("key"): m for m in mods if m.get("key")})
    rows: List[Dict[str, Any]] = []
    seen = set()
    for i, t in enumerate(targets):
        for m in (t.get("survey") or {}).get("modules") or []:
            key = m.get("key")
            if not key or key in seen:
                continue
            seen.add(key)
            tokens = capability_tokens(key)
            cells = []
            present = 0
            for j, other in enumerate(idx):
                hit, kind = None, "absent"
                for okey, omod in other.items():
                    k = _match_kind(tokens, capability_tokens(okey))
                    if k == "exact" or (k == "token" and kind != "exact"):
                        hit, kind = omod, k
                    if k == "exact":
                        break
                if hit:
                    present += 1
                cells.append({
                    "target": targets[j].get("name") or targets[j].get("ref"),
                    "match": kind,
                    "loc": int(hit.get("loc") or 0) if hit else 0,
                    "exports": len(((hit or {}).get("contract") or {}).get("exports") or []),
                })
            verdict = "不可比" if present < 2 else (
                "等价" if all(c["match"] in ("exact", "token") for c in cells) else "部分重合")
            rows.append({"capability": key, "tokens": tokens, "cells": cells,
                         "verdict": verdict})
    rows.sort(key=lambda r: (-sum(1 for c in r["cells"] if c["match"] != "absent"),
                             r["capability"]))
    return {"rows": rows[:80], "notes": [], "comparable": True}


def adopt_rows(compared: Dict[str, Any], targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把对比矩阵翻成「从谁借什么、怎么验收」（纯函数，只出方案不改代码）。"""
    out: List[Dict[str, Any]] = []
    names = [t.get("name") or t.get("ref") for t in targets]
    for row in (compared.get("rows") or [])[:40]:
        cells = row.get("cells") or []
        present = [c for c in cells if c.get("match") != "absent"]
        if len(present) != 1:
            continue                     # 双方都有或都没有 ⇒ 不是"借鉴"场景
        src = present[0]
        out.append({
            "capability": row["capability"],
            "borrow_from": src["target"],
            "counterparts": [c["target"] for c in cells if c is not src],
            "contract": "沿用 %s 的导出面与调用时序；先复制签名与错误语义，再改数据源" % src["target"],
            "minimal_surface": "只新增一个适配层模块，不改调用方现有函数签名",
            "acceptance": [
                "新增 L0 用例 ≥3 条：正常路径 1、边界 1、失败路径 1",
                "对外契约用同一组名字（导出符号与 %s 对齐）" % src["target"],
                "失败路径必须可判：错误类型/文案与来源项目一致或显式记录差异",
            ],
            "risks": ["许可证与依赖需复核（来源：%s）" % src["target"]],
        })
    return out


# ── 纯函数层：报告渲染 ────────────────────────────────────────────────────

def render_report(job: Dict[str, Any], targets: List[Dict[str, Any]]) -> str:
    """把一次任务渲染成可复制的 Markdown（纯函数）。"""
    lines: List[str] = []
    lines.append("# 借鉴评估：%s" % (job.get("title") or job.get("id")))
    lines.append("")
    lines.append("- 引擎：`%s`　结论：**%s**　阶段：%s" % (
        job.get("engine"), job.get("status"),
        " → ".join(STAGES)))
    lines.append("- 生成时间：%s（as of，引用前请回原文复核）" % job.get("created_at"))
    lines.append("")
    for t in targets:
        sv = t.get("survey") or {}
        lines.append("## %s　`%s`" % (t.get("name") or t.get("ref"), t.get("kind")))
        lines.append("")
        meta = sv.get("stats") or {}
        lines.append("- 文件 %s（跳过 %s）｜代码行 %s｜模块 %s" % (
            meta.get("files", 0), meta.get("skipped_total", 0),
            meta.get("code_loc", 0), len(sv.get("modules") or [])))
        lic = sv.get("license") or {}
        lines.append("- 许可证：%s %s" % (lic.get("kind", "unknown"), lic.get("spdx", "")))
        deps = sv.get("deps") or []
        if deps:
            lines.append("- 依赖（%d）：%s" % (len(deps), "、".join(deps[:12])))
        entries = sv.get("entrypoints") or []
        if entries:
            lines.append("- 入口候选：%s" % "、".join(entries[:6]))
        mods = (sv.get("modules") or [])[:8]
        if mods:
            lines.append("")
            lines.append("| 模块 | 代码行 | 文件 | 测试 | 导出 | 借鉴分 |")
            lines.append("|---|---|---|---|---|---|")
            for m in mods:
                lines.append("| %s | %s | %s | %s | %s | %s |" % (
                    m.get("key"), m.get("loc", 0), m.get("files", 0), m.get("tests", 0),
                    len(((m.get("contract") or {}).get("exports")) or []),
                    (m.get("score") or {}).get("score", 0)))
        dg = t.get("digest") or {}
        if dg.get("summary"):
            lines.append("")
            lines.append("**逻辑摘要**（%s%s）：%s" % (
                "LLM 归纳" if dg.get("enriched") else "词法兜底",
                ("，模型 " + dg["llm_model"]) if dg.get("llm_model") else "",
                dg.get("summary")))
        if dg.get("llm_error"):
            lines.append("")
            lines.append("> LLM 未补全：`%s`（词法结果仍有效）" % dg["llm_error"])
        stages = t.get("stages") or {}
        skips = ["%s：%s" % (k, v.get("reason")) for k, v in stages.items()
                 if (v or {}).get("state") == "skip"]
        if skips:
            lines.append("")
            lines.append("**跳过项**：" + "；".join(skips))
        lines.append("")
    comp = job.get("meta") or {}
    compared = comp.get("compare") or {}
    if compared.get("rows"):
        lines.append("## 对标矩阵")
        lines.append("")
        lines.append("| 能力 | 判定 | " + " | ".join(
            str(t.get("name") or t.get("ref")) for t in targets) + " |")
        lines.append("|---|---|" + "---|" * len(targets))
        for r in compared["rows"][:25]:
            cells = " | ".join(
                ("%s(%s)" % (c.get("match"), c.get("loc")) if c.get("match") != "absent" else "—")
                for c in r.get("cells") or [])
            lines.append("| %s | %s | %s |" % (r.get("capability"), r.get("verdict"), cells))
        lines.append("")
    for t in targets:
        plan = t.get("adopt") or {}
        if not plan:
            continue
        lines.append("## 落地方案 · %s" % (t.get("name") or t.get("ref")))
        lines.append("")
        if plan.get("note"):
            lines.append("> %s" % plan["note"])
            lines.append("")
        for item in plan.get("items") or []:
            lines.append("### %s ← %s" % (item["capability"], item["borrow_from"]))
            lines.append("")
            lines.append("- 契约：%s" % item["contract"])
            lines.append("- 最小改动面：%s" % item["minimal_surface"])
            for acc in item.get("acceptance") or []:
                lines.append("- 验收：%s" % acc)
            for r in item.get("risks") or []:
                lines.append("- 风险：%s" % r)
            lines.append("")
    lines.append("---")
    lines.append("只读声明：本次评估未修改任何目标项目文件；引用本报告结论前请回原文复核。")
    return "\n".join(lines)


# ── IO 层：本机只读扫描 ───────────────────────────────────────────────────

def _read_head(path: str, limit: int) -> str:
    """只读打开，读前 limit 字节。**任何模式下都不带写标志。**"""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(limit)
        return raw.decode("utf-8", "replace")
    except OSError:
        return ""


def _walk(root: str) -> Tuple[List[Dict[str, Any]], Dict[str, int], List[str]]:
    """遍历目标目录，返回 (files, skipped, notes)。

    `followlinks=False` + 每个条目判 `islink`：符号链接目录不进（防环），
    软链文件只计数不读（可能指到根外）。
    """
    files: List[Dict[str, Any]] = []
    skipped: Dict[str, int] = {}
    notes: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
        if depth >= LIMITS["max_depth"]:
            dirnames[:] = []
            skipped["depth"] = skipped.get("depth", 0) + 1
            continue
        keep = []
        for d in dirnames:
            if d in EXCLUDE_DIRS:
                skipped[d] = skipped.get(d, 0) + 1
            elif d.startswith(".") and d not in (".claude",):
                skipped[".hidden"] = skipped.get(".hidden", 0) + 1
            else:
                keep.append(d)
        dirnames[:] = keep
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if _is_link_outside(root, full):
                skipped["symlink"] = skipped.get("symlink", 0) + 1
                continue
            try:
                st = os.stat(full)
            except OSError:
                skipped["unreadable"] = skipped.get("unreadable", 0) + 1
                continue
            if not os.path.isfile(full):
                continue
            files.append({"rel": rel, "size": st.st_size, "lang": lang_of(rel),
                          "role": role_of(rel)})
            if len(files) >= LIMITS["max_files"]:
                notes.append("文件数达上限 %d，其余未计入" % LIMITS["max_files"])
                return files, skipped, notes
    return files, skipped, notes


def _read_deps(root: str, files: List[Dict[str, Any]]) -> List[str]:
    """依赖清单读取（只读少量清单文件，不做依赖解析）。"""
    deps: List[str] = []
    wanted = {"requirements.txt", "pyproject.toml", "package.json", "go.mod",
              "cargo.toml", "requirements-dev.txt", "setup.py"}
    for f in files:
        base = os.path.basename(f["rel"]).lower()
        if base not in wanted or f["size"] > 64 * 1024:
            continue
        txt = _read_head(safe_child(root, f["rel"]), 64 * 1024)
        if base == "package.json":
            try:
                data = json.loads(txt)
            except ValueError:
                continue
            deps += list((data.get("dependencies") or {}).keys())
            deps += list((data.get("devDependencies") or {}).keys())
        elif base == "go.mod":
            deps += re.findall(r"^\s+([\w./-]+)\s+v", txt, re.M)
        elif base in ("pyproject.toml", "cargo.toml"):
            deps += re.findall(r'^\s*([A-Za-z0-9_.-]+)\s*=\s*["\'{]', txt, re.M)[:40]
        else:
            for ln in txt.splitlines():
                ln = ln.split("#")[0].strip()
                if ln and not ln.startswith("-"):
                    deps.append(re.split(r"[<>=!\[; ]", ln)[0])
    seen, out = set(), []
    for d in deps:
        d = (d or "").strip()
        if d and d.lower() not in seen:
            seen.add(d.lower())
            out.append(d)
    return out[:40]


def _git_last_commit(root: str) -> str:
    """最近提交时间（只读 `git log`，失败就是空——不伪造活跃度）。"""
    try:
        import subprocess
        p = subprocess.run(["git", "--no-pager", "-C", root, "log", "-1",
                            "--format=%cI"], capture_output=True, timeout=6)
        return p.stdout.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def survey_local(root: str) -> Dict[str, Any]:
    """阶段 1（本机）：只读测绘。"""
    real = safe_target(root)
    files, skipped, notes = _walk(real)
    mods: Dict[str, Dict[str, Any]] = {}
    code_loc = 0
    test_files = 0
    lang_bytes: Dict[str, int] = {}
    for f in files:
        if f["role"] == "test":
            test_files += 1
        if f["lang"]:
            lang_bytes[f["lang"]] = lang_bytes.get(f["lang"], 0) + f["size"]
        key = module_key(f["rel"])
        m = mods.setdefault(key, {"key": key, "files": 0, "loc": 0, "tests": 0,
                                  "bytes": 0, "langs": {}})
        m["files"] += 1
        m["bytes"] += f["size"]
        if f["role"] == "test":
            m["tests"] += 1
        if f["lang"] in CODE_LANGS and f["size"] <= LIMITS["max_read_bytes"]:
            txt = _read_head(safe_child(real, f["rel"]), LIMITS["max_read_bytes"])
            n = txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
            m["loc"] += n
            code_loc += n
            m["langs"][f["lang"]] = m["langs"].get(f["lang"], 0) + n
    lic_text = ""
    lic_name = ""
    for f in files:
        if os.path.basename(f["rel"]).lower().startswith("license"):
            lic_name = f["rel"]
            lic_text = _read_head(safe_child(real, f["rel"]), 6000)
            break
    module_list = sorted(mods.values(), key=lambda m: -m["loc"])[:LIMITS["max_modules"]]
    for m in module_list:
        m["langs"] = dict(sorted(m["langs"].items(), key=lambda kv: -kv[1])[:3])
    entries = [f["rel"] for f in files
               if os.path.basename(f["rel"]).lower() in ENTRY_NAMES][:8]
    return {
        "engine": "local",
        "root": real,
        "as_of": _now(),
        "stats": {
            "files": len(files),
            "bytes": sum(f["size"] for f in files),
            "code_loc": code_loc,
            "test_files": test_files,
            "skipped_total": sum(skipped.values()),
        },
        "skipped": skipped,
        "notes": notes,
        "langs": dict(sorted(lang_bytes.items(), key=lambda kv: -kv[1])[:8]),
        "entrypoints": entries,
        "deps": _read_deps(real, files),
        "license": license_verdict(lic_name, lic_text),
        "activity": {"last_commit": _git_last_commit(real)},
        "modules": module_list,
        "_files": files,   # 内部用，落库前剔除
    }


def digest_local(root: str, survey: Dict[str, Any]) -> Dict[str, Any]:
    """阶段 2（本机）：对体量最大的模块抽契约（纯词法，零模型）。"""
    real = survey.get("root") or safe_target(root)
    files = survey.get("_files") or []
    by_mod: Dict[str, List[Dict[str, Any]]] = {}
    for f in files:
        by_mod.setdefault(module_key(f["rel"]), []).append(f)
    picked = sorted((survey.get("modules") or []), key=lambda m: -m["loc"])[:LIMITS["max_digest_modules"]]
    details: List[Dict[str, Any]] = []
    for m in picked:
        key = m["key"]
        cand = [f for f in by_mod.get(key, []) if f["role"] == "code"]
        cand.sort(key=lambda f: -f["size"])
        items: List[Dict[str, Any]] = []
        for f in cand[:LIMITS["max_files_per_module"]]:
            if f["size"] > LIMITS["max_read_bytes"]:
                continue
            txt = _read_head(safe_child(real, f["rel"]), LIMITS["max_read_bytes"])
            items.append(extract_contracts(txt, f["lang"]))
        if not items:
            continue
        contract = merge_contracts(items)
        enriched = dict(m)
        enriched["contract"] = contract
        enriched["license"] = survey.get("license") or {}
        enriched["score"] = score_module(enriched)
        details.append(enriched)
    return {
        "enriched": False,
        "basis": "lexical",
        "modules": details,
        "files_read": sum(1 for m in details for _ in [0]),
        "as_of": _now(),
    }


# ── IO 层：GitHub 只读 ────────────────────────────────────────────────────

def _token() -> str:
    """GitHub token：DB（设置页）→ env → token 文件首行。与 refscout 同源同序。"""
    tok = ""
    try:
        tok = ghsettings.db_get("token") or os.getenv("GITHUB_TOKEN", "")
    except Exception:
        tok = os.getenv("GITHUB_TOKEN", "")
    if not tok:
        try:
            tok = ghsettings.token_file().read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
        except (OSError, IndexError):
            tok = ""
    return (tok or "").strip()


def _gh_get(path: str, token: str, timeout: int = 20) -> Tuple[Any, str]:
    """GitHub REST GET。返回 (data, error)。**只读**，永不 POST。"""
    url = "https://api.github.com" + path
    reason = outbound.blocked_reason("api.github.com")
    if reason:
        return None, "出站被拦：%s" % reason
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "agenthub-borrow/1",
    } | ({"Authorization": "Bearer " + token} if token else {}))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp), ""
    except urllib.error.HTTPError as exc:
        return None, "HTTP%d" % exc.code
    except Exception as exc:            # noqa: BLE001 —— 网络错误类型多，统一收敛成自报字符串
        return None, type(exc).__name__


def parse_gh_ref(ref: str) -> Tuple[str, str, str]:
    """`owner/repo[/ref]` 或完整 URL → (owner, repo, ref)。非法抛 ValueError。"""
    s = (ref or "").strip()
    m = re.search(r"github\.com[/:]([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/tree/([\w./-]+))?/?$", s)
    if m:
        return m.group(1), m.group(2), m.group(3) or ""
    m = re.match(r"^([\w.-]+)/([\w.-]+?)(?:@([\w./-]+))?$", s)
    if m:
        return m.group(1), m.group(2), m.group(3) or ""
    raise ValueError("无法解析 GitHub 目标：%r（要 owner/repo 或完整 URL）" % ref)


def survey_github(ref: str) -> Dict[str, Any]:
    """阶段 1（GitHub）：REST 只读取 tree + 仓库元数据，不克隆。"""
    owner, repo, want = parse_gh_ref(ref)
    tok = _token()
    degraded: List[str] = []
    if not tok:
        degraded.append("no_token（匿名限额 60/h，可能 403）")
    data, err = _gh_get("/repos/%s/%s" % (owner, repo), tok)
    if err:
        raise ValueError("GitHub 仓库读取失败：%s" % err)
    branch = data.get("default_branch") or "main"
    sha = ((data.get("pushed_at") or "")[:19] or "")
    tree, terr = _gh_get("/repos/%s/%s/git/trees/%s?recursive=1"
                         % (owner, repo, urllib.parse.quote(want or branch)), tok)
    if terr:
        raise ValueError("GitHub tree 读取失败：%s" % terr)
    entries = [e for e in (tree.get("tree") or []) if e.get("type") == "blob"]
    truncated = bool(tree.get("truncated"))
    if truncated:
        degraded.append("tree_truncated（GitHub 返回被截断）")
    if len(entries) > LIMITS["max_gh_tree"]:
        entries = entries[:LIMITS["max_gh_tree"]]
        degraded.append("tree_capped（仅前 %d 个文件）" % LIMITS["max_gh_tree"])
    mods: Dict[str, Dict[str, Any]] = {}
    langs: Dict[str, int] = {}
    for e in entries:
        rel = e.get("path") or ""
        size = int(e.get("size") or 0)
        lang = lang_of(rel)
        role = role_of(rel)
        if lang:
            langs[lang] = langs.get(lang, 0) + size
        key = module_key(rel)
        m = mods.setdefault(key, {"key": key, "files": 0, "loc": 0, "tests": 0,
                                  "bytes": 0, "langs": {}})
        m["files"] += 1
        m["bytes"] += size
        if role == "test":
            m["tests"] += 1
        if lang in CODE_LANGS:
            # tree 只给字节数：按 40 字节/行估，并**标注是估算**
            est = max(1, size // 40) if size else 0
            m["loc"] += est
            m["langs"][lang] = m["langs"].get(lang, 0) + est
    module_list = sorted(mods.values(), key=lambda m: -m["loc"])[:LIMITS["max_modules"]]
    for m in module_list:
        m["langs"] = dict(sorted(m["langs"].items(), key=lambda kv: -kv[1])[:3])
        m["loc_estimated"] = True
    lic = data.get("license") or {}
    return {
        "engine": "github",
        "root": "%s/%s" % (owner, repo),
        "ref": (want or branch),
        "head_sha": (tree.get("sha") or ""),
        "as_of": _now(),
        "stats": {"files": len(entries), "bytes": int(data.get("size") or 0) * 1024,
                  "code_loc": sum(m["loc"] for m in module_list),
                  "test_files": sum(m["tests"] for m in module_list),
                  "skipped_total": 0},
        "skipped": {},
        "notes": ["代码行按 40 字节/行估算（tree 只给字节数）"],
        "langs": dict(sorted(langs.items(), key=lambda kv: -kv[1])[:8]),
        "entrypoints": [e["path"] for e in entries
                        if os.path.basename(e.get("path") or "").lower() in ENTRY_NAMES][:8],
        "deps": [],
        "license": {"kind": "permissive" if (lic.get("spdx_id") or "") in
                    ("MIT", "Apache-2.0", "BSD-3-Clause", "ISC") else
                    ("copyleft" if lic.get("spdx_id") else "unknown"),
                    "spdx": lic.get("spdx_id") or "", "why": "GitHub license 字段"},
        "activity": {"last_commit": sha, "pushed_at": data.get("pushed_at") or "",
                     "stars": data.get("stargazers_count")},
        "modules": module_list,
        "degraded": degraded,
        "_entries": entries,
    }


def digest_github(survey: Dict[str, Any]) -> Dict[str, Any]:
    """阶段 2（GitHub）：按需拉少量文件文本（contents API），其余不读。"""
    owner, repo, _ = parse_gh_ref(survey.get("root") or "")
    tok = _token()
    ref = survey.get("ref") or ""
    entries = survey.get("_entries") or []
    picked = sorted((survey.get("modules") or []), key=lambda m: -m["loc"])[:LIMITS["max_digest_modules"]]
    details: List[Dict[str, Any]] = []
    read = 0
    errors: List[str] = []
    for m in picked:
        key = m["key"]
        cand = [e for e in entries
                if module_key(e.get("path") or "") == key
                and lang_of(e.get("path") or "") in CODE_LANGS
                and int(e.get("size") or 0) <= 64 * 1024]
        cand.sort(key=lambda e: -int(e.get("size") or 0))
        items: List[Dict[str, Any]] = []
        for e in cand[:3]:
            if read >= LIMITS["max_gh_files"]:
                break
            path = "/repos/%s/%s/contents/%s?ref=%s" % (
                owner, repo, urllib.parse.quote(e["path"]), urllib.parse.quote(ref))
            data, err = _gh_get(path, tok)
            read += 1
            if err:
                errors.append("%s:%s" % (e["path"], err))
                continue
            try:
                txt = base64.b64decode((data or {}).get("content") or "").decode("utf-8", "replace")
            except Exception:
                continue
            items.append(extract_contracts(txt, lang_of(e["path"])))
        if not items:
            continue
        enriched = dict(m)
        enriched["contract"] = merge_contracts(items)
        enriched["license"] = survey.get("license") or {}
        enriched["score"] = score_module(enriched)
        details.append(enriched)
    return {"enriched": False, "basis": "lexical", "modules": details,
            "files_read": read, "errors": errors[:6], "as_of": _now()}


# ── IO 层：Claude Explore 导入 ────────────────────────────────────────────

_EXPLORE_META_RE = re.compile(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)', re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_H1_RE = re.compile(r"^#\s+(.+)$", re.M)


def fetch_explore_url(url: str, timeout: int = 15) -> Tuple[str, List[str]]:
    """尽力抓公开作品页 HTML（无登录、无凭据），返回 (text, degraded)。

    **必须自报降级**：Explore 是前端渲染的 Beta 页，抓到的可能只是壳 HTML，
    解析出来的字段会很少。这不是"抓失败"，而是"这个地址没有可解析的静态内容"，
    所以如实返回 degraded 让调用方决定是否让人工粘贴。
    """
    reason = outbound.check_url(url, require_https=True)
    if reason:
        raise ValueError("地址不可取：%s" % reason)
    req = urllib.request.Request(url, headers={"User-Agent": "agenthub-borrow/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(600 * 1024)
        text = raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise ValueError("取页失败：HTTP%d" % exc.code)
    except Exception as exc:            # noqa: BLE001
        raise ValueError("取页失败：%s" % type(exc).__name__)
    degraded = ["fetched_via_http（HTML 可能是前端壳，字段可能缺失）"]
    if len(text) < 2000:
        degraded.append("page_shell_only（页面过短，建议改用人工粘贴）")
    return text, degraded


def parse_explore(payload: str) -> Dict[str, Any]:
    """解析 Explore/Artifacts 作品页（HTML 或 Markdown 粘贴）。

    只做**词面**抽取：标题、描述、代码块数量、外连主机、数据连接迹象。
    这不是抓取器——Explore 无公开 API，本函数不请求任何地址。
    """
    text = payload or ""
    if not text.strip():
        raise ValueError("导入内容为空")
    title = ""
    m = _TITLE_RE.search(text)
    if m:
        title = re.sub(r"\s+", " ", m.group(1)).strip()
    if not title:
        m = _H1_RE.search(text)
        if m:
            title = m.group(1).strip()
    desc = ""
    m = _EXPLORE_META_RE.search(text)
    if m:
        desc = m.group(1).strip()
    if not desc:
        for ln in text.splitlines():
            ln = ln.strip()
            if ln and not ln.startswith(("<", "#", "```", "|", "-")):
                desc = ln[:200]
                break
    code_blocks = max(len(re.findall(r"```", text)) // 2, len(re.findall(r"<pre", text, re.I)))
    hosts = sorted({h.lower() for h in re.findall(r"https?://([\w.-]+)", text)
                    if not h.lower().endswith(("anthropic.com", "claude.ai"))})
    connects = bool(re.search(r"connector|api[_ -]?key|fetch\(|webhook|数据连接", text, re.I))
    return {
        "engine": "explore",
        "title": title or "(无标题作品)",
        "description": desc,
        "code_blocks": code_blocks,
        "hosts": hosts[:8],
        "connects_external": connects,
        "chars": len(text),
        "as_of": _now(),
        "basis": "manual_import",
        "degraded": ["no_public_api（Explore 为 2026-12-10 上线的 Web/桌面 Beta，无程序化接口）"],
    }


def explore_plan(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """给「Make your own」写一段可直接粘进 Claude 的改造指令草稿（纯函数）。"""
    title = parsed.get("title") or "该作品"
    lines = [
        "请以「%s」为参照，做一份**只借鉴逻辑**的私有版本：" % title,
        "",
        "1. 先复述它的输入、输出、状态与失败路径（不要开始写代码）；",
        "2. 列出它依赖的外部数据/连接器：%s；" % (
            "、".join(parsed.get("hosts") or []) or "无外连" ),
        "3. 用我的场景替换数据源，保持接口形状不变；",
        "4. 明确不需要的部分，并给出理由；",
        "5. 最后给验收清单：正常路径 / 边界 / 失败路径各一条。",
        "",
        "约束：不复制其源码或文案；不复用其凭据；不引入新的外部依赖。",
    ]
    return {
        "note": "Explore 无公开 API，本方案为导入式推断；粘贴到 Claude 的「Make your own」使用。",
        "items": [{
            "capability": title,
            "borrow_from": "Claude Explore 作品",
            "contract": "沿用其输入/输出/状态形状；外部连接改为本机可用来源",
            "minimal_surface": "单个 Artifact 原型，不接入生产",
            "acceptance": ["正常路径可跑通", "边界输入有明确提示", "失败路径不静默"],
            "risks": ["作品未经 Anthropic 逐项验证，关联账号前先看它要访问什么"],
        }],
        "prompt_draft": "\n".join(lines),
    }


def digest_explore(parsed: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "enriched": False,
        "basis": "manual_import",
        "modules": [{
            "key": parsed.get("title") or "(explore)",
            "loc": 0,
            "files": int(parsed.get("code_blocks") or 0),
            "tests": 0,
            "contract": {"files": int(parsed.get("code_blocks") or 0), "loc": 0,
                         "exports": [], "imports": parsed.get("hosts") or [],
                         "boundary": [], "error_handlers": 0, "write_calls": 0},
            "license": {"kind": "unknown", "spdx": "", "why": "作品页未声明许可"},
            "score": {"score": 40, "why": ["可读的界面与数据形状", "无源码，仅逻辑参考"]},
        }],
        "summary": parsed.get("description") or "",
        "as_of": _now(),
    }


# ── LLM 归纳（可选增强；失败不算阶段失败）─────────────────────────────────

def _llm_text(prompt: str, model: str, timeout: int, max_tokens: int = 1400) -> Tuple[str, str]:
    """同步调 Anthropic 兼容网关，返回 (text, error)。

    与 `refscout_collect._llm_text` 同源同写法，但**刻意不 import 那个私有函数**：
    跨域引私有名会把两个域的发布节奏绑在一起。地址与凭据仍只认 `llm` 模块这一处真源。
    """
    base = (llm.BASE_URL or "").rstrip("/")
    key = llm.API_KEY
    if not base:
        return "", "no-base"
    if not key:
        return "", "no-key"
    body = json.dumps({"model": model, "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
               "Authorization": "Bearer " + key}
    req = urllib.request.Request(gwurl.messages(base), data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
        text = "".join((b.get("text", "") for b in data.get("content", [])))
        return text, ("" if text else "only-thinking")
    except urllib.error.HTTPError as exc:
        return "", "HTTP%d" % exc.code
    except Exception as exc:            # noqa: BLE001
        return "", type(exc).__name__


def _llm_text_any(prompt: str, timeout: int = 45) -> Tuple[str, str, str, List[str]]:
    """按证据梯次试模型 × max_tokens，返回 (text, error, model, tries)。

    为什么是「梯次」而不是「单档 + 兜底」：2026-12-13 真机取证（同一网关、同一把 key、
    **同一段 prompt**）：
      · `workbuddy/deepseek-v4.1-flash` + max_tokens=1400 ⇒ **HTTP401**
        （报 "WorkBuddy refused this account's sign-in"）；
      · 同模型 + max_tokens=900 ⇒ **HTTP200**，正常出 JSON；
      · `dumate/deepseek-v4-flash-0731` ⇒ HTTP429（用户级限流）。
    也就是说 401 不是凭据坏了（900 能过），而是这一档在大输出预算下被上游拒；
    把「降预算重试」省掉，就会把一个**可恢复**的失败记成终态（首轮跑批正是如此）。
    `no-key`/`no-base` 是配置缺失，换档也没用 ⇒ 立刻返回。
    """
    ladder = ((llm.memory_model(), 1400), (llm.memory_model(), 1200),
              (llm.memory_model(), 900), (llm.free_fallback_model(), 900))
    tries: List[str] = []
    last_err, last_model = "empty", ""
    for model, max_tokens in ladder:
        if not model:
            continue
        last_model = model
        text, err = _llm_text(prompt, model=model, timeout=timeout, max_tokens=max_tokens)
        tries.append("%s@%d:%s" % (model, max_tokens, err or "ok"))
        if (text or "").strip():
            return text, "", model, tries
        last_err = err or "empty"
        if err in ("no-key", "no-base"):
            return "", err, model, tries
    return "", last_err, last_model, tries


def _digest_summary_prompt(name: str, modules: List[Dict[str, Any]]) -> str:
    """把**摘要**（不是源码）拼成提示词。`prompt_chars` 会在结果里自报。"""
    rows = []
    for m in modules[:6]:
        c = m.get("contract") or {}
        rows.append({
            "module": m.get("key"),
            "loc": m.get("loc"),
            "exports": (c.get("exports") or [])[:6],
            "imports": (c.get("imports") or [])[:6],
            "boundary": (c.get("boundary") or [])[:5],
            "tests": m.get("tests"),
        })
    return (
        "你是代码结构与契约分析员。下面是项目「%s」的**词法摘要**（不是源码），"
        "请只依据它归纳，不要臆造不存在的文件或类名。\n"
        "输出严格 JSON：{\"summary\":\"120 字以内的整体逻辑\","
        "\"borrow\":[{\"module\":\"...\",\"duty\":\"...\",\"contract\":\"...\","
        "\"risk\":\"...\"}]}\n摘要：%s" % (name, json.dumps(rows, ensure_ascii=False))
    )


def enrich_digest(name: str, digest: Dict[str, Any]) -> Dict[str, Any]:
    """给 digest 补 LLM 归纳。失败**不改** `basis`，只记 `llm_error`。"""
    mods = digest.get("modules") or []
    if not mods:
        digest.update({"enriched": False, "llm_error": "no_modules"})
        return digest
    prompt = _digest_summary_prompt(name, mods)
    text, err, used, tries = _llm_text_any(prompt, timeout=45)
    digest["prompt_chars"] = len(prompt)
    digest["llm_model"] = used
    digest["llm_tries"] = tries
    if err or not text.strip():
        digest["enriched"] = False
        digest["llm_error"] = err or "empty"
        return digest
    obj = None
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
        except ValueError:
            obj = None
    if not isinstance(obj, dict):
        # 截断打捞（与 refscout 的 _json_block 同一教训）：输出预算紧时 JSON 会从**字符串中间**
        # 断掉，严格解析必然失败。只要 `summary` 已经写出来就收下它 —— 丢掉的是几条
        # 模块注解，不是整轮归纳。**不许**把「截断的 JSON」当成完整结果：`salvaged` 明确置位。
        mm = re.search(r'"summary"\s*:\s*"([^"]{4,600})', text)
        if not mm:
            digest["enriched"] = False
            digest["llm_error"] = "unparsable"
            digest["raw_head"] = text[:300]
            return digest
        digest["enriched"] = True
        digest["salvaged"] = True
        digest["summary"] = mm.group(1)[:600]
        digest["llm_error"] = ""
        return digest
    by_key = {b.get("module"): b for b in (obj.get("borrow") or []) if isinstance(b, dict)}
    for mod in mods:
        note = by_key.get(mod.get("key"))
        if note:
            mod["llm_note"] = {k: note.get(k) for k in ("duty", "contract", "risk")}
    digest["enriched"] = True
    digest["summary"] = str(obj.get("summary") or "")[:600]
    return digest


# ── 任务编排（线程池；DB 行是唯一真相）────────────────────────────────────

_POOL = futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="borrow")
_INFLIGHT: set = set()
_INFLIGHT_LOCK = threading.Lock()


def _clean(survey: Dict[str, Any]) -> Dict[str, Any]:
    """落库前剔除内部字段（下划线开头）。"""
    return {k: v for k, v in survey.items() if not k.startswith("_")}


def _set_job(job_id: str, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    cols = ", ".join("%s=?" % k for k in fields)
    db.execute("UPDATE borrow_jobs SET %s WHERE id=?" % cols,
               tuple(fields.values()) + (job_id,))


def _set_target(tid: str, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    for k in ("stages", "survey", "digest", "adopt"):
        if k in fields and not isinstance(fields[k], str):
            fields[k] = _j(fields[k])
    cols = ", ".join("%s=?" % k for k in fields)
    db.execute("UPDATE borrow_targets SET %s WHERE id=?" % cols,
               tuple(fields.values()) + (tid,))


def _stage_mark(tid: str, name: str, rec: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """记一个阶段结果。

    **必须从库里读当前 `stages` 再合并**，不能吃调用方手里的局部字典：
    实测踩过——第一个阶段用 `{}` 写进库后，调用方那个局部变量仍是 `{}`，
    第二个阶段再写就把 `survey` 整条覆盖掉，最后只剩 digest/adopt 两条，
    而阅读侧完全看不出丢过（`stage` 列还停在 `survey`）。
    以库为准还顺带修好了「compare 在另一轮循环里算、adopt 在第三轮里写」的跨轮丢写。
    """
    rows = db.query("SELECT stages FROM borrow_targets WHERE id=?", (tid,))
    stages = _p(rows[0]["stages"] if rows else "", {})
    stages[name] = dict(rec, at=_now())
    _set_target(tid, stages=stages)
    db.execute("UPDATE borrow_targets SET stage=? WHERE id=?",
               (next_stage(stages) or STAGES[-1], tid))
    return stages


def create_job(engine: str, targets: List[Dict[str, str]], title: str = "",
               note: str = "", meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """建任务 + 投线程池。返回任务行（含 targets 骨架）。"""
    ensure_schema()
    if engine not in ENGINES:
        raise ValueError("未知引擎 %r（可用 %s）" % (engine, "/".join(ENGINES)))
    if not targets:
        raise ValueError("至少一个目标")
    if len(targets) > MAX_TARGETS:
        raise ValueError("目标数上限 %d" % MAX_TARGETS)
    for t in targets:
        if engine == "local":
            t["root"] = safe_target(t.get("ref") or "")
        elif engine == "github":
            parse_gh_ref(t.get("ref") or "")
        else:
            if not (t.get("text") or t.get("ref")):
                raise ValueError("explore 引擎需要粘贴作品页内容")
    job_id = "bw-" + uuid.uuid4().hex[:10]
    now = _now()
    db.execute(
        "INSERT INTO borrow_jobs(id,engine,title,status,stage,note,meta,error,created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (job_id, engine, title or (targets[0].get("ref") or "")[:80], "queued",
         "survey", note, _j(meta or {}), "", now, now))
    for t in targets:
        tid = "bt-" + uuid.uuid4().hex[:10]
        db.execute(
            "INSERT INTO borrow_targets(id,job_id,kind,ref,name,root,status,stage,stages,"
            "survey,digest,adopt,error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, job_id, engine, (t.get("ref") or "")[:400], t.get("name") or "",
             t.get("root") or "", "pending", "survey", "", "", "", "", "", now, now))
        t["_tid"] = tid
    _INFLIGHT.add(job_id)
    _POOL.submit(_run_job, job_id, targets)
    return get_job(job_id)


def _run_job(job_id: str, targets: List[Dict[str, str]]) -> None:
    """执行四阶段。每一步落库 ⇒ 前端随时可读部分结果。"""
    try:
        _set_job(job_id, status="running", stage="survey")
        for t in targets:
            tid = t["_tid"]
            t0 = time.time()
            try:
                _set_target(tid, status="running", stage="survey")
                if engine_is(job_id, "local"):
                    survey = survey_local(t.get("ref") or t.get("root"))
                elif engine_is(job_id, "github"):
                    survey = survey_github(t.get("ref") or "")
                else:
                    parsed = parse_explore(t.get("text") or t.get("ref") or "")
                    survey = {"engine": "explore", "root": parsed.get("title"),
                              "as_of": _now(),
                              "stats": {"files": 0, "bytes": 0, "code_loc": 0,
                                        "test_files": 0, "skipped_total": 0},
                              "skipped": {}, "notes": parsed.get("degraded") or [],
                              "langs": {}, "entrypoints": parsed.get("hosts") or [],
                              "deps": [],
                              "license": {"kind": "unknown", "spdx": "",
                                          "why": "作品页未声明许可"},
                              "activity": {}, "modules": [],
                              "explore": parsed,
                              "import_text": (t.get("text") or "")[:20000],
                              "_parsed": parsed}
            except Exception as exc:            # noqa: BLE001 —— 阶段失败必须落库
                _stage_mark(tid, "survey",
                            {"state": "fail", "error": "%s: %s" % (type(exc).__name__, exc)})
                _set_target(tid, status="failed", error=str(exc))
                continue
            keep = {k: v for k, v in survey.items() if k in (
                "engine", "root", "ref", "head_sha", "as_of", "stats", "skipped",
                "notes", "langs", "entrypoints", "deps", "license", "activity",
                "modules", "degraded", "explore", "import_text")}
            _set_target(tid, survey=keep, root=str(survey.get("root") or ""),
                        name=t.get("name") or os.path.basename(
                            str(survey.get("root") or "").rstrip("/")) or t.get("ref"))
            _stage_mark(tid, "survey",
                        {"state": "pass", "ms": int((time.time() - t0) * 1000)})

            t0 = time.time()
            try:
                if survey.get("engine") == "explore":
                    digest = digest_explore(survey.get("_parsed") or {})
                elif survey.get("engine") == "github":
                    digest = digest_github(survey)
                else:
                    digest = digest_local(str(survey.get("root") or ""), survey)
                digest = enrich_digest(str(survey.get("root") or ""), digest)
                _set_target(tid, digest=digest)
                _stage_mark(tid, "digest",
                            {"state": "pass", "ms": int((time.time() - t0) * 1000),
                             "enriched": bool(digest.get("enriched")),
                             "llm_model": digest.get("llm_model") or "",
                             "llm_error": digest.get("llm_error") or ""})
            except Exception as exc:            # noqa: BLE001
                _stage_mark(tid, "digest",
                            {"state": "fail", "error": "%s: %s" % (type(exc).__name__, exc)})
            _set_target(tid, status="running")

        # ── 阶段 3/4：需要全部目标的 survey ──
        full = get_job(job_id)
        trows = full.get("targets") or []
        ok = [r for r in trows if (r.get("survey") or {}).get("modules") is not None
              and r.get("status") != "failed"]
        compared: Dict[str, Any] = {}
        if len(ok) < 2:
            rec = skipped_stage("need_two_targets")
            for r in trows:
                _stage_mark(r["id"], "compare", rec)
            compared = {"rows": [], "comparable": False, "reason": "need_two_targets"}
        else:
            compared = compare_targets([
                {"name": r.get("name") or r.get("ref"), "ref": r.get("ref"),
                 "survey": r.get("survey") or {}} for r in ok])
            for r in trows:
                _stage_mark(r["id"], "compare",
                            {"state": "pass" if compared.get("comparable") else "skip",
                             "rows": len(compared.get("rows") or []),
                             "reason": "" if compared.get("comparable") else "no_overlap"})
        job_meta = full.get("meta") or {}
        job_meta["compare"] = compared
        _set_job(job_id, meta=_j(job_meta), stage="adopt")

        for r in trows:
            try:
                if (r.get("survey") or {}).get("engine") == "explore":
                    plan = explore_plan((r.get("survey") or {}).get("explore") or
                                        {"title": r.get("name") or ""})
                else:
                    plan = {"items": adopt_rows(compared, [
                        {"name": r.get("name"), "ref": r.get("ref")}]),
                        "note": "" if compared.get("comparable") else "单目标：无对标，仅给自评"}
                _set_target(r["id"], adopt=plan)
                _stage_mark(r["id"], "adopt", {"state": "pass",
                                               "items": len(plan.get("items") or [])})
            except Exception as exc:            # noqa: BLE001
                _stage_mark(r["id"], "adopt",
                            {"state": "fail", "error": "%s: %s" % (type(exc).__name__, exc)})
            final = get_target(r["id"])
            st = (final or {}).get("stages") or {}
            enriched = (st.get("digest") or {}).get("enriched", True)
            _set_target(r["id"], status=verdict_of(st, enriched=bool(enriched)))
        job_now = get_job(job_id)
        verdicts = [t.get("status") for t in job_now.get("targets") or []]
        status = ("failed" if verdicts and all(v == "failed" for v in verdicts) else
                  ("partial" if any(v != "ready" for v in verdicts) else "ready"))
        _set_job(job_id, status=status, stage="adopt", error="")
    except Exception as exc:                    # noqa: BLE001
        log.warning("borrow job %s 失败：%s", job_id, exc)
        _set_job(job_id, status="failed", error="%s: %s" % (type(exc).__name__, exc))
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(job_id)


def engine_is(job_id: str, engine: str) -> bool:
    row = db.query("SELECT engine FROM borrow_jobs WHERE id=?", (job_id,))
    return bool(row) and row[0]["engine"] == engine


# ── 读取 ─────────────────────────────────────────────────────────────────

def _shape_job(r: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(r)
    out["meta"] = _p(out.get("meta") or "", {})
    return out


def _shape_target(r: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(r)
    out["stages"] = _p(out.get("stages") or "", {})
    out["survey"] = _p(out.get("survey") or "", {})
    out["digest"] = _p(out.get("digest") or "", {})
    out["adopt"] = _p(out.get("adopt") or "", {})
    sv = out.get("survey") or {}
    if isinstance(sv, dict):
        sv.pop("_files", None)
        sv.pop("_entries", None)
        sv.pop("_parsed", None)
    return out


def list_jobs(limit: int = 50) -> List[Dict[str, Any]]:
    ensure_schema()
    rows = db.query("SELECT * FROM borrow_jobs ORDER BY created_at DESC LIMIT ?", (limit,))
    out = []
    for r in rows:
        j = _shape_job(r)
        cnt = db.query("SELECT COUNT(*) AS n FROM borrow_targets WHERE job_id=?", (r["id"],))
        j["target_count"] = int((cnt[0]["n"] if cnt else 0) or 0)
        out.append(j)
    return out


def get_job(job_id: str) -> Dict[str, Any]:
    ensure_schema()
    rows = db.query("SELECT * FROM borrow_jobs WHERE id=?", (job_id,))
    if not rows:
        raise KeyError(job_id)
    job = _shape_job(rows[0])
    job["targets"] = [_shape_target(r) for r in db.query(
        "SELECT * FROM borrow_targets WHERE job_id=? ORDER BY created_at", (job_id,))]
    return job


def get_target(tid: str) -> Optional[Dict[str, Any]]:
    rows = db.query("SELECT * FROM borrow_targets WHERE id=?", (tid,))
    return _shape_target(rows[0]) if rows else None


def delete_job(job_id: str) -> int:
    ensure_schema()
    n = db.execute("DELETE FROM borrow_targets WHERE job_id=?", (job_id,))
    db.execute("DELETE FROM borrow_jobs WHERE id=?", (job_id,))
    return int(n or 0)


# ── HTTP ─────────────────────────────────────────────────────────────────

class TargetIn(BaseModel):
    ref: str = ""
    name: str = ""
    text: str = ""


class JobIn(BaseModel):
    engine: str = Field(default="local")
    targets: List[TargetIn] = Field(default_factory=list)
    title: str = ""
    note: str = ""


class ImportIn(BaseModel):
    text: str = ""
    url: str = ""
    name: str = ""


@router.get("/api/borrow/engines")
async def engines():
    """引擎能力探测。**explore 恒为 ok=false** 并写明原因（无公开 API），不是失败态。"""
    tok = _token()
    return {
        "schema": SCHEMA,
        "stages": list(STAGES),
        "stage_states": list(STAGE_STATES),
        "verdicts": list(VERDICTS),
        "limits": LIMITS,
        "readonly": True,
        "engines": [
            {"id": "local", "ok": True, "what": "本机目录只读遍历",
             "caps": list(STAGES), "write": False},
            {"id": "github", "ok": True, "what": "GitHub REST 只读（不克隆）",
             "caps": list(STAGES), "write": False,
             "degraded": [] if tok else ["no_token（匿名限额 60/h）"]},
            {"id": "explore", "ok": False, "what": "Claude Explore / Artifacts 导入件",
             "caps": ["survey", "digest", "adopt"], "write": False,
             "why": "Explore 于 2026-12-10 上线，为 Web/桌面 Beta，仅有发现/分享/二创，无公开 API",
             "accepts": ["html", "markdown", "url-import"]},
        ],
    }


@router.get("/api/borrow/jobs")
async def jobs(limit: int = Query(default=50, le=200)):
    return {"jobs": list_jobs(limit), "inflight": sorted(_INFLIGHT)}


@router.post("/api/borrow/jobs")
async def new_job(body: JobIn):
    try:
        job = create_job(body.engine, [t.model_dump() for t in body.targets],
                         title=body.title, note=body.note)
    except (ValueError, PathGuardError) as exc:
        raise HTTPException(400, str(exc))
    return job


@router.get("/api/borrow/jobs/{job_id}")
async def job_detail(job_id: str):
    try:
        return get_job(job_id)
    except KeyError:
        raise HTTPException(404, "任务不存在：%s" % job_id)


@router.get("/api/borrow/jobs/{job_id}/report.md")
async def job_report(job_id: str):
    try:
        job = get_job(job_id)
    except KeyError:
        raise HTTPException(404, "任务不存在：%s" % job_id)
    return {"job_id": job_id, "markdown": render_report(job, job.get("targets") or [])}


@router.post("/api/borrow/jobs/{job_id}/retry")
async def retry_job(job_id: str):
    """按原参数重跑（新任务 id，旧行保留作对照）。**不原地重置**：历史结论不许被覆盖。"""
    try:
        old = get_job(job_id)
    except KeyError:
        raise HTTPException(404, "任务不存在：%s" % job_id)
    targets = []
    for t in old.get("targets") or []:
        sv = t.get("survey") or {}
        targets.append({"ref": t.get("ref") or "", "name": t.get("name") or "",
                        "text": sv.get("import_text") or ""})
    try:
        return create_job(old["engine"], targets, title=old.get("title") or "",
                          note=old.get("note") or "")
    except (ValueError, PathGuardError) as exc:
        raise HTTPException(400, str(exc))


@router.delete("/api/borrow/jobs/{job_id}")
async def drop_job(job_id: str):
    n = delete_job(job_id)
    if not n:
        raise HTTPException(404, "任务不存在：%s" % job_id)
    return {"deleted": n}


@router.post("/api/borrow/import")
async def import_explore(body: ImportIn):
    """Explore 导入的**解析预览**（不落库、不建任务）。用于前端粘贴后先看抽到了什么。"""
    text = body.text or ""
    extra: List[str] = []
    try:
        if not text.strip() and body.url.strip():
            text, extra = fetch_explore_url(body.url.strip())
        parsed = parse_explore(text)
        if extra:
            parsed["degraded"] = list(parsed.get("degraded") or []) + extra
        return {"parsed": parsed, "plan": explore_plan(parsed)}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/api/borrow/health")
async def borrow_health():
    ensure_schema()
    rows = db.query("SELECT status, COUNT(*) AS n FROM borrow_jobs GROUP BY status")
    return {"ok": True, "schema": SCHEMA, "jobs": {r["status"]: r["n"] for r in rows},
            "inflight": len(_INFLIGHT), "llm": bool(llm.API_KEY),
            "github_token": bool(_token())}