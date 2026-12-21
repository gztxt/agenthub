"""Leader 拆解：LLM 出 JSON DAG → 校验 → 落库，外加汇总节点与模型白名单。

搬运自 `tasks.py`（PT-20261031-02 片3 文件级第二刀），**不改任何行为**。
依赖方向：本模块 → `tasks_runner`（拆完可自动拉起执行）。不 import `tasks_replan`
（重拆要复用的 `ensure_synthesis` 在**本模块**，这样重拆层只朝下看）。
"""
import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import db
import verifier

import tasks_tiers as _tiers
import tasks_runner as _runner

#: 拆解路由：本模块自带 router，`tasks.py` 用 include_router 挂载
router = APIRouter()


class DecomposeIn(BaseModel):
    goal: str = Field(min_length=4, max_length=4000)
    default_agent: Optional[str] = None
    auto_run: bool = False
    # P0-3：产物验证 kind + 单任务预算（执行者只能产出，不能自定判据）。
    verify_kind: str = "nonempty"
    budget_ms: Optional[int] = None
    budget_tokens: Optional[int] = None
    # 2026-10-27 全链路编排：本轮跑完若未达标，是否自动重拆一次（受 MAX_ROUNDS 约束）。
    # **默认关**：自动重拆会真的再花一轮 token 且自动接受产物，属于「烧钱 + 改状态」
    # 的组合动作，必须由调用方显式点头（同 hub_skill_acquire 的 allow_install 口径）。
    auto_rounds: bool = False
    # 只拆不落库：给「先看拆解再决定跑不跑」用（MCP hub_dispatch 的默认路径）。
    # 不做的话每次预览都会在 tasks 表里留一条没人要的 run，把真 run 顶出列表。
    dry_run: bool = False
    # ── 2026-11-03 用户裁定（协同页四框）────────────────────────────────
    # 模型框：非空 = **钉死整条 run** 用这个模型（`tier="explicit"`）；空 = 沿用
    # difficulty→tiercfg 的自动档。只对模型域是 CCR 的 agent 生效，其余任务跳过并
    # 在返回的 `model_policy.skipped_agents` 里点名（塞 CCR ID 给 codebuddy/cursor
    # 必报 unknown model，静默降级会把「选了没生效」藏起来）。
    model: Optional[str] = Field(default=None, max_length=200)
    # 轮次框：1 = 不自动重拆（默认），2/3/5 = 未达标自动重拆，代码夹到 `ROUNDS_CEILING`。
    # `None` 时回落到老开关 `auto_rounds`（true→2，false→1），保证 MCP 老路径逐字不变。
    rounds: Optional[int] = None
    # ── 2026-11-27（T5 协同改造）：多 Agent 混排 ──────────────────────────
    # `agents` 非空 = 收窄候选池（Leader 只能从里面挑）；配合 `force_agents` 才是硬约束。
    #   · assign_mode=auto   ：仍是 Leader 按难度分配，但池子被收窄（默认）
    #   · assign_mode=spread ：轮转强制混排，第 i 个任务派给 agents[i % n]
    # 为什么要 `force_agents`：2026-11-27 实测 `--agent pi` 被 Leader 的 per-task agent_id
    # 静默覆盖（run 908a6cd0ae 两跳都派给 claude-code）。用户显式指定执行者时必须能作数。
    agents: Optional[List[str]] = None
    assign_mode: str = "auto"          # auto | spread
    force_agents: bool = False
    # ── 2026-11-29（第三轮）：计划对象 ──────────────────────────────────
    # `tasks` 非空 = 客户端把编辑后的计划原样送回来，跳过 LLM 拆解。
    # 这是「预览 → 修改 → 确认启动」的唯一闭环；没有它，预览只是一次性展示。
    tasks: Optional[List[dict]] = None
    # 计划评审：第二次 LLM 调用检查覆盖/并行/验收/预算。默认开，可关（省一次调用）。
    plan_review: bool = True
    # 2026-11-30（用户令「重新生成要把提醒全部优化完善」）：上一轮被指出的问题。
    # 非空 ⇒ 拼进 Leader 的用户消息，作为**硬约束**要求逐条修正；前端「重新生成」
    # 每轮把当前 warnings 回传，服务端不自己循环（一次请求 = 一次 LLM，成本可预期）。
    fix_warnings: Optional[List[str]] = None
    # ── 2026-12-16（协同收益评估 907）：默认单 agent + 成本闸门 ──────────
    # mode=single：不调 LLM 拆解、不评审，直接把目标落成 1 个任务（单 agent 执行）。
    # mode=auto  ：保留原 Leader 拆解路径（API/MCP 默认不变；协同页显式选 collab）。
    mode: str = "auto"
    # 预估 token 超阈值时，非 dry_run 落库必须显式带 confirm_cost=true（409 拦下）。
    confirm_cost: bool = False


LEADER_PROMPT = """你是任务编排器。把用户目标拆解为子任务 DAG，只输出 JSON 数组（不要围栏、不要解释）。
每项格式: {"id":"t1","task":"中文指令（自包含，可独立执行）","agent_id":"执行Agent","difficulty":2,"deps":[],"reads":["src/a.py"],"writes":["work/collab/out.md"]}
规则：
- agent_id 只能从这里选：{agents}（选最合适的；不确定用 {default}）
- **要读文件 / 跑命令 / 改代码**的子任务，必须选带工具环的执行 Agent（claude-code、codex、dsh、pi、codebuddy、grok、hermes、omp、cursor）；claude/jcode 是纯文本端点，做不了这类活，选它必编造
- difficulty 取 1/2/3：1 = 单点取证或机械核对；2 = 要读多份材料后归纳；3 = 要取舍/设计/跨模块推理
- model **一般省略**：省略后由 difficulty 决定起始档位（t1 便宜 / t2 中 / t3 强，失败会自动升档）。
  只有你确实要用某个特定模型时才填，且必须从 {models} 里选
- **`reads` / `writes` 必填（可为空数组）**：
  · `reads` = 开工前**必须已经存在**的输入路径（要读的源码/文档/配置）；
  · `writes` = 本任务**创建或修改**的产物路径（报告/补丁/生成文件）；
  · 相对仓库根，各最多 8 个；纯推理/检索类两项都写 []。
- **不要凭空造路径**：`reads` 里的每个路径必须在仓库里真实存在（机器会在启动前预检并阻断）；
  要新建的文件只能放 `writes`，**绝不放进 `reads`**。不确定仓库里有什么时，读“仓库现状”块，不要猜。
- 兼容：旧字段 `files` 仍接受（按 reads∪writes 解释），新计划请用 reads/writes。
- **文件重叠 ⇒ 必须串行**：两个子任务 `writes` 有交集时，**不许都是 `deps: []`**——
  要么合并成一个任务，要么给后一个写上前一个的 id。并行改同一文件会互相覆盖，
  实测后果是「同一份代码里并存两套实现，改一处另一处照旧生效」
- 子任务数 ≤ {maxn}；无依赖的兄弟任务会被并行执行，有依赖写 deps
- **互不依赖的子任务必须写 `deps: []`**：拆成单链会让一个任务超时把下游全部阻塞（实测 10 个任务串成链、名册 4 家 agent 只调到 1 家）。能并行的就不要串
- 聚合/汇总类任务必须 deps 列出全部上游
- **探索/检索/规划类子任务**：`role` 填 `research`、`model_class` 填 `cheap`（便宜档只用于信息收集/规划）；实现与修改类仍用 `implement`/`auto`
- 汇总类子任务：`role` 填 `synthesize`、`model_class` 填 `strong`
"""

#: 并行度闸门（2026-11-03 混排五缺陷 · 缺陷5）
# 判据：任务数 >= 3 且「无 deps 任务数 / 总数」< 该阈值 ⇒ 拆解可能被串成单链。
# 只告警不拒绝：串行 DAG 在真有依赖时是合法的，闸门的作用是让「退化」可见。
PARALLEL_RATIO_MIN = 0.5
PARALLEL_MIN_TASKS = 3


def parallelism_note(items: Optional[List[dict]]) -> Optional[dict]:
    """拆解后的并行度体检（纯函数，可单测；不读库、不读 env）。

    返回 `None`（合格 / 任务太少不判）或 `{"warning","ratio","free","total"}`。

    为什么值得单列：实证 run `e0f7de9912` 把 10 个子任务排成单链
    （t1→t2→{t3,t4,t6}→…→t9→t10），t2 一次 600s 超时就让剩下 8 个全部 `blocked/
    上游失败`，名册里 4 家 agent 实际只调度到 1 家 —— **混排的「多」在失败时归零**。
    这个退化从返回体里看不出来（每项都合法），所以要显式算一次。
    """
    total = len(items or [])
    if total < PARALLEL_MIN_TASKS:
        return None
    free = sum(1 for it in (items or []) if not (it.get("deps") or []))
    ratio = free / total
    if ratio >= PARALLEL_RATIO_MIN:
        return None
    return {
        "warning": ("并行度偏低：%d/%d 个任务无依赖（%.0f%% < %.0f%%）⇒ 拆解可能被串成单链，"
                    "任一任务超时会把下游全部阻塞（实测会读成「N 个上游失败」）"
                    % (free, total, ratio * 100, PARALLEL_RATIO_MIN * 100)),
        "ratio": round(ratio, 3),
        "free": free,
        "total": total,
    }


def _agent_model_block(models: Optional[List[str]]) -> str:
    """把模型候选压成提示词里的一个枚举。取不到清单时明写「省略该字段」，
    而不是给一个空枚举（空枚举会让 Leader 编一个不存在的 ID）。"""
    if models:
        return ", ".join(models)
    return "（模型清单暂不可用：省略 model 字段，用该 agent 的默认模型）"


#: Leader 拆解 / 重拆的 token 预算（JSON 产物场景专用，**不改全局 MAX_TOKENS**）：
#: 4096 对「多任务 × 多字段」的 DAG 太紧，截断在半个对象上时 json 报的错是
#: 「Expecting ',' delimiter」，看起来像模型写错 —— 2026-12-01 生产 502 即此。
PLAN_MAX_TOKENS = int(os.getenv("PLAN_MAX_TOKENS", "8192"))


def _scan_container(text: str, open_ch: str, close_ch: str):
    """从第一个 `open_ch` 起扫到配对闭合。**字符串内的括号不计深度**。

    返回 `(片段, truncated)`：`truncated=True` 指扫到结尾仍未闭合（典型是
    max_tokens 截断在半个对象上）。旧实现用 `rfind("]")` 取尾巴，
    产物里只要有一句 `notes: "见 a[0]"`，尾巴就会被叼走 ⇒ 越界切片。
    """
    start = text.find(open_ch)
    if start < 0:
        return None, False
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:i + 1], False
    return text[start:], True


def _fix_json_lexical(s: str) -> str:
    """修模型最爱犯的三类词法错：字符串内裸换行、尾随逗号、漏逗号。

    这三类是「Expecting ',' delimiter」的常见真身 —— 2026-12-01 生产 502 的原文
    只剩报错、没留正文，所以这里按三类**同时**兜，不靠猜是哪一个。
    """
    out, in_str, esc = [], False, False
    for ch in s:
        if in_str:
            if esc:
                out.append(ch)
                esc = False
            elif ch == "\\":
                out.append(ch)
                esc = True
            elif ch == '"':
                out.append(ch)
                in_str = False
            elif ch in "\n\r\t":
                # 裸控制字符在 JSON 字符串里非法 —— 未转义就落回来是模型最常见的写法
                out.append({chr(10): "\\n", chr(13): "\\r", chr(9): "\\t"}[ch])
            elif ord(ch) < 0x20:
                out.append("\\u%04x" % ord(ch))
            else:
                out.append(ch)
            continue
        if ch == '"':
            in_str = True
        out.append(ch)
    s = "".join(out)
    # 尾随逗号：`[,` `[,]` `{,]` —— 严格 json 不认，模型很爱写。
    s = re.sub(r",\s*([\]}])", r"\1", s)
    # 漏逗号：值结束后直接跟下一个值（`"a" "b"` / `{}{}` / `1 2`）。
    # 只补“值后面紧跟值开头”这一种；`"k": v` 与 `1}` 不会被误伤。
    s = re.sub(r'("[^"\\]*(?:\\.[^"\\]*)*"|[\]}\d]|true|false|null)\s*(?=["\[{\d])',
               r"\1, ", s)
    return s


def _json_slices(text: str, open_ch: str, close_ch: str, limit: int = 40):
    """对响应里**每一个** `open_ch` 位置各扫一次。

    不能只取第一个：正文里先出现 `a[0]` 这种不属于 JSON 的方括号是常态，
    从那里起扫会得到 `[0]` 并当真数组返回（实测踩过一次）。上限只是防病态输出。
    """
    i = 0
    for _ in range(limit):
        j = text.find(open_ch, i)
        if j < 0:
            return
        sl, truncated = _scan_container(text[j:], open_ch, close_ch)
        if sl:
            yield sl, truncated
        i = j + 1


def _json_candidates(sl: str, truncated: bool, close_ch: str):
    """产出 `(候选串, 丢掉的成员数)`，从最完整到最保守。

    没截断就只给原文；截断了就从最后一个顶层逗号处截断并补右括号
    （丢掉写了一半的那条）——保住已完整的成员，而不是整份丢掉。
    """
    yield sl, 0
    if not truncated:
        return
    depth, in_str, esc = 0, False, False
    cuts = []
    for i, ch in enumerate(sl):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 1:
            cuts.append(i)
    for n, cut in enumerate(reversed(cuts), start=1):
        yield sl[:cut] + "\n" + close_ch, n


def _short(s: str, n: int = 160) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def _dump_bad_json(raw: str, kind: str) -> str:
    """把解析失败的原文落盘 + 记一行日志。

    2026-12-01 生产 502 只有一句「Expecting ',' delimiter: char 2676」，
    **原文一个字都没留** ⇒ 只能靠猜是截断还是漏逗号。以后先有物证再谈定位。
    """
    try:
        d = os.path.join(_work_root(), "badjson")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "%s-%s.txt" % (time.strftime("%Y%m%d_%H%M%S"), kind))
        with open(p, "w", encoding="utf-8") as f:
            f.write(raw)
        print("[dag] JSON 解析失败，原文已存 %s（%d 字）；头：%s"
              % (p, len(raw), _short(raw, 100)), flush=True)
        return p
    except Exception as e:  # noqa: BLE001 —— 取证失败不得遮住原始错误
        print("[dag] JSON 原文落盘失败：%s；头：%s" % (e, _short(raw, 100)), flush=True)
        return ""


def _extract_json_array(text: str, notes: Optional[List[str]] = None) -> list:
    """从 LLM 回包里取 JSON 数组。**三级降级**：原样 → 修词法 → 截断回收。

    `notes` 非 None 时把「被截断、丢了 N 条」这类事实写回去，由调用方展示成
    plan warning —— 静默少几条任务比报错更危险。
    """
    raw = re.sub(r"```(?:json)?|```", "", str(text or ""))
    parsed = []
    for sl, truncated in _json_slices(raw, "[", "]"):
        for cand, dropped in _json_candidates(sl, truncated, "]"):
            hit = None
            for proto in (cand, _fix_json_lexical(cand)):
                try:
                    val = json.loads(proto)
                except ValueError:
                    continue
                if isinstance(val, list):
                    hit = val
                    break
            if hit is not None:
                parsed.append((hit, truncated, dropped))
                break
    if not parsed:
        if "[" not in raw:
            _dump_bad_json(raw, "array-nobracket")
            raise ValueError("LLM 未返回 JSON 数组（找不到 '['；原文开头：%s）" % _short(raw, 120))
        _dump_bad_json(raw, "array")
        raise ValueError("LLM 返回的 JSON 数组无法解析（已尝试修尾逗号/漏逗号/截断；"
                         "原文开头：%s）" % _short(raw, 120))
    # 优先「元素全是对象」的那份：正文里的 `a[0]` 会产出一个先于真数组的 `[0]`
    # 候选，不打这个优先级就会把位置索引当成任务列表。
    val, truncated, dropped = next(
        (p for p in parsed if p[0] and all(isinstance(x, dict) for x in p[0])), parsed[0])
    if truncated:
        msg = ("Leader 输出被截断（max_tokens 不够）：已保留 %d 条完整任务，"
               "末尾 %d 条未写完的已丢弃 —— 请确认任务数是否齐全"
               % (len(val), max(dropped, 1)))
        if notes is not None:
            notes.append(msg)
        print("[dag] " + msg, flush=True)
    return val


def _model_allowed(model: str, allowed: set) -> bool:
    """模型 ID 是否在候选清单里（纯函数）。

    容忍 provider 前缀：opencode/omp 的落点值是 `ccr/alibaba/...`，而清单里是裸 ID。
    只剥**已知的**前缀，不做通用剥离 —— 通用剥离会把 `openrouter/xxx` 这种真 ID 的首段吃掉。
    """
    m = (model or "").strip()
    if not m:
        return False
    if m in allowed:
        return True
    for pre in ("ccr/", "ccr:"):
        if m.startswith(pre) and m[len(pre):] in allowed:
            return True
    return False


def _clamp_difficulty(v: Any) -> int:
    """难度分归一到 1~3。读不出来就取 2（普通）**而不是报错**：
    这是 LLM 自评字段，格式噪声不该带倒整条 run；但也不能留空让下游各自猜默认值。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 2
    return max(1, min(3, n))


#: 单任务最多记几个文件（护栏，不是业务上限）。多于此数说明子任务边界本身没划清。
FILE_LIST_MAX = 8

#: 文件重叠闸门（2026-11-03 混排第五缺陷）
# 判据：无依赖的两个子任务 `files` 相交 ⇒ 自动给后者补 dep（串行），并留 note。
FILE_OVERLAP_ENFORCE = True


def _norm_files(v: Any) -> List[str]:
    """把 LLM 给的 files 归一成去重路径列表。非列表/坏项一律丢弃（自评字段不倒灌主流程）。"""
    out: List[str] = []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, (list, tuple)):
        return out
    for f in v:
        t = str(f or "").strip().replace("\\", "/")
        while t.startswith("./"):
            t = t[2:]
        if not t or len(t) > 200 or t in out:
            continue
        out.append(t)
        if len(out) >= FILE_LIST_MAX:
            break
    return out


#: 2026-12-17（协同 B1）：计划期的仓库布局快照与路径预检。
#:
#: 事故依据：e705c69fc0/143d8aa483 共 12 条任务被人工结项，原因全是 Leader 凭空
#: 假设了 `backend/pyproject.toml`、`frontend/package.json`、`axios`、`server/package.json`
#: 这些**本仓不存在**的路径；acfcc06995 的 t1 还因为引用不存在的 docs 文件跑满 600s。
#: 所以拆解期必须把「仓库真实长什么样」喂给 Leader，并在落库前机械预检路径。
_REPO_ROOT_CACHE: Dict[str, tuple] = {}
#: 任务原文出现这些词 ⇒ 该路径属于“可选输入”，缺失只提示不阻断。
_OPTIONAL_PATH_RE = re.compile(r"若存在|如存在|如果存在|可选|optional|if\s+exists", re.I)


def _repo_root() -> str:
    try:
        from adapters.cli_agent import DEFAULT_CWD
        return str(DEFAULT_CWD)
    except Exception:  # noqa: BLE001
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def repo_snapshot(root: Optional[str] = None, max_chars: int = 2200,
                  goal: str = "") -> str:
    """生成一份**可验证的**仓库布局快照（只读，不跑 LLM）。

    2026-12-17（B1）：执行者的 cwd 是 `DEFAULT_CWD`（工作区根），计划里的路径也相对它。
    只列根目录不够（用户目标常是根下某个项目）；所以：先列根，再在目标里出现某个
    顶层目录名时，额外列该项目的 src/static/templates/tests/docs，并**带项目前缀**
    （模型据此写 `agenthub/src/x.py` 而不是想当然的 `src/x.py`）。
    缓存键含根目录 mtime + 目标项目，避免每次拆解都扫盘；扫描失败返空串。
    """
    base = root or _repo_root()
    try:
        mtime = os.stat(base).st_mtime
    except OSError:
        return ""
    try:
        entries = sorted(os.scandir(base), key=lambda e: (not e.is_dir(), e.name.lower()))
        dirs = [e.name for e in entries if e.is_dir() and not e.name.startswith(".")]
        files = [e.name for e in entries if e.is_file() and not e.name.startswith(".")][:24]
    except Exception:  # noqa: BLE001
        return ""
    focus = ""
    g = str(goal or "")
    for name in sorted(dirs, key=len, reverse=True):
        if len(name) >= 3 and name in g:
            focus = name
            break
    key = (base, mtime, focus)
    hit = _REPO_ROOT_CACHE.get(key)
    if hit:
        return hit[1]
    lines: List[str] = ["工作区根: %s（计划里的相对路径以它为基准）" % base]
    if dirs:
        lines.append("顶层目录: " + ", ".join(dirs[:24]))
    if files:
        lines.append("顶层文件: " + ", ".join(files))
    markers = [m for m in ("requirements.txt", "pyproject.toml", "package.json",
                           "pnpm-lock.yaml", "Dockerfile", "Makefile")
               if os.path.exists(os.path.join(base, m))]
    lines.append("根目录依赖/构建标记: " + (", ".join(markers) if markers else "（无）"))
    prefix = ""
    if focus:
        prefix = focus + "/"
        lines.append("目标项目: %s/（以下路径已带前缀，直接用）" % focus)
        try:
            sub_entries = sorted(os.scandir(os.path.join(base, focus)),
                                 key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            sub_entries = []
        fnames = [e.name for e in sub_entries if e.is_file()][:16]
        if fnames:
            lines.append("%s: %s" % (prefix, ", ".join(fnames)))
    for sub in ("src", "static", "static/hub", "templates", "tests", "docs", "scripts"):
        p = os.path.join(base, prefix, sub)
        if not os.path.isdir(p):
            continue
        names = sorted(os.listdir(p))
        lines.append("%s%s/: %s%s" % (prefix, sub, ", ".join(names[:14]),
                                      " …" if len(names) > 14 else ""))
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…（仓库快照已截断）"
    _REPO_ROOT_CACHE[key] = (mtime, text)
    return text


def path_preflight(items: List[dict], root: Optional[str] = None) -> dict:
    """计划期路径预检（纯文件系统检查，不调 LLM）。

    返回 `{warnings, advisories, checked}`：
      · warnings   = 阻断型（前端会禁用启动）：reads 缺失且任务没有“若存在”类措辞、
                     路径越出仓库根、deliverable 越界；
      · advisories = 提示型：可选输入缺失、writes 的父目录尚不存在（允许执行者自建）。

    为什么 reads 缺失要阻断：它不是“判不了”，而是计划**已经错了** —— 执行者要么
    自己编一份内容，要么空跑 600s 才超时（acfcc06995 的 t1）。
    """
    base = Path(root or _repo_root()).resolve()
    warnings: List[str] = []
    advisories: List[str] = []
    checked = 0

    def _resolve(rel: str):
        p = Path(str(rel))
        return p if p.is_absolute() else (base / p)

    for it in items or []:
        tid = str(it.get("id") or "?")
        text = str(it.get("task") or it.get("action") or "")
        optional = bool(_OPTIONAL_PATH_RE.search(text))
        for rel in (it.get("reads") or []):
            checked += 1
            target = _resolve(rel)
            try:
                target.resolve().relative_to(base)
            except (ValueError, OSError):
                warnings.append("%s 的输入 %s 越出仓库根" % (tid, rel))
                continue
            if not target.exists():
                msg = "%s 的输入不存在：%s" % (tid, rel)
                (advisories if optional else warnings).append(msg)
        for rel in (it.get("writes") or []):
            checked += 1
            target = _resolve(rel)
            try:
                target.resolve().parent.relative_to(base)
            except (ValueError, OSError):
                warnings.append("%s 的产物 %s 越出仓库根" % (tid, rel))
                continue
            if not target.parent.exists():
                advisories.append("%s 的产物目录尚不存在（执行者需自建）：%s" % (tid, rel))
        deliv = str(it.get("deliverable") or "").strip()
        if deliv:
            checked += 1
            try:
                _resolve(deliv).resolve().relative_to(base)
            except (ValueError, OSError):
                warnings.append("%s 的 deliverable 越出仓库根：%s" % (tid, deliv))
    # 去重并限长：预检是给人看的，堆 50 条等于没提示。
    def _dedup(xs):
        out = []
        for x in xs:
            if x not in out:
                out.append(x)
        return out[:8]
    return {"warnings": _dedup(warnings), "advisories": _dedup(advisories),
            "checked": checked}


def _ancestors(items: List[dict]) -> Dict[str, set]:
    """每个任务的全部祖先集（含传递）。前置：DAG 已无环（`_validate_dag` 已查过）。"""
    by_id = {it["id"]: it for it in items}
    memo: Dict[str, set] = {}

    def walk(tid: str, stack: set) -> set:
        if tid in memo:
            return memo[tid]
        if tid in stack:  # 环：交给上层 Kahn 报错，这里不制造二次异常
            return set()
        acc: set = set()
        for d in (by_id.get(tid, {}).get("deps") or []):
            acc.add(d)
            acc |= walk(d, stack | {tid})
        memo[tid] = acc
        return acc

    for it in items:
        walk(it["id"], set())
    return memo


def file_driven_deps(items: List[dict]) -> list:
    """找出「因为有文件交集才该有的依赖」：`(task, dep, 交集文件)`。

    用途：区分**刻意串行**与**退化单链**。Leader 自己就按 `files` 写了 deps 时
    （实测一次 dry_run：t2 依赖 t1、t3 依赖 t2，三者同为 `templates/index.html`），
    `serialize_file_overlaps` 无事可做 ⇒ note 为 None，于是并行度告警会把它读成
    「拆解退化、可能串成单链」。**同一份 DAG，一次是对的，一次被报警** ——
    判据必须落在「这条依赖为什么存在」，而不是「有几个任务无依赖」。
    """
    by_id = {it["id"]: it for it in items}
    out = []
    for it in items:
        cur = set(it.get("files") or [])
        if not cur:
            continue
        for d in it.get("deps") or []:
            dep = by_id.get(d) or {}
            hit = cur & set(dep.get("files") or [])
            if hit:
                out.append((it["id"], d, sorted(hit)[:3]))
    return out


def autofill_contracts(items: List[dict]) -> tuple:
    """把「写类任务但 deliverable/accept 为空」机械补齐，返回 `(items, note)`。

    为什么必须自动补（2026-11-30 实测）：计划评审每次都把这类缺失报成 issue，
    而它**不需要模型判断**——写类任务的第一份产物路径（`files` 首项）就是天然的
    deliverable；有 deliverable、没 accept 时，`_check_accept` 本来就会默认按
    `[{"kind":"artifact","path":deliverable}]` 验收。把这些活推给用户重生成，
    等于拿钱换一次“本来就能确定性算出来”的结果。

    边界：只补**写类**且 deliverable 空、或已有 deliverable 但 accept 空的行；
    只读任务（files 是读目标）不许瞎写产物路径，否则会把“读文件”变成“必须产出它”。
    """
    import artifact_verify as _av
    filled = []
    for it in items:
        text = str(it.get("task") or it.get("action") or "")
        # 2026-12-17（B2）：产物只从 writes 取；直接调用方（测试/重拆）可能只有
        # 旧 `files`，写类任务回退到 files，保持既有契约不变。
        writes = [str(x) for x in (it.get("writes") or []) if str(x).strip()]
        if not writes:
            writes = [str(x) for x in (it.get("files") or []) if str(x).strip()]
        if not _av.is_write_task(text):
            continue
        deliv = str(it.get("deliverable") or "").strip()
        if not deliv and writes:
            it["deliverable"] = writes[-1]
            deliv = writes[-1]
            filled.append(it.get("id") or "?")
        accept = it.get("accept") or []
        if deliv and not accept:
            it["accept"] = [{"kind": "artifact", "path": deliv}]
            if it.get("id") not in filled:
                filled.append(it.get("id") or "?")
    note = {"filled": filled, "count": len(filled)} if filled else {}
    return items, note


def serialize_file_overlaps(items: List[dict]) -> tuple:
    """同文件集的并行子任务 ⇒ **强制串行**。返回 `(items, note|None)`。

    为什么这不是"锦上添花"：2026-11-03 实测同一条 UI 需求被拆成 4 个子任务并行派给
    4 家 agent，全都落在 `templates/index.html` 与 `static/hub/04-terminal-ws.js` 上，
    后写覆盖先写 ⇒ 落盘的是「两套并存的实现」，改一处另一处照旧生效。拆解层当时
    没有任何字段能表达「这两个任务会碰同一份文件」，所以**连告警都给不出来**。

    规则只有一条，且只在无环方向加边（后者依赖前者）：
      按声明顺序扫描，若 B 的 files 与某个更早的 A 相交，且 A 不在 B 的祖先集里，
      就给 B 补 `deps += [A]`。因为边只从后指向前，加边不可能造出环。
    """
    if not FILE_OVERLAP_ENFORCE:
        return items, None
    anc = _ancestors(items)
    added: List[dict] = []
    for i, cur in enumerate(items):
        cur_files = set(cur.get("files") or [])
        if not cur_files:
            continue
        # 先做**传递归约**再连边：若 prev 本身是另一个 prev 的祖先，只等后者即可。
        # 少了这一步，3 个任务碰同一文件会连出 t2←{t1}、t3←{t1,t2} 三条边 ——
        # 图是对的，但「等 t1 又等 t2（t2 本来就在等 t1）」是白等，且 note 计数虚高。
        cands = [p for p in items[:i] if cur_files & set(p.get("files") or [])]
        cands = [p for p in cands
                 if not any(p["id"] in anc.get(q["id"], set()) for q in cands if q is not p)]
        for prev in cands:
            if prev["id"] in anc.get(cur["id"], set()):
                continue
            cur.setdefault("deps", [])
            cur["deps"] = list(cur["deps"]) + [prev["id"]]
            anc[cur["id"]] = anc.get(cur["id"], set()) | {prev["id"]} | anc.get(prev["id"], set())
            added.append({"task": cur["id"], "after": prev["id"],
                          "files": sorted(cur_files & set(prev.get("files") or []))[:4]})
    if not added:
        return items, None
    return items, {
        "kind": "file_overlap_serialized",
        "count": len(added),
        "pairs": added[:6],
        "warning": ("%d 个子任务的文件集相交，已自动改为串行（后写覆盖先写会让产物互相抹掉）：%s"
                    % (len(added), "；".join("%s 等 %s" % (a["task"], a["after"]) for a in added[:4]))),
    }


def _apply_forced_agents(items: List[dict], agents: List[str],
                         mode: str) -> tuple:
    """把用户选定的执行者**硬钉**到子任务上（T5，2026-11-27）。

    返回 `(items, note)`；`note.changed` 逐条记录 `from → to`，供界面显示
    「Leader 原本想派谁、被你改成了谁」—— 没有这列，「强制生效了没有」只能靠猜。

    规则：
      · `auto`：全部非汇总节点用 `agents[0]`；
      · `spread`：第 i 个非汇总节点用 `agents[i % len]`（轮转混排）；
      · **汇总节点不碰**：它靠 `pinned_tier` 被抬到顶层执行者，钉成 a1/a2 会直接做不了汇总。
      · 钉死 `agent_forced=True`，`tiercfg.plan` 见它就不再做难度升档（否则用户的
        选择会被「难度 3 必须 a3」静默改写）。
    """
    pool = [a for a in dict.fromkeys(agents or []) if a]
    if not pool:
        return items, {"mode": mode, "pool": [], "forced": 0, "changed": [],
                       "warnings": ["agents 为空，未强制"]}
    changed, warned = [], []
    idx = 0
    for it in items:
        if it.get("pinned_tier"):
            continue
        want = pool[idx % len(pool)] if mode == "spread" else pool[0]
        idx += 1
        before = it.get("agent_id") or ""
        it["agent_forced"] = True
        it["agent_forced_from"] = before
        it["agent_id"] = want
        if before != want:
            changed.append({"id": it.get("id") or it.get("task_id"),
                            "from": before, "to": want})
        # 纯文本端点（a1）带 files 的子任务必编造 —— 用户有权这么选，但必须警告。
        if want in ("claude", "jcode") and (it.get("files") or []):
            warned.append("%s: %s 是纯文本端点，但该子任务要读写文件"
                          % (it.get("id") or "?", want))
    note = {"mode": mode, "pool": pool, "forced": idx, "changed": changed}
    if warned:
        note["warnings"] = warned
    return items, note


#: 计划契约的枚举。不认识的 role/model_class 回落，不让 Leader 的新词把整条 run 判死。
ROLES = ("research", "implement", "review", "synthesize")
MODEL_CLASSES = ("auto", "cheap", "standard", "strong", "agent-default")


def _clamp_minutes(v: Any) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return max(0, min(120, n))


def _short_title(text: str, limit: int = 60) -> str:
    """取第一句做标题，避免把整段指令截断在半个词上。"""
    s = str(text or "").strip()
    for sep in ("。", "；", "\n", ". ", "! ", "? "):
        i = s.find(sep)
        if 0 < i < limit:
            return s[:i + 1].strip()
    return (s[:limit].rstrip() + "…") if len(s) > limit else s


def _norm_accept(v: Any) -> List[dict]:
    """验收条件归一：允许字符串或 `{kind,path,min_bytes,contains}`。"""
    if v is None:
        return []
    if isinstance(v, (str, dict)):
        v = [v]
    out: List[dict] = []
    for item in list(v)[:8]:
        if isinstance(item, str):
            out.append({"kind": "text", "contains": item})
        elif isinstance(item, dict):
            kind = str(item.get("kind") or "artifact").strip().lower()
            if kind not in ("artifact", "text", "json", "contains"):
                continue
            row = {"kind": kind}
            for k in ("path", "contains", "min_bytes", "keys"):
                if item.get(k) is not None:
                    row[k] = item[k]
            out.append(row)
    return out


#: 既有汇总标记的两种形态（run_summary.pick_synthesis 同口径）：role 或 t_sum 前缀/id。
def _is_synth_node(node: dict) -> bool:
    return (str(node.get("role") or "") == "synthesize"
            or str(node.get("id") or "").startswith(SYNTH_ID))


def _is_leaf_ok(node: dict) -> bool:
    v = node.get("leaf_ok")
    return v is True or v == 1 or (isinstance(v, str) and v.strip().lower() in ("1", "true", "yes"))


def _orphan_leaves(items: List[dict]) -> List[str]:
    """最终图上的孤儿叶子：无下游、非汇总、无 leaf_ok 标记的叶子。

    豁免：只有一个叶子时它就是结论出口（run_summary 口径②），不算孤儿；
    单节点图同理。多个叶子时汇总节点/leaf_ok 之外的叶子即孤儿——它们跑完
    没有任何节点收口，正是 runner「无法调度（疑似悬挂）」整批强杀的成因之一。
    """
    leaves = _leaves(items)
    if len(leaves) <= 1:
        return []
    by_id = {x["id"]: x for x in items}
    return [lid for lid in leaves
            if not _is_synth_node(by_id[lid]) and not _is_leaf_ok(by_id[lid])]


def _assert_no_orphan_leaves(items: List[dict]) -> None:
    bad = _orphan_leaves(items)
    if bad:
        raise HTTPException(
            400, "孤儿叶子（无下游且非汇总、未标 leaf_ok）: %s"
                 "；请让总结/汇总节点 deps 覆盖它们，或给叶子标 leaf_ok=true" % ",".join(bad))


def _validate_dag(items: list, known_agents: set, default_agent: str,
                  allowed_models: Optional[Dict[str, set]] = None,
                  default_verify_kind: Optional[str] = None) -> List[dict]:
    """校验并归一 DAG。

    `allowed_models`：`{agent_id: {合法模型 ID}}`，**只校验在册的 agent**。
    不在字典里的 agent（自定义端口 agent）模型域在它自己那边，拿 CCR 清单判它非法是误杀。
    `None` = 整路不校验（清单取不到 ⇒ 判不了 ⇒ 不拦，与 P0-4 同口径）。
    非法模型**降级为 None**（= 用该 agent 的持久化默认）而不是 400：
    model 是 LLM 产出，幻觉一个 ID 不该让整条 run 拆不出来；而 `model_choice` 落库为 NULL，
    「这次没用上选型」在复盘里是可查的，不算静默。
    """
    if not (1 <= len(items) <= _tiers.MAX_TASKS):
        raise HTTPException(400, f"子任务数须在 1-{_tiers.MAX_TASKS}，得到 {len(items)}")
    normalized, ids = [], set()
    for i, it in enumerate(items):
        tid = str(it.get("id") or f"t{i+1}")
        if tid in ids:
            raise HTTPException(400, f"任务 id 重复: {tid}")
        ids.add(tid)
        agent = it.get("agent_id") or default_agent
        if agent not in known_agents:
            agent = default_agent if default_agent in known_agents else "jcode"
        model = None
        cand = str(it.get("model") or "").strip()
        if cand:
            if allowed_models is None or agent not in allowed_models:
                # 清单取不到 / 该 agent 的模型域不归 CCR 判 ⇒ **原样透传**，不替它做决定
                model = cand
            elif _model_allowed(cand, allowed_models[agent]):
                model = cand
        task_text = str(it.get("task") or it.get("action") or it.get("prompt") or "").strip()
        title = str(it.get("title") or _short_title(task_text)).strip()[:120]
        role = str(it.get("role") or "implement").strip().lower()
        if role not in ROLES:
            role = "implement"
        model_class = str(it.get("model_class") or "auto").strip().lower()
        if model_class not in MODEL_CLASSES:
            model_class = "auto"
        accept = _norm_accept(it.get("accept"))
        # 2026-12-17（协同 B2）：`files` 把「输入」与「产物」混为一谈，导致写类任务
        # 因为一个只读输入不存在就被判 failed（实测 12 条人工救回全是这个形态）。
        # 新契约拆成 reads/writes；旧计划按语义回推，保证存量行为不变：
        #   · 有 deliverable ⇒ 它进 writes，其余 files 视为 reads；
        #   · 无 deliverable 且写类 ⇒ files 全进 writes（旧严格语义）；
        #   · 无 deliverable 且只读 ⇒ files 全进 reads（不参与产物严格判定）。
        files = _norm_files(it.get("files"))
        reads = _norm_files(it.get("reads"))
        writes = _norm_files(it.get("writes"))
        deliverable = str(it.get("deliverable") or "").strip()[:300]
        try:
            import artifact_verify as _av0
            _write_task = _av0.is_write_task(task_text)
        except Exception:  # noqa: BLE001
            _write_task = False
        if not reads and not writes and files:
            if deliverable:
                writes = [deliverable]
                reads = [f for f in files if f != deliverable]
            elif _write_task:
                writes = list(files)
            else:
                reads = list(files)
        if deliverable and deliverable not in writes:
            writes.insert(0, deliverable)
        # Leader 常把产物只写进 writes；写类任务若无 deliverable，取 writes 最后一个，
        # 并落成可判定的 artifact 验收。只读任务不猜。
        if not deliverable and writes and _write_task:
            deliverable = writes[-1]
        # `files` 保留为兼容列（= reads ∪ writes），供文件重叠闸门与旧消费方使用。
        files = []
        for _p in list(writes) + list(reads):
            if _p and _p not in files:
                files.append(_p)
        # 有产物路径但没有验收条件 ⇒ 自动补一条 artifact 检查（不靠 Leader 记得写）。
        if deliverable and not accept:
            accept = [{"kind": "artifact", "path": deliverable}]
        # T-08 写类默认验收升级（逐项，优先级：单项显式 > run 级显式非默认 > 机械默认）：
        #   含 deliverable ⇒ artifacts（产物落地校验）；无 deliverable ⇒ nonempty 并显式记
        #   weak_verify。run 级传默认 "nonempty" 视为未显式指定（DecomposeIn 默认值不可分辨），
        #   故须与逐项默认合并判定；显式指定的路径一律不改（兼容铁律）。
        _explicit_vk = str(it.get("verify_kind") or "").strip()
        _verify_note = str(it.get("verify_note") or "").strip()[:300]
        _vk_derived = False
        if _explicit_vk in verifier.known_kinds():
            verify_kind_item = _explicit_vk
            if not _verify_note and verify_kind_item == "nonempty" and not deliverable:
                _verify_note = "weak_verify(explicit): 显式指定 nonempty 且无 deliverable，长文非空即可通过"
        elif (default_verify_kind and default_verify_kind != "nonempty"
              and default_verify_kind in verifier.known_kinds()):
            verify_kind_item = default_verify_kind
        elif deliverable:
            # 推导值：`_create_run` 可被调用方显式 run 级值覆盖（T-08 回归修复）。
            verify_kind_item = "artifacts"
            _vk_derived = True
        else:
            # 同样是推导值（nonempty 是机械默认，不是谁的显式意图）。
            # 不打此标记会让「重拆链」丢失 run 级 `contains`：第 2 轮 item 自带
            # nonempty ⇒ 盖掉 `first.verify_kind=contains` ⇒ stop_reason 变 complete
            # （`test_task_rounds_l0.test_second_round_stops_at_cap` 的成因）。
            verify_kind_item = "nonempty"
            _vk_derived = True
            if not _verify_note:
                _verify_note = "weak_verify(default): 无 deliverable，降级 nonempty 验收（长文非空即可通过）"
        # T3-04 智能调度元数据：只做形状归一/合法性校验，真正选人在派发前做
        # （此时才能拿到实时负载/成功率/熔断状态）；全空 ⇒ 沿用既有行为。
        task_type = str(it.get("task_type") or "").strip()[:60]
        sched_mode = str(it.get("schedule_mode") or "").strip().lower()
        if sched_mode and sched_mode not in ("manual", "auto", "multi", "agent_set"):
            raise HTTPException(
                400, f"未知 schedule_mode: {sched_mode}（可选 manual/auto/multi/agent_set）")
        def _str_list(v):
            if isinstance(v, str):
                v = [x.strip() for x in v.split(",")]
            if not isinstance(v, (list, tuple, set)):
                return []
            return [str(x).strip() for x in v if str(x).strip()]
        sched_allowed = _str_list(it.get("allowed_agents"))
        sched_caps = _str_list(it.get("required_caps"))
        sched_verifier = str(it.get("verifier_agent") or "").strip()[:120]
        # 自愈：T-08 默认升级标记写进 normalized 项（`_create_run` 据此裁决优先级）；
        # 注：早前误写成 `it = dict(it, ...)`，只改了循环内局部变量，标记随 append 丢失。
        normalized.append({"id": tid, "task": task_text, "title": title,
                           "action": str(it.get("action") or task_text).strip(),
                           "role": role, "agent_id": agent,
                           "deps": [str(d) for d in (it.get("deps") or [])],
                           "difficulty": _clamp_difficulty(it.get("difficulty")),
                           "model": model, "files": files,
                           "reads": reads, "writes": writes,
                           "deliverable": deliverable,
                           "accept": accept,
                           "rollback": str(it.get("rollback") or "").strip()[:500],
                           "checkpoint": str(it.get("checkpoint") or "").strip()[:500],
                           "model_class": model_class,
                           "verify_kind": verify_kind_item,
                           "verify_note": _verify_note,
                           "_vk_derived": _vk_derived,
                           "max_minutes": _clamp_minutes(it.get("max_minutes")),
                           "task_type": task_type,
                           "schedule_mode": sched_mode,
                           "allowed_agents": sched_allowed,
                           "required_caps": sched_caps,
                           "verifier_agent": sched_verifier,
                           "schedule_reason": str(it.get("schedule_reason") or "")[:500]})
        if _is_leaf_ok(it):
            normalized[-1]["leaf_ok"] = True
    for n in normalized:
        for d in n["deps"]:
            if d not in ids:
                raise HTTPException(400, f"悬挂依赖（deps 指向不存在的节点）: {n['id']} -> {d}")
    # 12 满挤占策略（T-12）：满员且多叶子、又没有现成汇总收口时，后续无法追加汇总
    # 节点（ensure_synthesis 只能静默放弃）⇒ 创建期拒单，报错点名叶子与容量。
    if len(normalized) >= _tiers.MAX_TASKS:
        leaves = _leaves(normalized)
        if len(leaves) > 1 and not any(_is_synth_node(x) for x in normalized):
            if not all(_is_leaf_ok(x) for x in normalized if x["id"] in leaves):
                raise HTTPException(
                    400,
                    "已达 %d 条上限且有 %d 个叶子（%s），无汇总节点可收口、又不能追加汇总节点"
                    "；请合并任务或预留汇总格（降到 %d 条内）"
                    % (_tiers.MAX_TASKS, len(leaves), ",".join(leaves),
                       _tiers.LEADER_MAXN))
    # Kahn 环检测
    indeg = {n["id"]: len(n["deps"]) for n in normalized}
    children: Dict[str, list] = {n["id"]: [] for n in normalized}
    for n in normalized:
        for d in n["deps"]:
            children[d].append(n["id"])
    queue = [k for k, v in indeg.items() if v == 0]
    visited = 0
    while queue:
        cur = queue.pop()
        visited += 1
        for ch in children[cur]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                queue.append(ch)
    if visited != len(normalized):
        cyclic = sorted(k for k, v in indeg.items() if v > 0)
        raise HTTPException(400, "检测到循环依赖，已拒绝该 DAG（环上节点: %s）" % ",".join(cyclic))
    return normalized


#: 汇总节点：代码自动追加，**不靠 Leader 记得写**。
#: 判例（2026-10-29）：Leader 提示词只写「聚合类任务必须 deps 列出全部上游」，
#: 而没有任何机制保证它真会写一条聚合 —— 结果可能是「三路全 success、run 收敛，
#: 但没有任何结论」。全绿的空转比失败更难发现，所以这条必须是结构约束。
SYNTH_ID = "t_sum"
SYNTH_TASK = ("汇总以下子任务的产出，给出一份统一结论：先逐条列出各处结论与其依据，"
              "再指出彼此冲突或缺口，最后给出可直接交付的答案。不要复述过程。")


def _leaves(items: List[dict]) -> List[str]:
    """叶子 = 不被任何节点依赖的节点（DAG 里的终点）。"""
    depended = {d for n in items for d in n["deps"]}
    return [n["id"] for n in items if n["id"] not in depended]


def ensure_synthesis(items: List[dict], default_agent: str) -> tuple:
    """多叶子 ⇒ 追加一个汇总节点（deps = 全部叶子）。返回 `(items, note)`。

    两种不追加（都返回原因，静默跳过＝又回到"全绿无结论"）：
      · `single_leaf` —— 本身就是一个结论，再加一层只多烧一次 token；
        注意「Leader 自己写了聚合」也落在这里：聚合节点必然是唯一叶子，
        所以**不需要单独一条 already_aggregated 分支**（那会是死代码）。
      · `capacity`    —— 已到 MAX_TASKS 硬上限，上限优先，由调用方决定是否重拆。
    """
    leaves = _leaves(items)
    if len(leaves) <= 1:
        # Leader 自己写的聚合节点同样是"结论出口"，失败最贵、最难发现 ⇒ 一并钉最高档。
        # 判据是结构（deps 覆盖其余全部），不是标题里有没有"汇总"二字。
        pinned = ""
        if len(leaves) == 1:
            for it in items:
                if it["id"] != leaves[0]:
                    continue
                covers = set(it["deps"]) >= {x["id"] for x in items} - {it["id"]}
                role = str(it.get("role") or "")
                text = str(it.get("task") or it.get("action") or "")
                # D2（2026-11-29）：单叶子不再无脑钉顶档。只有「确实是汇总/结论出口」
                # 才值得用最贵的模型；一个两任务的最后校验不该被钉成 t3。
                looks_synth = (role == "synthesize" or it["id"].startswith("t_sum")
                               or any(w in text for w in ("汇总", "总结", "综合结论", "统一结论")))
                if covers and (looks_synth or len(items) >= 3):
                    it["pinned_tier"] = "top"
                    pinned = it["id"]
        return items, {"added": False, "reason": "single_leaf", "leaves": leaves,
                       "pinned": pinned}
    if len(items) >= _tiers.MAX_TASKS:
        return items, {"added": False, "reason": "capacity", "leaves": leaves,
                       "hint": "已到 %d 条硬上限，未追加汇总节点" % _tiers.MAX_TASKS}
    sid, i = SYNTH_ID, 2
    while any(x["id"] == sid for x in items):
        sid = "%s%d" % (SYNTH_ID, i)
        i += 1
    # `pinned_tier="top"`：汇总是最不该省的那一步 —— 上游各档都对、汇总写歪，
    # 整条 run 的结论就废了，而这一点下游**看不出来**（router 文献里的
    # "never demote synthesis" 同一理由：失败最贵、最难发现）。
    out = items + [{"id": sid, "task": SYNTH_TASK, "title": "汇总",
                    "action": SYNTH_TASK, "role": "synthesize",
                    "agent_id": default_agent, "deps": list(leaves),
                    "difficulty": 2, "model": None, "pinned_tier": "top",
                    "deliverable": "", "accept": [], "rollback": "",
                    "checkpoint": "", "model_class": "strong", "max_minutes": 0,
                    "verify_kind": "nonempty",
                    "verify_note": "weak_verify(default): 汇总节点无 deliverable，降级 nonempty 验收（长文非空即可通过）"}]
    return out, {"added": True, "id": sid, "deps": leaves}


def _create_run(goal: str, items: List[dict], *, verify_kind: str,
                budget_ms: Optional[int], budget_tokens: Optional[int],
                parent_run_id: Optional[str] = None, origin: str = "api",
                auto_rounds: bool = False, round_no: int = 1,
                run_id: Optional[str] = None,
                max_rounds: Optional[int] = None) -> str:
    """落一条 run（tasks 行 + task_runs 行）。decompose 与 replan 共用，
    避免两处 INSERT 各自长出一套字段（那是最典型的「两套口径」起点）。
    `run_id` 可外部给：重拆要**先占位再落库**，否则并发两次重拆会生成两条子 run。"""
    run_id = run_id or uuid.uuid4().hex[:10]
    # 计划契约列必须先补齐再 INSERT；否则存量库第一次落 run 会因缺列失败。
    try:
        _runner.ensure_task_columns()
    except Exception:  # noqa: BLE001 — 补列失败交给后续 INSERT 报错，不静默改行为
        pass
    now = _tiers._now()
    for it in items:
        # T-08：逐项 verify_kind 落既有列。优先级（T-08 回归修复，2026-12-12）：
        #   ① 单项显式合法值（调用方/Leader 亲口指定）——最高；
        #   ② 调用方显式传入的 run 级 verify_kind（`decompose(body.verify_kind)`、
        #      `tasks_replan` 沿用首项值）——覆盖我们推导出的默认升级，否则调用方
        #      一指定就被静默改判（`test_task_rounds_l0` 因此红过）；
        #   ③ 我们推导出的逐项值（含 deliverable ⇒ artifacts）——最弱。
        _vk = it.get("verify_kind")
        _derived = bool(it.get("_vk_derived"))
        if _vk not in verifier.known_kinds() or (_derived and verify_kind):
            _vk = verify_kind
        db.execute(
            "INSERT INTO tasks(run_id,task_id,trace_id,goal,prompt,agent_id,deps,status,"
            "verify_kind,budget_ms,budget_tokens,difficulty,model_choice,"
            "tier,model_planned,tier_reason,agent_promoted_from,created_at,updated_at,files,"
            "reads,writes,title,action,role,deliverable,accept_json,rollback,checkpoint,"
            "model_class,max_minutes,"
            "task_type,schedule_mode,allowed_agents,required_caps,verifier_agent,"
            "schedule_reason)"
            " VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?)",
            (run_id, it["id"], run_id, goal, it["task"], it["agent_id"],
             json.dumps(it["deps"]), _vk, budget_ms, budget_tokens,
             it.get("difficulty"), it.get("model"),
             it.get("tier"), it.get("model_planned"), it.get("tier_reason"),
             it.get("agent_promoted_from") or "", now, now,
             json.dumps(it.get("files") or []),
             json.dumps(it.get("reads") or []),
             json.dumps(it.get("writes") or []),
             it.get("title") or "", it.get("action") or it["task"],
             it.get("role") or "implement", it.get("deliverable") or "",
             json.dumps(it.get("accept") or [], ensure_ascii=False),
             it.get("rollback") or "", it.get("checkpoint") or "",
             it.get("model_class") or "auto", it.get("max_minutes") or 0,
             it.get("task_type") or "",
             it.get("schedule_mode") or "",
             json.dumps(it.get("allowed_agents") or []),
             json.dumps(it.get("required_caps") or []),
             it.get("verifier_agent") or "",
             it.get("schedule_reason") or ""))
    # `max_rounds`：界面轮次框的**落库值**（2026-11-03）。存 NULL = 存量/老调用方，
    # 重拆层回落到 `MAX_ROUNDS`，行为与改版前逐字一致（不因新列出现就多跑几轮）。
    db.execute("INSERT INTO task_runs(run_id,parent_run_id,round,goal,origin,auto_rounds,"
               "max_rounds,created_at) VALUES(?,?,?,?,?,?,?,?)",
               (run_id, parent_run_id, round_no, goal, origin,
                1 if auto_rounds else 0,
                (_tiers.clamp_rounds(max_rounds) if max_rounds is not None else None), now))
    # 2026-12-17（协同 A2）：run 级预算以前只写在**每个任务行**上，`task_run_budgets`
    # 从未落过一行 ⇒ `/summary` 永远显示「未设预算」、`run_budget_exceeded()` 永远不拦、
    # v3 的重试余量闸也永远放行（实测 4 条 run 该表 0 行）。这里补上唯一真源；
    # 任务级 budget_* 保留（防止单任务在派发间隙把整条 run 的额度一次花穿）。
    if budget_ms is not None or budget_tokens is not None:
        try:
            _tiers.set_run_budget(run_id, budget_ms, budget_tokens)
        except Exception as e:  # noqa: BLE001 —— 预算落库失败不得带倒建 run
            print("[budget] run 级预算落库失败（任务级预算仍生效）：%s: %s"
                  % (type(e).__name__, e))
    return run_id


def _annotate_reviewer_models(items: List[dict], leader_model=None,
                              judge_model=None) -> None:
    """T-08 同模型自审标注：逐项写入 `reviewer_same_model` + `reviewer_models`。

    口径见 `verifier.reviewer_same_model`：已知 ≥2 全等⇒True，任一相异⇒False，
    已知 <2⇒None（不编造）。executor 取单项计划模型（`model`/`model_planned`）；
    Leader 拆解调用不回传实际模型 ⇒ 传 None；计划评审未钉模型时 judge 也为 None。
    """
    for it in items:
        exe = it.get("model") or it.get("model_planned")
        it["reviewer_same_model"] = verifier.reviewer_same_model(
            leader_model, judge_model, exe)
        it["reviewer_models"] = {"leader": leader_model, "judge": judge_model,
                                 "executor": exe}


def _allowed_models_for(known_agents: set) -> Optional[Dict[str, set]]:
    """能真正吃下 `model` 参数的 agent 的合法模型清单；取不到清单返回 None（= 不校验）。

    只给**模型域就是 CCR 的** agent 建白名单：claude/jcode（OpenAI 兼容端点）与
    `cli_agent.SPECS` 里 `model_path="ccr"` 的 CLI（pi/codex/claude-code/omp/grok/hermes，
    实测 `--model` 直接吃 CCR ID）。其余不建：
      · codebuddy/cursor 的模型域是厂商自有清单，塞 CCR ID 必报 unknown model；
      · dsh 的模型在 profile 里，没有 CLI 开关；
      · 自定义端口 agent 的模型域在它自己那边 ⇒ 拿清单判它会误杀。
    `catalog_ids()` 取不到（网关挂/无凭据）时 `checked=False` ⇒ 返回 None，
    与 P0-4「判不了就不拦」同口径，绝不把「取不到」写成「选了非法模型」。
    """
    try:
        import modelcfg
        cat = modelcfg.catalog_ids()
        ids = {str(x) for x in (cat.get("ids") or set())}
        if not cat.get("checked") or not ids:
            return None
    except Exception:  # noqa: BLE001 — 选型是增强，不许带倒拆解
        return None
    try:
        from adapters.cli_agent import SPECS as _CLI
        ccr = {a for a, sp in _CLI.items() if sp.get("model_path") == "ccr"}
    except Exception:  # noqa: BLE001
        ccr = set()
    return {a: ids for a in ({"claude", "jcode"} | ccr) if a in known_agents} or None


def _apply_pinned_model(items: List[dict], model: Optional[str],
                        allowed_models: Optional[Dict[str, set]]) -> tuple:
    """界面「模型」框 → 整条 run 钉死一个模型。返回 `(items, note)`。

    为什么在 `_plan_tiers` **之后** 调：档位层会先按难度提升执行者（`promote_agent`），
    钉模型必须以**最终执行者**判模型域；反过来先钉再抬，抬到 codebuddy 上就是必失败。

    四条边界：
      · 空值 ⇒ 不动（`mode=auto`，按难度→档位）；
      · 清单取得了但 ID 不在册 ⇒ **400**（界面只列在册 ID，到这里说明调用方写错了；
        静默降级会让用户把「没生效」当成模型太弱）；
      · 清单取不到（`checked=False`）⇒ 判不了就不拦，只给 CCR 域 agent 钉；
      · 模型域不是 CCR 的 agent ⇒ 跳过并点名（与 `_allowed_models_for` 同一口径）。
    """
    m = (model or "").strip()
    if not m:
        return items, {"mode": "auto",
                       "note": "未钉死模型：按难度→档位（t1/t2/t3），失败自动升档"}
    checked = allowed_models is not None
    if checked:
        allowed_ids = set().union(*allowed_models.values()) if allowed_models else set()
        if m not in allowed_ids:
            raise HTTPException(400, "模型 %s 不在网关清单里（界面只列在册 ID）；"
                                     "清单取不到时不会走到这条判据" % m)
        target = set(allowed_models.keys())
    else:
        target = _tiers._ccr_model_agents()
    applied, skipped = [], []
    for it in items:
        if it.get("agent_id") in target:
            it["model"] = m
            it["tier"] = "explicit"
            it["model_planned"] = m
            it["tier_reason"] = "pinned:界面钉死模型"
            applied.append(it["id"])
        else:
            skipped.append(it.get("agent_id") or "-")
    note = {"mode": "pinned", "model": m, "applied": applied,
            "skipped_agents": sorted(set(skipped)), "catalog_checked": checked}
    note["note"] = ("已钉死 %s（%d 个任务）" % (m, len(applied)) if applied else
                    "该模型不适用于本条 run 的 agent（%s），已跳过"
                    % ",".join(sorted(set(skipped))))
    return items, note


def _model_choices(known_agents: set) -> Optional[List[str]]:
    """给 Leader 提示词用的模型候选（排序后取前 40，避免把整张清单灌进 token）。"""
    m = _allowed_models_for(known_agents)
    if not m:
        return None
    union = sorted(set().union(*m.values()))
    return union[:40]


REVIEW_PROMPT = """你是任务计划评审员。只输出 JSON 对象（不要围栏、不要解释）：
{"verdict":"ok|issues","issues":[{"id":"t?","detail":"一句话指出问题"}],"suggestions":["一句话建议"]}

评审清单（逐条判，不满足就写 issue）：
1. 覆盖：每个子任务合起来是否覆盖用户目标；有没有漏掉的前置步骤或最终交付。
2. 并行：互不依赖的任务是否写成 deps:[]；是否被串成单链（有文件交集才允许串行）。
3. 文件：同一文件被多个无依赖任务读写却没有 deps 或合并。
4. 验收：每个任务是否有可判定的 deliverable/accept（产物路径/命令/JSON/明确子串）；
   只写“完成/正常/已处理”不算可判定。
5. 执行者：读文件/跑命令/改代码的任务是否选了带工具环的 agent；
   纯文本 agent 是否被派了文件任务。
6. 预算：任务数、单任务体量、总预算是否明显不匹配（任务过大或过碎）。
7. 汇总：多叶子是否有汇总节点；汇总是否 deps 覆盖全部叶子。
8. 路径：`reads` 里的文件是否真实存在（对照消息里的 repo 布局）？不存在的输入必须报 issue；
   新建产物应在 `writes`，不得把要新建的文件放进 `reads`。带项目前缀（如 agenthub/src/x.py）
   才能定位的路径不得写成裸 src/x.py。

只报你**能从计划里指出具体位置**的问题；没有就 verdict=ok。最多 8 条。"""


def _extract_json_object(text: str) -> dict:
    """从 LLM 回包里取 JSON 对象（评审用）。走与 `_extract_json_array` 同一套降级：
    原样 → 修词法 → 截断回收。取不到回 `{}`，由调用方判 fail-closed。"""
    raw = re.sub(r"```(?:json)?|```", "", str(text or ""))
    for sl, truncated in _json_slices(raw, "{", "}"):
        for cand, _dropped in _json_candidates(sl, truncated, "}"):
            for proto in (cand, _fix_json_lexical(cand)):
                try:
                    val = json.loads(proto)
                except ValueError:
                    continue
                if isinstance(val, dict):
                    return val
    _dump_bad_json(raw, "object")
    return {}


def _work_root() -> str:
    try:
        from adapters.cli_agent import DEFAULT_CWD
        base = DEFAULT_CWD
    except Exception:  # noqa: BLE001
        base = "/fs/1000/ftp/技术文档"
    return os.path.join(base, "work", "collab")


def _write_text(path: str, text: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def _brief_text(goal: str, context_block: str, items: List[dict],
                agent_note: dict) -> str:
    """一份共享的 run brief：目标 + 接单线索 + 任务表 + 验收清单。

    为什么落盘而不是把全文塞进每个 prompt：12 个子任务各带 4000 字上游产物，
    同一段上下文会被重复计费十几次；落一份 brief，任务只带路径 + 摘要。
    """
    lines = ["# Run brief", "", "## 目标", goal.strip(), ""]
    if context_block.strip():
        lines += ["## 接单线索（来自记忆/知识库/技能；引用前回原文核对）",
                  context_block.strip()[:6000], ""]
    lines += ["## 任务表", ""]
    for it in items:
        deps = ",".join(it.get("deps") or []) or "-"
        lines.append("- `%s` [%s] agent=%s model=%s deps=%s"
                     % (it.get("id"), it.get("role") or "implement",
                        it.get("agent_id") or "-",
                        it.get("model_planned") or it.get("model") or "auto", deps))
        if it.get("title"):
            lines.append("  - 标题：%s" % it["title"])
        if it.get("deliverable"):
            lines.append("  - 产物：%s" % it["deliverable"])
        if it.get("accept"):
            lines.append("  - 验收：%s" % json.dumps(it["accept"], ensure_ascii=False))
        if it.get("files"):
            lines.append("  - 文件：%s" % ", ".join(it["files"]))
    if agent_note and agent_note.get("changed"):
        lines += ["", "## 执行者调整", json.dumps(agent_note, ensure_ascii=False)]
    lines += ["", "## 纪律",
              "- 产物只写 work/ 或子任务 deliverable 指定的路径；不要改无关文件。",
              "- 开工前先读本 brief；有上游产物时先读上游产物路径。",
              "- 完成时回报：产物路径 + 验收证据（命令输出/引用来源），只回“完成”不算。"]
    return "\n".join(lines) + "\n"


async def _plan_context(goal: str, pool: List[str]) -> tuple:
    """拆解前取一次本地线索（记忆/知识库/技能），失败降级但不阻塞。"""
    block, meta = "", {}
    try:
        block, meta = await _tiers._retrieval_for(goal, "", "leader")
    except Exception as e:  # noqa: BLE001
        meta = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    caps = {}
    try:
        from adapters.cli_agent import SPECS
        for a in pool:
            sp = SPECS.get(a) or {}
            caps[a] = {"model_path": sp.get("model_path"), "label": sp.get("label")}
    except Exception:  # noqa: BLE001
        caps = {a: {} for a in pool}
    return block, {"retrieval": meta, "agents": caps}


def _fix_warnings_block(warnings: Optional[List[str]]) -> str:
    """把上一轮提醒转成 Leader 提示里的**硬约束块**（纯函数，可单测）。

    为什么必须回写（2026-11-30 实测）：同一 goal 连拆两次，结果几乎逐字相同 ——
    「并行度偏低」这类结构性问题不会因为"再生成一次"就消失，必须显式告诉模型
    "上一轮被指出这条，本轮逐条修正"。去重且最多 12 条，防止提示膨胀。
    """
    seen: List[str] = []
    for w in (warnings or [])[:12]:
        w = str(w or "").strip()
        if w and w not in seen:
            seen.append(w)
    if not seen:
        return ""
    return ("\n\n## 上一轮计划被指出的问题（本轮必须逐条修正，\n"
            "## 且不得为修正而牺牲覆盖、验收与文件重叠约束）\n"
            + "\n".join("- " + w for w in seen))


async def _review_plan(goal: str, brief: str, items: List[dict],
                       repo_block: str = "") -> dict:
    """第二次 LLM：计划评审。失败/超时 ⇒ `ok=False`，不阻塞启动。

    模型选择（2026-11-30 实测修正）：旧实现固定用 `tiers['t1'][0]`（最便宜的档），
    实测拿到 `workbuddy/hy4flash-free`，同一份计划评审要 **237s**（首轮 120s 超时、
    第二轮才回来）—— 用户看到的就是「评审未完成：TimeoutError」。评审是**一次性短任务**，
    便宜模型省不下钱、却把闸门卡死。现口径：
      · 默认用全局模型（与拆解同一条通道，实测可用）；
      · `PLAN_REVIEW_MODEL` 可显式指定（运维想换强模型时用）。
    """
    import llm
    review_model = (os.getenv("PLAN_REVIEW_MODEL") or "").strip() or None
    payload = json.dumps({"goal": goal, "brief": brief[:5000], "tasks": items,
                          "repo": (repo_block or "")[:1800]},
                         ensure_ascii=False)
    # 2026-11-30（用户报「评审未完成：TimeoutError」）：默认 45s 对 7+ 任务的计划太短。
    # 两档：首轮 `PLAN_REVIEW_TIMEOUT_S`（默认 120s），失败再试一次（brief 减半，降延迟）。
    # 两次都失败 ⇒ `ok=False` + 错误，前端据此**禁止启动**（用户令：无提醒才能跑）。
    last_err = ""
    for attempt in (1, 2):
        tmo = float(os.getenv("PLAN_REVIEW_TIMEOUT_S", "120"))
        body = payload if attempt == 1 else json.dumps(
            {"goal": goal, "brief": brief[:2000], "tasks": items,
             "repo": (repo_block or "")[:1200]}, ensure_ascii=False)
        try:
            answer, _ = await asyncio.wait_for(llm.chat_tools_loop(
                [{"role": "system", "content": REVIEW_PROMPT},
                 {"role": "user", "content": body}],
                [], None, max_rounds=1, model=review_model, scene="plan_review"),
                timeout=tmo)
            obj = _extract_json_object(answer)
            if not obj:
                last_err = "评审回包不可解析"
                continue
            issues = obj.get("issues") or []
            if not isinstance(issues, list):
                issues = []
            return {"ok": True, "verdict": obj.get("verdict") or ("issues" if issues else "ok"),
                    "issues": issues[:8],
                    "suggestions": (obj.get("suggestions") or [])[:8],
                    "model": review_model, "attempts": attempt}
        except Exception as e:  # noqa: BLE001 —— 评审是增强，不许带倒计划
            last_err = "%s: %s" % (type(e).__name__, str(e)[:200])
            continue
    return {"ok": False, "error": last_err or "unknown", "issues": []}


def _log_plan_review(run_id, review, advisories, warnings, default_agent=None):
    """T6-04：把计划评审结果落一条 profile_events（source='task_plan',
    status='plan_review'，subject=agent），供质量指标「计划审查问题率」汇总。
    best-effort：留痕失败不得让拆解整体失败；返回是否写入成功。"""
    try:
        issues = review.get("issues") or []
        detail = {
            "run": run_id,
            "ok": bool(review.get("ok")),
            "verdict": str(review.get("verdict") or "")[:40],
            "issues_count": len(issues),
            "issues": [(str(it.get("id") or "plan")[:60] if isinstance(it, dict)
                        else str(it)[:60]) for it in issues][:8],
            "advisory_count": len(advisories or []),
            "warning_count": len(warnings or []),
            "skipped": bool(review.get("skipped")),
            "model": review.get("model"),
        }
        db.log_profile_event("task_plan", default_agent or "leader", "plan_review",
                             0, trace_id=run_id, detail=detail)
        return True
    except Exception:  # noqa: BLE001 —— 留痕失败不得让拆解整体失败
        return False


#: 每任务 token 量级（本机实测：9 任务 run 6.87M / 7 任务 1.56M；这里取保守量级）。
PLAN_TASK_TOKENS = {1: 120_000, 2: 250_000, 3: 500_000}
#: 预估 token 超此阈值需显式 confirm_cost（env 可调；<=0 关闭闸门）。
COST_GATE_TOKENS_DEFAULT = 400_000
#: 2026-12-17（B4）：历史分位缓存。旧常量比实测低 2–7 倍（t3 均值 936k、最大 6.87M），
#: 成本闸门挂在假数字上等于没挂。有 ≥5 个同难度样本时用 p50（不低于原常量，封顶 2M）；
#: 样本不足时退回常量（不编造）。300s 缓存，不每请求扫表。
_HIST_TOKENS: Dict[str, Any] = {"at": 0.0, "data": {}}
_HIST_TOKENS_TTL_S = 300.0
_HIST_TOKENS_CEILING = 2_000_000


def _history_task_tokens(days: int = 180) -> Dict[int, list]:
    import time as _time
    now = _time.monotonic()
    if now - float(_HIST_TOKENS.get("at") or 0) < _HIST_TOKENS_TTL_S:
        return _HIST_TOKENS.get("data") or {}
    data: Dict[int, list] = {}
    try:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        since = (_dt.now(_tz.utc) - _td(days=days)).isoformat()
        rows = db.query("SELECT difficulty,spent_tokens FROM tasks"
                        " WHERE spent_tokens>0 AND difficulty IS NOT NULL AND created_at>=?",
                        (since,))
        for r in rows:
            try:
                data.setdefault(int(r["difficulty"]), []).append(int(r["spent_tokens"]))
            except (TypeError, ValueError):
                continue
    except Exception:  # noqa: BLE001 — 读不到历史就用常量
        data = {}
    _HIST_TOKENS.update({"at": now, "data": data})
    return data


def _task_token_estimate(difficulty: int) -> int:
    """单任务 token 量级：历史 p50 优先（n≥5），否则回退常量。纯读，不写库。"""
    base = PLAN_TASK_TOKENS.get(difficulty, PLAN_TASK_TOKENS[2])
    vals = sorted(_history_task_tokens().get(difficulty) or [])
    if len(vals) < 5:
        return base
    p50 = vals[len(vals) // 2]
    return max(base, min(_HIST_TOKENS_CEILING, int(p50)))


def _cost_gate_threshold() -> int:
    try:
        return int(os.getenv("TASK_COST_GATE_TOKENS", str(COST_GATE_TOKENS_DEFAULT)))
    except (TypeError, ValueError):
        return COST_GATE_TOKENS_DEFAULT


def _estimate_plan(goal: str, items: List[dict], rounds: int = 1) -> dict:
    # 不按价格猜 credits：没有可靠单价时给区间不如写 unknown。tokens/minutes 只作量级提示。
    # 2026-12-16：旧的 900 tokens/任务 比本机实测低 2 个数量级（实测 223k~763k/任务），
    # 成本闸门挂在假数字上等于没挂；改为按难度量级估算，并注明 confidence=low。
    per = sum(_task_token_estimate(_clamp_difficulty(it.get("difficulty")))
              for it in items)
    factor = 1.0 + 0.5 * max(0, int(rounds or 1) - 1)
    tokens = int((len(goal or "") // 2 + per) * factor)
    minutes = sum(_clamp_minutes(it.get("max_minutes")) or 2 for it in items)
    return {"tokens": tokens, "minutes": minutes, "credits": None,
            "confidence": "low",
            "note": "按任务难度量级估算（非实测）；credits 依赖实际路由与账本，启动后由回填给出"}


def _cost_gate(estimate: Optional[dict], confirm: bool = False) -> dict:
    """成本闸门（纯函数）：预估 token 超阈值 ⇒ 非 dry_run 落库须 confirm_cost=true。"""
    threshold = _cost_gate_threshold()
    est = int((estimate or {}).get("tokens") or 0)
    required = threshold > 0 and est > threshold
    confirmed = bool(confirm) and required
    msg = ""
    if required and not confirm:
        msg = ("预计 ~%d tokens 超过确认阈值 %d（TASK_COST_GATE_TOKENS）；"
               "确认后重试并带 confirm_cost=true" % (est, threshold))
    return {"threshold_tokens": threshold, "estimated_tokens": est,
            "requires_confirm": required, "confirmed": confirmed, "message": msg}


def _single_plan_items(goal: str, agent: str) -> List[dict]:
    """单 agent 模式：目标直接成为 1 个任务（不拆解，不追加汇总）。"""
    return [{"id": "t1", "task": goal, "title": _short_title(goal),
             "agent_id": agent, "deps": [], "difficulty": 2,
             "files": [], "role": "implement", "model_class": "auto"}]


def _single_agent(body_default, pool_agents: List[str], known: set,
                  fallback: str) -> str:
    """单 agent 模式选执行者：显式默认 > 所选池首个 > 带工具环的常见执行者。"""
    if body_default:
        return body_default
    if pool_agents:
        return pool_agents[0]
    for cand in ("claude-code", "codex", "dsh", "pi"):
        if cand in known:
            return cand
    return fallback


def recommend_mode(goal: str) -> dict:
    """零 LLM 的模式建议（纯启发式，不花钱、不写库）。

    2026-12-16（协同 v3 / 907+OSS 调研）：多 Agent 只在「目标可拆成独立并列
    子任务」时有净收益；默认单 Agent。这里给前端一个稳定的成本/模式对照：
    没测到并列信号就建议 single，并给出两臂量级预估让人自己选。
    """
    raw = str(goal or "")
    text = " ".join(raw.split())
    signals: List[str] = []
    lines = [x.strip() for x in raw.splitlines() if x.strip()]
    enum = [x for x in lines if re.match(r"^(\d+[.)、]|[-*•])\s*\S", x)]
    if len(enum) >= 2:
        signals.append("列出 %d 个并列条目" % len(enum))
    if any(k in text for k in ("分别", "各自", "并行", "同时产出", "逐一", "逐个")):
        signals.append("明确要求分别/并行产出")
    if any(k in text for k in ("多个模块", "多份", "两个方案", "三种", "各模块", "多个文件")):
        signals.append("存在多个可独立对象")
    # 写入同一处/强顺序的耦合信号：降低「拆开并行」的建议强度
    if any(k in text for k in ("同一文件", "单线程", "依次修改", "统一重写")):
        signals = []
    collab = bool(signals) and len(text) >= 24
    single = _estimate_plan(text, [{"difficulty": 2}])["tokens"]
    multi_items = [{"difficulty": 2} for _ in range(3)]
    collab_tokens = _estimate_plan(text, multi_items)["tokens"]
    if collab:
        reasons = list(signals) + [
            "可拆成 2–4 个独立子任务；预计约 %d× 单 Agent token（先预览，不直接启动）"
            % max(1, round(collab_tokens / max(1, single)))
        ]
    else:
        reasons = ["未检测到清晰的并列子目标：单 Agent 上下文连续、成本约为协同的 1/%d"
                   % max(1, round(collab_tokens / max(1, single)))]
    return {"ok": True, "mode": "recommend",
            "recommended": "collab" if collab else "single",
            "reasons": reasons, "signals": signals,
            "estimates": {"single": single, "collab": collab_tokens},
            "ratio": round(collab_tokens / max(1, single), 1),
            "tasks_hint": 3 if collab else 1, "dry_run": True}


def _plan_doc(plan_id: str, goal: str, items: List[dict], *,
              brief: str, context: dict, review: dict, warnings: List[str],
              synthesis: dict, tier_note: dict, pin_note: dict,
              agent_note: dict, file_note: dict, par_note: Optional[dict],
              rounds: int, advisories: Optional[List[str]] = None) -> dict:
    return {
        "plan_id": plan_id,
        "goal": goal,
        "brief": brief,
        "brief_path": "",
        "context": context,
        "pattern": ("single" if len(items) <= 1 else
                    ("pipeline" if par_note is None and any(it.get("deps") for it in items)
                     else "parallel")),
        "tasks": items,
        "warnings": warnings,
        #: 评审建议（**不拦启动**）。回写给下一轮 Leader 用，前端单独展示。
        "advisories": advisories or [],
        "review": review,
        "estimate": _estimate_plan(goal, items, rounds),
        "orchestration": {"max_concurrency": _tiers.MAX_CONCURRENCY,
                          "max_tasks": _tiers.MAX_TASKS, "rounds": rounds},
        "synthesis": synthesis,
        "tiers": tier_note,
        "model_policy": pin_note,
        "agent_policy": agent_note,
        "file_serialization": file_note,
        "parallelism_warning": (par_note or {}).get("warning"),
        "auto_rounds": rounds >= 2,
        "rounds": rounds,
        "max_rounds": rounds,
        "round_choices": list(_tiers.ROUND_CHOICES),
    }


@router.post("/api/tasks/decompose")
async def decompose(body: DecomposeIn):
    import llm
    if body.verify_kind not in verifier.known_kinds():
        raise HTTPException(400, "未知 verify_kind: %s（可用 %s）"
                            % (body.verify_kind, ", ".join(verifier.known_kinds())))
    known = set()
    if _tiers._ctx.get("agent_ids_fn"):
        known = set(_tiers._ctx["agent_ids_fn"]())
    # 2026-11-27：多选执行者收窄候选池。传了却全不在池里 ⇒ 400，不静默退回全集
    # （退回全集会让「我选了 3 个」变成「其实 11 个都能上」，是最难发现的那种假生效）。
    pool_agents: List[str] = []
    if body.agents:
        pool_agents = [a for a in dict.fromkeys(body.agents) if a in known]
        unknown = [a for a in body.agents if a not in known]
        if unknown:
            raise HTTPException(400, "执行者不在池里：%s（可用 %s）"
                                % (", ".join(unknown), ", ".join(sorted(known)) or "-"))
        if not pool_agents:
            raise HTTPException(400, "agents 为空（传了就至少给一个）")
    if body.assign_mode not in ("auto", "spread"):
        raise HTTPException(400, "assign_mode 只支持 auto|spread")
    if body.force_agents and not pool_agents:
        raise HTTPException(400, "force_agents=true 需要同时给 agents")
    leader_pool = pool_agents or sorted(known)
    default = (body.default_agent
               or (pool_agents[0] if pool_agents else None)
               or ("jcode" if "jcode" in known else (sorted(known)[0] if known else "jcode")))
    allowed = _allowed_models_for(known)
    plan_id = "p_" + uuid.uuid4().hex[:10]

    context_block, context_meta = "", {}
    # 拆解阶段的取证：必须在分支**外**初始化 —— 客户端提交计划时走另一分支，
    # 留着在 else 里定义会让后面的 warnings.extend 直接 NameError。
    if body.mode not in ("auto", "single", "recommend"):
        raise HTTPException(400, "mode 只支持 auto|single|recommend")
    if body.mode == "recommend":
        if body.tasks is not None:
            raise HTTPException(400, "mode=recommend 不接收 tasks")
        return recommend_mode(body.goal)
    if body.mode == "single" and body.tasks is not None:
        raise HTTPException(400, "mode=single 与 tasks 二选一（单任务模式不接收外部计划）")
    extract_notes: List[str] = []
    client_plan = body.tasks is not None
    if client_plan:
        items = body.tasks or []
        review = {"ok": False, "error": "客户端提交的计划，跳过评审", "issues": []}
    elif body.mode == "single":
        single_agent = _single_agent(body.default_agent, pool_agents, known, default)
        items = _single_plan_items(body.goal, single_agent)
        review = {"ok": True, "skipped": True, "issues": [],
                  "note": "single 模式：单 agent 直接执行，不拆解、不评审"}
    else:
        if not llm.configured():
            raise HTTPException(503, "LLM 未配置，无法拆解")
        context_block, context_meta = await _plan_context(body.goal, leader_pool)
        user = body.goal
        user += _fix_warnings_block(body.fix_warnings)
        if context_block.strip():
            user += ("\n\n## 本地线索（只作拆解参考；引用前回原文核对）\n"
                     + context_block.strip()[:5000])
        _repo = repo_snapshot(goal=body.goal)
        if _repo:
            # 2026-12-17（B1）：Leader 看不到仓库时只能编路径（实测 12 条任务因此人工救回）。
            user += "\n\n## 仓库现状（机器扫描；reads 必须真实存在，新建文件放 writes）\n" + _repo
            context_meta = dict(context_meta or {})
            context_meta["repo_snapshot"] = {"ok": True, "chars": len(_repo)}
        messages = [{"role": "system", "content": (
            LEADER_PROMPT
            .replace("{agents}", ", ".join(sorted(known)) or "jcode")
            .replace("{default}", default)
            .replace("{models}", _agent_model_block(_model_choices(known)))
            .replace("{maxn}", str(_tiers.LEADER_MAXN)))},
            {"role": "user", "content": user}]
        # 2026-12-01：JSON 产物场景单独抬预算。4096 token 对「多任务 × 多字段」的
        # DAG 太紧，截断在半个对象上时 json 报的错是「缺逗号」，看起来像模型写错了
        # —— 实测 502 就是这么来的。默认值不变，只在这里覆盖。
        plan_tokens = PLAN_MAX_TOKENS
        try:
            answer, _ = await asyncio.wait_for(llm.chat_tools_loop(
                messages, [], None, max_rounds=1, scene="decompose",
                max_tokens=plan_tokens),
                timeout=float(os.getenv("PLAN_TIMEOUT_S", "60")))
            items = _validate_dag(_extract_json_array(answer, extract_notes),
                                  known, default, allowed,
                                  default_verify_kind=body.verify_kind)
        except HTTPException:
            raise
        except asyncio.TimeoutError:
            raise HTTPException(504, "Leader 拆解超时（PLAN_TIMEOUT_S）；"
                                     "可重试或换更快的模型")
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"Leader 拆解失败: {e}")

    # 文件重叠闸门必须在 ensure_synthesis **之前**、档位层**之前**：
    #   · 之前（相对汇总节点）：串行化会改 deps，汇总节点的 deps 要按**串行化后的叶子**算，
    #     否则会 dep 到一个已经不是叶子的节点（冗余等待，且掩盖真正缺口）；
    #   · 之前（相对档位层）：叶子才钉最高档，档位层必须看到最终形态。
    if client_plan or body.mode == "single":
        items = _validate_dag(items, known, default, allowed,
                              default_verify_kind=body.verify_kind)
    items, file_note = serialize_file_overlaps(items)
    # 汇总节点在 try 之外补：它抛错是**我们的** bug，不该被报成「Leader 拆解失败」。
    items, synth = ensure_synthesis(items, default)
    # 2026-12-16：Auto 拆解默认条数上限（COLLAB_MAX_TASKS，默认 4，含代码追加的汇总）。
    # 客户端提交的计划（用户手改）不受此限，仍由 MAX_TASKS=12 兜底。
    if not client_plan and body.mode != "single" and len(items) > _tiers.COLLAB_MAX_TASKS:
        raise HTTPException(
            400, "拆出 %d 个任务（含汇总）超过默认上限 %d（TASK_COLLAB_MAX_TASKS）；"
                 "请减少任务数或调大 TASK_COLLAB_MAX_TASKS"
                 % (len(items), _tiers.COLLAB_MAX_TASKS))
    # T-12：落库前最终形态再检孤儿叶子。_validate_dag 阶段多叶子合法（汇总还没补），
    # 只有到这里才能判定「谁被收口、谁是真孤儿」；手动/API 直落库（client_plan /
    # plan/run）与 LLM 拆解共用本入口，同一把尺。
    _assert_no_orphan_leaves(items)
    # 2026-11-30：契约机械补齐放在**评审之前** —— 让评审看到真实计划，
    # 而不是报一堆“deliverable 为空”这种确定性可补的 issue（它们会让闸门永远清不了零）。
    items, contract_note = autofill_contracts(items)
    # 2026-12-17（B1）：落库前做路径预检。reads 缺失 = 计划已经错了（不是判不了）：
    # 执行者只能编内容或空跑到超时。可选输入（原文写“若存在”）只提示不阻断。
    pre = path_preflight(items)
    # T-08：契约补齐后新得 deliverable 的默认项（note 仍为 weak_verify(default)）升级为
    # artifacts 并清注记；显式 nonempty 项带 weak_verify(explicit)，不在此列（兼容铁律）。
    for _it in items:
        if (str(_it.get("deliverable") or "").strip()
                and _it.get("verify_kind") == "nonempty"
                and str(_it.get("verify_note") or "").startswith("weak_verify(default)")):
            _it["verify_kind"] = "artifacts"
            _it["verify_note"] = ""
    # 2026-11-27（T5）：强制执行者放在这里 —— 两个边界都必须满足：
    #   · 在 `ensure_synthesis` **之后**：汇总节点靠 `pinned_tier=top` 被抬到顶层执行者，
    #     先强制会把汇总也钉成用户选的 a1/a2（实测第一版就出了 `reason=forced` 的汇总节点）；
    #   · 在 `_plan_tiers` **之前**：模型按执行者的模型域算，先算模型再换执行者
    #     会得到不属于该 agent 域的模型 ID。
    agent_note = {"mode": body.assign_mode, "pool": pool_agents, "forced": 0, "changed": []}
    if body.force_agents:
        items, agent_note = _apply_forced_agents(items, pool_agents, body.assign_mode)
    items, tier_note = _tiers._plan_tiers(items, known)
    # 钉死模型必须在档位层**之后**（见 `_apply_pinned_model` 文档串）：档位层会提升执行者，
    # 先钉再抬可能把 CCR 模型 ID 抬到一个不吃它的 agent 上。
    items, pin_note = _apply_pinned_model(items, body.model, allowed)
    # 并行度体检：只告警不拒绝（串行 DAG 在真有依赖时合法，这里让「退化」可见）。
    par_note = parallelism_note(items)
    if par_note and not file_note:
        # Leader 自己按 files 串的：不是退化。全部非空依赖都有文件交集 ⇒ 直接不报警；
        # 只有部分有交集才补一句说明（剩余部分仍可能是真退化，不能一并静音）。
        driven = file_driven_deps(items)
        total_deps = sum(len(it.get("deps") or []) for it in items)
        if driven and total_deps and len(driven) >= total_deps:
            par_note = None
        elif driven:
            par_note = dict(par_note, reason="partly_file_overlap",
                            file_driven_deps=len(driven),
                            warning=par_note["warning"] + (
                                "（其中 %d 条依赖由同文件声明决定，属刻意串行，不算退化）"
                                % len(driven)))
    if par_note and file_note:
        # 刻意串行不是退化：不加这句，「为防同文件覆盖而串行」会被读成「Leader 又拆成单链」。
        par_note = dict(par_note, reason="file_overlap",
                        file_serialization=file_note["count"],
                        warning=par_note["warning"] + (
                            "（其中 %d 处是为避免同文件覆盖而**刻意**串行，见 file_serialization）"
                            % file_note["count"]))
    # 轮次：显式 `rounds` 优先，其次老开关 `auto_rounds`（true→2/false→1），最后默认 1。
    rounds = _tiers.clamp_rounds(
        body.rounds if body.rounds is not None else (2 if body.auto_rounds else 1))

    # ── 计划评审（第二次 LLM）──
    # 2026-11-30：客户端提交的计划**也要评**（除非 plan_review=false）。旧实现在
    # `tasks` 非空时直接跳过 ⇒ 用户改完卡片无法重评审，闸门永远只能靠“再拆一次”清。
    if body.plan_review:
        if body.mode != "single":
            brief_for_review = _brief_text(body.goal, context_block, items, agent_note)
            review = await _review_plan(body.goal, brief_for_review, items,
                                         repo_block=repo_snapshot(goal=body.goal))
    # T-08 同模型标注（拆解 Leader 实际模型未回传 ⇒ leader=None；未评/未钉 judge=None）
    _annotate_reviewer_models(
        items, leader_model=None,
        judge_model=(review.get("model") if body.plan_review else None))
    # 2026-11-30（用户令「零提醒才能启动」的落地）：
    # **阻断型** = 可机械判定、可修的结构问题（并行度 / 文件重叠 / 执行者 / 线索不可用 /
    # 评审未跑完）。**建议型** = 评审员对计划的文字意见 —— 它们是开放集合，实测「6→3→6」
    # 越重生成越多（每轮都是新计划新 nit），若一并拦启动，闸门会变成永久死锁。
    # 所以：`warnings` 只放阻断型（前端据此禁用启动），评审意见落 `advisories` 单独展示，
    # 且**仍会回写给下一轮 Leader**（先消建议，再消阻断，收敛更快）。
    warnings: List[str] = []
    advisories: List[str] = []
    # 拆解阶段的取证（截断丢条）必须变成可见 warning —— 静默少几条任务比报错更危险。
    warnings.extend(extract_notes)
    warnings.extend(pre.get("warnings") or [])
    advisories.extend(pre.get("advisories") or [])
    if par_note:
        warnings.append(par_note["warning"])
    if agent_note.get("warnings"):
        warnings.extend(agent_note["warnings"])
    for issue in (review.get("issues") or []):
        if isinstance(issue, dict):
            advisories.append("%s: %s" % (issue.get("id") or "plan", issue.get("detail") or ""))
        else:
            advisories.append(str(issue))
    if review.get("ok") is False:
        # 评审没跑完本身就是阻断项：没评过就不该放行（用户令）。
        warnings.append("评审未完成：%s" % (review.get("error") or "unknown"))
    if not (context_meta.get("retrieval") or {}).get("ok", True) and not client_plan:
        warnings.append("接单线索不可用：%s"
                        % (context_meta.get("retrieval") or {}).get("error", "unknown"))

    brief = _brief_text(body.goal, context_block, items, agent_note)
    doc = _plan_doc(plan_id, body.goal, items, brief=brief, context=context_meta,
                    review=review, warnings=warnings, synthesis=synth, tier_note=tier_note,
                    advisories=advisories,
                    pin_note=pin_note, agent_note=agent_note, file_note=file_note,
                    par_note=par_note, rounds=rounds)
    if contract_note:
        doc["contract_fill"] = contract_note
    doc["preflight"] = pre
    doc["mode"] = body.mode
    gate = _cost_gate(doc.get("estimate"), body.confirm_cost)
    doc["cost_gate"] = gate
    # 预览也落一份 brief，方便用户/执行者核对；不落库、不产生 run。
    brief_path = _write_text(os.path.join(_work_root(), "plans", plan_id, "brief.md"), brief)
    doc["brief_path"] = brief_path

    if body.dry_run:
        doc.update({"run_id": None, "running": False, "dry_run": True, "round": 1,
                    "note": "dry_run：只拆解未落库；确认后把 tasks 原样传回并 dry_run=false"})
        return doc

    if gate["requires_confirm"] and not body.confirm_cost:
        raise HTTPException(409, gate["message"])

    run_id = _create_run(body.goal, items, verify_kind=body.verify_kind,
                         budget_ms=body.budget_ms, budget_tokens=body.budget_tokens,
                         auto_rounds=rounds >= 2, max_rounds=rounds)
    run_brief_path = _write_text(os.path.join(_work_root(), run_id, "brief.md"), brief)
    doc.update({"run_id": run_id, "brief_path": run_brief_path, "running": body.auto_run,
                "round": 1})
    if body.auto_run:
        _runner._start_runner(run_id)
    if file_note:
        try:
            db.log_profile_event("task_plan", body.default_agent or "leader", "file_overlap",
                                 0, trace_id=run_id, detail=dict(file_note, run=run_id))
        except Exception:  # noqa: BLE001 —— 留痕失败不得让拆解整体失败
            pass
    try:
        db.log_profile_event(
            "task_plan", body.default_agent or "leader", "verify_policy", 0,
            trace_id=run_id,
            detail={"run": run_id, "tasks": [
                {"id": _it.get("id"), "verify_kind": _it.get("verify_kind"),
                 "verify_note": _it.get("verify_note"),
                 "reviewer_same_model": _it.get("reviewer_same_model"),
                 "reviewer_models": _it.get("reviewer_models")}
                for _it in items]})
    except Exception:  # noqa: BLE001 —— 留痕失败不得让拆解整体失败
        pass
    if par_note:
        # 只有真落库的 run 才留痕（dry_run 不写库是既有约定，见 DecomposeIn.dry_run 注释）
        try:
            db.log_profile_event("task_plan", body.default_agent or "leader", "low_parallelism",
                                 0, trace_id=run_id, detail=dict(par_note, run=run_id))
        except Exception:  # noqa: BLE001 —— 留痕失败不得让拆解整体失败
            pass
    # T6-04：计划评审结果落 profile_events（供质量指标「计划审查问题率」）
    _log_plan_review(run_id, review, advisories, warnings, body.default_agent)
    return doc


class PlanRunIn(BaseModel):
    """确认后的计划 → 落库执行。

    与 DecomposeIn 的差别只有一点：**不再调 LLM**。计划是用户在预览里改过的，
    再拆一次等于把用户的修改丢掉。
    """
    goal: str = Field(min_length=4, max_length=4000)
    tasks: List[dict]
    verify_kind: str = "nonempty"
    budget_ms: Optional[int] = None
    budget_tokens: Optional[int] = None
    rounds: int = 1
    auto_run: bool = True
    default_agent: Optional[str] = None
    model: Optional[str] = None
    agents: Optional[List[str]] = None
    confirm_cost: bool = False


@router.post("/api/tasks/plan/run")
async def plan_run(body: PlanRunIn):
    """把确认后的计划原样落 run（不重新拆解）。"""
    return await decompose(DecomposeIn(
        goal=body.goal, tasks=body.tasks, verify_kind=body.verify_kind,
        budget_ms=body.budget_ms, budget_tokens=body.budget_tokens,
        rounds=body.rounds, auto_run=body.auto_run, default_agent=body.default_agent,
        model=body.model, agents=body.agents, dry_run=False, plan_review=False,
        confirm_cost=body.confirm_cost))
