"""CLI Agent 适配器：一次子任务 = 一个**无头进程**。

为什么需要（2026-10-29 实测）：派发池此前只有 claude/jcode 两个 OpenAI 兼容端点，
`chat()` 只发 messages、不带 `tools` ⇒ 文件/命令类子任务只能**编造**，而文本层
verifier 判不出来（实测 `/etc/hostname` 真值 `zzst`，claude 回 `AGNES-2.5-FLASH`
且 `verdict=pass`）。这些 CLI 自带工具环，是唯一能把这类活干完的执行者。

判据（每条都有实测依据，改之前先看）：
  ① **一进程一任务**，stdout 即产物；不做 `--resume` 续接 —— 子任务之间本不该共享上下文，
     续接还会把上一次的失败上下文带进重试。
  ② 超时由调用方给（`timeout_s`），到点杀**整个进程组**：这些 CLI 都会派生子进程，
     只 kill 父进程会留孤儿继续烧 token。
  ③ **空输出 = 失败**。`pi` 的默认模型实测返回空响应（退出码 0），记 success 就是
     又一次假绿 —— 与 `openai_compat` 的 `nonempty` 判据同口径。
  ④ 二进制找不到 ⇒ `available()` 为假 ⇒ registry 不把它放进派发池（运行期才炸太贵）。
  ⑤ `model_path` 分两档：`ccr` 的 CLI 直接吃 CCR 模型 ID（实测 claude/pi 生效）；
     `native` 的（codebuddy/cursor）模型域是自己的厂商清单，塞 CCR ID 必报
     `unknown model` ⇒ **不透传**，只记 `model="native"`。
     ⚠ codebuddy 的这条**依然成立**（2026-11-03 复核）：它只认**本地清单里有的**
     CCR ID —— 实测 `alibaba/qwen3.8-flash`（已写进 ~/.codebuddy/models.json；
     独立 CLI 读这份，桌面端/包内 CLI 读 ~/.workbuddy/models.json，两份都要有）
     真回包，而 `alibaba/qwen3.8-max`（不在本地清单）报
     "Please use --model <model_id>"。故派发侧按档位透传 CCR ID 仍是必失败，
     `model_path="native"` 保持不变（判例 321）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import events
from .base import BaseAdapter

#: dsh 的 headless 需要 provider 凭据；与 `systemctl --user cat dsh` 的
#: `EnvironmentFile=` 同一来源（同一台机、同一个用户，不另存一份）。
DSH_ENV_FILE = "/fs/1000/ftp/技术文档/dsh-src/.env"

#: pi 的默认模型（`ccr-free` → `deepseek/deepseek-flash`）实测**返回空响应**，
#: 必须显式给一个可用模型才出话。默认值与 dsh/claude 当前生产口径一致。
#:
#: 🚩 2026-11-02：原值 `agnes/agnes-2.5-flash` 已被上游从 CCR 清单摘掉（400
#: `model_resolution`）⇒ 任何**未指定 model** 的任务派发都会静默返回空输出
#: （`empty-output` 分支，`cli_agent.py` 会判失败但报的是「空输出」不是「模型不存在」）。
PI_DEFAULT_MODEL = os.getenv("TASK_CLI_MODEL", "workbuddy/glm-5.3-flash")


# ── argv 构造（每个 CLI 一行，便于逐条核对）────────────────────────────

def _argv_claude(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    return ["-p"] + list(x) + [p, "--output-format", "text"] + (["--model", m] if m else [])


def _argv_codex(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    # --json 出 NDJSON：能同时拿到正文与 usage，省掉解析横幅
    a = ["exec", "--skip-git-repo-check", "--json"] + list(x)
    return a + (["-m", m] if m else []) + [p]


def _argv_dsh(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    # 模型在 profile 的 `agent-default-model` 里，无 CLI 开关
    return list(x) + ["headless", p]


def _argv_pi(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    return ["-p"] + list(x) + (["--model", m] if m else []) + [p]


def _argv_codebuddy(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    # --no-session-persistence：headless 派发/子代理调用不落会话文件，
    # 否则每次派发都会在 <cwd 桶> 写一条会话，污染用户的「历史会话」下拉
    # （2026-11-09 实测 /tmp 与 workspace 桶都混进过测试会话）。
    a = ["-p", p, "--output-format", "text", "--no-session-persistence"] + list(x)
    return a + (["--model", m] if m else [])


def _argv_grok(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    return ["-p", p] + list(x) + (["--model", m] if m else [])


def _argv_hermes(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    return ["-z", p] + list(x) + (["--model", m] if m else [])


def _argv_omp(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    return ["-p", p] + list(x) + (["--model", m] if m else [])


def _argv_cursor(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    return ["-p", p] + list(x) + (["--model", m] if m else [])


# T3-03 分阶段接入：未进派发池的两家先用显式 staged 规格。
# OpenClaw 本机 2026-07-11 已下线（无二进制），OpenCode 已安装但直接塞进
# SPECS 会让 registry.dispatchable_ids() 立刻多出它 ⇒ 改变既有调度行为。
# 故只在 STAGED_SPECS 登记，经 staged_adapter() 显式构造，不进 build_adapters()。
def _argv_openclaw(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    return ["agent", "--message", p] + list(x) + (["--model", m] if m else [])


def _argv_opencode(p: str, m: Optional[str], x: List[str] = ()) -> List[str]:
    # 2026-12-20 本机 `opencode run --help`：-m/--model provider/model
    return ["run"] + list(x) + (["-m", m] if m else []) + [p]


# ── 输出清洗 ─────────────────────────────────────────────────────────

_PI_BANNER = re.compile(
    r"^\[(?:auto-plan|mem|empty-response-guard|hub-facade|security-guard|summary-owner|wigolo)\]")


def _clean_text(out: str) -> Tuple[str, Optional[dict]]:
    return out.strip(), None


def _clean_codex(out: str) -> Tuple[str, Optional[dict]]:
    """NDJSON：正文在 `item.completed/agent_message`，用量在 `turn.completed/usage`。"""
    texts: List[str] = []
    usage: Optional[dict] = None
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "item.completed":
            it = ev.get("item") or {}
            if it.get("type") == "agent_message" and it.get("text"):
                texts.append(it["text"])
        elif ev.get("type") == "turn.completed":
            u = ev.get("usage") or {}
            if u.get("output_tokens") is not None:
                usage = {"prompt_tokens": u.get("input_tokens"),
                         "completion_tokens": u.get("output_tokens"),
                         "total_tokens": (u.get("input_tokens") or 0)
                         + (u.get("output_tokens") or 0)}
    if not texts:   # 非 JSON 尾部（旧版 codex）回落纯文本
        return out.strip(), usage
    return "\n".join(texts).strip(), usage


def _codex_usage(u: dict) -> Optional[dict]:
    """codex 的 usage 字段名（input/output_tokens）→ 事件契约的通用口径。"""
    if not isinstance(u, dict) or u.get("output_tokens") is None:
        return None
    return {"prompt_tokens": u.get("input_tokens"),
            "completion_tokens": u.get("output_tokens"),
            "total_tokens": (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0)}


def _codex_line_events(obj: dict) -> List[Tuple[str, dict]]:
    """codex `--json` NDJSON 单行 → v1 事件（type, payload）列表。

    字段识别与 `_clean_codex` 同源：正文在 `item.completed/agent_message`，
    用量在 `turn.completed/usage`；工具类 item 只在能确定类型时映射，
    不认识的 item 忽略（不让上游新增类型把事件层打挂）。
    """
    out: List[Tuple[str, dict]] = []
    if not isinstance(obj, dict):
        return out
    typ = obj.get("type")
    it = obj.get("item") or {}
    itt = it.get("type")
    if typ == "item.completed" and itt == "agent_message" and it.get("text"):
        out.append(("message_delta", {"text": it["text"]}))
    elif typ in ("item.started", "item.completed") and itt in (
            "command_execution", "mcp_tool_call", "file_change", "web_search"):
        cid = it.get("id") or it.get("call_id")
        if typ == "item.started":
            out.append(("tool_call", {
                "call_id": cid, "name": itt,
                "input": it.get("command") or it.get("arguments")
                         or it.get("query") or ""}))
        else:
            out.append(("tool_result", {
                "call_id": cid, "name": itt,
                "output": it.get("aggregated_output") or it.get("output")
                          or it.get("result") or "",
                "exit_code": it.get("exit_code")}))
    elif typ == "turn.completed":
        u = _codex_usage(obj.get("usage") or {})
        if u:
            out.append(("usage", u))
    elif typ in ("error", "turn.failed"):
        err = obj.get("error")
        msg = (obj.get("message") or (err.get("message") if isinstance(err, dict) else err)
               or json.dumps(obj, ensure_ascii=False)[:300])
        out.append(("error", {"reason": "provider_error", "message": str(msg)}))
    return out


def _clean_pi(out: str) -> Tuple[str, Optional[dict]]:
    lines = [ln for ln in out.splitlines() if not _PI_BANNER.match(ln)]
    return "\n".join(lines).strip(), None


def _clean_omp(out: str) -> Tuple[str, Optional[dict]]:
    lines = [ln for ln in out.splitlines() if ln.strip() != "Working..."]
    return "\n".join(lines).strip(), None


def _clean_dsh(out: str) -> Tuple[str, Optional[dict]]:
    """`dsh headless` 会先打 `dsh: reasoning:` 一段推理，再空两行给正文。"""
    s = out.strip()
    if s.startswith("dsh: reasoning:"):
        parts = re.split(r"\n\s*\n", s, maxsplit=1)
        s = parts[1].strip() if len(parts) > 1 else ""
    return s, None


def _structured_errors(stdout: str) -> List[str]:
    """从 NDJSON 尾巴里抽**结构化错误**（codex `--json` 的 error/turn.failed 行）。

    为什么单独抽：这些行的正文才是真原因（如 401 报文），而 stderr 只有进程提示。
    """
    out: List[str] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        typ = str(ev.get("type") or "")
        if typ not in ("error", "turn.failed", "failure", "stream_error"):
            continue
        e = ev.get("error")
        msg = (e.get("message") if isinstance(e, dict) else str(e or "")) or ev.get("message")
        if msg:
            out.append("%s: %s" % (typ, str(msg)))
    return out


#: CLI 打到 stderr 的**非致命告警**：`[<agent>:<code>] {json}` 单行。
#: 2026-11-28 实测（hub 适配器直调 claude-code）：标题生成子调用用
#: `workbuddy/glm-5.3-flash[1m]` 时必打这一行，而主调用照常成功（exit 0 / 回文正常）。
#: 旧实现把它当失败原因入库 ⇒ 库里 2 条任务的 error 只剩这行告警、真原因不可见
#: （`exit:1: [claude-code:unrecognized_model] {...}`）。与 codex
#: `Reading additional input from stdin...` 同族：**任何单个流都不得独占结论**。
_AGENT_WARN_RE = re.compile(r"^\[[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+\]\s*\{.*\}\s*$")


def _failure_tail(stderr: str, stdout: str, extra: Tuple[str, ...] = (),
                  limit: int = 500) -> str:
    """退出码非 0 时拼出**真正的失败原因**（优先级：结构化错误 > 显式报文 > stderr > stdout）。

    2026-11-27 实测反例：codex 把 `Reading additional input from stdin...`（纯进程提示）
    写在 stderr，真正的 401 在 stdout 的 NDJSON 里；旧实现 `(stderr or stdout)` 只要
    stderr 非空就**把 stdout 整段丢掉** ⇒ 库里 4 条任务的 error 全是这句提示，
    根因不可见。判据：任何单个流都不能独占结论，拼起来再截断。
    """
    parts: List[str] = []
    for m in extra:
        if (m or "").strip():
            parts.append(str(m).strip())
    parts.extend(_structured_errors(stdout))
    err_lines = (stderr or "").splitlines()
    informative = [ln for ln in err_lines if ln.strip() and not _AGENT_WARN_RE.match(ln.strip())]
    warnings = [ln for ln in err_lines if ln.strip() and _AGENT_WARN_RE.match(ln.strip())]
    if informative:
        parts.append("\n".join(informative).strip())
    if not parts and (stdout or "").strip():
        parts.append(stdout.strip())
    if not parts and warnings:
        # 只剩非致命告警：仍保留原文，但标明它**不是**失败原因，避免下次再被当根因。
        parts.append("\n".join(warnings).strip() + "（仅非致命告警，未捕获真原因）")
    text = " ‖ ".join(dict.fromkeys(p for p in parts if p))
    return text[-limit:] if len(text) > limit else text


# ── 规格表 ───────────────────────────────────────────────────────────

# CodeBuddy CLI 位置（2026-11-09）：官方 native 安装 ~/.local/bin（2.181.0，自更新）优先；
# 缺失时回落 WorkBuddy 包内 2.137.1（该副本只随桌面端 deb 更新）。绝对路径是硬要求：
# 派发进程 PATH 不保证含 ~/.local/bin。
_CB_LOCAL = os.path.expanduser("~/.local/bin/codebuddy")
CODEBUDDY_BIN = (_CB_LOCAL if os.access(_CB_LOCAL, os.X_OK)
                 else "/opt/WorkBuddy/resources/app.asar.unpacked/cli/bin/codebuddy")

SPECS: Dict[str, Dict[str, Any]] = {
    # 注意 id 是 `claude-code` 不是 `claude`：`claude` 这个 id 在 registry 里
    # 早已是 CCR 的 OpenAI 兼容端点（对话页/设置页都在用），改名会静默改变既有语义。
    # 想用带工具环的 Claude Code 就选这个新 id。
    "claude-code": {"bin": "claude", "argv": _argv_claude, "clean": _clean_text,
                    "model_path": "ccr", "approve": ("--permission-mode", "bypassPermissions"),
                    # 2026-11-29 实测：claude-code 2.x 对网关侧任意模型 ID 会以
                    # “not described by this version's model catalog” 退出 1（提示可加 [1m]
                    # 或 behavesAs）。派发链必须允许这类模型；关掉窗口强校验后它退化为
                    # 等 API 报真实窗口，不再把整条任务判死。这是适配器层局部开关，
                    # 不改用户全局配置。
                    "env": {"CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT": "1"},
                    "label": "Claude Code（-p）"},
    "codex": {"bin": "codex", "argv": _argv_codex, "clean": _clean_codex,
              "model_path": "ccr", "approve": ("-s", "workspace-write"),
              "label": "Codex CLI（exec --json）"},
    "dsh": {"bin": "dsh", "argv": _argv_dsh, "clean": _clean_dsh,
            "model_path": None, "label": "DeepSeek Harness（headless）",
            "env_file": DSH_ENV_FILE, "env_keys": ("DEEPSEEK_API_KEY",)},
    "pi": {"bin": "pi", "argv": _argv_pi, "clean": _clean_pi,
           "model_path": "ccr", "model_fallback": PI_DEFAULT_MODEL,
           "label": "pi（-p）"},
    # ⚠ 不能用 `-y`：2.181.0 起它只跳过低风险，**HIGH/CRITICAL 仍会停下来问**
    # （`--help` 原文 "HIGH/CRITICAL still ask"），非交互派发会卡住。
    # `--permission-mode bypassPermissions` 两版(2.137.1/2.181.0)都支持且全量放行。
    "codebuddy": {"bin": CODEBUDDY_BIN,
                  "argv": _argv_codebuddy, "clean": _clean_text,
                  "model_path": "native",
                  "approve": ("--permission-mode", "bypassPermissions"),
                  "label": "CodeBuddy CLI（-p）"},
    "grok": {"bin": "grok", "argv": _argv_grok, "clean": _clean_text,
             "model_path": "ccr", "approve": ("--permission-mode", "bypassPermissions"),
             "label": "grok（-p）"},
    "hermes": {"bin": "hermes", "argv": _argv_hermes, "clean": _clean_text,
               "model_path": "ccr", "approve": ("--yolo",),
               "label": "hermes（-z）"},
    "omp": {"bin": "omp", "argv": _argv_omp, "clean": _clean_omp,
            "model_path": "ccr", "approve": ("--auto-approve",),
            "label": "omp / oh-my-pi（-p）"},
    "cursor": {"bin": "cursor-agent", "argv": _argv_cursor, "clean": _clean_text,
               "model_path": "native", "approve": ("--force",),
               "label": "Cursor Agent（-p）"},
}

#: T3-03 分阶段接适配器的验收顺序：Claude / Hermes / OpenClaw 优先，
#: 再 Codex / OpenCode / Pi。前 4 家已在 SPECS（照常走既有派发池）。
STAGING_ORDER = ("claude-code", "hermes", "openclaw", "codex", "opencode", "pi")

#: 仅显式接入的暂存规格：不注册进 registry ⇒ 不改变 dispatchable_ids()。
STAGED_SPECS: Dict[str, Dict[str, Any]] = {
    "openclaw": {"bin": "openclaw", "argv": _argv_openclaw, "clean": _clean_text,
                 "model_path": None, "label": "OpenClaw（agent --message，待验证）",
                 "staged": True},
    "opencode": {"bin": "opencode", "argv": _argv_opencode, "clean": _clean_text,
                 "model_path": "ccr", "label": "OpenCode（run，待验证）",
                 "staged": True},
}

#: 默认工作目录：与终端入口/交接口令一致（这些 CLI 都以 cwd 为工作根）
DEFAULT_CWD = "/fs/1000/ftp/技术文档"

#: 非交互模式下，CLI 遇到工具调用会**停下来等审批**并以退出码 0 结束
#: （2026-10-29 实测 claude-code：输出「请允许以下权限…」→ verifier 判 pass ⇒
#:  什么都没干却记成功）。两条处置缺一不可：
#:   ① 起进程时带各家的免审批旗标（下表 `approve`），让工具真的能跑；
#:   ② 万一没跑起来，把这些"在要权限"的说法判成**失败**，不许静默 pass。
_YOLO_OFF = ("0", "false", "no", "off")


def _yolo_enabled() -> bool:
    """`TASK_CLI_YOLO=0` 可关掉免审批（关掉后 CLI 只会要求授权 ⇒ 任务显式失败）。"""
    return os.getenv("TASK_CLI_YOLO", "1").strip().lower() not in _YOLO_OFF


def _approve_flags_for_spec(spec: Dict[str, Any]) -> List[str]:
    if not _yolo_enabled():
        return []
    return list(spec.get("approve") or ())


def _approve_flags(agent_id: str) -> List[str]:
    return _approve_flags_for_spec(SPECS[agent_id])


_NEEDS_APPROVAL = re.compile(
    r"(请允许(?:以下|我)?(?:权限|执行|读取|使用)|需要(?:您|你)?(?:批准|授权)"
    r"|等待(?:权限|批准)|approval required|waiting for (?:approval|permission)"
    r"|would you like (?:me )?to (?:proceed|allow))", re.I)


def _read_env_file(path: str, keys: Tuple[str, ...]) -> Dict[str, str]:
    """只取 `keys` 里的键。整份吞进来会把无关凭据带进子进程（放大面）。"""
    out: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k in keys:
                    out[k] = v.strip().strip('"').strip("'")
    except OSError:
        return out
    return out


def _kill_group(proc) -> None:
    """杀整个进程组：CLI 会派生 node/bun 子进程，只 kill 父进程会留孤儿。"""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


# ── 孤儿回收（2026-11-03）────────────────────────────────────────────────────
#: 活着的子进程：`pgid -> {"pid","tag","t0"}`。`tag` 写成 `<run_id>/<task_id>`，
#: 这样回收日志能直接对上 run 表。
_LIVE: dict = {}

#: 启动清扫只杀「比这个时间更老」的自有子进程，避免误杀刚拉起的活任务。
REAP_MIN_AGE_S = 120.0


def register_process(proc, tag: str = "") -> None:
    """登记刚 spawn 的进程组。closest 失败也不抛（回收是增强，不许带倒主流程）。"""
    try:
        _LIVE[proc.pid] = {"pid": proc.pid, "tag": tag, "t0": time.monotonic()}
    except Exception:  # noqa: BLE001
        pass


def unregister_process(proc) -> None:
    try:
        _LIVE.pop(proc.pid, None)
    except Exception:  # noqa: BLE001
        pass


def live_processes() -> list:
    """当前登记在案的子进程（供探针与 /health 观测，不改状态）。"""
    return [dict(v) for v in list(_LIVE.values())]


def _pgid_of(pid: int) -> int:
    try:
        return os.getpgid(pid)
    except Exception:  # noqa: BLE001
        return pid


# ── T2-06：取消/超时的精确进程组清理（SIGTERM → 宽限 → SIGKILL）──────────────
# 本机禁 `pkill -f` / `killall`：只对**已知 pgid**（start_new_session 建的组）
# 或 `_LIVE` 里精确 tag 匹配到的条目发信号，绝不按命令行匹配。


def _pgid_alive(pgid: int, proc_root: str = "/proc") -> bool:
    """进程组里是否还有非僵尸进程。只读 /proc 的 pgrp/state 列。"""
    if not pgid or pgid <= 1:
        return False
    found = False
    scanned = False
    try:
        names = os.listdir(proc_root)
        scanned = True
    except OSError:
        names = []
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, "stat"), "r") as fh:
                fields = fh.read().rsplit(")", 1)[1].split()
            state, pgrp = fields[0], int(fields[2])
        except Exception:  # noqa: BLE001 — 进程在枚举期间消失是常态
            continue
        if pgrp != pgid:
            continue
        found = True
        if state != "Z":
            return True
    if found:
        return False  # 只剩僵尸：等父进程 wait 回收，不算「活着」
    if scanned:
        return False
    # /proc 不可读时退回 killpg(0)（保守：可能把僵尸当活着）
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001
        return False


def _signal_pgid(pgid: int, sig: int) -> bool:
    """对精确 pgid 发信号；拒绝对自身进程组与 pid<=1 发信号。"""
    if not pgid or pgid <= 1 or pgid == os.getpgrp() or pgid == os.getpid():
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    except Exception:  # noqa: BLE001
        return False


async def terminate_pgid(pgid: int, grace_s: float = 1.0) -> dict:
    """先 SIGTERM，宽限后仍活 ⇒ SIGKILL（精确 pgid）。返回处置记录。"""
    out = {"pgid": int(pgid or 0), "term": False, "kill": False, "alive": False}
    if not pgid or pgid <= 1 or pgid == os.getpgrp():
        return out
    if not _pgid_alive(pgid):
        return out
    out["term"] = _signal_pgid(pgid, signal.SIGTERM)
    deadline = time.monotonic() + max(0.05, float(grace_s))
    while time.monotonic() < deadline:
        if not _pgid_alive(pgid):
            return out
        await asyncio.sleep(0.05)
    if _pgid_alive(pgid):
        out["kill"] = _signal_pgid(pgid, signal.SIGKILL)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and _pgid_alive(pgid):
            await asyncio.sleep(0.05)
    out["alive"] = _pgid_alive(pgid)
    return out


def _live_match(tag: str = "", prefix: str = "") -> list:
    out = []
    for v in list(_LIVE.values()):
        t = str(v.get("tag") or "")
        if tag and t == tag:
            out.append(dict(v))
        elif prefix and not tag and t.startswith(prefix):
            out.append(dict(v))
    return out


async def terminate_tag(tag: str = "", prefix: str = "",
                        grace_s: float = 0.5) -> list:
    """按 `_LIVE` 登记表里**精确 tag**（或 run 前缀 `task-<run>-`）收进程组。

    只处理本进程登记过的 pid（自建临时进程/本服务派出的 CLI），不发命令名匹配。
    返回每个进程组的 `terminate_pgid` 处置记录。
    """
    entries = _live_match(tag=tag, prefix=prefix)
    results = []
    for e in entries:
        pid = int(e.get("pid") or 0)
        if not pid or pid == os.getpid():
            continue
        pgid = _pgid_of(pid)
        res = await terminate_pgid(pgid, grace_s=grace_s)
        results.append(res)
        _LIVE.pop(pid, None)
    return results


async def _await_proc_term(proc, grace_s: float = 2.0) -> dict:
    """取消/超时收尾：SIGTERM 进程组 → 宽限 → 仍活则 SIGKILL → wait 回收。"""
    res = await terminate_pgid(_pgid_of(proc.pid), grace_s=grace_s)
    try:
        await asyncio.wait_for(proc.wait(), timeout=max(1.0, grace_s + 1.0))
    except Exception:  # noqa: BLE001 — 已判死，等回收失败不改变结论
        pass
    return res


def reap_orphans(parent_pid: int, min_age_s: float = REAP_MIN_AGE_S,
                 proc_root: str = "/proc") -> list:
    """杀掉 `parent_pid` 名下的**孤儿**子进程组，返回被杀的 pid 列表。

    判据（三者同时成立才动手，缺一不可）：
      ① `PPID == parent_pid` —— 只碰自己的子进程，绝不动别人的；
      ② `pgid == pid` —— 是 `start_new_session` 建的独立进程组（CLI 派生的 node/bun
         会共享这个 pgid，所以杀组才杀得干净）；
      ③ 存活时长 > `min_age_s` —— 刚拉起的活任务不动（回收器与派发器并发跑）。

    为什么必须有这一层：2026-11-03 实测一条 run 在 01:53 已判 `failed/max_rounds` 并闭合，
    它派出去的 `claude -p`（PPID=hub）**43 分钟后仍在运行**并持续读写仓库文件——
    产物无人收集，token 照烧（20 秒采样 rchar +1261B/wchar +1168B，连接挂在网关）。
    `_kill_group` 只覆盖超时分支；run 被整体关闭/服务重启时没有任何一处去收子进程。
    """
    killed: list = []
    try:
        now = time.time()
        for name in os.listdir(proc_root):
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                with open(os.path.join(proc_root, name, "stat"), "r") as fh:
                    fields = fh.read().rsplit(")", 1)[1].split()
                ppid, pgrp = int(fields[1]), int(fields[2])
                ticks = int(fields[19])
                with open("/proc/uptime", "r") as fh:
                    uptime = float(fh.read().split()[0])
                age = uptime - ticks / os.sysconf("SC_CLK_TCK")
            except Exception:  # noqa: BLE001 — 进程在枚举期间消失是常态
                continue
            # pid==自身必须排除：调用方若误传祖先 pid（如测试传 getppid），
            # 且调用方恰是进程组长时三判据全中 ⇒ 回收器自杀（2026-12-15 实测）。
            if ppid != parent_pid or pgrp != pid or pid == os.getpid() or (now and age < min_age_s):
                continue
            try:
                os.killpg(pgrp, signal.SIGTERM)
                killed.append(pid)
            except (ProcessLookupError, PermissionError):
                continue
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001 — 回收失败不得带倒启动
        pass
    for pid in killed:
        _LIVE.pop(pid, None)
    return killed


def kill_all_live() -> list:
    """服务关停时把登记在案的进程组全收掉（优雅停机不放任子进程逃生）。"""
    killed = []
    for pid in list(_LIVE):
        try:
            os.killpg(_pgid_of(pid), signal.SIGTERM)
            killed.append(pid)
        except Exception:  # noqa: BLE001
            pass
    _LIVE.clear()
    return killed


class CliAgentAdapter(BaseAdapter):
    """按 SPECS 把一个 agent id 变成一次无头 CLI 调用。"""

    # 统一契约（T3-01）：CLI 一次性执行 → execute/stream/cancel 支持；
    # 模型域在各 CLI 自身、无 hub 侧会话、无独立用量查询 → 其余沿用显式 unsupported。
    _CONTRACT_SUPPORTED = frozenset({
        "discover", "health", "capabilities",
        "execute", "stream", "cancel",
    })

    def __init__(self, config, agent_id: str, spec: Optional[Dict[str, Any]] = None):
        super().__init__(config)
        self.agent_id = agent_id
        self.spec = spec if spec is not None else SPECS[agent_id]
        self.display_name = self.spec.get("label") or agent_id
        self._bin: Optional[str] = None

    # ── 解析与自检 ──────────────────────────────────────────────────
    def bin_path(self) -> Optional[str]:
        if self._bin:
            return self._bin
        raw = self.spec["bin"]
        if os.path.isabs(raw):
            self._bin = raw if os.access(raw, os.X_OK) else None
            return self._bin
        try:
            from profiles import which as _which   # 延迟导入：adapters 先于 profiles 加载
            self._bin = _which(raw)
        except Exception:  # noqa: BLE001
            self._bin = None
        return self._bin

    def env(self) -> Dict[str, str]:
        try:
            from profiles import cli_env
            env = cli_env()
        except Exception:  # noqa: BLE001
            env = dict(os.environ)
        # 适配器级环境补丁（只对该 CLI 生效，不写用户配置）
        for k, v in (self.spec.get("env") or {}).items():
            env.setdefault(k, str(v))
        keys = tuple(self.spec.get("env_keys") or ())
        if keys and self.spec.get("env_file"):
            missing = [k for k in keys if not env.get(k)]
            if missing:
                env.update(_read_env_file(self.spec["env_file"], keys))
        return env

    def available(self) -> Tuple[bool, str]:
        """(能否派发, 原因)。原因要能直接给人看 —— 池子里少了谁必须说得出口。"""
        if not self.bin_path():
            return False, "binary_not_found: %s" % self.spec["bin"]
        keys = tuple(self.spec.get("env_keys") or ())
        if keys:
            env = self.env()
            miss = [k for k in keys if not env.get(k)]
            if miss:
                return False, "missing_env: %s（来源 %s）" % (",".join(miss),
                                                             self.spec.get("env_file") or "环境")
        return True, ""

    def resolve_model(self, requested: Optional[str]) -> Optional[str]:
        """要注入给 CLI 的模型；None = **不要**注入（用 CLI 自己的配置）。

        `native` 也返回 None：Leader 的 `model` 字段是拿 CCR 清单校验过的，
        塞给 codebuddy/cursor 必报 unknown model —— 这两个的模型只能在它们自己的
        配置文件里改。**"设了但不生效"要能在库里看出来**：`model` 列写 `native`。
        """
        if self.spec.get("model_path") not in ("ccr",):
            return None
        m = (requested or "").strip()
        if m:
            return m
        return self.spec.get("model_fallback") or None

    @staticmethod
    def _build_prompt(message: str, history: Optional[list]) -> str:
        """CLI 无会话续接：把历史压成前言（chat() 与 chat_events() 共用同一口径）。"""
        if not history:
            return message
        head = "\n".join("%s: %s" % (h.get("role"), h.get("content"))
                         for h in history if h.get("content"))
        if not head:
            return message
        return "以下是同一会话的历史（仅供参考）：\n%s\n\n当前任务：\n%s" % (
            head[-4000:], message)

    # ── 对话 ────────────────────────────────────────────────────────
    async def chat(self, message: str, session_id: Optional[str] = None,
                   model: Optional[str] = None, history: Optional[list] = None,
                   cwd: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        ok, why = self.available()
        if not ok:
            return {"success": False, "agent": self.agent_id, "error": why}
        if not (message or "").strip():
            return {"success": False, "agent": self.agent_id, "error": "empty-prompt"}

        prompt = self._build_prompt(message, history)

        # ── 派发产物落点守卫（PT-20261127-02 / v0.13.223）─────────────────
        # 只在**派发**调用上启用（tag=`task-<run>-<task>` 或显式 run_id/task_id）；
        # 交互式终端聊天不带 tag ⇒ scope 为空 ⇒ 行为逐字不变。
        art_run, art_task = "", ""
        tmp_before: set = set()
        try:
            import dispatch_artifacts as _art
            art_run, art_task = _art.scope_from(dict(kwargs, tag=kwargs.get("tag") or ""))
            if art_run and art_task:
                prompt += _art.contract_note(art_run, art_task)
                tmp_before = _art.snapshot_tmp()
        except Exception as e:  # noqa: BLE001 —— 守卫是增强层，绝不带倒派发
            print("[artifacts] 守卫初始化失败（不影响派发）：%s: %s" % (type(e).__name__, e))
            art_run, art_task = "", ""

        used_model = self.resolve_model(model)
        argv = [self.bin_path()] + self.spec["argv"](prompt, used_model,
                                                     _approve_flags_for_spec(self.spec))
        # 成本精确归因：调用方（_chat_dispatch）按需注入 env/argv；argv 只带变量名。
        cost_argv = list(kwargs.get("cost_argv") or [])
        if cost_argv:
            argv = argv[:-1] + cost_argv + argv[-1:]
        try:
            timeout_s = float(kwargs.get("timeout_s") or 600)
        except (TypeError, ValueError):
            timeout_s = 600.0

        t0 = time.monotonic()
        env_vars = self.env()
        if art_run and art_task:
            try:
                import dispatch_artifacts as _art
                env_vars.update(_art.env(art_run, art_task))
            except Exception as e:  # noqa: BLE001
                print("[artifacts] TMPDIR 注入失败：%s: %s" % (type(e).__name__, e))
        # 成本 key 最后覆盖（env 变量名与用户配置不同，不会覆盖普通配置）
        env_vars.update(kwargs.get("cost_env") or {})
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=cwd or self.spec.get("cwd") or DEFAULT_CWD,
                env=env_vars, start_new_session=True)
        except Exception as e:  # noqa: BLE001
            return {"success": False, "agent": self.agent_id,
                    "error": "spawn_failed: %s: %s" % (type(e).__name__, str(e)[:200])}

        register_process(proc, str(kwargs.get("tag") or ""))
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.CancelledError:
            # 2026-11-21：心跳判死 / 外层 wait_for 超时都会 cancel 到这里。旧实现只接
            # Exception ⇒ CancelledError 静默穿过，子进程组继续跑，而重试又起一份：
            # 同一子任务两个进程并发改同一文件（实测 43 分钟孤儿）。必须杀组再上抛。
            unregister_process(proc)
            try:
                await _await_proc_term(proc, grace_s=2.0)
            except Exception:  # noqa: BLE001 — 已判死，等回收失败不改变结论
                pass
            raise
        except asyncio.TimeoutError:
            _kill_group(proc)
            unregister_process(proc)
            try:
                await _await_proc_term(proc, grace_s=3.0)
            except Exception:  # noqa: BLE001
                pass
            leaks: list = []
            if art_run and art_task:
                try:
                    import dispatch_artifacts as _art
                    leaks = _art.sweep_run(art_run, art_task, before=tmp_before,
                                           since=time.time() - (time.monotonic() - t0))
                except Exception:  # noqa: BLE001 —— 守卫失败不许改结论
                    pass
            return {"success": False, "agent": self.agent_id,
                    "error": "timeout(%ds)：进程组已终止" % int(timeout_s),
                    "ms": int((time.monotonic() - t0) * 1000),
                    "tmp_leaks": leaks}
        except Exception as e:  # noqa: BLE001
            _kill_group(proc)
            unregister_process(proc)
            return {"success": False, "agent": self.agent_id,
                    "error": "run_failed: %s: %s" % (type(e).__name__, str(e)[:200])}

        unregister_process(proc)
        dur = int((time.monotonic() - t0) * 1000)
        stdout = out_b.decode("utf-8", "ignore")
        stderr = err_b.decode("utf-8", "ignore")
        text, usage = self.spec["clean"](stdout)
        rc = proc.returncode or 0
        base = {"agent": self.agent_id, "ms": dur, "exit_code": rc,
                "model": used_model if self.spec.get("model_path") == "ccr" else "native",
                "usage": usage, "raw_chars": len(stdout)}
        if kwargs.get("cost_key_name"):
            base["cost_key_name"] = kwargs["cost_key_name"]
        # 事后层（第 3 层强制）：把归属本任务的 /tmp 产物搬走；其余新增只记账。
        if art_run and art_task:
            try:
                import dispatch_artifacts as _art
                # `t0` 是 monotonic 时钟，`st_mtime` 是墙钟 —— 必须换算，否则时间窗判据
                # 在长运行机器上会静默失效（本次实测即被 `names[:200]` 与时钟混用一起掩盖）。
                wall_start = time.time() - (time.monotonic() - t0)
                leaks = _art.sweep_run(art_run, art_task, before=tmp_before, since=wall_start)
                if leaks:
                    base["tmp_leaks"] = leaks
            except Exception as e:  # noqa: BLE001 —— 守卫失败不许改结论
                print("[artifacts] 扫 /tmp 失败：%s: %s" % (type(e).__name__, e))
        if rc != 0:
            tail = _failure_tail(stderr, stdout)
            base.update({"success": False,
                         "error": ("exit:%d: %s" % (rc, tail))[:500]})
            return base
        if not text.strip():
            # ③ 退出码 0 但没说话 —— 静默记 success 会把"什么都没干"记成"干完了"
            base.update({"success": False,
                         "error": "empty-output: 退出码 0 但无正文（stderr %d 字）"
                                  % len(stderr)})
            return base
        if _NEEDS_APPROVAL.search(text):
            # 退出码 0、有正文，但正文是在**要权限**：这是最危险的一种假绿
            base.update({"success": False,
                         "error": ("needs_approval: 执行者在等审批，未真正执行（%s；"
                                   "设 TASK_CLI_YOLO=1 可让 CLI 非交互执行）"
                                   % text.strip()[:160])})
            return base
        base.update({"success": True, "response": text})
        return base

    async def chat_stream(self, message: str, session_id: Optional[str] = None,
                          model: Optional[str] = None, history: Optional[list] = None,
                          **kwargs):
        r = await self.chat(message, session_id=session_id, model=model,
                            history=history, **kwargs)
        if r.get("success"):
            yield r.get("response") or ""
        else:
            yield "[error] %s" % (r.get("error") or "unknown")

    async def chat_events(self, message: str, session_id: Optional[str] = None,
                          model: Optional[str] = None, history: Optional[list] = None,
                          cwd: Optional[str] = None, **kwargs):
        """v1 事件流：codex 逐行增量解析，其余 CLI 走基类默认包装。"""
        if self.agent_id != "codex":
            async for ev in super().chat_events(message, session_id=session_id,
                                                model=model, history=history,
                                                cwd=cwd, **kwargs):
                yield ev
            return
        async for ev in self._codex_events(message, session_id=session_id, model=model,
                                           history=history, cwd=cwd, **kwargs):
            yield ev

    async def _codex_events(self, message: str, session_id: Optional[str] = None,
                            model: Optional[str] = None, history: Optional[list] = None,
                            cwd: Optional[str] = None, **kwargs):
        """codex --json 的 NDJSON 逐行读（替代 chat() 的 communicate 整段收）。

        语义与 chat() 对齐：空输出 / 需审批 / 非零退出码都判失败；额外把
        item.completed 与 turn.completed 映射成 message_delta / usage。
        中断走运行登记表：endpoint 调 interrupt() → SIGTERM 进程组 → 这里读到 EOF
        后按 entry["interrupted"] 出 error{interrupted} + turn_completed。
        """
        sid = session_id or ""
        run_id = kwargs.pop("run_id", None) or uuid.uuid4().hex[:12]
        em = events.EventEmitter(sid, self.agent_id, kwargs.pop("turn_id", None))
        events.unregister_run(run_id)      # 同 id 重入：先清旧账（正常路径不会发生）
        yield em.emit("turn_started", model=model)

        ok, why = self.available()
        if not ok:
            yield em.error("provider_error", why)
            yield em.emit("turn_completed", success=False, reason="provider_error")
            return
        if not (message or "").strip():
            yield em.error("provider_error", "empty-prompt")
            yield em.emit("turn_completed", success=False, reason="provider_error")
            return

        prompt = self._build_prompt(message, history)
        used_model = self.resolve_model(model)
        argv = [self.bin_path()] + self.spec["argv"](prompt, used_model,
                                                     _approve_flags_for_spec(self.spec))
        cost_argv = list(kwargs.get("cost_argv") or [])
        if cost_argv:
            argv = argv[:-1] + cost_argv + argv[-1:]
        try:
            timeout_s = float(kwargs.get("timeout_s") or 600)
        except (TypeError, ValueError):
            timeout_s = 600.0

        t0 = time.monotonic()
        env_vars = self.env()
        env_vars.update(kwargs.get("cost_env") or {})
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=cwd or self.spec.get("cwd") or DEFAULT_CWD,
                env=env_vars, start_new_session=True,
                limit=4 * 1024 * 1024)     # NDJSON 单行可能远超默认 64KiB
        except Exception as e:  # noqa: BLE001
            yield em.error("provider_error",
                           "spawn_failed: %s: %s" % (type(e).__name__, str(e)[:200]))
            yield em.emit("turn_completed", success=False, reason="provider_error")
            return

        register_process(proc, str(kwargs.get("tag") or ""))
        entry: Dict[str, Any] = {}

        def _stop() -> bool:
            entry["interrupted"] = True
            _kill_group(proc)
            return True

        entry = events.register_run(run_id, self.agent_id, sid,
                                    interrupt=_stop, turn_id=em.turn_id)
        stderr_buf = bytearray()

        async def _drain() -> None:
            try:
                while True:
                    b = await proc.stderr.read(4096)
                    if not b:
                        break
                    if len(stderr_buf) < 8000:
                        stderr_buf.extend(b)
            except Exception:  # noqa: BLE001
                pass

        drain = asyncio.create_task(_drain())
        texts: List[str] = []
        plain: List[str] = []
        got_error: Optional[str] = None
        timed_out = False
        try:
            deadline = time.monotonic() + timeout_s
            while True:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    timed_out = True
                    break
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=remain)
                except asyncio.TimeoutError:
                    timed_out = True
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                if not line.startswith("{"):
                    plain.append(line)     # 旧版 codex / 非 JSON 尾部：回落整段文本
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    plain.append(line)
                    continue
                for typ, payload in _codex_line_events(obj):
                    if typ == "message_delta":
                        texts.append(payload.get("text") or "")
                    elif typ == "error":
                        got_error = payload.get("message")
                    yield em.emit(typ, **payload)
            if timed_out:
                _kill_group(proc)
        finally:
            # T2-06：上游 CancelledError / 超时 / 中断走到这里时进程可能还活着。
            # 旧写法 wait(10) 空等 10 秒才 SIGTERM、且从不升级 SIGKILL；改为
            # 精确 pgid SIGTERM→宽限→SIGKILL 并 wait 回收。
            try:
                if proc.returncode is None:
                    await _await_proc_term(proc, grace_s=2.0)
                else:
                    await asyncio.wait_for(proc.wait(), timeout=10)
            except Exception:  # noqa: BLE001
                _kill_group(proc)
            try:
                drain.cancel()
                await drain
            except Exception:  # noqa: BLE001
                pass
            unregister_process(proc)
            events.unregister_run(run_id)

        dur = int((time.monotonic() - t0) * 1000)
        rc = proc.returncode or 0
        if timed_out:
            yield em.error("timeout", "timeout(%ds)：进程组已终止" % int(timeout_s),
                           ms=dur)
            yield em.emit("turn_completed", success=False, reason="timeout", ms=dur)
            return
        if entry.get("interrupted"):
            yield em.error("interrupted", "本轮被用户中断", ms=dur)
            yield em.emit("turn_completed", success=False, reason="interrupted", ms=dur)
            return
        if rc != 0:
            tail = _failure_tail(bytes(stderr_buf).decode("utf-8", "ignore"),
                                 "\n".join(plain),
                                 extra=((got_error or ""),))
            yield em.error("provider_error", ("exit:%d: %s" % (rc, tail))[:500], ms=dur)
            yield em.emit("turn_completed", success=False, reason="provider_error", ms=dur)
            return
        if got_error:
            # 上游已显式报过错（error/turn.failed 行）：最终态必须一致，不许记成功。
            yield em.emit("turn_completed", success=False, reason="provider_error", ms=dur)
            return
        if not texts and plain:
            txt = "\n".join(plain).strip()
            texts.append(txt)
            yield em.emit("message_delta", text=txt)
        text = "\n".join(t for t in texts if t).strip()
        if not text:
            yield em.error("provider_error",
                           "empty-output: 退出码 0 但无正文（stderr %d 字）" % len(stderr_buf),
                           ms=dur)
            yield em.emit("turn_completed", success=False, reason="provider_error", ms=dur)
            return
        if _NEEDS_APPROVAL.search(text):
            yield em.error("provider_error",
                           ("needs_approval: 执行者在等审批，未真正执行（%s）"
                            % text.strip()[:160]), ms=dur)
            yield em.emit("turn_completed", success=False, reason="provider_error", ms=dur)
            return
        yield em.emit("turn_completed", success=True, ms=dur, chars=len(text),
                      model=used_model if self.spec.get("model_path") == "ccr" else "native")

    async def get_sessions(self, limit: int = 10) -> list:
        return []   # CLI 一次性调用，不建 hub 侧会话

    async def get_models(self) -> list:
        return []   # 模型域在各 CLI 自己那边，hub 不猜

    async def health_check(self) -> Dict[str, Any]:
        ok, why = self.available()
        return {"status": "ok" if ok else "error", "agent": self.agent_id,
                "binary": self.bin_path(), "reason": why or None}

    # --- 统一 Adapter 契约（T3-01） ------------------------------------

    async def discover(self) -> Dict[str, Any]:
        out = await super().discover()
        ok, why = self.available()
        out.update({
            "kind": "cli",
            "display_name": self.display_name,
            "binary": self.bin_path(),
            "available": bool(ok),
            "unavailable_reason": why or None,
        })
        return out

    async def execute(self, message: str, session_id: Optional[str] = None,
                      model: Optional[str] = None, history: Optional[list] = None,
                      cwd: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        result = await self.chat(message, session_id=session_id, model=model,
                                 history=history, cwd=cwd, **kwargs)
        return self._execute_result(result)

    async def stream(self, message: str, session_id: Optional[str] = None,
                     model: Optional[str] = None, history: Optional[list] = None,
                     cwd: Optional[str] = None, **kwargs) -> AsyncIterator[dict]:
        async for ev in self.chat_events(message, session_id=session_id, model=model,
                                         history=history, cwd=cwd, **kwargs):
            yield ev

    async def cancel(self, run_id: Optional[str] = None,
                     session_id: Optional[str] = None, tag: Optional[str] = None,
                     **kwargs: Any) -> Dict[str, Any]:
        """取消正在执行的 CLI 运行。

        tag 给定：按 tag 精确收进程组（terminate_tag）。
        否则按 run_id/session_id 查活跃运行，调用其登记的 interrupt 回调。
        找不到运行或没有 interrupt 时如实返回 error，不假装已取消。
        """
        if tag:
            results = await terminate_tag(tag=tag)
            return self._contract_result(
                "cancel", cancelled=bool(results), results=results)
        run = events.find_run(self.agent_id, sid=session_id, run_id=run_id)
        if not run:
            return self._contract_result(
                "cancel", ok=False, status="error", error="run_not_found")
        fn = run.get("interrupt")
        if not callable(fn):
            return self._contract_result(
                "cancel", ok=False, status="error", error="interrupt_unavailable")
        fn()
        return self._contract_result(
            "cancel", cancelled=True, run_id=run.get("run_id"))


def staged_adapter(config, agent_id: str) -> CliAgentAdapter:
    """T3-03：按 STAGED_SPECS 显式构造适配器；不在派发池里。"""
    if agent_id not in STAGED_SPECS:
        raise KeyError(agent_id)
    return CliAgentAdapter(config, agent_id, spec=STAGED_SPECS[agent_id])
