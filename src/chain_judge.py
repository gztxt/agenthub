# -*- coding: utf-8 -*-
"""主链判定：把本地模型放到「有处置后果、但判错不致命」的两个位置（2026-10-23）。

## 为什么不用技能里的 `choice` 原语

`jev-decision` 的 choice 让模型输出「各选项概率」。实测（`qwen2.5:1.5b`）：

| 输入 | criteria 顺序 | 选中 |
|---|---|---|
| 与任务完全无关的天气文本 | `completed` 在首位 | **completed**（conf 1.0） |
| 同一段文本 | `off_topic` 在首位 | **off_topic**（conf 0.5） |

⇒ 它**总是选第一个**，与内容无关（位置偏置）。这种信号拿去做任何裁决都是假的：
接进主链就是「永远不拦」，等于没接。同理 `noul` 恒 1.0、YES/NO 恒「否」。

## 换成它真能干的两件事

模型的强项是**逐字复述**，不是判断。所以两处落点都改成「让它产出可机械核对的东西」：

1. `classify_output`：要求它**从产物里逐字摘一句能证明任务完成的原文**，无关则输出 `NONE`。
   - 摘到的句子**必须在产物里原样存在**（幻觉守卫），否则按「没判成」处理；
   - 结果只区分 `completed` / `off_topic` —— 刚好是 `tasks.py` 唯一需要的区分
     （只有 `off_topic` 会触发人工复核）。
   - 实测：无关文本→`NONE`；只写函数没写调用示例→摘到函数定义；完整产物→摘到函数+调用。1.5~3.7s。
2. `pick_candidate`：把候选列成编号清单，要求它先写编号再写理由。
   - 实测**不受位置影响**：同一组候选正序/倒序各问一次，两次都指向同一条（1.6~1.8s）。
   - 运行时**两序各问一次并要求一致**；不一致（=偏置回来了）就当没判成，不改序。
     这是自证：不靠「相信模型」，靠「两次独立提问能不能对齐」。

## 后端（2026-10-23 晚变更）

本机 Ollama 已删除，`_gen` 改为跟随 `local_judge.BACKEND`：默认 **remote**
（2026-10-29 起为 `agnes/agnes-2.5-flash`，此前是 `deepseek/deepseek-flash`）。
上面那张 1.5b 的表是**换后端之前**的实测，保留作
「为什么不用 choice 原语」的依据；换成 flash 后位置偏置**没有重测**，所以
`pick_candidate` 仍然跑「正序/倒序各一次、一致才采信」，不靠模型自觉。
`CHAIN_JUDGE` 默认仍为 0；shadow 档（2026-11-12）＝ 判定照跑攒质量对照、处置零影响。

## 纪律

1. **永不抛**：调用点在主链上，`tasks.py` 外层 `except` 会把任何异常记成 `failed`。
2. **输入硬截断**：任务 400 字、产物 1500 字、候选 4 条 × 描述 120 字（ctx 4096）。
3. **统计不另建**：成功/失败都写回 `local_judge`（计数、连续失败告警、`/api/vitals` 可见）。
4. **可关可回滚**：`CHAIN_JUDGE=0`（off）/ `shadow`（只算不落地）/ `1`（enforce）。
5. **单飞**：Ollama 串行，进程内信号量 + `CHAIN_JUDGE_QUEUE_WAIT`，等不到就不判。
"""
import json
import os
import re
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional

import local_judge
import remote_judge

#: 主链判定模式三档（2026-11-12 增 shadow，借 TokenEconomizer 的影子设计：
#: 决策照算、证据照记、处置零影响——与 `mcpgw` ACL 的 `effect=shadow` 同一纪律）：
#:   off（默认）＝ 旧 `CHAIN_JUDGE=0` 行为，不判（这条链没做过质量对照，只作预备）；
#:   shadow     ＝ 判定照跑、judge_json/profile_events 照记，但 off_topic 不拦、
#:                pick_candidate 不改序——先攒质量对照数据，再决定是否 enforce；
#:   enforce    ＝ 旧行为（`CHAIN_JUDGE=1`）：off_topic 转人工复核。
#: 2026-10-28 核实：本注释块此前写「默认开——否则又回到『接了但从不调用』的休眠态」，
#: 与代码方向相反。注释说开、代码是关，恰恰把那个休眠态掩盖了：线上
#: `local_judge.status().calls=0`、`data/agents.db` 的 `tasks.judge_json` 全为 NULL。
#: 要启用须显式 `CHAIN_JUDGE=shadow|1` 并重启 hub；enforce 前先读判例 250 §4（四个
#: 落点里模型零决策权，质量不是瓶颈）——shadow 档正是补那条质量对照的安全路径。
# 2026-12-17（B5 文档对齐）：代码默认仍是 off（`CHAIN_JUDGE=0`），但**生产部署不是默认值**：
# `deploy/agenthub.service` 与生产 user unit 都显式 `Environment=CHAIN_JUDGE=1`（enforce）。
# 所以排查时以 `/health` 的 `judge.mode` 为准，不要据“默认 0”推断生产没在判。
# 要回到影子档（只算不拦）必须显式改 unit 为 shadow 并重启。
_RAW_MODE = os.getenv("CHAIN_JUDGE", "0").strip().lower()
MODE = ("shadow" if _RAW_MODE == "shadow"
        else ("off" if _RAW_MODE in ("0", "false", "off", "no") else "enforce"))
#: 判定链是否**跑**（shadow 也跑——「跑不跑」与「影不影响处置」是两件事）。
ENABLED = MODE != "off"
#: 影子档：跑了但对处置零影响（`accept_decision` 与 refscout 改序都看它）。
SHADOW = MODE == "shadow"
#: 单次超时。实测 1.5~3.7s，45s 只是兜底（Ollama 冷加载 / 别的活占着）。
TIMEOUT_S = float(os.getenv("CHAIN_JUDGE_TIMEOUT", "45"))
#: 产物短于此长度不值得判（「完成」两个字复述不出证据）。
MIN_OUTPUT_CHARS = int(os.getenv("CHAIN_JUDGE_MIN_CHARS", "40"))
OUTPUT_CHARS = int(os.getenv("CHAIN_JUDGE_OUTPUT_CHARS", "1500"))
TASK_CHARS = 400
MAX_CANDIDATES = 4
#: 排队等待上限（秒）。等不到就别等——这一次不判比把任务拖 100s 好。
QUEUE_WAIT_S = float(os.getenv("CHAIN_JUDGE_QUEUE_WAIT", "5"))
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")

#: 判官模型（2026-11-30 换大）。旧默认 `qwen2.5:1.5b` 是**本机 Ollama 已删除**时代
#: 留下的死值：remote 后端下它只是**标签**（实际跑 `remote_judge.MODEL`），
#: 所以线上 judge_json 写着 1.5b、真判官却另有其人 —— 标签与实体分叉是这轮的根因之一。
#: 现在标签与实体统一从 `remote_judge.MODEL` 派生，可被本变量显式覆盖。
MODEL = os.getenv("CHAIN_JUDGE_MODEL", "").strip() or remote_judge.MODEL

#: 判官**自愈升级链**（2026-11-30）：只在一个方向上多花钱 —— 判官说 `off_topic`
#: （=拦人）时，换更强模型重判；任一档摘到证据即按 `completed` 处置。
#: 反向（`completed`）不升级：那本来就是旧行为，多问一次只白烧钱。
#: 实测依据（2026-11-30，t7/t8 真实产物）：默认判官 2/2 判 `off_topic` 且 evidence=null；
#: `workbuddy/deepseek-v4-pro` 2/2 摘到证据 ⇒ 单靠一个模型不可靠是常态。
ESCALATE_MODELS = [m.strip() for m in os.getenv(
    "CHAIN_JUDGE_ESCALATE", "dumate/qwen3.8-max,workbuddy/glm-5.4").split(",")
    if m.strip()]
#: 最多升几档（含首个升级模型）。判官必须**放弃得快**：拦不下就放行，不把任务拖死。
ESCALATE_MAX = int(os.getenv("CHAIN_JUDGE_ESCALATE_MAX", "2"))

_SEM = threading.BoundedSemaphore(1)


def enabled() -> bool:
    return ENABLED


def _norm(s: str) -> str:
    """比对用归一化：折叠所有空白（模型复述时常把换行改成空格）。"""
    return re.sub(r"\s+", "", s or "")


def _fail(why: str, ms: int = 0, skipped: bool = False) -> Dict[str, Any]:
    return {"ok": False, "skipped": skipped, "why": why, "ms": ms,
            "model": None, "evidence": None}


def _gen(prompt: str, timeout_s: Optional[float] = None,
         model: Optional[str] = None) -> str:
    """一次文本生成。后端跟随 `local_judge.BACKEND`（默认 remote=网关模型）。

    `model` 缺省用本模块 `MODEL`；判官升级链传更强模型重判同一提示词。
    异常交给 `_call` 统一处理（主链上必须自包）。Ollama 分支保留但已无服务可用：
    走它必然抛 URLError ⇒ `_fail` ⇒ 调用方按「没判成」走旧行为。
    """
    if local_judge.BACKEND == "remote":
        txt, _usage = remote_judge.generate(
            prompt, timeout_s or TIMEOUT_S,
            max_tokens=int(os.getenv("CHAIN_JUDGE_MAX_TOKENS", "1200")),
            model=model or MODEL)
        return txt
    body = json.dumps({
        "model": model or MODEL, "stream": False, "prompt": prompt,
        "options": {"temperature": 0.1, "num_ctx": 4096},
    }).encode("utf-8")
    req = urllib.request.Request(OLLAMA_URL + "/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_s or TIMEOUT_S) as resp:
        d = json.loads(resp.read().decode("utf-8"))
    return str(d.get("response") or "").strip()


def _call(fn, *a, **kw):
    """统一入口：信号量 + 失败写回 local_judge（成功由各分支自己记，便于带 model）。"""
    if not _SEM.acquire(timeout=QUEUE_WAIT_S):
        return _fail("判定队列忙（另一路在跑），本次不判", skipped=True)
    try:
        return fn(*a, **kw)
    except Exception as e:  # noqa: BLE001 —— 主链上任何异常都不许外溢
        why = "%s: %s" % (type(e).__name__, str(e)[:120])
        local_judge.record(False, 0, why, kind="chain")
        return _fail(why)
    finally:
        _SEM.release()


def classify_output(task: str, output: str,
                    timeout_s: Optional[float] = None,
                    use_cache: bool = True) -> Dict[str, Any]:
    """执行产物：`off_topic` 或 `completed`（附逐字证据）。

    返回 `{ok,label,evidence,ms,model,why,skipped}`。`ok=False` ⇒ 调用方按接入前行为走。
    `use_cache` 仅为签名兼容：本实现单次 1.5~3.7s，不落缓存（见模块头）。
    """
    if not ENABLED:
        return _fail("CHAIN_JUDGE=0（主链判定已关闭）", skipped=True)
    task = (task or "").strip()[:TASK_CHARS]
    body = (output or "").strip()
    if not task:
        return _fail("任务描述为空，无法判", skipped=True)
    if len(body) < MIN_OUTPUT_CHARS:
        return _fail("产物仅 %d 字（<%d），不足以判定" % (len(body), MIN_OUTPUT_CHARS),
                     skipped=True)
    prompt = ("任务：%s\n\n执行产物：\n%s\n\n"
              "请只从产物里摘录一句能直接证明任务已完成的原文（必须逐字摘录，不许改写）。"
              "如果产物与任务无关、或没有完成，只输出 NONE。"
              % (task, body[:OUTPUT_CHARS]))
    return _classify_escalating(prompt, body, timeout_s)


def _classify_escalating(prompt: str, body: str,
                         timeout_s: Optional[float]) -> Dict[str, Any]:
    """判官自愈：先主模型判；仅当它说 `off_topic`（拦人）时换更强模型重判。

    判据（不是拍的）：2026-11-30 实测同一对（任务/产物）在四个模型上结论不一致，
    默认判官对 t7/t8 两个**实际完成**的任务都给了 `NONE`；`deepseek-v4-pro` 则摘到了证据。
    模型间分歧是常态 ⇒ 单模型把任务判死不可接受。升级方向刻意单向：
    `completed` 不重判（那是旧行为，重判只白烧钱）；只有「要拦人」才需要第二意见。
    """
    first = _call(_classify_once, prompt, body, timeout_s, None)
    if first.get("label") != "off_topic" or not first.get("ok"):
        return first
    tried = [first.get("model") or MODEL]
    for m in ESCALATE_MODELS[:max(0, ESCALATE_MAX)]:
        if m in tried:
            continue
        r = _call(_classify_once, prompt, body, timeout_s, m)
        tried.append(m)
        if r.get("label") == "completed" and r.get("ok"):
            r["escalated_from"] = first.get("model") or MODEL
            r["models_tried"] = tried
            return r
    first["models_tried"] = tried
    first["escalated"] = len(tried) > 1
    return first


def _classify_once(prompt: str, body: str, timeout_s: Optional[float],
                   model: Optional[str] = None) -> Dict[str, Any]:
    t0 = time.monotonic()
    txt = _gen(prompt, timeout_s, model)
    ms = int((time.monotonic() - t0) * 1000)
    used = model or MODEL
    if not txt or txt.strip().upper().startswith("NONE"):
        local_judge.record(True, ms, kind="chain")
        # 2026-12-17（B5）：`off_topic` 以前与「模型没摘到证据」混为一谈且 why 为空，
        # 复盘时无法区分「产物真无关」与「判官只会回 NONE」。现在显式落原因。
        return {"ok": True, "label": "off_topic", "evidence": None,
                "ms": ms, "model": used, "evidence_chars": 0,
                "why": "模型未从产物中摘到可核对原文（输出 NONE）", "skipped": False}
    ev = txt.strip().strip("`\"'“”‘’")
    if _norm(ev) and _norm(ev) in _norm(body):
        local_judge.record(True, ms, kind="chain")
        return {"ok": True, "label": "completed", "evidence": ev[:300],
                "ms": ms, "model": used, "evidence_chars": len(ev),
                "why": "", "skipped": False}
    # 摘出来的句子产物里没有 ⇒ 幻觉，不能据此判定（也不许当成 off_topic 去拦人）
    local_judge.record(False, ms, "evidence_not_in_output", kind="chain")
    return _fail("摘录不在产物里（疑似幻觉），本次不判", ms=ms)


def pick_candidate(query: str, candidates: List[Dict[str, str]],
                   timeout_s: Optional[float] = None,
                   use_cache: bool = True) -> Dict[str, Any]:
    """在同层候选里选一条：正序 / 倒序各问一次，**两次一致才算数**。

    返回 `{ok,picked,index,agreed,ms,model,why}`；`index` 是 `candidates` 里的下标。
    """
    if not ENABLED:
        return _fail("CHAIN_JUDGE=0（主链判定已关闭）", skipped=True)
    q = (query or "").strip()[:TASK_CHARS]
    cands = [c for c in (candidates or [])[:MAX_CANDIDATES] if (c.get("name") or "").strip()]
    if not q:
        return _fail("查询为空，无法判", skipped=True)
    if len(cands) < 3:
        return _fail("候选仅 %d 条（<3），不值得花一次推理" % len(cands), skipped=True)
    return _call(_pick_once, q, cands, timeout_s)


def _pick_once(q: str, cands: List[Dict[str, str]],
               timeout_s: Optional[float]) -> Dict[str, Any]:
    t0 = time.monotonic()
    first = _ask_pick(q, cands, timeout_s)
    rev = list(reversed(cands))
    second = _ask_pick(q, rev, timeout_s)
    ms = int((time.monotonic() - t0) * 1000)
    a = cands[first]["name"] if first is not None else None
    b = rev[second]["name"] if second is not None else None
    if a and a == b:
        local_judge.record(True, ms, kind="chain")
        return {"ok": True, "picked": a, "index": first, "agreed": True,
                "ms": ms, "model": MODEL, "why": "", "skipped": False}
    local_judge.record(False, ms, "pick_disagree", kind="chain")
    return _fail("两次顺序选择不一致（位置偏置），本次不判", ms=ms)


def _ask_pick(q: str, cands: List[Dict[str, str]],
              timeout_s: Optional[float]) -> Optional[int]:
    lines = "\n".join("%d. %s —— %s" % (i + 1, c["name"], str(c.get("desc") or "")[:120])
                      for i, c in enumerate(cands))
    prompt = ("任务：%s\n\n候选参考资料：\n%s\n\n哪个候选最适合作为该任务的参考？"
              "先单独一行写编号（只要数字），再写一句理由。" % (q, lines))
    txt = _gen(prompt, timeout_s)
    m = re.search(r"([1-9]\d?)", txt or "")
    if not m:
        return None
    i = int(m.group(1)) - 1
    return i if 0 <= i < len(cands) else None


def accept_decision(auto_accept: bool, judge: Dict[str, Any],
                    shadow: Optional[bool] = None) -> Dict[str, Any]:
    """把「自动接受开关 + 判定结果」折成处置。**纯函数**，便于 L0 钉死方向。

    返回 `{accept, status, review, reason}`：
    - `accept=True`  ⇒ 走原 `success` 分支（AUTO_ACCEPT 且未判成 off_topic）；
    - `accept=False` ⇒ 走 `submitted`（AUTO_ACCEPT 关，或判定说答非所问）；
    - `review=True`  ⇒ 其中「判定拦下」的那一种，`reason` 必须落库，否则复核的人
      会把「模型认为答非所问」误读成「verifier 失败」。

    影子档（2026-11-12，`shadow=True`）：判定照算但**对处置零影响**——off_topic
    不拦（与「未判成 off_topic」同一处置、不制造人工复核），另附 `would_block`
    供调用方留证（`profile_events` 的 `chain_judge_shadow`）；enforce 档照旧拦。
    灰度是**选择进入**的：`shadow=None` 取模块档位（`CHAIN_JUDGE` 环境值）。
    """
    if shadow is None:
        shadow = SHADOW
    off = bool(judge.get("ok") and judge.get("label") == "off_topic")
    if shadow:
        if auto_accept:
            return {"accept": True, "status": "success", "review": False, "reason": None,
                    "shadow": True, "would_block": off}
        return {"accept": False, "status": "submitted", "review": False, "reason": None,
                "shadow": True, "would_block": off}
    if auto_accept and not off:
        return {"accept": True, "status": "success", "review": False, "reason": None}
    if not off:
        return {"accept": False, "status": "submitted", "review": False, "reason": None}
    return {"accept": False, "status": "submitted", "review": True,
            "reason": ("judge off_topic（%s）：产物与任务要求无关或未摘到可核对证据，"
                       "待人工复核——verifier 结构判据已通过"
                       % (str(judge.get("why") or "未给出原因")[:120]))}


def promote_within_bucket(rows: List[Dict[str, Any]], index: int) -> bool:
    """把 `rows[index]` 提到**它所在桶的首位**。返回是否真的移动过。

    「桶」= `rows[i]["bucket"]`。没有 bucket 字段时整列视为一桶。
    越界 / 已在首位 ⇒ 不动并返回 False（调用方据此知道「判定选了但次序没变」）。
    """
    if index < 0 or index >= len(rows):
        return False
    bucket = rows[index].get("bucket")
    head = next((k for k, r in enumerate(rows) if r.get("bucket") == bucket), index)
    if head == index:
        return False
    rows.insert(head, rows.pop(index))
    return True
