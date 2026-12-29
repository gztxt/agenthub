"""派发准备：chat 签名适配、prompt 拼装、执行目标决议、检索注入、调度决策。

拆分阶段5 自 tasks_runner.py 逐字搬运（只搬运不改行为）。
_artifact_cwd 已于阶段4 随结算簇迁 tasks_settle，本簇不依赖它。
patch 点：_resolve_exec_target 等须 patch 本模块，门面赋值不传导；
db 绑定同理（patch tasks_dispatch.db）。配额/状态/快照走
tasks_gate/tasks_state/tasks_snapshot 模块属性（_gate.X 等）。
logger 暂保 "tasks_runner"（日志检索口径，改名另行批准）。
"""
import inspect
import json
import logging
import os
from typing import Any, Dict, Optional, Tuple

import db
import task_scheduler

import tasks_gate as _gate
import tasks_snapshot as _snap
import tasks_state as _state
import tasks_tiers as _tiers

log = logging.getLogger("tasks_runner")


def _chat_arity(fn) -> int:
    """chat_fn 能接几个**位置参数**（≥4 才能收 model）。取不到签名就当 3（保守）。

    为什么要探测而不是直接传：`set_context` 的接线方不止一处（main.py 的对话通道、
    cron、L0 用例），有的只写 3 参 lambda。直接多传一个参数会 TypeError，
    而「重试一次」的写法会在已花钱之后才炸 ⇒ 只能事前问签名。
    """
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return 3
    n = 0
    for p in params:
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            n += 1
        elif p.kind == p.VAR_POSITIONAL:
            return 99
    return n


def _accepts_kwarg(fn, name: str) -> bool:
    """callable 收不收这个关键字参数（显式声明或 `**kwargs` 都算）。

    与 `_chat_arity` 同一套理由：`set_context` 的接线方不止一处，有的只写
    3 参 lambda。多传一个它不认识的 kwarg 会 TypeError，而那时钱已经花掉了。
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == p.VAR_KEYWORD for p in params.values())


def _third_param_name(fn) -> str:
    """第 3 个位置参数名（chat_fn 的第三位在历史上被当作 session/trace 混用）。"""
    try:
        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return ""
    return params[2].name if len(params) >= 3 else ""


async def _call_chat(chat_fn, agent_id: str, prompt: str, tag: str,
                     model: Optional[str], tier=None, trace_id: Optional[str] = None,
                     exec_timeout_s: Optional[float] = None):
    """按 chat_fn 的实际签名决定要不要把选型模型/派发标签传下去。

    传不下去时**不报错**（拆解意图不等于执行契约），但这条事实是可查的：
    `model_choice` 有值而 `model`（实发回包）是另一个值，就是「选了没生效」的证据。

    超时（2026-10-29）：adapter 一侧必须**晚于**外层 `asyncio.wait_for` 超时，
    否则 TASK_TIMEOUT_S 这道闸永不触发 —— 症状是所有长任务都被记成「执行者失败」，
    归因错一层（真实原因是客户端 120s 先断）。

    `tag`（2026-11-21）：CLI 适配器把子进程登记到 `live_processes()` 时用它做键，
    心跳判死（CPU ticks 无增长）靠 `"task-<run>-<task>"` 找回 pid。不传 ⇒ 登记表里
    tag 恒空 ⇒ 心跳永远采不到 pid，600s 满超时升级形同虚设（实测 11-03 仍复现）。
    """
    kw: Dict[str, Any] = {}
    if _accepts_kwarg(chat_fn, "timeout_s"):
        # 2026-11-03 缺陷1：adapter 侧超时按档位走（tier 未知 ⇒ 回落 TASK_TIMEOUT_S）。
        # 2026-11-30 缺陷5（本轮）：**必须用本次派发的真实墙钟** `_tout`（无预算时
        # = TASK_HARD_TIMEOUT_S=1800），而不是档位超时（t3=900）。旧写法让 adapter
        # 的 900+30 先杀，外层 1800 永远不触发 ⇒ v0.13.226 的「墙钟兜底」是死代码。
        # 余量 60s：adapter 必须晚于外层 `wait_for`，这样归因落在「超时熔断 Ns」而不是
        # 「adapter 超时」——后者会被误读成执行者的错。
        base = exec_timeout_s if (exec_timeout_s or 0) > 0 else _gate._timeout_s_for(tier)
        margin = 60 if exec_timeout_s else 30
        kw["timeout_s"] = base + margin
    third = _third_param_name(chat_fn)
    # 第三方 chat_fn 的第三位有的叫 session_id、有的叫 trace_id：按名字给值，
    # 否则「tag 占位 + trace_id 关键字」会在 `trace_id` 形参上撞成 TypeError。
    third_val = trace_id if (third == "trace_id" and trace_id is not None) else tag
    if _accepts_kwarg(chat_fn, "tag") and third != "tag":
        kw["tag"] = tag
    if trace_id is not None and third != "trace_id" and _accepts_kwarg(chat_fn, "trace_id"):
        kw["trace_id"] = trace_id
    if model and _chat_arity(chat_fn) >= 4:
        return await chat_fn(agent_id, prompt, third_val, model, **kw)
    return await chat_fn(agent_id, prompt, third_val, **kw)


async def _prepare_prompt(run_id: str, row: dict) -> str:
    """拼装执行 prompt：上游产物注入 + 上一次验证失败的提示。

    2026-10-31 从 `_run_task`（277 行）拆出，纯拼装、不写库，便于单测。
    """
    # 2026-12-17（协同 A3）：调度把 `submitted` 当已交付（DEP_OK_STATUSES），但这里
    # 只取 `success` ⇒ 判官拦成待复核的上游会被下游**空手**消费（实测 t7/t8 产物 23KB，
    # 下游却拿不到）。两端口径必须一致；待复核的内容必须带显式标记，不能让下游
    # 误以为是已被接受的结论。
    # `SELECT *` 而不是点名列：L0 夹具/老库不一定有 deliverable 等扩展列，
    # 点名会在缺列时直接抛（实测 test_task_restart_recovery 两条用例）。
    ups = db.query("SELECT * FROM tasks WHERE run_id=?"
                   " AND status IN ('success','submitted')", (run_id,))
    # 2026-12-17（协同 A3）：调度把 `submitted` 当已交付（DEP_OK_STATUSES），但这里
    # 只取 `success` ⇒ 判官拦成待复核的上游会被下游**空手**消费（实测 t7/t8 产物 23KB，
    # 下游却拿不到）。两端口径必须一致；待复核的内容必须带显式标记，不能让下游
    # 误以为是已被接受的结论。
    upstream = {u["task_id"]: u for u in ups}
    prompt = row.get("action") or row["prompt"]
    dep_outputs = []
    for d in json.loads(row["deps"] or "[]"):
        u = upstream.get(d)
        if not u:
            continue
        block = _tiers.format_upstream(d, u.get("output") or "")
        if str(u.get("status") or "") == "submitted":
            why = str(u.get("verify_reason") or "待复核").strip()[:160]
            block = ("⚠ 上游 %s 尚未被接受（%s），以下内容仅供参考、不得当作已验收结论：\n"
                     % (d, why)) + block
        # 文件式交接（Anthropic 实践）：文本会被 6000 字总预算截断，完整产物路径
        # 必须单独给出，下游才能回去读原文。
        if str(u.get("deliverable") or "").strip():
            block += "\n（上游产物文件：%s）" % u["deliverable"]
        dep_outputs.append(block)
    if dep_outputs:
        # 2026-12-16（协同 v3）：多个上游按**总预算**压缩（默认 6000 字符），
        # 超预算保留头尾并带显式省略标记，避免汇总/下游重复吞下全部上游全文。
        prompt = (f"总目标：{row['goal']}\n\n你的子任务：{prompt}\n\n"
                  + _tiers.compact_handoff_blocks(dep_outputs))
    elif row.get("goal"):
        prompt = f"总目标：{row['goal']}\n\n你的子任务：{prompt}"

    # ── 2026-11-29：计划契约 + 共享 brief ──────────────────────────────
    # 12 个子任务各自带 4000 字上游产物 = 同一段上下文重复计费十几次。
    # 改成：落一份 run brief，任务只带路径 + 自己那一段。
    try:
        from adapters.cli_agent import DEFAULT_CWD
        root = DEFAULT_CWD
    except Exception:  # noqa: BLE001
        root = ""
    if root:
        brief_path = os.path.join(root, "work", "collab", str(row.get("run_id") or ""),
                                  "brief.md")
        if os.path.isfile(brief_path):
            prompt = ("共享 run brief：%s（开工前先读；它含目标、任务表与纪律）\n\n"
                      % brief_path) + prompt
    accept = row.get("accept_json") or ""
    if accept:
        try:
            accept = json.loads(accept)
        except (TypeError, ValueError):
            pass
    if accept:
        prompt += "\n\n验收条件（必须给出可核证据）：%s" % (
            json.dumps(accept, ensure_ascii=False) if not isinstance(accept, str) else accept)
    if row.get("deliverable"):
        prompt += "\n\n产物路径：%s" % row["deliverable"]
    # 2026-12-17（B2）：输入/产物分开告知，避免执行者把只读输入当产物去“修改”。
    try:
        _reads = json.loads(row.get("reads") or "[]")
    except (TypeError, ValueError):
        _reads = []
    try:
        _writes = json.loads(row.get("writes") or "[]")
    except (TypeError, ValueError):
        _writes = []
    if _reads:
        prompt += "\n\n必须先读（输入，不要修改）：%s" % ", ".join(str(x) for x in _reads)
    if _writes:
        prompt += "\n\n本任务产物（需创建/修改）：%s" % ", ".join(str(x) for x in _writes)
    if row.get("rollback"):
        prompt += "\n失败回退：%s" % row["rollback"]
    if row.get("checkpoint"):
        prompt += "\n进度检查点：%s" % row["checkpoint"]
    prompt += ("\n\n完成时回报：产物路径 + 验收证据（命令输出/引用来源/文件清单）；"
               "只回“完成”或“已处理”不算完成。")

    # ── B3：上一次验证失败的提示（自动重试时带上，否则重跑就是原样再赌一次）──
    attempts_done = int(row.get("attempts") or 0)
    if attempts_done:
        prompt = ("—— 上一次验证未通过（自动重试 %d/%d）：%s ——\n\n"
                  % (attempts_done, _tiers.MAX_AUTO_RETRY,
                     str(row.get("verify_reason") or "")[:300])) + prompt

    # ── 重启恢复注记：放最前（它定的是「先核对现场再动手」的总纪律，优先于其余上下文）──
    note = str(row.get("recovery_note") or "").strip()
    if note:
        prompt = "—— 上一次执行被服务重启中断 ——\n%s\n\n" % note + prompt
    return prompt


def _resolve_exec_target(run_id: str, row: dict, attempts_done: int) -> Tuple[str, Optional[str]]:
    """升档决议：第 N 次重试换一档（模型优先、其次 agent），换不动就写明原因。

    返回 `(agent_id, model)`。副作用：升档成功时改写 tasks.agent_id 并记 escalate 事件
    （`agent_id` 必须同步改写，否则展示面与实际执行者不一致 —— v0.13.177 实弹）。
    """
    exec_agent = row["agent_id"]
    # 三列三口径：model_planned（按档位决议）> model_choice（Leader 显式）>
    # None（用该 agent 自己的默认）。执行前一律以"决议值"为准。
    exec_model = row.get("model_planned") or row.get("model_choice")
    # 模型回退是**已裁决的显式选择**：本次不再让「按 attempts 升档」把它覆盖掉，
    # 否则自动换模型的结论会被下一档降级/升档改写（同一任务来回换）。
    forced_fallback = str(row.get("tier_reason") or "").startswith("model_fallback")
    if exec_model == _tiers.AGENT_DEFAULT_MODEL:
        exec_model = None          # 哨兵：不传 --model，用 agent 自己的默认模型
    cat, cat_ok = _tiers._catalog_snapshot()
    # ── 2026-11-21：派发前先验「选型还活着」──────────────────────────────
    # 拆解→执行之间网关清单会变（实测 agnes 48h 内被摘牌）。不当场换，执行就以
    # unknown model / 空输出收场，再靠失败路径换模型多烧一轮。这里提前一步；
    # 换不动（清单不可用/非 CCR 域/候选已试尽）⇒ 不动，保持旧行为。
    if exec_model and not forced_fallback and exec_agent in _tiers._ccr_model_agents():
        if cat_ok and cat and exec_model not in cat:
            tried = _tiers.parse_models_tried(row.get("models_tried"))
            if exec_model not in tried:
                tried.append(exec_model)
            repl = _tiers.model_fallback_target(exec_agent, row.get("tier"), tried,
                                                catalog=cat, catalog_checked=True)
            if repl:
                db.execute("UPDATE tasks SET model_planned=?,tier_reason=?,models_tried=?,"
                           "updated_at=? WHERE run_id=? AND task_id=?",
                           (repl, "model_unavailable:dispatch",
                            json.dumps(tried, ensure_ascii=False), _tiers._now(),
                            run_id, row["task_id"]))
                db.log_profile_event("task_exec", exec_agent, "model_switch", 0,
                                     trace_id=row["trace_id"],
                                     detail={"task": row["task_id"],
                                             "stage": "dispatch",
                                             "from_model": exec_model, "to_model": repl,
                                             "tried": tried})
                row["model_planned"] = repl
                exec_model = repl
    # ── 2026-11-03 缺陷2：超时后**降一档**（不是升档）──────────────────
    # 超时的语义是「任务太重 / 预算不够」，升档只会更慢更难在预算内跑完
    # （实测 run 159ae98077 t2：codex+t3 超时 600s → 升档 claude-code + t3 再超 600s，
    #  两轮共 20 分钟零产出）。此处只对 `last_fail_kind='timeout'` 生效；其它失败仍走
    # `escalate_target` 的升档逻辑，逐字不变。
    if str(row.get("last_fail_kind") or "") == "timeout":
        nxt = _gate._prev_tier_of(row.get("tier"))
        if nxt:
            new_model = _gate._first_usable_of(nxt, cat, cat_ok) or exec_model
            db.execute("UPDATE tasks SET tier=?,tier_reason=?,model_planned=?,"
                       "escalated_from_model=?,updated_at=? WHERE run_id=? AND task_id=?",
                       (nxt, "downgrade:timeout", new_model, exec_model, _tiers._now(),
                        run_id, row["task_id"]))
            db.log_profile_event("task_exec", exec_agent, "downgrade", 0,
                                 trace_id=row["trace_id"],
                                 detail={"task": row["task_id"], "reason": "timeout",
                                         "from_tier": row.get("tier"), "to_tier": nxt,
                                         "from_model": exec_model, "to_model": new_model,
                                         "attempt": attempts_done})
            return exec_agent, new_model
    if not forced_fallback:
        esc = _tiers.escalate_target(exec_agent, exec_model, attempts_done,
                              _tiers._known_agent_ids(),
                              tier=row.get("tier"), catalog=cat, catalog_checked=cat_ok)
    else:
        esc = {"changed": False}
    if esc["changed"]:
        exec_agent, exec_model = esc["agent_id"], esc["model"]
        db.execute("UPDATE tasks SET agent_id=?,escalated_from_agent=?,escalated_from_model=?,"
                   "updated_at=? WHERE run_id=? AND task_id=?",
                   (exec_agent, esc["from_agent"], esc["from_model"], _tiers._now(),
                    run_id, row["task_id"]))
        db.log_profile_event("task_exec", exec_agent, "escalate", 0,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "reason": esc["reason"],
                                     "from_agent": esc["from_agent"],
                                     "from_model": esc["from_model"],
                                     "tier": row.get("tier"),
                                     "attempt": attempts_done})
    return exec_agent, exec_model


async def _attach_retrieval(run_id: str, row: dict, prompt: str, exec_agent: str) -> str:
    """B1 接单前置检索 + 技能说明书注入，把线索拼进 prompt 并落 retrieval_json。

    失败/超时一律降级（不阻塞），但**必须留下痕迹**（retrieval_json 里的 error）。
    2026-10-31 从 `_run_task` 拆出：这段是「取增强」，与执行/结算无关。
    """
    rmeta: Dict[str, Any] = {}
    if _tiers.TASK_RETRIEVAL:
        block, rmeta = await _tiers._retrieval_for(row.get("goal") or "", prompt,
                                            row.get("agent_id") or "")
        if block:
            prompt = block + "\n\n" + prompt
    if _tiers.TASK_SKILL_INJECT:
        sblock, smeta = await _tiers._skill_inject_for(row.get("goal") or "", row["prompt"] or "",
                                                exec_agent)
        if sblock:
            prompt = sblock + "\n\n" + prompt
        rmeta = dict(rmeta or {})
        rmeta["skill_inject"] = smeta
    if rmeta:
        try:
            db.execute("UPDATE tasks SET retrieval_json=?,updated_at=? "
                       "WHERE run_id=? AND task_id=?",
                       (json.dumps(rmeta, ensure_ascii=False)[:6000], _tiers._now(),
                        run_id, row["task_id"]))
        except Exception:  # noqa: BLE001 — 落库失败不得带倒子任务（检索是增强）
            pass
    return prompt



def _apply_schedule(run_id: str, row: dict) -> bool:
    """T3-04：派发前做一次调度决策并写回行。

    返回 True = 可以继续派发；False = 调度失败，任务已置 failed 且不得派发。
    没有调度元数据时 `resolve_schedule` 返回 None ⇒ 直接放行（既有行为零变化）。
    `row["_schedule_done"]` 防重入：guarded 调过一次后 `_run_task` 不再重复决策。
    """
    if row.get("_schedule_done"):
        return True
    row["_schedule_done"] = True
    if int(row.get("attempts") or 0) > 0:
        # 已有尝试（重试/升级/恢复）沿用当前执行者，不重新选人。
        return True
    try:
        dec = task_scheduler.resolve_schedule(row, run_id=run_id)
    except Exception as e:  # noqa: BLE001 — 调度器异常按拒派处理，不静默放行
        dec = {"ok": False, "error": "scheduler_error:%s" % str(e)[:200],
               "mode": row.get("schedule_mode") or "",
               "verifier_agent": None, "ranked": [], "skipped": {}}
    if dec is None:
        return True
    now = _tiers._now()
    if not dec.get("ok"):
        err = str(dec.get("error") or "schedule_failed")[:500]
        db.log_profile_event("task_exec", row.get("agent_id") or "-",
                             "schedule_failed", 0, trace_id=row.get("trace_id"),
                             detail={"task": row["task_id"], "error": err,
                                     "skipped": dec.get("skipped") or {}})
        try:
            _state.set_task_status(run_id, row["task_id"], "failed", why="schedule_failed",
                            sets=[("error=?", ("schedule_failed: " + err,)),
                                  ("schedule_reason=?", (err,)),
                                  ("finished_at=?", (now,)),
                                  ("updated_at=?", (now,))])
        except Exception as e:  # noqa: BLE001 — 状态迁移失败仍必须阻止派发
            log.warning("[schedule] task=%s 置 failed 失败: %s", row["task_id"], e)
        try:
            _snap._restore_existing_snapshot(run_id, row, "failed")
        except Exception:  # noqa: BLE001
            pass
        return False
    chosen = dec.get("agent_id") or row.get("agent_id") or ""
    verifier = dec.get("verifier_agent") or ""
    reason = str(dec.get("reason") or dec.get("mode") or "")[:500]
    try:
        db.execute("UPDATE tasks SET agent_id=?,verifier_agent=?,schedule_reason=?,"
                   "updated_at=? WHERE run_id=? AND task_id=?",
                   (chosen, verifier, reason, now, run_id, row["task_id"]))
    except Exception as e:  # noqa: BLE001 — 写库失败不阻断（行内已同步）
        log.warning("[schedule] task=%s 写回失败: %s", row["task_id"], e)
    row["agent_id"] = chosen
    if verifier:
        row["verifier_agent"] = verifier
    row["schedule_reason"] = reason
    db.log_profile_event("task_exec", chosen or "-", "schedule", 0,
                         trace_id=row.get("trace_id"),
                         detail={"task": row["task_id"], "mode": dec.get("mode"),
                                 "agent_id": chosen, "verifier": verifier or None,
                                 "reason": reason, "ranked": dec.get("ranked") or []})
    return True
