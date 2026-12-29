"""结算与验收：执行者自称失败复核、accept 检查、验证后结算。

拆分阶段4 自 tasks_runner.py 逐字搬运（只搬运不改行为）。
_artifact_cwd 唯一调用方在本簇，随迁（原方案阶段5，提前至此）；
patch 点：_verify_and_settle/_artifact_cwd 等须 patch 本模块，
门面赋值不传导。attempt 明细走 tasks_attempt 模块属性（_att.X）。
"""
import asyncio
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

import adapters.cli_agent as _cli_agent
import chain_judge
import db
import verifier

import tasks_attempt as _att
import tasks_state as _state
import tasks_tiers as _tiers


def _artifact_cwd() -> str:
    """产物校验的解析基准：与派发 cwd 同源（执行者在哪写，就在哪判）。

    用 `adapters.cli_agent.DEFAULT_CWD` 而不是 `os.getcwd()`：hub 服务的 cwd 取决于
    systemd 的 WorkingDirectory，换一处启动就会变；派发默认目录是同一份常量。
    """
    return _cli_agent.DEFAULT_CWD
import chain_judge


async def _settle_self_failure(run_id: str, row: dict, result: dict, attempts_done: int,
                             exec_agent: str, exec_model, dur: int, spent_tokens: int,
                             used_model, attempt_id=None, artifact_refs=None) -> bool:
    """执行者自称失败时的结算：过一遍独立复核并留痕；能升档就排重试。

    返回 True 表示已处理（调用方直接 return），False 表示执行者其实报了 success
    （调用方继续走④的验证分支）。2026-10-31 从 `_run_task` 拆出。
    """
    # ③ 自称失败：**失败方向仍保守**（不因产物非空就升级），但必须过一遍独立复核并留痕。
    #    §7-④：执行者不得自证 success（④），也**不得自证 fail**（本支）——旧实现直接 failed、
    #    不看产物、不留结论 ⇒「其实产物合格」被静默掩盖、事后不可复核。
    if not result.get("success"):
        err = (result.get("error") or "unknown")[:500]
        kind = row.get("verify_kind") or verifier.DEFAULT_KIND
        produced = str(result.get("response") or "")
        if not produced.strip():
            # 2026-11-27（协同失败复盘）：**没产物就没有可复核的东西**。
            # 旧实现仍跑一遍 verifier，得到 `insufficient(nonempty): no_output` 并写进
            # 同一行 ⇒ 读起来像「执行者失败 + verifier 也失败」两件事，实际只有一件：
            # 执行者根本没回产物（实测 4 条任务都是这样）。此处直接记单项原因，
            # 同时**不置 verifying**（避免界面上看一眼「复核中」又立刻变失败）。
            reason = ("executor_claimed_failure; no_output"
                      "（执行者自述失败且未回产物）: %s" % err)[:500]
            status_v, verify_ms, event = "skipped", 0, "fail"
        else:
            # §7-①：复核走**线程**（`to_thread`）而非就地同步调用 —— 否则协程从不 yield，
            # 置下的 `verifying` 在 DB 上没人读得到。
            _state.set_task_status(run_id, row["task_id"], "verifying", why="settle_self_failure:verify",
                            sets=[("verify_started_at=?", (_tiers._now(),)),
                                  ("updated_at=?", (_tiers._now(),))])
            v0 = asyncio.get_event_loop().time()
            verdict = await asyncio.to_thread(verifier.verify, kind,
                                              output=produced,
                                              expect=row.get("verify_expect"))
            verify_ms = int((asyncio.get_event_loop().time() - v0) * 1000)
            status_v = verdict["status"]
            if status_v == verifier.STATUS_PASS:
                reason = ("executor_claimed_failure_but_output_verified: %s" % err)[:500]
                event = "mismatch"
            else:
                gaps = "; ".join("%s: %s" % (g["id"], g["detail"]) for g in verdict["gaps"])
                reason = ("executor_claimed_failure; verifier %s (%s): %s"
                          % (status_v, kind, gaps))[:500]
                event = "fail"
        # ── 执行者自身失败也走升档重试（v0.13.177）──
        # 2026-10-29 实弹：dsh 连吃两次 `RATE_LIMIT 429` → 这条分支**直接写 failed**，
        # 绕过了下面 verifier 失败分支的 `should_retry` ⇒ 整条 run 的 t2/t3 一次都不重试，
        # t4 因为上游 failed 变 blocked，汇总永远跑不到。而 429 恰恰是「换一家就活」
        # 的典型场景 —— 不重试等于把可恢复故障记成终态。
        # 判据用 `escalate_target` 的 `changed`：**没有升档路径就不重试**（同 agent 同模型
        # 原地再赌一次是纯浪费，那正是 v0.13.174 之前的错）。
        if _tiers._schedule_exec_retry(run_id, row, err, reason, attempts_done,
                                exec_agent, exec_model, dur=dur,
                                spent_tokens=spent_tokens, used_model=used_model,
                                kind=kind):
            _att._attempt_finish(attempt_id, "retry", retry_reason="settle_self_failure",
                            error=err, verification_result=reason,
                            tokens=spent_tokens, artifact_refs=artifact_refs,
                            external_run_id=_att._external_run_id(result))
            return True
        # ⚠ 口径冲突处理（2026-10-16）：P0-b 的契约是「**没过 verifier（含自述失败）的路径
        #   `verdict` 必须 NULL**」，而 P0-b 闸门 `test_verdict_null_on_self_reported_failure`
        #   钉着这一条。所以本条修复**不写 `verdict`**（保持 NULL），复核结论落 `verify_reason`
        #   + `mismatch` 事件 —— 目的（**不再静默**）达到了，且不破别人的契约。
        _state.set_task_status(run_id, row["task_id"], "failed", why="settle_self_failure:fail",
                        sets=[("error=?", (err,)), ("verify_reason=?", (reason,)),
                              ("verify_ms=?", (verify_ms,)), ("duration_ms=?", (dur,)),
                              ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                              ("model=?", (used_model,)), ("finished_at=?", (_tiers._now(),)),
                              ("updated_at=?", (_tiers._now(),))])
        db.log_profile_event("task_exec", row["agent_id"], event, dur,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "verify": kind,
                                     "verify_status": status_v, "claimed_failure": True})
        _att._attempt_finish(attempt_id, "failed", error=err, verification_result=reason,
                        tokens=spent_tokens, artifact_refs=artifact_refs,
                        external_run_id=_att._external_run_id(result))
        return True
    return False


def _check_accept(row: dict, output: str) -> Optional[dict]:
    """执行契约验收：artifact 存在/大小/子串、text 子串、json 键。返回 verifier 形状。

    与 `artifact_verify` 的分工：它检查 `files` 是否被真实改动（防“说做了没做”）；
    这里检查任务自己声明的 `deliverable/accept`（防“产物不是交付物”）。
    两者都只给**确定反证**才判 fail；判不了（无 accept）返回 None，交回原 verdict。
    """
    raw = row.get("accept_json") or ""
    try:
        accept = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or [])
    except (TypeError, ValueError):
        accept = []
    if not isinstance(accept, list):
        accept = []
    deliverable = str(row.get("deliverable") or "").strip()
    if deliverable and not accept:
        accept = [{"kind": "artifact", "path": deliverable}]
    if not accept:
        return None
    root = _artifact_cwd()
    gaps: List[dict] = []
    checked = 0
    text = str(output or "")
    for item in accept:
        if isinstance(item, str):
            item = {"kind": "text", "contains": item}
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "artifact").lower()
        if kind == "artifact":
            rel = str(item.get("path") or deliverable or "").strip()
            if not rel:
                continue
            checked += 1
            target = Path(rel)
            if not target.is_absolute():
                target = Path(root) / rel
            try:
                target.resolve().relative_to(Path(root).resolve())
            except (ValueError, OSError):
                gaps.append({"id": "accept_escape", "detail": "%s 不在工作区内" % rel})
                continue
            if not target.exists():
                gaps.append({"id": "accept_missing", "detail": "%s 不存在" % rel})
                continue
            try:
                size = target.stat().st_size
            except OSError:
                size = 0
            min_bytes = int(item.get("min_bytes") or 1)
            if size < min_bytes:
                gaps.append({"id": "accept_empty",
                             "detail": "%s 只有 %d 字节（要求 ≥%d）" % (rel, size, min_bytes)})
            needle = str(item.get("contains") or "")
            if needle:
                try:
                    body = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    body = ""
                if needle not in body:
                    gaps.append({"id": "accept_contains",
                                 "detail": "%s 不含 %r" % (rel, needle)})
        elif kind in ("text", "contains"):
            needle = str(item.get("contains") or item.get("path") or "").strip()
            if not needle:
                continue
            checked += 1
            if needle not in text:
                gaps.append({"id": "accept_text", "detail": "产物不含 %r" % needle})
        elif kind == "json":
            checked += 1
            try:
                body = json.loads(re.sub(r"```(?:json)?|```", "", text).strip())
            except ValueError:
                gaps.append({"id": "accept_json", "detail": "产物不是合法 JSON"})
                continue
            for key in (item.get("keys") or []):
                if isinstance(body, dict) and key not in body:
                    gaps.append({"id": "accept_json_key", "detail": "JSON 缺键 %s" % key})
    if not checked:
        return None
    if gaps:
        return {"status": verifier.STATUS_FAIL, "kind": "accept", "gaps": gaps,
                "repairable": True, "detail": "; ".join(g["detail"] for g in gaps)}
    return {"status": verifier.STATUS_PASS, "kind": "accept", "gaps": [],
            "repairable": False, "detail": "执行契约通过"}


async def _verify_and_settle(run_id: str, row: dict, result: dict, attempts_done: int,
                            exec_agent: str, exec_model, dur: int, spent_tokens: int,
                            used_model, attempt_id=None, artifact_refs=None) -> None:
    """④ 执行者不自证：置 verifying → verifier 独立判产物 → 按结论结算。

    三条出口：过 ⇒ 主链判定后 success/submitted；可修复 ⇒ 排自动重试（pending）；
    不可修复 ⇒ failed。2026-10-31 从 `_run_task` 拆出，仅搬代码不改判据。
    """
    # ④ **执行者不自证**：先 verifying，再由 verifier 独立判产物（P0-3 主判据）。
    kind = row.get("verify_kind") or verifier.DEFAULT_KIND
    _state.set_task_status(run_id, row["task_id"], "verifying", why="verify_and_settle:verify",
                    sets=[("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                          ("updated_at=?", (_tiers._now(),)),
                          ("verify_started_at=?", (_tiers._now(),))])
    v0 = asyncio.get_event_loop().time()
    # T2-07：按任务类型（代码/文档/运维）分验收规则；无信号/歧义 ⇒ generic（旧判据）。
    task_type = verifier.infer_task_type(
        prompt=row.get("prompt") or row.get("goal") or "",
        files=(row.get("writes") if row.get("writes") is not None
               else row.get("files")),
        task_type=row.get("task_type"))
    # §7-①：走线程 ⇒ 协程在此 yield，外部读得到 `verifying`
    verdict = await asyncio.to_thread(verifier.verify, kind,
                                      output=result.get("response"),
                                      expect=row.get("verify_expect"),
                                      task_type=task_type)
    # ── 2026-11-28（用户令 A）：产物落地校验 ──────────────────────────────
    # verifier 只判回包文本 ⇒「回了一句"已写入"」也算 pass（假绿主源）。
    # 子任务的 `files` 声明了会读或写的文件，但此前后从没参与判定。这里只补
    # **确定的反证**：写类任务声明文件没改过 / 声明文件不存在或是空文件 ⇒ 覆盖成 fail，
    # 走统一的「可修复 ⇒ 自动重试 / 不可修复 ⇒ failed」出口。
    # 判不了（没声明 files、路径越界）**不覆盖**：不拿"没证据"当"失败"。
    if verdict["status"] == verifier.STATUS_PASS:
        try:
            import artifact_verify as _artv
            if _artv.enabled():
                since_ts = None
                if row.get("started_at"):
                    try:
                        since_ts = datetime.fromisoformat(str(row["started_at"])).timestamp()
                    except (ValueError, TypeError):
                        since_ts = None
                av = await asyncio.to_thread(
                    _artv.check, (row.get("writes") if row.get("writes") is not None
                                  else row.get("files")),
                    cwd=_artifact_cwd(), since=since_ts, prompt=row.get("prompt"))
                if av.get("status") == _artv.STATUS_FAIL:
                    verdict = av
        except Exception as e:  # noqa: BLE001 —— 校验是增强，异常不得带倒结算
            print("[artifacts] 落地校验失败（按原 verdict 结算）：%s: %s"
                  % (type(e).__name__, e))
    # ── 2026-11-29：执行契约（deliverable/accept）──────────────────────
    # 只有**确定反证**才覆盖：missing/empty/contains 失败 ⇒ fail；无 accept ⇒ 不动。
    if verdict["status"] == verifier.STATUS_PASS:
        try:
            cv = _check_accept(row, str(result.get("response") or ""))
            if cv and cv.get("status") == verifier.STATUS_FAIL:
                verdict = cv
        except Exception as e:  # noqa: BLE001 —— 契约检查是增强，异常不得带倒结算
            print("[accept] 契约校验失败（按原 verdict 结算）：%s: %s"
                  % (type(e).__name__, e))
    verify_ms = int((asyncio.get_event_loop().time() - v0) * 1000)
    if verdict["status"] == verifier.STATUS_PASS:
        # P1-4：**产物过 verifier ≠ 被接受**。AUTO_ACCEPT 开（默认）则立刻接受（＝旧行为），
        # 关则停在 `submitted` 等外部 `POST /accept`。两条路都写 submitted_at，
        # 于是「提交→接受」的时延在两种模式下都可度量。
        out = str(result.get("response") or "")[:20000]
        # ── 主链判定（2026-10-23）──
        # verifier 只判**结构**（非空 / 是 JSON 数组 / 含指定子串），不判「有没有答任务」。
        # 这里补一次三态分类（completed / partial / off_topic），处置方向刻意单向：
        #   判成 off_topic ⇒ 不自动接受，转 `submitted` 等人工复核；
        #   判成 partial/completed ⇒ 与接入前一致（partial 只记附注，不拦）；
        #   判定没跑成（脚本缺失/超时/标签不在枚举） ⇒ **完全旧行为**，不拦不降级。
        # 为什么不是「判成 completed 才接受」：1.5b 的置信度不可信（451 题以 0.95 选错），
        # 拿它当放行闸等于把「模型觉得像」当成事实；反过来只让它拦，错了最多多一次人看。
        jv = await asyncio.to_thread(
            chain_judge.classify_output,
            row.get("goal") or row.get("prompt") or "", out)
        judge_json = json.dumps(jv, ensure_ascii=False)[:2000]
        # 处置折成纯函数（`chain_judge.accept_decision`），L0 才能把「方向」钉死：
        # 判成 off_topic 只降级不丢弃；判定没跑成 = 旧行为。
        decision = chain_judge.accept_decision(_tiers.AUTO_ACCEPT, jv)
        if decision.get("shadow"):
            # 影子档留证（2026-11-12，source=chain_judge_shadow，与 mcp_acl_shadow 同款
            # 纪律）：would_block=若在 enforce 档本会拦下；处置本身零影响。
            try:
                db.log_profile_event("chain_judge_shadow", row["agent_id"],
                                      "would_block" if decision.get("would_block")
                                      else "no_block",
                                      int(jv.get("ms") or 0),
                                      trace_id=row["trace_id"],
                                      detail={"task": row["task_id"],
                                              "judge": (jv.get("label") if jv.get("ok")
                                                        else "unjudged"),
                                              "auto_accept": bool(_tiers.AUTO_ACCEPT)})
            except Exception:  # noqa: BLE001 — 留证失败不得带上处置
                pass
        need_review = decision["review"]
        if decision["accept"]:
            _state.set_task_status(run_id, row["task_id"], "success", why="verify_and_settle:pass",
                            sets=[("output=?", (out,)), ("duration_ms=?", (dur,)),
                                  ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                                  ("model=?", (used_model,)), ("verdict=?", (verdict["status"],)),
                                  ("verify_reason=?", (None,)), ("verify_ms=?", (verify_ms,)),
                                  ("judge_json=?", (judge_json,)), ("submitted_at=?", (_tiers._now(),)),
                                  ("accepted_at=?", (_tiers._now(),)), ("accepted_by=?", ("auto",)),
                                  ("finished_at=?", (_tiers._now(),)), ("updated_at=?", (_tiers._now(),))])
        else:
            # need_review 时这里就是「verifier 过了但判定说答非所问」——原因写进
            # verify_reason（它此时必为 NULL），让复核的人知道**不是** verifier 失败。
            reason = decision["reason"]
            _state.set_task_status(run_id, row["task_id"], "submitted", why="verify_and_settle:review",
                            sets=[("output=?", (out,)), ("duration_ms=?", (dur,)),
                                  ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                                  ("model=?", (used_model,)), ("verdict=?", (verdict["status"],)),
                                  ("verify_reason=?", (reason,)), ("verify_ms=?", (verify_ms,)),
                                  ("judge_json=?", (judge_json,)), ("submitted_at=?", (_tiers._now(),)),
                                  ("updated_at=?", (_tiers._now(),))])
        db.log_profile_event("task_exec", row["agent_id"],
                             "success" if (_tiers.AUTO_ACCEPT and not need_review) else "submitted",
                             dur,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "verify": kind,
                                     "task_type": task_type,
                                     "rule": verdict.get("rule"),
                                     "model": used_model,
                                     "auto_accept": _tiers.AUTO_ACCEPT and not need_review,
                                     "judge": jv.get("label") if jv.get("ok") else "unjudged",
                                     "judge_ok": bool(jv.get("ok")),
                                     "judge_shadow": bool(decision.get("shadow")),
                                     "judge_ms": jv.get("ms")})
        _att._attempt_finish(attempt_id,
                        "success" if decision["accept"] else "submitted",
                        execution_result=_att._attempt_exec_summary(result),
                        verification_result=("pass" if decision["accept"] else reason),
                        tokens=spent_tokens, artifact_refs=artifact_refs,
                        external_run_id=_att._external_run_id(result))
    else:
        gaps = "; ".join("%s: %s" % (g["id"], g["detail"]) for g in verdict["gaps"])
        err = ("verifier %s (%s): %s" % (verdict["status"], kind, gaps))[:500]
        # ── B3：可修复的验证失败，自动重试 MAX_AUTO_RETRY 次（默认 1）──
        # 只对 `repairable` 重试：`insufficient`（未知 kind / 无产物）重跑也不会变好。
        # 次数写进 `attempts` 列并在重跑时把上次的 verify_reason 接进 prompt（否则就是原样再赌）。
        _allow_retry, _budget_why = _tiers.run_budget_allows(
            run_id, next_tokens=spent_tokens)
        if not _allow_retry:
            err = (err + "；预算不足未自动重试：" + _budget_why)[:500]
        if _tiers.should_retry(verdict["status"], verdict.get("repairable"),
                               attempts_done) and _allow_retry:
            _state.set_task_status(run_id, row["task_id"], "pending", why="verify_and_settle:auto_retry",
                            sets=[("attempts=?", (attempts_done + 1,)),
                                  ("error=?", (("%s（自动重试 %d/%d，升档 %s）"
                                                 % (err, attempts_done + 1, _tiers.MAX_AUTO_RETRY,
                                                    _tiers._next_escalation_note(exec_agent, exec_model,
                                                                          attempts_done + 1,
                                                                          row.get("tier"))))[:500],)),
                                  ("verify_reason=?", (gaps[:500],)),
                                  ("verdict=?", (verdict["status"],)),
                                  ("verify_ms=?", (verify_ms,)), ("spent_ms=?", (dur,)),
                                  ("spent_tokens=?", (spent_tokens,)), ("model=?", (used_model,)),
                                  ("finished_at=NULL", ()), ("updated_at=?", (_tiers._now(),))])
            db.log_profile_event("task_exec", row["agent_id"], "retry", dur,
                                 trace_id=row["trace_id"],
                                 detail={"task": row["task_id"], "verify": kind,
                                         "task_type": task_type,
                                         "rule": verdict.get("rule"),
                                         "verify_status": verdict["status"],
                                         "attempt": attempts_done + 1,
                                         "model": used_model})
            _att._attempt_finish(attempt_id, "retry", retry_reason="verify_and_settle:auto_retry",
                            error=err, verification_result=gaps,
                            tokens=spent_tokens, artifact_refs=artifact_refs,
                            external_run_id=_att._external_run_id(result))
            return
        _state.set_task_status(run_id, row["task_id"], "failed", why="verify_and_settle:fail",
                        sets=[("error=?", (err,)), ("duration_ms=?", (dur,)),
                              ("spent_ms=?", (dur,)), ("spent_tokens=?", (spent_tokens,)),
                              ("model=?", (used_model,)), ("verdict=?", (verdict["status"],)),
                              ("verify_reason=?", (gaps[:500],)),
                              ("finished_at=?", (_tiers._now(),)), ("updated_at=?", (_tiers._now(),))])
        db.log_profile_event("task_exec", row["agent_id"], "fail", dur,
                             trace_id=row["trace_id"],
                             detail={"task": row["task_id"], "verify": kind,
                                     "task_type": task_type,
                                     "rule": verdict.get("rule"),
                                     "verify_status": verdict["status"],
                                     "model": used_model})
        _att._attempt_finish(attempt_id, "failed", error=err, verification_result=gaps,
                        tokens=spent_tokens, artifact_refs=artifact_refs,
                        external_run_id=_att._external_run_id(result))
