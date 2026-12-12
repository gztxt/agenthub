#!/usr/bin/env python3
"""Claude Code `UserPromptSubmit` hook：把 hub 的技能候选注入 Claude 的上下文。

**为什么是这个形状**
- Claude Code 的 UserPromptSubmit hook 是**同步阻塞在用户输入之前**的 ⇒ 本脚本的第一属性
  不是「检索得多准」，是**绝不拖慢、绝不拦住用户**。故：
  · 全程零第三方依赖（只用标准库），不 import 仓内模块（避免连累 hub 的 import 链）；
  · 任何异常都吞掉并 `exit 0` —— hook 返回非零会让 Claude **拒绝这次输入**，
    把「技能没检索到」升级成「用户发不出消息」；
  · 单次 HTTP + 硬超时（`urllib` 的 `timeout=`），默认 500ms。
- 与 pi 的 `hub-facade.ts`（D4）**同源同参**：都打 `/api/skill/relevant`、都 `rerank=false`。
  理由是实测：该端点 rerank=true 时 `took_ms=1064.5`（2026-10-22 外部 jev 实测；
  切本地模型后更慢），两条注入通道的预算都小于它，开着判定附注等于「每次都超时静默丢弃」。

**注入什么、不注入什么**（2026-12-11 T-22 收紧）：默认只推「名字 + 一句用途 + 路径
+ 命中词」，**不推正文**；正文由 agent 自己 Read 磁盘路径决定要不要读。
旧实现「BM25≥20 就内联正文、要求照单执行」与本节原则冲突，且把词面相关的噪声正文
硬塞进上下文（D3 实测：外部 jev 对噪声置信 0.85 高于正确答案 0.53，该端点已下线）。
现在正文内联是**例外**：仅在技能 frontmatter 显式 `inline_ok`，或「任务型技能且
BM25≥INLINE_HIGH_MIN」时发生，且块内标来源供事后归因误召回。

用法：
    echo '{"prompt":"..."}' | python3 scripts/hub_skill_inject.py
    python3 scripts/hub_skill_inject.py --self-test   # 不联网的纯函数自测
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List

HUB = os.environ.get("HUB_FACADE_URL", "http://127.0.0.1:3102")
#: 注入预算（ms）。实测 BM25 层 12~53ms；500ms 是墙钟上限，不是目标值。
#: 2026-12-08 实测改：500ms 太紧。hub 的技能扫描有 30s TTL（`SKILL_SCAN_TTL`），
#: **空闲超过 30s 后的第一条提示必然撞冷启动**（实测冷查 >500ms ⇒ 静默丢弃，
#: codebuddy 日志里就是 `elapsed=1048ms` 却零注入）。故默认提到 1200ms，
#: 并在超时后**再试一次**（第二跳命中热缓存，实测 10~25ms）。
TIMEOUT_MS = int(os.environ.get("HUB_SKILL_TIMEOUT_MS", "1200"))
#: top-N。设计书：注入时 top-3 保留全描述。
TOP_N = 3
#: 后端侧 token 上限；防止极端查询把注入块撑大。
MAX_TOKENS = 600
MIN_PROMPT_LEN = 4
#: T-22（2026-12-11）：默认**关闭**正文内联，恢复「名字 + 用途 + 路径」旧口径。
#: 内联是例外而非默认：只有 ① 显式开关打开 且 ② `inline_reason()` 给出资格（元数据
#: `inline_ok`，或任务型技能 + 高分）才取正文；正文仍受长度上限约束。
INLINE_BODY = os.environ.get("HUB_SKILL_INLINE_BODY", "0") not in ("0", "false", "no", "off")
#: 旧阈值 20 只保留给外部脚本/旧测试读取，**不再参与内联判据**——它正是「BM25≥20
#: 就塞全文」这条提示污染的来源。真正判据是下面的 `INLINE_HIGH_MIN`。
INLINE_MIN = float(os.environ.get("HUB_SKILL_INLINE_MIN", "20"))
#: 高分任务型门槛。取 45 的依据：实测强命中「派发并行子代理」bm25=55.0，
#: 纯噪声查询通常 <10；20 落在中间灰区会把似是而非的正文也塞进来，45 只放行
#: 明显强命中且作者标了 `type/kind: task` 的技能。改值须重跑技能检索 eval 前后对比。
INLINE_HIGH_MIN = float(os.environ.get("HUB_SKILL_INLINE_HIGH_MIN", "45"))
INLINE_MAX = int(os.environ.get("HUB_SKILL_INLINE_MAX", "6000"))
_TRUE_WORDS = ("1", "true", "yes", "on")
#: 埋点里的调用方标识。
#: 2026-12-07 改：不再写死 claude。原因实测——grok 复用 `~/.claude/settings.json` 的
#: UserPromptSubmit（`~/.grok/logs/hooks.log` 明写 `source=SettingsFile("/home/gztxt/.claude/settings.json")`，
#: hook_count=2 均 completed），但埋点把它的注入记成 `caller=claude` ⇒ `/api/skill/usage` 里
#: grok 恒 0、claude 虚高。三层判定：`--caller` 显式 > 环境变量 > `transcript_path` 推断 > 默认。
DEFAULT_CALLER = "claude"
#: transcript_path 路径前缀 → 调用方。实测各家把会话转录放在自己家目录下。
_CALLER_BY_PATH = (
    ("/.grok/", "grok"),
    ("/.codebuddy/", "codebuddy"),
    ("/.codex/", "codex"),
    ("/.claude/", "claude"),
)


def detect_caller(raw: str, argv: List[str]) -> str:
    """判定本次注入的实际调用方。**任何异常都不许抛**（hook 非零退出会拦住用户输入）。"""
    try:
        for i, a in enumerate(argv):
            if a == "--caller" and i + 1 < len(argv) and argv[i + 1].strip():
                return argv[i + 1].strip()
            if a.startswith("--caller=") and a.split("=", 1)[1].strip():
                return a.split("=", 1)[1].strip()
        env = os.environ.get("HUB_SKILL_CALLER", "").strip()
        if env:
            return env
        d = json.loads(raw or "{}")
        if isinstance(d, dict):
            for k in ("transcript_path", "cwd"):
                v = d.get(k)
                if isinstance(v, str):
                    for frag, name in _CALLER_BY_PATH:
                        if frag in v:
                            return name
    except Exception:
        pass
    return DEFAULT_CALLER


def wrap_hermes(block: str) -> str:
    """包成 hermes `pre_llm_call` 的输出 schema：`{"context": "..."}`。

    实证：`~/.hermes/agent-hooks/hermes-session-recall.sh` 文件头明写
    「协议：stdin 收 {"hook_event_name","session_id",...}；stdout 输出 {"context":"..."} 即注入」，
    且 `~/.hermes/config.yaml` 的 `hooks.pre_llm_call` 已在用这条通道。
    输入侧与 Claude/codex 同族（session_id 同名字段）。
    """
    return json.dumps({"context": block}, ensure_ascii=False)


#: 调用方 → 输出壳。**一个接口、多种壳**：每家 agent 只需一行 hook 配置，壳由 caller 决定：
#:   text   —— 纯文本 stdout（Claude Code / grok / codebuddy 直吃）
#:   codex  —— `{"hookSpecificOutput":{"hookEventName","additionalContext"}}`
#:   hermes —— `{"context":"..."}`
#: ⚠️ 只登记**实测过输出协议**的调用方。workbuddy 虽基于 codebuddy CLI，但未实测其 hook 是否吃裸 stdout ⇒ 不猜，留 text。
_FORMAT_BY_CALLER = {"codex": "codex", "hermes": "hermes"}


def pick_format(argv: List[str], caller: str) -> str:
    """选输出壳：`--format X` 显式 > 按 caller 推断 > text。"""
    for i, a in enumerate(argv):
        if a.startswith("--format="):
            return a.split("=", 1)[1].strip() or "text"
        if a == "--format" and i + 1 < len(argv) and argv[i + 1].strip():
            return argv[i + 1].strip()
    return _FORMAT_BY_CALLER.get(caller, "text")


def wrap(block: str, fmt: str) -> str:
    if fmt == "codex":
        return wrap_codex(block)
    if fmt == "hermes":
        return wrap_hermes(block)
    return block


def wrap_codex(block: str) -> str:
    """包成 codex 的 UserPromptSubmit 输出 schema。

    codex 与 Claude Code 的差别：Claude 把 hook 的**纯文本 stdout** 并入上下文，codex 要求 JSON
    `{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","additionalContext":"..."}}`
    （schema 实证：codex 二进制内嵌 JSON Schema `UserPromptSubmitHookSpecificOutputWire`，
    `additionalProperties:false` + `hookEventName` 必填）。裸文本在 codex 里等于没注入。
    输入侧两家兼容（`hook_event_name`/`transcript_path`/`session_id`/`prompt` 均在 codex 二进制里）。
    """
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                              "additionalContext": block}},
                      ensure_ascii=False)


def first_prompt(raw: str) -> str:
    """从 hook 的 stdin 里取用户输入。

    **容错是第一要求**：Claude 给的 JSON 结构若与预期不同（字段改名、被包一层），
    这里必须安静返回空串而不是抛栈 —— 抛栈会让 hook 非零退出，拦住用户输入。
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        d = json.loads(raw)
    except Exception:
        return ""
    if not isinstance(d, dict):
        return ""

    def _unwrap(v: Any) -> str:
        """user_message 可能是 str / {"text":...} / [{"text":...}]（多模态）——统一取文本。"""
        if isinstance(v, str):
            return v.strip()
        if isinstance(v, dict):
            for k in ("text", "content", "message", "value"):
                s = _unwrap(v.get(k)) if k in v else ""
                if s:
                    return s
            return ""
        if isinstance(v, list):
            for it in v:
                s = _unwrap(it)
                if s:
                    return s
        return ""

    for k in ("prompt", "user_prompt", "text", "message", "user_message"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    # hermes `pre_llm_call`：真实载荷把提示词放在 `extra.user_message`（实测 agent/shell_hooks.py 的
    # _payload_fields：顶层只提升 tool_name/args/session_id/parent_session_id，其余全进 extra）。
    extra = d.get("extra")
    if isinstance(extra, dict):
        for k in ("user_message", "prompt", "text", "message"):
            s = _unwrap(extra.get(k))
            if len(s) >= MIN_PROMPT_LEN:
                return s
    # 退一步：任何够长的字符串字段都算（总比不注入强）
    for v in d.values():
        if isinstance(v, str) and len(v.strip()) >= MIN_PROMPT_LEN:
            return v.strip()
    return ""


#: 正文只注入**一次/会话/技能**：不去重的话每一轮用户输入都塞 6KB 正文，
#: 那是把「省一轮工具调用」换成「每轮多 6KB」——净亏，正撞用户「减少消耗」的要求。
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "hub-skill-inject")
CACHE_TTL_S = int(os.environ.get("HUB_SKILL_INLINE_TTL", str(2 * 3600)))


def session_key(raw: str) -> str:
    """从 hook JSON 里取会话标识（取不到就退到 ppid —— 至少同一进程内稳定）。"""
    try:
        d = json.loads(raw or "{}")
    except Exception:
        d = {}
    if isinstance(d, dict):
        for k in ("session_id", "conversation_id", "transcript_path"):
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()[:120]
    return "ppid-%d" % os.getppid()


def already_inlined(sess: str, name: str) -> bool:
    """本会话是否已经内联过这个技能（写过标记文件，按 TTL 过期）。"""
    try:
        path = os.path.join(CACHE_DIR, "%s-%s" % (re.sub(r"[^0-9a-zA-Z_.-]", "_", sess)[:60],
                                                  re.sub(r"[^0-9a-zA-Z_.-]", "_", name)[:60]))
        if not os.path.exists(path):
            return False
        if time.time() - os.path.getmtime(path) > CACHE_TTL_S:
            return False
        return True
    except Exception:
        return False


def mark_inlined(sess: str, name: str) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        path = os.path.join(CACHE_DIR, "%s-%s" % (re.sub(r"[^0-9a-zA-Z_.-]", "_", sess)[:60],
                                                  re.sub(r"[^0-9a-zA-Z_.-]", "_", name)[:60]))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(datetime.now().isoformat())
    except Exception:
        pass      # 标记写不进去最多多注入一次，不该影响注入本身


def format_skills(payload: Dict[str, Any]) -> str:
    """把端点响应渲染成注入块。字段缺失/变形一律返回空串（不抛）。"""
    bm25 = (payload or {}).get("bm25")
    if not isinstance(bm25, dict):
        return ""
    items = bm25.get("items")
    if not isinstance(items, list) or not items:
        return ""
    lines: List[str] = []
    for it in items[:TOP_N]:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        desc = str(it.get("description") or "").split("。")[0].split("\n")[0][:70]
        matched = it.get("matched")
        hit = " ".join(str(m) for m in matched[:4]) if isinstance(matched, list) else ""
        tail = "（命中：%s）" % hit if hit else ""
        # T-22：默认块必须给「路径」，agent 才能自己 Read；没有 path（如 TDAI 路）时退到 route。
        path = str(it.get("path") or "").strip()
        route = str(it.get("route") or "").strip()
        where = (" · 路径：%s" % path) if path else ((" · route：%s" % route) if route else "")
        lines.append("· %s — %s%s%s" % (name, desc, tail, where))
    if not lines:
        return ""
    return ("## 可能用得上的技能（来源：hub /api/skill/relevant BM25 top-%d · 只给线索；"
            "要读全文自己 Read 该技能的 SKILL.md）\n%s" % (len(lines), "\n".join(lines)))


def _truthy(v: Any) -> bool:
    """`/relevant` 回的是布尔，`/read` 元数据可能是字符串；统一判真。"""
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in _TRUE_WORDS


def inline_reason(item: Dict[str, Any]) -> str:
    """返回内联来源标记；**空串 = 不准内联**（默认路径恒为空）。

    两条互斥资格（满足其一即可）：
      ① 技能 frontmatter 显式 `inline_ok`（作者担保可直接照正文做）；
      ② `type`/`kind: task` 任务型技能 且 bm25 ≥ `INLINE_HIGH_MIN`。
    分数解析失败按不合格处理，不猜、不静默放行。
    """
    if not INLINE_BODY or not isinstance(item, dict):
        return ""
    if _truthy(item.get("inline_ok")):
        return "frontmatter inline_ok"
    if _truthy(item.get("task_type")):
        try:
            score = float(item.get("bm25") or 0)
        except (TypeError, ValueError):
            return ""
        if score >= INLINE_HIGH_MIN:
            return "高分任务型 BM25=%.1f" % score
    return ""


def inline_body(item: Dict[str, Any], deadline_ms: int) -> str:
    """把 top-1 技能的正文取回来（`/api/skill/read` 是 GET，不过写闸门）。

    **资格由 `inline_reason` 决定，默认不取正文**。取回失败一律静默降级：只输出名字 ——
    内联是优化，不是前提。超时按剩余预算算（`deadline_ms`），不给 hook 叠加第二个 500ms。
    """
    reason = inline_reason(item)
    if not reason:
        return ""
    name = str(item.get("name") or "").strip()
    if not name:
        return ""
    route = str(item.get("route") or "").strip()
    src = "来源：hub BM25 · %s%s · %s" % (
        name, (" route=%s" % route) if route else "", reason)
    qs = urllib.parse.urlencode({"name": name, "route": item.get("route") or "",
                                 "with_body": "true"})
    req = urllib.request.Request(HUB + "/api/skill/read?" + qs,
                                 headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=max(0.05, deadline_ms / 1000.0)) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return ""
    body = str(d.get("content") or "")
    if not body:
        return ""
    if len(body) > INLINE_MAX:
        return ("\n\n### %s 正文（%s；前 %d / 共 %d 字，其余自己 Read %s；"
                "参考，须与任务契约核对）\n%s\n"
                % (name, src, INLINE_MAX, len(body), d.get("path") or name,
                   body[:INLINE_MAX]))
    return ("\n\n### %s 正文（%s；参考，须与任务契约核对）\n%s\n"
            % (name, src, body))


def fetch(prompt: str, timeout_ms: int = TIMEOUT_MS, sess: str = '',
          caller: str = DEFAULT_CALLER) -> str:
    """打一次 hub，返回注入块；**任何异常都返回空串**。

    连接被拒 / 超时 / 非 JSON / 404（旧版后端没有该端点）——这四种在本 hook 的语义里
    全部等价于「这次没有候选」，都不该拦住用户输入。
    """
    if not prompt or len(prompt) < MIN_PROMPT_LEN:
        return ""
    qs = urllib.parse.urlencode({
        "q": prompt, "n": TOP_N, "max_tokens": MAX_TOKENS, "rerank": "false",
        # 2026-10-20：自报身份，让 /api/skill/relevant 的埋点能回答「谁自动拿的候选」。
        # via=hook 是唯一的「自动」判据（runlog._mode_of）；缺了它，这条会被记成
        # 人工查询，权重统计里就看不到 agent 的自动发现行为。
        "caller": caller, "via": "hook",
    })
    req = urllib.request.Request(HUB + "/api/skill/relevant?" + qs,
                                 headers={"Accept": "application/json"})
    t0 = time.monotonic()
    payload = None
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=max(0.05, timeout_ms / 1000.0)) as r:
                if getattr(r, "status", 200) != 200:
                    return ""
                payload = json.loads(r.read().decode("utf-8", "replace"))
                break
        except Exception:
            # 第一跳超时多半是 hub 的 30s 扫描 TTL 冷启动：再试一次（第二跳命中热缓存）。
            if attempt == 2:
                return ""
            continue
    if payload is None:
        return ""
    block = format_skills(payload)
    if not block:
        return ""
    # 剩余预算才去取正文（不给 hook 叠加第二个满额超时）
    left = timeout_ms - int((time.monotonic() - t0) * 1000)
    if left > 80:
        items = ((payload or {}).get("bm25") or {}).get("items") or []
        top = items[0] if items else {}
        name = str((top or {}).get("name") or "")
        # 本会话这个技能已经内联过 ⇒ 只给名字（否则每轮都塞一遍正文 = 净亏）
        if name and not already_inlined(sess, name):
            try:
                extra = inline_body(top, left)
            except Exception:
                extra = ""
            if extra:
                block += extra
                mark_inlined(sess, name)
    return block


def _self_test() -> int:
    # T-22：下面要临时改开关做资格断言；不声明 global 会变成局部变量，
    # 在 `_ob = INLINE_BODY` 处抛 UnboundLocalError 并被 main 的外层 except 吞成「静默 0」。
    global INLINE_BODY
    ok = fail = 0

    def check(label: str, got: Any, want: Any) -> None:
        nonlocal ok, fail
        if got == want:
            ok += 1
            print("  PASS  %s" % label)
        else:
            fail += 1
            print("  FAIL  %s：got=%r want=%r" % (label, got, want))

    # ── stdin 解析：坏输入必须安静 ──
    check("空 stdin", first_prompt(""), "")
    check("非法 JSON 不抛", first_prompt("{not json"), "")
    check("非 dict 不抛", first_prompt("[1,2]"), "")
    check("取 prompt 字段", first_prompt('{"prompt":"帮我整理报告"}'), "帮我整理报告")
    check("字段改名仍能取到", first_prompt('{"text":"帮我整理报告"}'), "帮我整理报告")
    check("未知结构退到长字符串", first_prompt('{"foo":"帮我整理报告"}'), "帮我整理报告")
    check("prompt 为空串", first_prompt('{"prompt":"  "}'), "")

    # ── 渲染：字段变形不得抛 ──
    check("无 bm25", format_skills({}), "")
    check("bm25 非 dict", format_skills({"bm25": "x"}), "")
    check("items 非 list", format_skills({"bm25": {"items": {}}}), "")
    check("items 空", format_skills({"bm25": {"items": []}}), "")
    check("条目指针非 dict", format_skills({"bm25": {"items": ["x", 3]}}), "")
    check("条目无 name", format_skills({"bm25": {"items": [{"description": "d"}]}}), "")

    good = {"bm25": {"items": [{"name": "agent-dispatch", "description": "派活用的。后续略",
                                "matched": ["派活", "任务"]}]}}
    blk = format_skills(good)
    check("渲染含名字", "agent-dispatch" in blk, True)
    check("渲染含命中词", "命中：派活 任务" in blk, True)
    check("描述只取首句", "后续略" in blk, False)

    # ── fetch 的短路条件（不发请求）──
    check("空 prompt 不打网络", fetch(""), "")
    check("过短 prompt 不打网络", fetch("ab"), "")

    # ── 2026-12-07：调用方归属与 codex 包壳 ──
    claude_raw = json.dumps({"prompt": "帮我看看", "transcript_path":
                             "/home/gztxt/.claude/projects/-fs-1000-ftp/abc.jsonl"})
    grok_raw = json.dumps({"prompt": "帮我看看", "transcript_path":
                           "/home/gztxt/.grok/sessions/abc.jsonl"})
    codex_raw = json.dumps({"prompt": "帮我看看", "transcript_path":
                            "/home/gztxt/.codex/sessions/abc.jsonl"})
    check("claude 路径推断", detect_caller(claude_raw, []), "claude")
    check("grok 路径推断", detect_caller(grok_raw, []), "grok")
    check("codex 路径推断", detect_caller(codex_raw, []), "codex")
    check("--caller 优先", detect_caller(grok_raw, ["--caller", "codex"]), "codex")
    check("--caller=X 形式", detect_caller(grok_raw, ["--caller=jcode"]), "jcode")
    check("坏 stdin 不抛", detect_caller("{{{", []), DEFAULT_CALLER)
    wrapped = json.loads(wrap_codex("a\nb"))
    check("codex 包壳字段", wrapped["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
    check("codex 包壳正文", wrapped["hookSpecificOutput"]["additionalContext"], "a\nb")
    check("包壳可被解析", isinstance(wrapped, dict), True)
    # ── 2026-12-07 多壳：hermes {context} + caller 决定壳 ──
    check("hermes 壳字段", json.loads(wrap_hermes("a\nb"))["context"], "a\nb")
    check("codex caller 默认 codex 壳", pick_format([], "codex"), "codex")
    check("hermes caller 默认 hermes 壳", pick_format([], "hermes"), "hermes")
    check("claude caller 默认 text 壳", pick_format([], "claude"), "text")
    check("--format 可覆盖推断", pick_format(["--format", "text"], "codex"), "text")
    check("--format=X 形式", pick_format(["--format=hermes"], "claude"), "hermes")
    check("wrap codex", json.loads(wrap("x", "codex"))["hookSpecificOutput"]["additionalContext"], "x")
    check("wrap text 原样", wrap("x", "text"), "x")
    # ── 2026-12-07 hermes extra.user_message（剥自 agent/shell_hooks.py _payload_fields）──
    hy = json.dumps({"hook_event_name": "pre_llm_call", "session_id": "s1", "extra": {
        "user_message": "给所有 skill 做一次体检", "is_first_turn": True}})
    check("hermes extra 取到 user_message", first_prompt(hy), "给所有 skill 做一次体检")
    hy_mm = json.dumps({"extra": {"user_message": [{"text": "多模态里的正文"}]}})
    check("hermes 多模态取 text", first_prompt(hy_mm), "多模态里的正文")
    hy_none = json.dumps({"extra": {"user_message": {"role": "user"}}})
    check("hermes 取不到就空串", first_prompt(hy_none), "")
    check("hermes 壳可选", pick_format([], "hermes"), "hermes")
    # ── 2026-12-08：冷启动预算（500ms 撞 30s 扫描 TTL 是「hook 跑了却零注入」的真因）──
    check("默认预算已放宽到 1200ms", TIMEOUT_MS >= 1200, True)
    # ── 2026-12-11 T-22：默认不内联；资格只有 inline_ok 或高分任务型 ──
    _ob = INLINE_BODY
    INLINE_BODY = False
    try:
        check("开关关闭时无资格", inline_reason({"name": "x", "bm25": 99}), "")
    finally:
        INLINE_BODY = _ob
    INLINE_BODY = True
    try:
        check("高分非任务型无资格", inline_reason({"name": "x", "bm25": 99}), "")
        check("任务型低分无资格", inline_reason({"name": "x", "bm25": 5,
                                              "task_type": True}), "")
        check("高分任务型有资格", bool(inline_reason({"name": "x", "bm25": 55,
                                                 "task_type": True})), True)
        check("inline_ok 有资格", bool(inline_reason({"name": "x", "bm25": 0,
                                                 "inline_ok": True})), True)
    finally:
        INLINE_BODY = _ob
    return 0 if fail == 0 else 1


def main(argv: List[str]) -> int:
    if "--self-test" in argv:
        return _self_test()
    raw = sys.stdin.read()
    caller = detect_caller(raw, argv)
    fmt = pick_format(argv, caller)
    prompt = first_prompt(raw)
    if prompt:
        block = fetch(prompt, sess=session_key(raw), caller=caller)
        if block:
            # 注入块走 stdout（Claude Code 把它并入上下文；codex 需要 JSON 包壳）。**不写 stderr**——
            # stderr 在非调试模式下会进用户的转录，成为噪音。
            sys.stdout.write(wrap(block, fmt) + "\n")
            return 0
    # 没候选、或 hub 不可达、或 stdin 是坏的：一律静默成功。
    # 非零退出会让 Claude 拒绝这次输入 —— 那比「没注入技能」严重得多。
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        # 最后一道闸：main 自己抛了也不能让 hook 非零退出。
        sys.exit(0)