"""任务分层与检索注入（tasks.py 的纯逻辑层，PT-20261031-02 片3 文件级拆分）。

搬运自 `tasks.py` 45–572 段，**不改任何行为**：状态枚举、预算、升档/重试、检索块。
为什么单独一层：这些全是**纯函数/纯判定**，可 L0 直测，不需要 DB 或协程环境；
留在 1900 行的编排文件里时，任何一次改动都要跑整条任务链才敢信。

跨模块引用纪律（见 `agent-knowledge/` 片1 教训）：外部读这些名字一律经模块属性
（`tasks_tiers.X`），不要在别处 `from tasks_tiers import X` 后再打桩到本模块——
名字拷贝会让补丁静默失效。
"""
import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import db
import verifier


# ── 运行期配置（2026-10-31 随片3 下移到本层）────────────────────────
# 谁需要它们谁读 `_tiers.X`；**本层是唯一定义处**，别再在上层留第二份。
TASK_TIMEOUT_S = int(os.getenv("TASK_TIMEOUT_S", "600"))
MAX_CONCURRENCY = 4
MAX_TASKS = 12
#: 拆解默认条数上限（2026-12-16：协同收益评估——多 agent 成本是单 agent 的
#: 2–15×，默认收紧到 4；env `TASK_COLLAB_MAX_TASKS` 可调，硬上限仍是 MAX_TASKS）。
try:
    _collab_cap = int(os.getenv("TASK_COLLAB_MAX_TASKS", "4"))
except (TypeError, ValueError):
    _collab_cap = 4
COLLAB_MAX_TASKS = max(2, min(MAX_TASKS, _collab_cap))
#: 告诉 Leader 的条数上限 = 默认拆解上限 − 1：**留一格给代码追加的汇总节点**
#: （`ensure_synthesis`）。不留这一格，Leader 顶满时多叶子就拿不到汇总，
#: 又回到「全绿无结论」。这是结构性预留，不是保守取值。
LEADER_MAXN = COLLAB_MAX_TASKS - 1
#: 调度循环步长（秒）。做成常量是为了让 L0 闸门能把它压到毫秒级（不起真等待）。
LOOP_SLEEP_S = float(os.getenv("TASK_LOOP_SLEEP_S", "1.5"))

#: 过了 verifier 后是否**自动接受**（= P1-4 之前的行为，默认开）。
#: 置 0 则任务停在 `submitted` 等外部 `POST /accept`。
#: 做成**模块级常量**（不是每次读 env）：与 MAX_CONCURRENCY/LOOP_SLEEP_S 同口径，测试可整体替换。
AUTO_ACCEPT = os.getenv("TASK_AUTO_ACCEPT", "1").strip().lower() not in ("0", "false", "no", "off")

UPSTREAM_TRIM = 4000
#: P1-3：截断预算**只算正文**，标记开销另计（标记必须存在，否则下游无法分辨
#: 「上游只写了这么多」与「被我砍掉了」—— 静默截断是最坏形态，见 format_upstream 文档串）。
#: 头尾比例 1:1：结论通常在尾部，整体砍尾丢的正是结论。
UPSTREAM_HEAD = UPSTREAM_TRIM // 2
UPSTREAM_TAIL = UPSTREAM_TRIM - UPSTREAM_HEAD


# ── 状态枚举（P0-3）─────────────────────────────────────────────────
#: 全量状态。`verifying` 是执行者交产物后、验证器判定前的**短暂态**；
#: `waiting_*` / `paused` 是**等待态**（parked）：既不占执行资源，也不算终态。
TASK_STATUSES = ("pending", "running", "verifying", "submitted", "success", "failed", "blocked",
                 "cancelled", "waiting_input", "waiting_approval", "paused")
#: 终态：run 的收敛条件。
TERMINAL_STATUSES = ("success", "failed", "blocked", "cancelled")
#: 等待态：让出执行资源，等外部输入/批准/恢复；run 在此**挂起**而非空转。
PARKED_STATUSES = ("waiting_input", "waiting_approval", "paused")
#: **待接受态（P1-4）**：执行者已交产物**且过了 verifier**，但**尚未被接受**。
#: 手册 B12：把「执行者提交成功」与「审核方接受」分开——提交只是**候选成果**。
#: 资源语义与等待态同类（都已让出执行槽），但**刻意不进 `PARKED_STATUSES`**：
#: 等待态的出口是 `/resume`（→pending 重跑），而 submitted 的出口是 `/accept`→success
#: 或 `/reject`→failed。混进 PARKED_STATUSES 会被 `requeue_waiting` 误置回 pending。
SUBMITTED_STATUSES = ("submitted",)

#: 下游依赖「已交付」的状态集合（2026-11-30）。`submitted` = 产物已过 verifier 但待人工
#: 复核 —— 它**有产物**，不该把整条 run 卡死在等人。旧实现只认 success ⇒ 一次主链判定
#: 误判（acfcc06995 的 t7/t8 被判 off_topic）就让 12 个任务线全线 blocked/pending 永久停摆。
#: 与 PARKED_STATUSES 区分：parked 是「没有产物、等外部输入」，那种才真该挂起。
DEP_OK_STATUSES = ("success", "submitted")

# ── 转移表（T-07）────────────────────────────────────────────────────
# 反推依据：全仓 `UPDATE tasks SET status=` 写点逐一登记（2026-12-11 grep 全量）。
# 规范转移（主干）在此；两条运维复活**故意不在表内**，统一走恢复入口
# `tasks_runner.recover_task_status(kind=...)`，按来源区分：
#   · failed→pending   （manual_retry=tasks.retry_run 人工重跑；auto_retry=执行期自动重试）
#   · blocked→pending  （manual_retry=tasks.retry_run 人工重跑；system_recovery=runner 自愈）
# 理由：任务书硬要求「终态无出边」；把复活写进表会让终态有出边、状态机失去收敛语义。
# 非法转移由 tasks_runner.set_task_status 一律拒绝并抛 ValueError，不再有 shadow 放行。
RETRY_KINDS = ("manual_retry", "system_recovery", "auto_retry")
REVIVE_RULES = {
    ("failed", "pending"): frozenset(("manual_retry", "auto_retry")),
    ("blocked", "pending"): frozenset(("manual_retry", "system_recovery")),
}
#: from → 合法 to 集。终态四项无出边（空 frozenset）。
TRANSITIONS: dict = {
    "pending": frozenset({"running", "blocked", "failed", "paused", "cancelled"}),
    "running": frozenset({"verifying", "pending", "failed",
                          "waiting_input", "waiting_approval", "paused", "cancelled"}),
    "verifying": frozenset({"success", "submitted", "failed", "pending", "cancelled"}),
    "submitted": frozenset({"success", "failed", "cancelled"}),
    # PARKED 出口以 requeue_waiting 为准（→pending）；另有两条现网事实：
    # →failed（resume_expired_waits 等待超时收尸）、waiting_*→paused（pause_run 暂停整 run）。
    # paused 本身即 parked，故 waiting→paused 不违反「parked 只回 pending 或进终态」精神，单列声明。
    "waiting_input": frozenset({"pending", "failed", "cancelled", "paused"}),
    "waiting_approval": frozenset({"pending", "failed", "cancelled", "paused"}),
    "paused": frozenset({"pending", "failed", "cancelled"}),
    "success": frozenset(),
    "failed": frozenset(),
    "blocked": frozenset(),
    "cancelled": frozenset(),
}


def transition_ok(frm, to) -> bool:
    """(frm→to) 是否在 TRANSITIONS 内。纯函数，不连库；未知 frm/to 一律 False。"""
    return to in TRANSITIONS.get(frm, frozenset())


def revive_ok(frm, to, kind) -> bool:
    """终态复活是否被允许：仅声明过的 (frm,to) 且 kind 匹配对应来源。"""
    if kind not in RETRY_KINDS:
        return False
    return kind in REVIVE_RULES.get((frm, to), frozenset())


def explain(frm, to) -> str:
    """人话原因。合法时说明合法；非法时给出合法去向（终态/未知态给出对应提示）。"""
    legal = TRANSITIONS.get(frm)
    if legal is None:
        return ("未知状态 %r（不在 TASK_STATUSES）；合法状态：%s"
                % (frm, ", ".join(TASK_STATUSES)))
    if to in legal:
        return "%s → %s 合法" % (frm, to)
    if not legal:
        return ("%s → %s 非法：%s 是终态（TERMINAL_STATUSES）无出边；"
                "合法去向：无（复活须走 recover_task_status 恢复命令）" % (frm, to, frm))
    if to not in TASK_STATUSES:
        return ("%s → %r 非法：目标不是合法状态；%s 的合法去向：%s"
                % (frm, to, frm, ", ".join(sorted(legal))))
    return ("%s → %s 非法：不在转移表内；合法去向：%s"
            % (frm, to, ", ".join(sorted(legal))))

#: 无显式 `max_minutes` 的任务的墙钟兜底上限（秒）。档位超时（t2=600s）原被当硬墙 ⇒
#: 仍在干活的长任务被拦腰砍断（acfcc06995 的 t1：kill 前 4s 心跳 ticks 仍在增长）。
#: 真止损仍是心跳判据（`HEARTBEAT_STALL_S`=120s，CPU ticks 不增长才杀）。
TASK_HARD_TIMEOUT_S = int(os.getenv("TASK_HARD_TIMEOUT_S", "1800"))


#: B1（2026-10-22）：子任务派发前是否跑一次接单前置检索，把线索拼进 prompt。
#: 默认开；`TASK_RETRIEVAL=0` 关掉（回归对比 / 离线跑测用）。
TASK_RETRIEVAL = os.getenv("TASK_RETRIEVAL", "1").strip().lower() not in ("0", "false", "no", "off")
#: 检索块的正文预算（字符）。与 UPSTREAM_TRIM 同一口径：超了要带**显式省略标记**，
#: 不能让下游分不清「上游只给了这么多」与「被砍掉了」。
RETRIEVAL_TRIM = int(os.getenv("TASK_RETRIEVAL_TRIM", "1200"))
#: 检索自身的超时（秒）。检索只是增强，**绝不能拖死一个子任务**：
#: 超时就当「本次无线索」进 prompt（并显式写出来），子任务照跑。
RETRIEVAL_TIMEOUT_S = float(os.getenv("TASK_RETRIEVAL_TIMEOUT_S", "8"))


#: **分步任务必须先拿技能说明书**（用户 2026-10-31 裁定「执行 3」）。
#:
#: 背景：B1 只把「技能命中」写成一行提示（`hub_skill_auto(task=...)`），要不要去调
#: 全靠执行者自觉 —— 实测子任务直接进 LLM，把本该照说明书做的活重新发明一遍，
#: 既慢又偏。这里改成**派发时就把正文注入 prompt**：本地优先（BM25 归一化 ≥0.40），
#: 不够像才走商店（受 `SKILL_STORE_AUTO` / 小时额度 / 质量门槛约束）。
#:
#: 三条边界，缺一条就会变成新的「静默不可用」：
#: ① 失败**不阻塞**子任务（技能是增强，不是前提），但必须把原因写进 `retrieval_json`；
#: ② 正文按 `TASK_SKILL_MAX_CHARS` 截断并**显式标出省略量**（同 `format_upstream` 纪律）；
#: ③ `TASK_SKILL_INJECT=0` 可整体关掉（离线跑测 / 回归对照）。
TASK_SKILL_INJECT = os.getenv("TASK_SKILL_INJECT", "1").strip().lower() not in ("0", "false", "no", "off")
TASK_SKILL_MAX_CHARS = int(os.getenv("TASK_SKILL_MAX_CHARS", "6000"))
TASK_SKILL_TIMEOUT_S = float(os.getenv("TASK_SKILL_TIMEOUT_S", "12"))
#: B3：验证失败且**可修复**时自动重试的最大次数。默认 1（= 最多跑两遍）。
#: 不做无限重试：验证失败如果每次原因相同，重跑只是烧钱（本仓铁律：失败即止损）。
MAX_AUTO_RETRY = int(os.getenv("TASK_AUTO_RETRY", "1"))

#: 2026-11-21 用户裁定：**协同 agent 的模型不能正常使用 ⇒ 自动切换到可用模型**。
#: 与 `MAX_AUTO_RETRY` 分开记账：换模型是「同一能力档里换一条能用通道」，不是
#: 「同档原地再赌一次」，也不该吃掉验证失败的重试额度。默认 2 次 = 最多试三个模型，
#: 防止清单里全挂时无限换。
MAX_MODEL_FALLBACK = int(os.getenv("TASK_MODEL_FALLBACK", "2"))


#: 全链路编排（2026-10-27）：一个 goal 最多自动跑几**轮**（拆解→派发→汇总→重拆）。
#: 默认 2 = 首轮 + 最多一次重拆。轮与「attempt」不是一回事：attempt 是**同一个子任务**
#: 重跑（MAX_AUTO_RETRY），round 是**整条 run 重新拆解**。两个上限各自独立、都可配。
#: 依据 wiki `多轮迭代终止条件设计` / `终止条件与升级机制`：2 轮作安全上限，
#: 连续两轮 FAIL 签名相同或 diff 无变化 ⇒ 立即升人会签（见 `replan_gate`）。
MAX_ROUNDS = int(os.getenv("TASK_MAX_ROUNDS", "2"))

#: 2026-11-03 用户裁定（协同页四框）：轮次改成**界面可选的预算旋钮**，默认 1 = 不自动重拆，
#: 可选 2/3/5。因此 `MAX_ROUNDS` 的语义收窄为「调用方没给值时的默认值」，真正的硬闸是
#: `ROUNDS_CEILING` —— 传 5 允许，传 50 夹到 5（轮次是预算而不是契约，超了截断不报错，
#: 与 `budget_ms` 同口径）。为什么不直接把 MAX_ROUNDS 改成 5：存量调用方（MCP 的
#: `hub_replan`、老脚本）拿不到新字段时行为必须**逐字不变**，否则一次界面改版会悄悄
#: 给所有老调用方多跑三轮。
ROUNDS_CEILING = int(os.getenv("TASK_ROUNDS_CEILING", "5"))
#: 界面下拉的三档（+ 默认 1）。只做提示，不做校验 —— 校验一律走 `clamp_rounds`。
ROUND_CHOICES = (1, 2, 3, 5)


def clamp_rounds(value: Any, default: int = 1) -> int:
    """界面/调用方给的轮次 → `1..ROUNDS_CEILING`。读不出来用 `default`（不猜 0）。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = int(default)
    return max(1, min(ROUNDS_CEILING, n))


_ctx: Dict[str, Any] = {}


def set_context(chat_fn=None, agent_ids_fn=None):
    if chat_fn:
        _ctx["chat_fn"] = chat_fn
    if agent_ids_fn:
        _ctx["agent_ids_fn"] = agent_ids_fn


#: 失败原因归因规则（2026-11-03，协同页「为什么失败」栏）。顺序即优先级：
#: 先认「模型/凭据/限流」这类**能立刻行动**的原因，再退到 exit code 与原文前 40 字。
#: 为什么不在 SQL 里做：SQLite 的 LOWER/INSTR 组合表达不出这几档优先级，写进 SQL 就是
#: 一份永远改不动的大字符串；而这是纯函数，能 L0 直测（`tests/test_task_stats_l0.py`）。
_ERROR_BUCKETS = (
    ("模型不在册", r"unrecognized_model|unknown model|model_not_found|invalid model"
     r"|不支持该模型"),
    ("限流/配额", r"rate.?limit|429|too many requests|quota"),
    ("超时", r"timeout|timed out|超时|deadline"),
    ("预算耗尽", r"预算|budget"),
    ("上游失败(传导)", r"^上游失败$"),
    ("鉴权/凭据", r"\b401\b|\b403\b|unauthor|forbidden|api[ _-]?key|credential|未配置口令"),
    ("验证未过", r"verifier|verify|产物"),
    ("空产物", r"empty|为空|nonempty"),
)


def error_bucket(err: Any) -> str:
    """失败原文 → 可统计的归因桶（纯函数）。

    没命中任何规则时返回 `exit:<code>`（有退出码）或原文前 40 字 —— **不返回“其他”**：
    把 20 种不同失败全归成“其他”，汇总表就只是一块好看的空白。
    """
    s = str(err or "").strip()
    if not s:
        return "无错误信息"
    low = s.lower()
    for name, pat in _ERROR_BUCKETS:
        if re.search(pat, low, re.I):
            return name
    m = re.match(r"exit:(\d+)", low)
    if m:
        return "exit:%s" % m.group(1)
    m = re.search(r"\[([a-z0-9_-]+):([a-z0-9_-]+)\]", low)
    if m:
        return "%s:%s" % (m.group(1), m.group(2))
    return s.replace("\n", " ")[:40]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


#: §7-② 等待自愈：等待态的**默认期限**（秒）与**最大唤醒次数**。
#: 到期限未等来输入 ⇒ 自动重新排队（自愈）；唤醒次数到顶 ⇒ 如实 failed（不再永久悬空）。
WAIT_RESUME_S = int(os.getenv("TASK_WAIT_RESUME_S", "300"))
MAX_WAKES = int(os.getenv("TASK_MAX_WAKES", "3"))

#: run 级墙钟截止（秒）。2026-12-17（协同 A5）：实测 f5ab16d2f5 墙钟 14h52m、
#: 任务耗时之和仅 35m；acfcc06995 在 waiting 上挂了 15 天。没有 run 级截止，
#: 「中途不跑了」只能靠人发现。默认 2 小时；<=0 关闭（只靠任务级超时）。
#: 注意它只计「允许执行」的时间：进入等待态（parked）时清空，恢复后重新给额。
RUN_DEADLINE_S = int(os.getenv("TASK_RUN_DEADLINE_S", "7200"))
#: 等待态最长挂多久（秒）。超过 ⇒ 把未终态任务收尸为 failed，不再无限期占位。
RUN_PARKED_MAX_S = int(os.getenv("TASK_RUN_PARKED_MAX_S", "3600"))


def deadline_from(now_iso: str, seconds: Optional[int] = None) -> str:
    """从一个 ISO 时间点推截止时刻（纯函数，可测）。seconds<=0 ⇒ 返回 ""（不设限）。"""
    sec = RUN_DEADLINE_S if seconds is None else int(seconds)
    if sec <= 0:
        return ""
    try:
        base = datetime.fromisoformat(str(now_iso))
    except (TypeError, ValueError):
        base = datetime.now(timezone.utc)
    return (base + timedelta(seconds=sec)).isoformat()


def deadline_passed(deadline_at: Any, now_iso: Optional[str] = None) -> bool:
    """截止是否已到。空值/脏值 ⇒ False（判不了就不杀，与全仓同口径）。纯函数。"""
    if not str(deadline_at or "").strip():
        return False
    try:
        dl = datetime.fromisoformat(str(deadline_at))
    except (TypeError, ValueError):
        return False
    try:
        now = datetime.fromisoformat(now_iso) if now_iso else datetime.now(timezone.utc)
    except (TypeError, ValueError):
        now = datetime.now(timezone.utc)
    if dl.tzinfo is None:
        dl = dl.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now >= dl


def budget_exceeded(row: dict, spent_ms: Optional[int], spent_tokens: int = 0) -> Optional[str]:
    """任务级预算闸（纯函数，便于单测）：返回超限原因，未超返回 None。

    预算为 None = **不设限**；预算与实测同时存在才比较（判不了就不拦 —— 与 P0-4 同口径，
    但这里“不拦”是设计选择，因为预算是成本护栏、不是正确性判据）。
    """
    bm = row.get("budget_ms")
    if bm is not None and spent_ms is not None and spent_ms > bm:
        return "耗时 %sms 超预算 %sms" % (spent_ms, bm)
    bt = row.get("budget_tokens")
    if bt is not None and spent_tokens is not None and spent_tokens > bt:
        return "token %s 超预算 %s" % (spent_tokens, bt)
    return None


# ── §7-③ run 级预算 ────────────────────────────────────────────────────
def set_run_budget(run_id: str, budget_ms: Optional[int] = None,
                   budget_tokens: Optional[int] = None) -> None:
    """设/改 run 级预算（**upsert**：一个 run 只一行）。None = 该项不设限。"""
    db.execute("INSERT INTO task_run_budgets(run_id,budget_ms,budget_tokens,created_at)"
               " VALUES(?,?,?,?)"
               " ON CONFLICT(run_id) DO UPDATE SET budget_ms=excluded.budget_ms,"
               " budget_tokens=excluded.budget_tokens",
               (run_id, budget_ms, budget_tokens, _now()))


def run_spent(run_id: str) -> dict:
    """run 累计消耗 = 各任务 `spent_ms` / `spent_tokens` 之和（未跑的不计）。"""
    r = db.query("SELECT COALESCE(SUM(spent_ms),0) ms, COALESCE(SUM(spent_tokens),0) tk"
                 " FROM tasks WHERE run_id=?", (run_id,))[0]
    return {"ms": int(r["ms"] or 0), "tokens": int(r["tk"] or 0)}


def run_budget_exceeded(run_id: str) -> Optional[str]:
    """run 级累计超限原因；**未设预算 ⇒ None**（不设限，不是「超了」）。

    与任务级同一口径：只有「预算与实测同时存在」才比较 ⇒ 判不了就不拦。
    """
    rows = db.query("SELECT * FROM task_run_budgets WHERE run_id=?", (run_id,))
    if not rows:
        return None
    b, s = rows[0], run_spent(run_id)
    bm, bt = b.get("budget_ms"), b.get("budget_tokens")
    if bm is not None and s["ms"] > bm:
        return "耗时 %sms 超 run 预算 %sms" % (s["ms"], bm)
    if bt is not None and s["tokens"] > bt:
        return "token %s 超 run 预算 %s" % (s["tokens"], bt)
    return None


def run_budget_allows(run_id: str, next_tokens: int = 0,
                      next_ms: int = 0) -> tuple:
    """自动重试/续派前的预算余量检查（纯判定，返回 `(允许, 原因)`）。

    2026-12-16（协同 v3）：`run_budget_exceeded` 只在**派发前**看已花金额，
    重试/升档会再花一次同样的 token，可能把剩余预算整段吃穿后才失败。
    这里用「上次该任务花了多少」做下界预估：余量不够覆盖同样的一次尝试就不重试，
    把预算留给人决定（而不是静默多烧一轮）。未设预算/读不到 ⇒ 允许（不拦）。
    """
    try:
        rows = db.query("SELECT * FROM task_run_budgets WHERE run_id=?", (run_id,))
    except Exception:  # noqa: BLE001 —— 预算表读不到不拦执行（成本护栏不是正确性判据）
        return True, ""
    if not rows:
        return True, ""
    b, s = rows[0], run_spent(run_id)
    bm, bt = b.get("budget_ms"), b.get("budget_tokens")
    if bt is not None:
        remain = bt - int(s["tokens"] or 0)
        if remain <= 0:
            return False, "token 预算已耗尽（已用 %s / 预算 %s）" % (s["tokens"], bt)
        if next_tokens and remain < int(next_tokens):
            return False, ("剩余 token 预算 %s 小于上次尝试 %s，重试可能超预算"
                           % (remain, int(next_tokens)))
    if bm is not None:
        remain_ms = bm - int(s["ms"] or 0)
        if remain_ms <= 0:
            return False, "耗时预算已耗尽（已用 %sms / 预算 %sms）" % (s["ms"], bm)
        if next_ms and remain_ms < int(next_ms):
            return False, ("剩余耗时预算 %sms 小于上次尝试 %sms"
                           % (remain_ms, int(next_ms)))
    return True, ""


def format_upstream(task_id: str, text: str) -> str:
    """上游产物注入下游 prompt 时的**交接块**（P1-3，纯函数）。

    原实现是 `upstream[d][:UPSTREAM_TRIM]` —— **静默整体截断**：不留标记、不保尾部。
    那个形态最坏，有两个独立的原因：

    1. **下游无从分辨**「上游本来就只写了 4000 字」与「上游写了 8000 字被我砍到 4000」。
       两种情况的 prompt 长得一模一样，下游只能猜；猜错就是**基于缺失内容下结论**。
    2. **事后不可复盘**。任务表里不留「这条被截了多少」，出了错只能回放原始 DB 才知道。

    所以截断必须**自带可断言的标记**：原始长度 + 省略量，且**保留头尾**
    （结论通常在尾部，砍尾丢的正是结论）。

    短文本（≤ `UPSTREAM_TRIM`）**逐字节原样返回，不加任何标记** —— 绝大多数任务走这条路，
    给它们套一层壳纯属噪声（这也是最容易写坏的地方，见 tests 的红向自证）。

    超长时返回四段：`头` + 省略标记（含原始总长与省略量）+ `尾` + 任务标题。
    正文字符数**恒 ≤ `UPSTREAM_TRIM`**；标记与标题是固定开销，不占正文预算。
    """
    body = text or ""
    if len(body) <= UPSTREAM_TRIM:
        return "—— 任务 %s 的结果 ——\n%s" % (task_id, body)
    omitted = len(body) - UPSTREAM_TRIM
    return ("—— 任务 %s 的结果 ——（原文 %d 字符，已省略中间 %d 字符，"
            "保留头 %d + 尾 %d）——\n%s\n……（以上省略 %d 字符）……\n%s"
            % (task_id, len(body), omitted, UPSTREAM_HEAD, UPSTREAM_TAIL,
               body[:UPSTREAM_HEAD], omitted, body[-UPSTREAM_TAIL:]))


#: 单任务上游交接总预算（字符）。2026-12-16（协同 v3，调研 907/OSS）：
#: 每个上游最多 4000 字符、多个上游线性叠加 ⇒ 汇总任务可能吃 4×4000；改成**总预算**，
#: 超了按块等比缩减并保留头尾+显式省略标记（不静默截断）。env 可调，<=0 关闭。
HANDOFF_TOTAL_CHARS = int(os.getenv("TASK_HANDOFF_TOTAL_CHARS", "6000"))


def compact_handoff_blocks(blocks: List[str],
                           total_limit: Optional[int] = None) -> str:
    """把多条上游交接块压进**总字符预算**（纯函数；短了逐字节原样合并）。

    与 `format_upstream` 同一条纪律：任何裁切都要有可见标记（原文长度/省略量/预算）。
    预算按块均分（每块扣固定标记开销），每块保留头尾；极端小预算也至少留头尾各 1 字符。
    """
    blocks = [str(b or "") for b in (blocks or []) if str(b or "")]
    if not blocks:
        return ""
    limit = HANDOFF_TOTAL_CHARS if total_limit is None else int(total_limit)
    joined = "\n\n".join(blocks)
    if limit <= 0 or len(joined) <= limit:
        return joined
    n = len(blocks)
    marker_reserve = 90 * n
    per = max(80, (limit - marker_reserve) // n)
    out: List[str] = []
    for b in blocks:
        if len(b) <= per:
            out.append(b)
            continue
        head = max(1, per * 2 // 3)
        tail = max(1, per - head)
        omitted = len(b) - head - tail
        out.append(
            "%s\n……（交接总预算 %d 字符：本块原文 %d 字符，已省略中间 %d 字符，"
            "保留头 %d + 尾 %d）……\n%s"
            % (b[:head], limit, len(b), omitted, head, tail, b[-tail:]))
    text = "\n\n".join(out)
    # 固定标记开销可能让总量略超 limit：超了就在末尾显式标注（不静默砍结论）
    if len(text) > limit + marker_reserve:
        overflow = len(text) - (limit + marker_reserve)
        text = text[:(limit + marker_reserve)] + (
            "\n……（交接总量仍超预算，已再省略末尾 %d 字符）……" % overflow)
    return text


def can_accept(status: str) -> bool:
    """纯函数（P1-4）：该状态可否被接受。**只有 `submitted` 可** ——
    `success` 已经接受过（重复接受应是 no-op，不该被算成一次接受）；
    其余状态（pending/running/failed/…）根本没有可接受的候选产物。"""
    return status in SUBMITTED_STATUSES


def should_retry(verdict_status: str, repairable: bool, attempts: Any) -> bool:
    """B3 纯函数：这次验证失败该不该自动重试一次（可单测，避免把判据埋进 400 行协程）。

    三条同时成立才重试：
      ① `repairable` —— 产物**明确不合格**（缺内容/非法 JSON）。`insufficient`
         （未知 kind / 没有产物 / 判据缺失）重跑一次不会变好，重试只是烧钱；
      ② `attempts < MAX_AUTO_RETRY` —— 有界，防「失败→重跑→再失败」无限循环；
      ③ 状态是 fail（passthrough 保险：调用方传错也不重试）。

    为什么不在 `insufficient` 上重试：那是**判不了**，不是**做错了**。判不了时重跑同一
    执行者、同一判据，结果只会再来一次判不了 —— 这正是「无限等待」禁令的同族。
    """
    try:
        n = int(attempts or 0)
    except (TypeError, ValueError):
        n = MAX_AUTO_RETRY          # 读不出来就当已用完（保守：不重试）
    return bool(repairable) and verdict_status == verifier.STATUS_FAIL and n < MAX_AUTO_RETRY


def _known_agent_ids() -> set:
    """当前可用派发池（`set_context` 的 agent_ids_fn，即 `dispatchable_ids()`）。"""
    fn = _ctx.get("agent_ids_fn")
    if not fn:
        return set()
    try:
        return set(fn())
    except Exception:  # noqa: BLE001 —— 池子读不出来只影响升档，不许带倒任务
        return set()


def _next_escalation_note(agent_id: str, model: Optional[str], next_attempt: int,
                          tier: Optional[str] = None) -> str:
    """写进 error 字段的一句话：下一次重试会升到哪 —— 没有目标就直说没有。"""
    cat, checked = _catalog_snapshot()
    t = escalate_target(agent_id, model, next_attempt, _known_agent_ids(), tier=tier,
                        catalog=cat, catalog_checked=checked)
    return t["reason"]


def _csv_env(name: str, default: str = "") -> List[str]:
    raw = os.getenv(name, default) or ""
    return [x.strip() for x in raw.split(",") if x.strip()]


def _ccr_model_agents() -> set:
    """模型域 = CCR 的 agent（只有它们的 `--model` 能吃同一个模型 ID）。"""
    try:
        from adapters.cli_agent import SPECS as _CLI
        return {"claude", "jcode"} | {a for a, sp in _CLI.items()
                                      if sp.get("model_path") == "ccr"}
    except Exception:  # noqa: BLE001
        return {"claude", "jcode"}


def _catalog_snapshot() -> tuple:
    """CCR 当前可用模型清单 → `(ids, checked)`。取不到就 `(set(), False)`。

    **升档和拆解必须用同一份清单**：2026-10-29 实测 `escalate_target` 的三处调用
    都没传 `catalog`，`first_usable()` 恒返回 None ⇒ 档位升档路径**运行时永不生效**，
    每次都掉到 agent 阶梯（claude-code 超时后换成了 codex，而不是升到 t2 模型）。
    只写单测看不出来，因为单测自己传了 catalog。
    """
    try:
        import modelcfg
        cat = modelcfg.catalog_ids()
        ids = {str(x) for x in (cat.get("ids") or set())}
        return ids, bool(cat.get("checked")) and bool(ids)
    except Exception:  # noqa: BLE001 — 选型是增强，不许带倒任何主流程
        return set(), False


def _agent_scores() -> dict:
    """近 N 天各执行者首轮成功率（`tier_perf.agent_perf`）；取不到就空表。

    2026-11-30：升档阶梯与执行者自愈都按它排序 —— 「换谁」应由实测决定，
    而不是写死顺序。纯增强：任何异常都退化为原序，不许带倒任务。
    """
    try:
        import tier_perf
        return tier_perf.agent_perf()
    except Exception:  # noqa: BLE001
        return {}


def _plan_tiers(items: List[dict], pool: set) -> tuple:
    """难度→起始档位的**接线层**：只负责取清单与池子，判断全在 `tiercfg.py`（纯函数）。

    清单取不到（网关挂/无凭据）时 `checked=False` ⇒ 不注入任何模型，
    原因写 `catalog_unavailable`。这里绝不"给个默认值凑合"——
    那会把「不知道」伪装成「选过了」。

    2026-11-12 起附带影子留证（`_shadow_dispatch_note`）：plan 完成后把「历史权重
    会推荐谁」记进 profile_events，选型一字不动——A/B 数据通道，不是选型输入。
    """
    import tiercfg as tierlib
    ids, checked = _catalog_snapshot()
    # 2026-11-28（用户令 B）：档内顺序交给**实测**——近 30 天同模型首轮成败的
    # Wilson 下界。取不到（读库异常/样本不足）⇒ 空表 ⇒ tiercfg 保持清单原序，
    # 「不知道」不伪装成「更差」。tiercfg 仍不读库（分数注入，纯函数可单测）。
    try:
        import tier_perf
        perf = tier_perf.model_perf()
    except Exception:  # noqa: BLE001 —— 排序是增强，绝不带倒派发
        perf = {}
    out = tierlib.plan(items, catalog=ids, checked=checked, ccr_agents=_ccr_model_agents(),
                        pool=pool, perf=perf)
    _shadow_dispatch_note(items, pool)
    return out


def _shadow_dispatch_note(items: Optional[List[dict]], pool: Optional[set]) -> None:
    """影子派发留证（2026-11-12，借 TokenEconomizer shadow；只多说话不改选型）。

    dispatch_weights 自述「权重直接接管选型需要先跑 A/B，这条写进
    PENDING-TASKS」——本函数就是那条 A/B 的**数据通道**：在 `_plan_tiers` 之后，
    把历史三维权重（质量 Wilson 下界/p50/每成功一次 token）对每个子任务族的
    建议位记进 `profile_events`（source=`dispatch_shadow`，status=`would_pick`，
    detail 带 suggested/actual 对照面）。跑一段时间后，suggested 与 actual 的
    成绩差即 A/B 证据，届时再裁接管与否。

    纪律：
    - **零选型影响**：只读历史、只写事件，items 原样返回（L0 有逐字节断言）；
    - suggest 无证据（返回 None）⇒ 不记事件（「没有够格的证据」不是一条建议）；
    - 任何异常 ⇒ 静默跳过（增强层降级口径同 `_catalog_snapshot`——绝不带倒选型）；
    - 整表只读一次（`_by_family` 注入），不按子任务重复扫库。
    """
    if not items:
        return
    try:
        import dispatch_weights
        pool_ids = {str(a) for a in (pool or set())}
        table = dispatch_weights._by_family(30)
        for it in items:
            tid = str(it.get("task_id") or it.get("id") or "")
            family = dispatch_weights.task_family(
                {"task_id": tid, "files": it.get("files"),
                 "prompt": str(it.get("prompt") or "")})
            sug = dispatch_weights.suggest(pool_ids, family, by_family=table)
            if sug:
                db.log_profile_event(
                    "dispatch_shadow", str(it.get("agent_id") or "-"), "would_pick", 0,
                    detail={"task": tid, "family": family,
                            "suggested_agent": sug.get("agent_id"),
                            "suggested_model": sug.get("model"),
                            "actual_agent": it.get("agent_id"),
                            "actual_model": it.get("model_planned") or it.get("model"),
                            "suggested_quality": sug.get("quality"),
                            "suggested_n": sug.get("n")})
    except Exception:  # noqa: BLE001 — 影子是增强，绝不带倒选型（同 _catalog_snapshot）
        pass


def reassign_for_retry(row: dict) -> Dict[str, Any]:
    """「重新执行」时的**换人换模型**（用户令 2026-11-28）。

    要求原话：「主任务和子任务都加重新执行按钮 … 不一定要使用之前设定的 agent 和模型，
    要根据任务情况做变更，因为之前执行失败了，肯定是 agent 或者模型有问题」。

    判据顺序（每一层都**不看**上次那组）：
      ① agent 不在当前可用池（被摘/不可用）⇒ 直接换池里另一个；
      ② 档位链路还有上一档 ⇒ `escalate_target` 升档（attempts 强制 +1，保证至少走一步）；
      ③ 升档无路 ⇒ 模型回退表里换**没试过**的模型；
      ④ 仍然无路 ⇒ 换 agent 阶梯里另一个（排除当前）。
    返回**纯数据**（不写库），调用方决定落哪些列。全不可换时 `changed=False` 且
    `reason` 说清为什么（绝不假装换过）。
    """
    try:
        cat, checked = _catalog_snapshot()
    except Exception:  # noqa: BLE001 —— 选型增强不得带倒重试
        cat, checked = set(), False
    agent = str(row.get("agent_id") or "")
    model = str(row.get("model") or row.get("model_sent") or row.get("model_planned")
                or row.get("model_choice") or "")
    tier = row.get("tier")
    attempts = int(row.get("attempts") or 0)
    tried = parse_models_tried(row.get("models_tried"))
    known = _known_agent_ids()
    out = {"agent_id": agent, "model": model, "tier": tier, "changed": False,
           "reason": "", "from_agent": agent, "from_model": model,
           "models_tried": tried, "attempts": attempts + 1}

    # ① agent 已不在可用池：换池里另一个（优先历史上成功的，其次声明序）
    if known and agent not in known:
        for cand in sorted(known - {agent}):
            out.update(agent_id=cand, model="", changed=True,
                       reason="agent_unavailable:%s" % cand)
            return out

    # ② 升档（模型或 agent），attempts+1 ⇒ 至少前进一档
    esc = escalate_target(agent, model, attempts + 1, known,
                          ccr_agents=_ccr_model_agents(), tier=tier,
                          catalog=cat, catalog_checked=checked)
    if esc.get("changed"):
        out.update(agent_id=esc.get("agent_id") or agent,
                   model=esc.get("model") if esc.get("agent_id") == agent else "",
                   tier=(tier if esc.get("agent_id") != agent else tier),
                   changed=True, reason=esc.get("reason") or "escalate")
        return out

    # ③ 模型回退：换没试过的模型（避开已知坏 provider）
    if agent in _ccr_model_agents() and checked:
        nxt = model_fallback_target(agent, tier, tried, catalog=cat,
                                    catalog_checked=checked,
                                    avoid_providers=_unhealthy_providers())
        if nxt and nxt != model:
            out.update(model=nxt, changed=True, reason="model_fallback:%s" % nxt)
            return out

    # ④ 换 agent（阶梯里排除当前那个）
    for cand in _csv_env("TASK_ESCALATE_LADDER", "claude-code,codex"):
        if cand != agent and cand in known:
            out.update(agent_id=cand, model="", changed=True, reason="agent:%s" % cand)
            return out

    out["reason"] = "no_reassign_path（可用池里没有第二个 agent，档位与模型也都无路）"
    return out


def escalate_target(agent_id: str, model_choice: Optional[str], attempts: Any,
                    known: set, ccr_agents: Optional[set] = None,
                    tier: Optional[str] = None, tiers_cfg: Optional[dict] = None,
                    catalog: Optional[set] = None,
                    catalog_checked: bool = False,
                    agent_scores: Optional[dict] = None) -> Dict[str, Any]:
    """失败重试的**升档**目标（纯函数，可单测）。

    旧行为（v0.13.174 之前）：重试＝同 agent、同模型原地再跑一遍，只是把上次的
    `verify_reason` 塞进 prompt —— 同一执行者、同一能力，失败原因若是"能力不够"
    就必然再失败一次，白烧一轮钱。这里改成 cascade：**换一档**再试。

    两条路径，按优先级：
      ① 模型升档：`TASK_ESCALATE_MODELS`（逗号分隔），第 N 次重试用第 N 项。
         只对模型域 = CCR 的 agent 生效 —— 给 codebuddy/cursor 塞 CCR 模型 ID 必报
         `unknown model`，那是把"升档"做成"必失败"。
      ② agent 升档：没有模型通道时换阶梯里的下一个（`TASK_ESCALATE_LADDER`，
         默认 `claude-code,codex`，工具环最完整的两家），且必须在**当前可用池**里。

    都不成立时**原样重跑但写明 reason**（`no_escalation_path`）——
    静默当已升档会让复盘把"同一档又输一次"读成"升档无效"。
    """
    try:
        n = int(attempts or 0)
    except (TypeError, ValueError):
        n = 0
    base = {"agent_id": agent_id, "model": model_choice, "changed": False,
            "from_agent": agent_id, "from_model": model_choice}
    if n <= 0:
        return dict(base, reason="first_attempt")

    # ⓪ 档位路径（v0.13.176）：难度决定了起点档，失败就**上一档**，而不是跳到一个
    #    和当前档无关的模型。已在最高档 ⇒ 落到 agent 阶梯。永不向下（next_tier 只向上）。
    if tier and tier not in ("explicit", "native"):
        import tiercfg as tierlib
        cfg = tiers_cfg if tiers_cfg is not None else tierlib.parse_tiers()
        nxt = tierlib.next_tier(tier, cfg)
        if nxt and agent_id in (ccr_agents if ccr_agents is not None else _ccr_model_agents()):
            m, why = tierlib.first_usable(nxt, cfg, catalog, catalog_checked)
            # 2026-11-27：升档不能档位升级但 provider 降级 —— 目标模型属于已知坏
            # provider 时等于把「升档」做成「必失败」（同 model_fallback_target）。
            if m and not _provider_ok(m, _unhealthy_providers()):
                m = None
            if m and m != (model_choice or ""):
                return dict(base, agent_id=agent_id, model=m, changed=True,
                            reason="tier:%s:%s" % (nxt, m))

    chain = _csv_env("TASK_ESCALATE_MODELS")
    if chain and agent_id in (ccr_agents if ccr_agents is not None else _ccr_model_agents()):
        m = chain[min(n - 1, len(chain) - 1)]
        if m and m != (model_choice or ""):
            return dict(base, agent_id=agent_id, model=m, changed=True,
                        reason="model:%s" % m)

    ladder = list(_csv_env("TASK_ESCALATE_LADDER", "claude-code,codex"))
    # 2026-11-30：阶梯按**实测首轮成功率**排序（agent_scores 由调用方给），
    # 写作顺序 `claude-code,codex` 只是无数据时的回退。实测依据：同档位里不同 agent
    # 成功率差一倍以上时，固定顺序等于拿运气选人。
    if agent_scores:
        try:
            import tier_perf as _perf
            ladder = _perf.order(ladder, agent_scores)
        except Exception:  # noqa: BLE001 —— 排序是增强，腐烂不得带倒升档
            pass
    for cand in ladder:
        if cand != agent_id and cand in known:
            return dict(base, agent_id=cand, model=None, changed=True,
                        reason="agent:%s" % cand)

    return dict(base, reason="no_escalation_path")


# ── 模型不可用 → 自动换模型（2026-11-21 用户裁定）─────────────────────
# 只认**显式**的模型报文：generic 失败（429/超时/空输出）不在此列 —— 误判会白烧一次
# 调用。空输出单独由 CLI 适配器判失败，交给正常升档路径。
_MODEL_FAIL_RE = re.compile(
    r"(?i)(unrecognized_model"
    r"|unknown\s+model"
    r"|model[\s_\-]*(?:not\s+found|not\s+exist|invalid|unsupported|not\s+supported)"
    r"|model[^\n]{0,120}(?:not\s+found|not\s+exist)"
    r"|(?:invalid|unsupported|unknown)[^\n]{0,24}model"
    r"|model_resolution|please\s+use\s+--model|model_not_found"
    r"|no\s+available\s+(?:channel|provider|model)"
    r"|refused\s+this\s+account'?s\s+sign-?in"
    r"|模型(?:不存在|不可用|不支持)|不支持(?:该|此)?模型|没有可用(?:的)?模型)")


def is_model_failure(*texts: Any) -> bool:
    """回包/异常里是否在说「这个模型不能用」。空值安全，纯函数可 L0 直测。

    2026-11-27 补两支实测写法（以前漏掉 ⇒ 不触发换模型，直接记终态 failed）：
      · `unrecognized_model` —— claude-code 的原话（11-27 12:46 两条任务 t1/t3）；
      · `refused this account's sign-in` —— magpie 透传的 WorkBuddy 401 原话
        （同刻 dumate/raccoon 实测 200 ⇒ 确实是这家 provider 不能用，换就活）。
    """
    for t in texts:
        if t and _MODEL_FAIL_RE.search(str(t)):
            return True
    return False


#: 「provider 限流」——429 / RATE_LIMIT / too many requests。
#: 2026-11-27 用户裁定：429 也要自动换模型再试（以前只升档换 agent，不换模型）。
#: 刻意与 `is_model_failure` 分开：那是「模型 ID 不可用」，这是「provider 太挤」；
#: 两者都导向换模型，但 429 必须**避开同一个 provider**（换同家另一个 ID 只会再撞限流）。
#: 只认明确限流写法，不把 generic 的 "upstream connect error" 算进来（避免白烧）。
_RATE_LIMIT_RE = re.compile(
    r"(?i)(\b429\b|rate[\s_\-]*limit|too\s+many\s+requests"
    r"|RATE_LIMIT|限流|请求过于频繁)")


def is_rate_limit_failure(*texts: Any) -> bool:
    """回包/异常里是否在说「provider 限流 429」⇒ 换模型且避开同一 provider。"""
    for t in texts:
        if t and _RATE_LIMIT_RE.search(str(t)):
            return True
    return False


#: 「模型本身在册，但它走的**通道**不可用」——2026-11-21 实弹：pi/omp 派 `alibaba/*`
#: 报 `No API key found for vercel-ai-gateway`，模型 ID 完全合法。这类失败换同档模型
#: 几乎必然再撞同一通道，正确动作是先回落到 agent 自己的默认模型（实测可用），
#: 再谈档位。只认凭据/通道的说法，不把 401/403 泛化成通道问题（那是账号级故障）。
_CHANNEL_FAIL_RE = re.compile(
    r"(?i)(no\s+api\s+key(\s+found)?|missing\s+api\s+key|api\s+key\s+(?:is\s+)?(?:missing|not\s+found)"
    r"|provider[^\n]{0,30}not\s+configured|no\s+available\s+(?:channel|provider))")


def is_channel_failure(*texts: Any) -> bool:
    """模型在册但通道/凭据不可用 ⇒ 应优先回落到 agent 默认模型。"""
    for t in texts:
        if t and _CHANNEL_FAIL_RE.search(str(t)):
            return True
    return False


#: 「agent 自己的模型清单里没有这个 ID」——pi: `Model "x" not found. Use --list-models`；
#: omp: `Run omp models find …`。这与网关摘牌不同：换同档另一个 CCR ID 只会再吃一次
#: not found（pi/omp 的本地清单不含 tier 表里的 alibaba/*），正确动作是立刻回默认模型。
_LOCAL_CATALOG_MISS_RE = re.compile(
    r"(?i)(use\s+--list-models|--list-models|run\s+`?omp\s+models"
    r"|omp\s+models\s+find|not\s+found[^\n]{0,80}(?:list-models|omp\s+models))")


def is_agent_catalog_miss(*texts: Any) -> bool:
    """错误在说「这个 agent 本地没有该模型」⇒ 换 ID 无用，回 agent 默认模型。"""
    for t in texts:
        if t and _LOCAL_CATALOG_MISS_RE.search(str(t)):
            return True
    return False


def prefers_agent_default(*texts: Any) -> bool:
    """换模型时应**先回 agent 默认**（通道故障 / 本地清单没有该 ID）。"""
    return is_channel_failure(*texts) or is_agent_catalog_miss(*texts)


#: `model_planned` 的哨兵：本次不带 `--model`，用 agent 自己的默认模型。
#: 不能写空串 —— 空串会被 `exec_model = model_planned or model_choice` 回落到坏模型。
AGENT_DEFAULT_MODEL = "@agent-default"


def _agent_default_model(agent_id: str) -> Optional[str]:
    """agent 的默认模型 ID（有显式 `model_fallback` 才返回）；没有 ⇒ None。

    CLI 规格里只有 pi 显式声明了 `model_fallback`，其余 agent 的默认模型在自己的配置里，
    hub 不知道 ID，用 `AGENT_DEFAULT_MODEL` 哨兵表达「别传 --model」。
    """
    try:
        from adapters.cli_agent import SPECS
        sp = SPECS.get(agent_id) or {}
        return (sp.get("model_fallback") or "").strip() or None
    except Exception:  # noqa: BLE001 — 取不到就不是「知道默认模型」
        return None


def parse_models_tried(raw: Any) -> List[str]:
    """`models_tried` 列（JSON 数组，兼容旧逗号串）→ 去重后的有序列表。"""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        seq = [str(x) for x in raw]
    else:
        try:
            v = json.loads(str(raw))
        except Exception:  # noqa: BLE001 — 旧值/脏值按逗号串读，不抛
            v = str(raw).split(",")
        seq = [str(x) for x in v] if isinstance(v, list) else [str(v)]
    out: List[str] = []
    for x in seq:
        x = x.strip()
        if x and x not in out:
            out.append(x)
    return out


def _unhealthy_providers() -> set:
    """当前被额度闸门 / 错误窗判坏的 provider（读不到 ⇒ 空集，**不挡**）。

    2026-11-27：旧实现换模型时只看「在册且没试过」，会从
    `workbuddy/deepseek-v4.1-flash`（401）换到 `workbuddy/glm-5.3-flash`（同一个
    死 provider）—— 换了个 ID、撞同一把锁。故障域是 provider，筛选条件也必须是 provider。
    """
    try:
        import magpie_client as mc
        blocked, _why = mc.blocked_providers()
        return {str(p) for p in (blocked or {})}
    except Exception:  # noqa: BLE001 —— 读不到不挡（不知道不等于坏）
        return set()


def _provider_ok(model_id: str, bad: set) -> bool:
    prov = (model_id or "").split("/", 1)[0]
    return bool(prov) and prov not in bad


def model_fallback_target(agent_id: str, tier: Optional[str], tried: Any, *,
                          catalog: Optional[set] = None,
                          catalog_checked: bool = False,
                          tiers_cfg: Optional[Dict[str, List[str]]] = None,
                          prefer_agent_default: bool = False,
                          avoid_providers: Optional[set] = None) -> Optional[str]:
    """模型不可用时，下一条**在册且没试过**的模型；None = 无可换（交给升档/失败）。

    选择顺序（每档都跳过 `tried`）：
      ① 通道/凭据故障、或 agent 本地清单没有该 ID（`prefer_agent_default=True`）⇒ **先**
         agent 默认模型：同一通道换档位
         只会再撞同一把锁（实测 pi/omp 的 alibaba 全系都走 vercel-ai-gateway）；
      ② 当前档其余模型 —— 换通道不换能力；
      ③ 更高档 —— 当前档全挂才向上；
      ④ 更低档 —— 兜底，保证「高档全挂」时仍有可跑的；
      ⑤ agent 默认模型（显式 ID 或 `AGENT_DEFAULT_MODEL` 哨兵）—— 最后的安全网。
    `tier` 为 explicit/native/未知 ⇒ 按档位顺序全表挑第一个未试的。

    只对模型域 = CCR 的 agent 生效：codebuddy/cursor 的模型是厂商自有清单，塞 CCR ID
    就是「换一个也报 unknown model」；dsh 没有 `--model` 开关。清单取不到时同样返回
    None —— 「不知道有哪些」不等于「随便挑一个」。
    """
    if agent_id not in _ccr_model_agents():
        return None
    if not catalog_checked or not catalog:
        return None
    import tiercfg as tierlib
    tiers = tiers_cfg if tiers_cfg is not None else tierlib.parse_tiers()
    tried_set = {str(x) for x in parse_models_tried(tried)}
    order_ = tierlib.order(tiers)
    t = (tier or "").strip()
    if t in order_:
        i = order_.index(t)
        seq = [t] + order_[i + 1:] + list(reversed(order_[:i]))
    else:
        seq = list(order_)

    bad_providers = _unhealthy_providers()
    # 429 场景：调用方传入「本次限流的 provider」，必须和账本里的坏 provider 合并排除 ——
    # 换同家另一个模型 ID 只是换个名字撞同一道闸（实测 dsh 连吃两次 RATE_LIMIT 429）。
    if avoid_providers:
        bad_providers = set(bad_providers) | {str(p) for p in avoid_providers if p}

    def _tier_candidates():
        for name in seq:
            for m in tiers.get(name) or []:
                if m and m not in tried_set and m in catalog and _provider_ok(m, bad_providers):
                    yield m

    default = _agent_default_model(agent_id)
    default_cand = default if (default and default not in tried_set) else None
    # 429 时 agent 默认模型如果也属于被限流 provider，同样不能回退过去。
    if default_cand and not _provider_ok(default_cand, bad_providers):
        default_cand = None
    # AGENT_DEFAULT_MODEL 哨兵不带具体 ID，无法判 provider；限流场景下不让它是唯一安全网，
    # 否则「换模型」实际可能还是同一家 —— 交给升档路径处理。
    fallback_sentinel = AGENT_DEFAULT_MODEL if AGENT_DEFAULT_MODEL not in tried_set else None
    if avoid_providers:
        fallback_sentinel = None
    if not default_cand and fallback_sentinel:
        default_cand = fallback_sentinel
    if prefer_agent_default:
        if default_cand:
            return default_cand
        for m in _tier_candidates():
            return m
        return None
    for m in _tier_candidates():
        return m
    return default_cand


def _schedule_exec_retry(run_id: str, row: dict, err: str, reason: str,
                         attempts_done: int, exec_agent: str, exec_model: Optional[str],
                         *, dur: int = 0, spent_tokens: int = 0,
                         used_model: Optional[str] = None, kind: str = "",
                         detail: Optional[dict] = None) -> bool:
    """执行者自身失败（异常/超时/429）→ 有升档路径就排一次重试，返回是否已排。

    为什么单独抽出来：`_execute_task` 里现在有**三条**执行失败出口（自称失败、
    超时、任意异常），各写一遍重试必然漂移（2026-10-29 就是只给 verifier 失败
    写了重试，执行失败三处全漏 ⇒ dsh 429 直接终态、汇总永远跑不到）。
    """
    # T2-04：自愈/模型回退的 UPDATE 依赖 `dispatch_seq`；存量库可能尚未补列。
    try:
        _runner.ensure_task_columns()
    except Exception:  # noqa: BLE001 — 补列失败不阻断判断，UPDATE 走旧行为
        pass
    # 2026-12-16（协同 v3）：重试也要花钱 —— 余量不够覆盖上次尝试就不再排重试，
    # 交给调用方落 failed 并保留预算原因（未设预算时恒允许）。
    _allow, _ = run_budget_allows(run_id, next_tokens=int(spent_tokens or 0))
    if not _allow:
        return False
    rate_limited = is_rate_limit_failure(err, reason, row.get("error"))
    model_like = (is_model_failure(err, reason, row.get("error"))
                  or prefers_agent_default(err, reason, row.get("error"))
                  or rate_limited)
    # CLI 的 `empty-output` 也按模型问题处理：pi 的注记写着「模型被摘牌 ⇒ 静默空输出」，
    # 而空正文没有别的可判据。非 CCR 域（codebuddy/cursor/dsh）没有可换的 model 通道，
    # 该判据不会触发它们。
    if (not model_like and str(err or "").startswith("empty-output")
            and exec_agent in _ccr_model_agents()):
        model_like = True
    if attempts_done >= MAX_AUTO_RETRY and not model_like:
        return False
    # ── ⓪′ 执行者自愈（2026-11-30）──────────────────────────────────
    # 执行者被摘牌 / CLI 已消失时就换人，**不占验证重试额度**，也不等 attempts 用尽。
    # 旧实现里「换 agent」只发生在 escalate_target 的阶梯分支，而阶梯只看前两项，
    # 于是坏 agent 会被反复派发到终态。`known` = 当前派发池（scanner 唯一真相）。
    known = _known_agent_ids()
    if known and exec_agent and exec_agent not in known:
        nxt_agent = pick_healthy_agent(exec_agent, known, _agent_scores())
        if nxt_agent:
            import tasks_runner as _runner
            _runner.recover_task_status(
                run_id, row["task_id"], "pending",
                why="agent_selfheal:not_in_pool", kind="auto_retry",
                sets=[("agent_id=?", (nxt_agent,)),
                      # T2-04：自愈不占 attempts，必须显式递增 dispatch_seq，
                      # 否则新派发命中上一执行者的旧回执被误判重放跳过。
                      ("dispatch_seq=COALESCE(dispatch_seq,0)+1", ()),
                      ("model_planned=NULL", ()),
                      ("model=NULL", ()),
                      ("model_sent=NULL", ()),
                      ("tier_reason=?", ("agent_selfheal:not_in_pool",)),
                      ("error=?", (("执行者不可用（%s 不在派发池），已自愈换人 %s→%s"
                                    % (err[:160], exec_agent, nxt_agent))[:500],)),
                      ("verify_reason=?", (reason[:500],)),
                      ("finished_at=NULL", ()),
                      ("updated_at=?", (_now(),))])
            db.log_profile_event("task_exec", exec_agent, "agent_selfheal", dur,
                                 trace_id=row["trace_id"],
                                 detail=dict({"task": row["task_id"],
                                              "from_agent": exec_agent,
                                              "to_agent": nxt_agent,
                                              "pool": sorted(known)}, **(detail or {})))
            return True
    cat, checked = _catalog_snapshot()
    # ── ⓪ 模型不可用 ⇒ 先换模型（2026-11-21 用户裁定）──────────────────
    # 放在 attempts/升档闸门之前：换模型不占验证失败的重试额度，也不要求「有升档路径」。
    # 反过来（先判升档）会让「模型被摘牌」被记成 out of attempts 的终态 —— 那正是
    # 2026-11-02 agnes 被摘牌后任务静默 0 产出的形态。
    if model_like:
        done = int(row.get("model_fallbacks") or 0)
        if done < MAX_MODEL_FALLBACK:
            tried = parse_models_tried(row.get("models_tried"))
            for m in (exec_model, used_model, row.get("model_sent"),
                      row.get("model"), row.get("model_planned"), row.get("model_choice")):
                m = str(m or "").strip()
                if m and m != "native" and m not in tried:
                    tried.append(m)
            # 429：从失败模型的 provider 提取出来显式排除，换到别家才有效。
            avoid = set()
            if rate_limited:
                for m in (exec_model, used_model, row.get("model_sent"), row.get("model")):
                    p = str(m or "").split("/", 1)[0] if m else ""
                    if p and p != "@agent-default":
                        avoid.add(p)
            nxt = model_fallback_target(
                exec_agent, row.get("tier"), tried,
                catalog=cat, catalog_checked=checked,
                prefer_agent_default=prefers_agent_default(err, reason, row.get("error")),
                avoid_providers=avoid)
            if nxt:
                import tasks_runner as _runner
                _runner.recover_task_status(
                    run_id, row["task_id"], "pending",
                    why="model_fallback:model_unusable", kind="auto_retry",
                    sets=[("model_planned=?", (nxt,)),
                          # T2-04：模型回退不占 attempts，显式递增 dispatch_seq 生成新 command_id。
                          ("dispatch_seq=COALESCE(dispatch_seq,0)+1", ()),
                          ("tier_reason=?", ("model_fallback:model_unusable",)),
                          ("models_tried=?", (json.dumps(tried, ensure_ascii=False),)),
                          ("model_fallbacks=COALESCE(model_fallbacks,0)+1", ()),
                          ("error=?", (("模型不可用（%s），已自动切换 %s→%s（第 %d/%d 次模型回退）"
                                        % (err[:200], exec_model or "?", nxt,
                                           done + 1, MAX_MODEL_FALLBACK))[:500],)),
                          ("verify_reason=?", (reason[:500],)),
                          ("finished_at=NULL", ()),
                          ("updated_at=?", (_now(),))])
                db.log_profile_event("task_exec", row["agent_id"], "model_fallback", dur,
                                     trace_id=row["trace_id"],
                                     detail={"task": row["task_id"],
                                             "error": err[:200],
                                             "from_model": exec_model, "to_model": nxt,
                                             "tried": tried, "attempt": done + 1})
                return True
    if attempts_done >= MAX_AUTO_RETRY:
        return False
    esc = escalate_target(exec_agent, exec_model, attempts_done + 1,
                          _known_agent_ids(), tier=row.get("tier"),
                          catalog=cat, catalog_checked=checked,
                          agent_scores=_agent_scores())
    if not esc.get("changed"):
        return False
    # ⚠ 不在这里写 agent_id / model_planned：真正的换人换模型发生在派发时的
    # `_resolve_exec_target`（它按 attempts 再算一次 escalate_target）。这里也写就等于
    # 一跳两档（2026-11-30 自我纠正）。
    import tasks_runner as _runner
    _runner.recover_task_status(
        run_id, row["task_id"], "pending", why="auto_retry:escalate", kind="auto_retry",
        sets=[("attempts=?", (attempts_done + 1,)),
              ("error=?", (("%s（自动重试 %d/%d，升档 %s→%s）"
                            % (err, attempts_done + 1, MAX_AUTO_RETRY,
                               exec_agent, esc.get("agent_id")))[:500],)),
              ("verify_reason=?", (reason[:500],)),
              ("spent_ms=?", (dur,)),
              ("spent_tokens=?", (spent_tokens,)),
              ("model=?", (used_model,)),
              ("finished_at=NULL", ()),
              ("updated_at=?", (_now(),))])
    db.log_profile_event("task_exec", row["agent_id"], "retry", dur,
                         trace_id=row["trace_id"],
                         detail=dict({"task": row["task_id"], "verify": kind,
                                      "exec_failed": True,
                                      "attempt": attempts_done + 1,
                                      "escalate_to": esc.get("agent_id"),
                                      "escalate_reason": esc.get("reason")},
                                     **(detail or {})))
    return True


def pick_healthy_agent(current: str, known: set,
                       perf: Optional[dict] = None,
                       exclude: Any = ()) -> Optional[str]:
    """执行者自愈：从**当前可用池**里挑一个最能成功的替身（纯函数）。

    判据顺序：先去掉 current 与显式排除的，再按近 N 天首轮成功率（Wilson 下界）
    降序；无实测数据时保持声明顺序。全不可换 ⇒ None（调用方不回退就不动）。
    为什么需要它：旧实现只在「升档」里换 agent，且只看阶梯前两项；执行者被摘牌/
    CLI 坏掉时，任务会在同一个坏 agent 上反复失败到 attempts 用尽。
    """
    banned = {current} | set(exclude or ())
    cands = [a for a in sorted(known or ()) if a and a not in banned]
    if not cands:
        return None
    if perf:
        try:
            import tier_perf as _perf
            cands = _perf.order(cands, perf)
        except Exception:  # noqa: BLE001
            pass
    return cands[0]


def retrieval_block(rep: Dict[str, Any], limit: int = RETRIEVAL_TRIM) -> str:
    """把一份 intake 结果压成**给执行者看的**线索块（B1，纯函数，可单测）。

    只取三类有动作价值的东西：
      · 约束：带「必须/禁止/不得…」的命中 ⇒ 开工前要知道的红线；
      · 回读：有路径的原文 ⇒ 需要细节时去读而不是凭空发挥；
      · 技能：命中时给 `hub_skill_auto(task=...)` 调用式 ⇒ 拿到说明书。

    **截断必须显式**（与 `format_upstream` 同一条纪律）：超预算时尾部写
    「已省略 N 字符」而不是默默截掉 —— 否则下游无法区分「本来就这么少」与「被砍了」。
    空结果返回空串（调用方据此**不加块**，不制造一个空标题占位）。
    """
    plan = rep.get("plan") or {}
    lines: List[str] = []
    for c in (plan.get("constraints") or [])[:3]:
        lines.append("- 约束（%s）：%s" % (c.get("src") or "?", str(c.get("text") or "")[:160]))
    for x in (plan.get("must_read") or [])[:2]:
        lines.append("- 回读：%s —— %s" % (x.get("path") or "?", str(x.get("why") or "")[:100]))
    sk = rep.get("skill") or {}
    if sk.get("ok"):
        lines.append("- 技能：%s ⇒ 需要步骤时调 hub_skill_auto(task=\"…\")" % (sk.get("name"),))
    if not lines:
        return ""
    head = ("—— 检索线索（hub intake·%s 路·判定 %s；**只是线索不是结论**）——\n"
            % (plan.get("coverage") or "?", plan.get("verdict") or "?"))
    body = head + "\n".join(lines)
    if len(body) <= limit:
        return body
    keep = max(0, limit - len(head))
    return body[:len(head) + keep] + "\n……（检索线索已省略 %d 字符）……" % (len(body) - len(head) - keep)


def skill_inject_block(got: Dict[str, Any], limit: int = 0) -> str:
    """把 acquire 结果压成**注入给执行者**的技能块（纯函数，L0 可直测）。

    只在真的拿到正文时出块：`ok=true` 但正文为空（`with_body=false` 场景）
    说明「找到技能但没取内容」——那种情况给一行指引比给个空标题有用。
    截断**显式**：尾部写省略了多少字符，否则下游分不清「说明书就这么短」与「被砍了」。
    """
    limit = limit or TASK_SKILL_MAX_CHARS
    if not isinstance(got, dict) or not got.get("ok"):
        return ""
    name = got.get("name") or "?"
    route = got.get("route") or "?"
    src = got.get("source") or "local"
    body = str(got.get("content") or "")
    head = ("—— 技能说明书（%s · 来源 %s；**按它做，别自己重发明**）——\n" % (name, src))
    if not body:
        return head + "- 已定位技能 `%s`（route=%s），正文未取回：需要细节时调 `hub_skill_invoke(name=\"%s\")`。\n" % (name, route, name)
    keep = max(0, limit - len(head))
    if len(body) > keep:
        tail = "\n……（技能正文已省略 %d 字符；需要全文调 hub_skill_invoke(name=\"%s\")）……" % (len(body) - keep, name)
        body = body[:keep] + tail
    return head + body + "\n"


async def _skill_inject_for(goal: str, prompt: str, agent_id: str) -> tuple:
    """派发前取一次技能说明书，返回 `(块文本, 落库用的 dict)`。**任何失败都不阻塞**。

    调 `skill_store.acquire`（与 `/api/skill/auto` 同一条链路，不另立门槛 ——
    两套门槛必然漂移，漂移形态是「同一任务两个入口选到不同技能」）。
    """
    import skill_store as store_mod        # 局部导入：skill_store 依赖 skill，顶层会成环
    t0 = asyncio.get_event_loop().time()
    meta: Dict[str, Any] = {"enabled": TASK_SKILL_INJECT, "ok": False}
    try:
        got = await asyncio.wait_for(
            store_mod.acquire((goal + " :: " + prompt)[:1500], caller="task:%s" % (agent_id or "?"),
                              task=(goal or "")[:500], allow_install=True, local_only=False),
            timeout=TASK_SKILL_TIMEOUT_S)
    except asyncio.TimeoutError:
        meta["error"] = "超时 %.0fs" % TASK_SKILL_TIMEOUT_S
        meta["ms"] = int((asyncio.get_event_loop().time() - t0) * 1000)
        return ("", meta)
    except Exception as e:  # noqa: BLE001 —— 技能链路坏了不许带倒子任务
        meta["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
        meta["ms"] = int((asyncio.get_event_loop().time() - t0) * 1000)
        return ("", meta)
    meta.update({"ok": bool(got.get("ok")), "source": got.get("source"),
                 "name": got.get("name"), "route": got.get("route"),
                 "norm": (got.get("local") or {}).get("norm"),
                 "installed": bool((got.get("store") or {}).get("installed")),
                 "reason": (got.get("store") or {}).get("reason") or got.get("reason"),
                 "ms": int((asyncio.get_event_loop().time() - t0) * 1000)})
    return (skill_inject_block(got), meta)


async def _retrieval_for(goal: str, prompt: str, agent_id: str) -> tuple:
    """跑一次接单前置检索，返回 `(块文本, 落库用的 dict)`。**任何失败都不阻塞子任务**。

    为什么要串这一层（B1 的全部理由）：本轮实测发现「自动拆解→检索→验证」三段
    各自存在但**从未串联**（`grep -E 'skill|relevant|intake|memory|kb' src/tasks.py` = 0 命中），
    生产 `tasks` 表也只有 1 个 run（2026-09-06）。拆出来的子任务直接进 LLM，
    拿不到任何记忆/文档/技能线索 ⇒ 同一个任务，人在对话里做会先查旧账，
    流水线做则凭空重写一遍。

    ⚠ 边界：`deep=False` + `escalate="off"` —— 派发阶段**不准联网、不准查 GitHub**
    （那是 20~90s 且吃额度），只走本地三路；且整段有 `RETRIEVAL_TIMEOUT_S` 超时，
    超时/异常一律降级为空块，**在返回里写明原因**（不许静默当作「没有线索」）。
    """
    import intake as intake_mod          # 局部导入：intake 依赖 skill_store/refscout，
                                        # 顶层导入会把启动依赖面拉爆（且可能成环）
    t0 = asyncio.get_event_loop().time()
    try:
        rep = await asyncio.wait_for(
            intake_mod.run(intake_mod.IntakeIn(
                task=(goal + " :: " + prompt)[:2000], caller="task:%s" % (agent_id or "?"),
                deep=False, auto_deep=False, escalate="off")),
            timeout=RETRIEVAL_TIMEOUT_S)
    except asyncio.TimeoutError:
        return "", {"ok": False, "error": "检索超时 %.1fs" % RETRIEVAL_TIMEOUT_S}
    except Exception as e:  # noqa: BLE001 — 检索是增强，不许带倒任务
        return "", {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    plan = rep.get("plan") or {}
    meta = {
        "ok": True,
        "verdict": plan.get("verdict"),
        "coverage": plan.get("coverage"),
        "strong": plan.get("strong"),
        "skill_strong": plan.get("skill_strong"),
        "skill": (rep.get("skill") or {}).get("name"),
        "constraints": len(plan.get("constraints") or []),
        "must_read": [x.get("path") for x in (plan.get("must_read") or [])][:4],
        "ms": int((asyncio.get_event_loop().time() - t0) * 1000),
    }
    return retrieval_block(rep), meta
