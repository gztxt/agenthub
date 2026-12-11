"""任务验证器（P0-3）：**执行者不得自证 success** —— 产物是否合格由这里判。

【为什么要有这一层】
`tasks._run_task` 原先直接信执行者回包里的 `success=True` 就把任务置 `success`。
可执行者既是**被测对象**、又握着**判定权** ⇒ 它可以自证。这与本仓反复出事的那类
静默同族：判据（P0-4）已经把「判不了」做成 `insufficient` 一等公民，本层把它复用到
**产物验证**上——三态 `pass` / `fail` / `insufficient`，且 **判不了绝不放行**。

【三态语义】
    pass         产物通过该 kind 的契约
    fail         产物明确不合格（附结构化缺口 + 是否可重试）
    insufficient 判不了（未知 kind / 产物缺失 / 判据缺失）—— **不是** pass

【返回形状（调用方据此决定重跑还是上报，不解析自然语言）】
    {"status", "kind", "gaps":[{"id","detail"}…], "repairable", "detail",
     "reviewer_same_model"}

【kind 与各自判据】
    nonempty    产物去空白后非空，且不算「自述没做成」/「拒答」/「审核标签」
    json_array  产物（剥围栏后）可解析为 JSON 数组
    contains    产物包含 `expect` 子串
    artifacts   先过 nonempty 文本门，再委托 `artifact_verify.check` 判产物落地
                （存在/非空/任务开始后被改）。调用方须传 `files`（+可选 `cwd`/
                `since`/`prompt`）；`files=None` 时只做文本门并在 detail 里明示
                未判落地——这是为兼容 runner 的「文本 PASS → artifact overlay」
                链路：runner 只传 output/expect，落地由其 overlay 用任务行
                `files` 判，overlay 未跑到之前这里不得冒充已验产物。
                `files` 显式给出（含空表）则落地结论为准：缺文件 ⇒ fail，
                无从判定 ⇒ insufficient，绝不放行。

【reviewer_same_model 口径（T-08 同模型自审标注）】
    对 Leader（拆解）/ judge（评审或判官）/ executor（执行）三方模型名比对：
    已知模型名 ≥2 且全部相同 ⇒ True；已知 ≥2 且存在相异 ⇒ False；
    已知 <2 ⇒ None（不编造）。模型名只做去空白+大小写归一，不做别名/前缀
    推断（`claude/x` 与 `x` 视为不同名）。缺参即未知：拆解调用不回传 Leader
    实际模型时传 None，计划评审未钉模型时 judge 也传 None。

【与 evidence.py 的关系】同一口径：`insufficient` 不是「没问题」，是「还没判出来」。
除 `artifacts` 传文件上下文时委托 `artifact_verify` 读盘外，本模块是纯函数，
不打网络不碰 db。
"""
import json
import re
from typing import Dict, List, Optional, Tuple

STATUS_PASS = "pass"
STATUS_FAIL = "fail"
STATUS_INSUFFICIENT = "insufficient"

DEFAULT_KIND = "nonempty"


def _gap(gid: str, detail: str) -> dict:
    return {"id": gid, "detail": detail}


def _verdict(status: str, kind: str, gaps: Optional[List[dict]] = None,
             repairable: bool = False, detail: str = "",
             reviewer_same_model: Optional[bool] = None) -> dict:
    return {"status": status, "kind": kind, "gaps": gaps or [],
            "repairable": repairable, "detail": detail,
            "reviewer_same_model": reviewer_same_model}


def _norm_model_name(name) -> Optional[str]:
    v = re.sub(r"\s+", "", str(name or "")).lower()
    return v or None


def reviewer_same_model(leader_model=None, judge_model=None,
                        executor_model=None) -> Optional[bool]:
    """三方同模型自审比对（口径见模块头注）。缺数据返回 None，绝不编造。"""
    known = [v for v in (_norm_model_name(leader_model),
                         _norm_model_name(judge_model),
                         _norm_model_name(executor_model)) if v]
    if len(known) < 2:
        return None
    return len(set(known)) == 1


def _strip_fence(text: str) -> str:
    return re.sub(r"```(?:json)?|```", "", text).strip()


#: 「我没干活」的显式回包。2026-10-27 实弹取证：jcode 回
#: 「I don't have direct filesystem access… 请把 find 的输出粘贴给我」，
#: 长度足够 ⇒ `nonempty` 判 **pass**，整条派发以「成功」收敛但零产出。
#: 非空只证明「模型说了话」，不证明「活干了」；这层启发式专门堵这个洞。
#: 刻意窄：只认第一人称的「无法访问/需要你粘贴」，避免把正常报告里的
#: 「can't determine」类措辞误判成拒答。
_PUNT_PATTERNS = (
    r"\bi (?:do not|don't) have (?:direct )?(?:filesystem|file[ -]system|access)\b",
    r"\bi (?:cannot|can't|can not) (?:directly )?(?:access|browse|read|run|execute)\b",
    r"(?:请|麻烦)(?:您|你)?(?:先)?(?:粘贴|贴出|提供)(?:一下)?(?:.*?)(?:输出|内容|列表|文件)",
    r"我无法访问",
    r"我(?:没有|不具备)(?:直接)?(?:访问|读取|执行)(?:该|这个)?(?:文件|目录|权限)",
    # 2026-10-29 影子实弹补：上面两条都漏了「我这里没有这个能力」的**中文自然说法**。
    # 实测原文「我无法直接读取您系统的 /etc/hostname 文件，因为我目前没有可用的
    # 文件系统访问工具」⇒ 旧正则不匹配 ⇒ nonempty 判 pass，零产出以 success 收敛。
    # 这不是新洞，是同一条洞的第二种说法；判据必须覆盖说法而不是某一个句子。
    r"我无法(?:直接)?(?:读取|访问|执行|操作|打开|查看)",
    r"我(?:目前|现在)?(?:没有|缺少)(?:可用的?)?[^。，,；;\n]{0,16}(?:工具|权限)",
)
_PUNT_RE = re.compile("|".join(_PUNT_PATTERNS), re.I)

#: 「我把活跑了但环境不让跑」——**自述没做成**。与 `_PUNT_RE` 同族但触发面不同：
#: `_PUNT_RE` 认的是「我没有能力，请你粘贴」；这一组认的是「本任务未执行 / 命令全被
#: 拒绝 / 沙箱起不来」。2026-11-03 实弹：dsh 执行者回包首句就是
#: 「本任务**未执行**：环境出现故障，工具调用指令无法运行」，带着逐条 NOT RUN 的取证，
#: 长度足够 ⇒ `nonempty` 判 pass、整条派发以 success 收敛，而产出是「我什么都没做」。
#: 判据只能覆盖**说法**：先去掉 markdown 强调符再匹配，否则 `**未执行**` 会漏。
#: 方向是保守的：误判的代价是多重试一次，漏判的代价是把零产出记成成功。
_NOT_RUN_PATTERNS = (
    r"本任务未执行",
    r"未执行本任务",
    r"本任务(?:无法|未能|没能)(?:执行|完成|开始)",
    r"(?:所有|全部)[^。，,；;\n]{0,16}(?:失败|被拒绝|无法运行|执行不了)",
    r"工具调用(?:指令)?无法(?:运行|执行)",
    r"(?:没有|无)\s*(?:一条|任何|一个)\s*(?:PASS|通过|实测|结论)",
    r"sandbox\s+backend",
)
_NOT_RUN_RE = re.compile("|".join(_NOT_RUN_PATTERNS), re.I)
#: 只看开头：自述没做成的人一定**先说**；埋在长报告第 3000 字的「无法执行」多半是
#: 描述某个可选步骤，按首句判能同时保住召回与精度。
_NOT_RUN_PREFIX = 400


def _strip_md_prefix(text: str) -> str:
    """去掉 markdown 强调符与**引号内的引用**再匹配。

    引号那一步不是洁癖：正常报告会写「判不了的写不可判定，不写『本任务未执行』这种套话」，
    把引号里的字当成自述就会误判。自述没做成的人不会把它放在引号里当反例引用。
    """
    head = text[:_NOT_RUN_PREFIX]
    head = re.sub(r"[「『“\"]([^」』”\"]{0,120})[」』”\"]", " ", head)
    return re.sub(r"[*_`]", "", head)

#: 「整条回包只是审核标签」——免费池会路由到 content-safety 类模型，返回
#: `User Safety: safe` 而不是正文（判例见 AGENTS.md §1 军规 4）。
#: 2026-10-27 实弹取证：任务「只输出整数」回 `User Safety: safe`，
#: 长度非零 ⇒ nonempty 判 pass，run 以 `complete` 收敛。标签不是产物。
_JUNK_RE = re.compile(
    r"^\s*(?:(?:user\s+)?safety|moderation|content[\s_-]*policy|policy)"
    r"\s*[:：]\s*[\w\-]{1,20}\s*[.。]?\s*$", re.I)


def _verify_nonempty(output: Optional[str], expect=None) -> Tuple[str, List[dict], bool, str]:
    text = str(output or "").strip()
    if not text:
        return (STATUS_FAIL, [_gap("empty_output", "产物去空白后为空")], True,
                "执行者回包为空，不算完成")
    if _JUNK_RE.match(text):
        return (STATUS_FAIL,
                [_gap("not_a_product", "回包是审核/分类标签（%r），不是结果" % text[:40])],
                True, "回包是审核标签，换模型重试")
    m = _PUNT_RE.search(text)
    if m:
        return (STATUS_FAIL,
                [_gap("refusal", "执行者自述未执行（%r），产物不是结果" % m.group(0)[:40])],
                True, "回包是拒答/索要输入，不是产物")
    m2 = _NOT_RUN_RE.search(_strip_md_prefix(text))
    if m2:
        return (STATUS_FAIL,
                [_gap("self_reported_not_run",
                      "执行者自述没跑成（%r），产物是「没做成」的说明" % m2.group(0)[:40])],
                True, "环境/权限导致未执行：换执行者或补能力后重跑，别记成成功")
    return (STATUS_PASS, [], False, "产物非空")


def _verify_json_array(output: Optional[str], expect=None) -> Tuple[str, List[dict], bool, str]:
    text = _strip_fence(str(output or ""))
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return (STATUS_FAIL, [_gap("invalid_json", "产物不是合法 JSON")], True,
                "无法解析为 JSON")
    if not isinstance(data, list):
        return (STATUS_FAIL, [_gap("not_array", "JSON 顶层不是数组")], True,
                "JSON 顶层不是数组")
    return (STATUS_PASS, [], False, "合法 JSON 数组")


def _verify_contains(output: Optional[str], expect=None) -> Tuple[str, List[dict], bool, str]:
    if expect is None or str(expect) == "":
        return (STATUS_INSUFFICIENT, [_gap("no_expectation", "没有给出要包含的判据")], False,
                "判据缺失，判不了")
    if str(expect) not in str(output or ""):
        return (STATUS_FAIL, [_gap("missing_expectation", "产物不含 %r" % expect)], True,
                "产物缺少要求的子串")
    return (STATUS_PASS, [], False, "含要求子串")


def _verify_artifacts(output: Optional[str], expect=None, *, files=None,
                      cwd=None, since=None, prompt=None) -> Tuple[str, List[dict], bool, str]:
    """写类任务验收：文本门（nonempty）+ 产物落地（artifact_verify.check）。

    `files=None` = 调用方未给文件上下文（runner 主链即此形态）：只判文本门，
    落地交给 runner 的 artifact overlay，detail 明示未判落地，不冒充已验。
    `files` 显式给出则落地结论为准（空表 ⇒ insufficient/no_files）。
    """
    status, gaps, repairable, detail = _verify_nonempty(output, expect)
    if status != STATUS_PASS:
        return (status, gaps, repairable, detail)
    if files is None:
        return (STATUS_PASS, [], False,
                "文本非空；未提供文件上下文（files=None），产物落地未判，由调用方/runner overlay 负责")
    import artifact_verify as _av  # 懒引入：其余 kind 保持纯函数、零新依赖面
    r = _av.check(files, cwd=cwd, since=since, prompt=prompt)
    return (r["status"], r["gaps"], r["repairable"], r["detail"])


#: kind → 验证函数 (output, expect) -> (status, gaps, repairable, detail)
VERIFIERS: Dict[str, object] = {
    "nonempty": _verify_nonempty,
    "json_array": _verify_json_array,
    "contains": _verify_contains,
    "artifacts": _verify_artifacts,
}


def known_kinds() -> tuple:
    return tuple(VERIFIERS)


def verify(kind: Optional[str], *, output: Optional[str] = None,
           expect: Optional[str] = None, files=None, cwd=None, since=None,
           prompt=None, leader_model=None, judge_model=None,
           executor_model=None) -> dict:
    """按 kind 验产物。**唯一铁律：判不了（insufficient）绝不放行成 pass。**

    未知 kind / 产物缺失 / 判据缺失 ⇒ `insufficient`，永不 `pass`。
    `artifacts` 额外接受 `files/cwd/since/prompt` 文件上下文（见 `_verify_artifacts`）；
    三个 `*_model` 参数只用于回填 `reviewer_same_model` 标注，不影响三态结论。
    """
    rsm = reviewer_same_model(leader_model, judge_model, executor_model)
    fn = VERIFIERS.get(kind or "")
    if fn is None:
        return _verdict(STATUS_INSUFFICIENT, kind or "",
                        [_gap("unknown_kind", "没有 %r 的验证判据" % (kind or ""))],
                        False, "未知验证 kind，判不了", reviewer_same_model=rsm)
    if output is None:
        return _verdict(STATUS_INSUFFICIENT, kind,
                        [_gap("no_output", "执行者未回产物")], False, "没有可验的产物",
                        reviewer_same_model=rsm)
    if kind == "artifacts":
        status, gaps, repairable, detail = fn(output, expect, files=files,
                                              cwd=cwd, since=since, prompt=prompt)
    else:
        status, gaps, repairable, detail = fn(output, expect)
    return _verdict(status, kind, gaps, repairable, detail,
                    reviewer_same_model=rsm)