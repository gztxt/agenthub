"""写端点鉴权闸门（v0.13.6 / P1-7 扩展）。

为什么做成中间件而不是往 34 个 handler 里各插一行：
`src` 下写类路由实测 34 条，散落脚本改法必然漏，而**漏一条就等于没做**——
攻击者只会去打漏的那条。集中一处 + 一条"路由清单必须被覆盖"的静态护栏
（tests/test_writeauth.py），才是可审计的形态。

红基线（09-23 实测，生产 :3102，匿名空 body）：
    状态码分布 {422:16, 404:8, 400:2, 200:6, 401:2}  ⇒ 34 条里只有 2 条拒了
    其中 6 条对匿名写返回 **200**：PUT /api/memory/l2、PUT /api/memory/l3、
    POST /api/memory/l2/rebuild、POST /api/scan/run、POST /api/vitals/sweep、
    POST /api/tasks/{id}/retry —— 这不是理论风险：本次取证中 rebuild 真的重写了
    用户手写的 L2 记忆（已按 09-06 在册副本逐字回滚，len 338 复核一致）。

豁免名单是这里唯一需要逐条给理由的东西 —— 一条"顺手加的白名单"就是永久的洞。
"""
import collections
import hmac
import os
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple

from starlette.responses import JSONResponse

import approvals
from logjson import get_logger

#: 结构化审计走本模块 logger（logjson 统一出口，hublog 页读 journal 可见）。
#: 不顶层 `import hublog`：hublog.py 顶层 import writeauth，循环导入。
log = get_logger("writeauth")

#: enforce 判定异常计数（T-04）：按 exc_type 分桶，`enforce_error_count()` 返回总数。
#: 只计次不存正文——异常消息可能含路径参数/凭据片段，不得落账。
_ENFORCE_ERRS = collections.Counter()
_ENFORCE_ERR_LOCK = threading.Lock()


def enforce_error_count() -> int:
    """enforce 判定异常累计次数（供 healthx 判 degraded）。"""
    with _ENFORCE_ERR_LOCK:
        return int(sum(_ENFORCE_ERRS.values()))

# ── T1-04 关键端点 fail-closed ────────────────────────────────────────────
# 判定异常时，普通写端点仍 fail-open（观测期不许因新逻辑把合法请求打成 500）；
# 关键端点（关机/重启、用户与凭据、审批票、全局配置、MCP 外呼）改为拒绝。
# 回滚开关：HUB_AUTHZ_FAILCLOSED=0/false/off/no ⇒ 全部退回 fail-open。
_CRITICAL_PREFIXES: Tuple[str, ...] = (
    "/api/system/",
    "/api/users/",
    "/api/approvals/",
    "/api/settings/",
    "/mcp/",
)


def fail_closed_enabled() -> bool:
    return os.getenv("HUB_AUTHZ_FAILCLOSED", "1").strip().lower() not in (
        "0", "false", "off", "no")


def is_critical_path(path: str) -> bool:
    return any(str(path).startswith(p) for p in _CRITICAL_PREFIXES)

WRITE_METHODS: Tuple[str, ...] = ("POST", "PUT", "PATCH", "DELETE")


# ── P0-2 干跑日志的降噪口径（2026-12-05）────────────────────────────
# 实测：hub 24h 产出 2.52MB 日志，其中 **99.5%** 是 `[writegate][dryrun]`：
# 一行一请求（含 GET /health 这种每秒级的），而各会话 scopes 全是 NULL ⇒
# 每一行都是同一个结论 `legacy`。它把真故障（Traceback / 401 / 5xx）淹掉了。
#
# 处置原则：**不改判定、不改准入**，只改「哪些值得单独成行」：
#   · mode=off      —— 完全不打（逃生口）
#   · mode=writes   —— 只对**写方法**打（默认）：干跑的目的就是给写端点切 enforce 取证，
#                      GET 的 legacy 判定没有任何决策价值
#   · mode=all      —— 逐请求打（等值于改前行为）
#   · 另有一条独立通道：判定**与 legacy 不同**（would_deny / unscoped / error）时
#     无论 mode 都打，且加 `[interesting]` 前缀 —— 那才是切 enforce 需要的证据。
#
# 为什么不做「按窗口聚合成一行」：实测写请求一天只有几十条（10 分钟窗口里 0 条 POST），
# 聚合省不下什么，却引入模块级状态（跨请求/跨用例互相吞行，实测让 2 条既有闸门变红）。
# 噪声的 99.5% 来自 GET，把 GET 关掉就够了；对剩下的几十条做聚合是**用复杂度换零收益**。
#: 与 legacy 同源、但 `interesting` 是否值得单独成行的判据（2026-12-05 二改）。
#:
#: 第一版把 `tag != "legacy"` 全当 interesting ⇒ **实测仍然刷屏 169 行/10min**：
#: 因为 `authz.scope_for_path()` 只登记写端点的 scope，所有 GET（/health、
#: /api/term/activity、/mcp/servers…）都必然返回 `unscoped` —— 那个 tag 对 GET
#: 是**恒真的结构事实**，不是信号。把它当证据，等于把「端点没有写 scope 声明」
#: 这件已知的事重复 169 次。
#:
#: 真正需要取证的是**写端点上的异常判定**（切 enforce 时会改变准入的那批）：
#:   · would_deny  会话缺 scope（enforce 后会 403）
#:   · error       判定过程自身异常（证据链断了）
#:   · unscoped    **且是写方法**（端点是写、却没声明 scope ⇒ 真缺口）
#: 其余（legacy / 非写方法的 unscoped / would_allow）按 mode 走逐条或静默。
_INTERESTING_TAGS = frozenset({"would_deny", "error"})


def _is_interesting(tag: str, method: str) -> bool:
    if tag in _INTERESTING_TAGS:
        return True
    # unscoped 只在「写方法」时是缺口；GET 的 unscoped 是结构常态（见上面注释）。
    return tag == "unscoped" and method.upper() in WRITE_METHODS


DRYRUN_LOG_MODE = (os.getenv("HUB_WRITEGATE_DRYRUN_LOG", "writes") or "writes").strip().lower()


def _dry_log(tag: str, need, method: str, path: str, why: str) -> None:
    """干跑观测出口（替代原来那行无条件 print）。

    **绝不抛**：观测面失败不得把业务请求打挂（与调用点原注释同口径）。
    """
    try:
        if DRYRUN_LOG_MODE == "off":
            return
        line = f"{tag} need={need} {method} {path} —— {why}"
        if _is_interesting(tag, method):
            print(f"[writegate][dryrun][interesting] {line}")
            return
        if DRYRUN_LOG_MODE == "all":
            print(f"[writegate][dryrun] {line}")
            return
        if DRYRUN_LOG_MODE == "writes" and method.upper() not in WRITE_METHODS:
            return
        print(f"[writegate][dryrun] {line}")
    except Exception:  # noqa: BLE001 —— 观测面绝不影响准入
        return

#: 2026-11-07 用户裁定：**共享 token 兼容面已删除**。请求凭据只有两种：
#: ① 浏览器 —— HttpOnly 会话 Cookie `hub_session`（/api/users/login 种下）；
#: ② 机器 —— HTTP Basic（同一份用户名+密码）。
#: `x-hub-token` / `x-term-token` / `?token=` 一律不再接受（任何残留调用点都是 bug，
#: 不是"兼容期"）。2026-11-07 C 档：设置写端点已收口到同一登录闸门，
#: HUB_PASSCODE / TERM_TOKEN 两套共享口令全部废弃，全站单一认证面。

#: 不经过本闸门的写路由，**每条必须自带鉴权**，理由写死在这里。
#: 2026-11-07 C 档：设置写端点（model / github / term-token）已全部收回登录闸门，
#: 原来的 HUB_PASSCODE 自校验与对应豁免一并删除；只剩下面三条，都是「不豁免就自锁死」。
EXEMPT_PREFIXES: Dict[str, str] = {
    "/telemetry/events/":
        "hook.py 自带方案：设了 HOOK_AUTH_TOKEN 必须 Bearer；未设则只允许回环来源。",
    "/api/users/login":
        "密码登录端点：自带密码校验（错→401）+ 进程内限速（连败 5 次锁 60s）。"
        "若被 write_gate 当普通写端拦掉，未登录用户永远进不来＝自锁死。"
        "它只签发用户自己的会话 Cookie，不碰其他用户面；改密走 /api/users/{name}/password（需已登录，不豁免）。",
    "/api/users/logout":
        "退出端点：只吊销请求自带 Cookie 对应的会话并清 Cookie，幂等。"
        "未登录也必须能调（否则会话过期后前端连「退出」都做不到）。",
    "/api/term/status":
        "终端进度上报（2026-12-06）：端点自带鉴权 —— per-session 随机 token"
        "（X-Hub-Term-Token，只存在于该会话子进程 env）+ 回环来源，两道同时判。"
        "作用域只有一个展示字段：不能建/杀会话、不接受命令，拿到 token 也越不出自己那条。",
}


def exempt_reason(path: str) -> Optional[str]:
    for p, why in EXEMPT_PREFIXES.items():
        if path.startswith(p):
            return why
    return None


def decide(method: str, path: str, identity: bool, users_ready: bool) -> Tuple[str, str]:
    """纯判定，便于 L0 空 HOME 下取证。返回 (verdict, reason)。

    `identity`：本次请求是否已解析出登录用户（Cookie 会话或 HTTP Basic）。
    `users_ready`：用户库是否可用（不可用 ⇒ 503，而不是把所有人的写操作放行）。

    fail-closed 的两处细节：
      · 用户库不可用 → 503 而不是放行（"不知道该不该信"不等于"可以写"）；
      · 拒绝原因里绝不回显任何凭据。
    """
    if method.upper() not in WRITE_METHODS:
        return "allow", "非写方法"
    why = exempt_reason(path)
    if why:
        return "exempt", why
    if identity:
        return "allow", "登录用户（Cookie 会话 / HTTP Basic）"
    if not users_ready:
        return "misconfig", "用户库不可用，写端点一律拒绝（fail-closed）"
    return "deny", "未登录（须 hub 会话 Cookie 或 HTTP Basic）"


def decide_req(request, method: str = "") -> Tuple[str, str]:
    """给各模块「保险带」用的一行式封装：自己解析身份，不再接受共享 token。

    `method` 留空则用请求自身的；导出/审计这类「GET 也算数据外流」的端点显式传
    "POST"，保持改动前「强制按写方法判」的语义。
    """
    try:
        ok = identity_ok(request)
    except Exception:  # noqa: BLE001
        ok = False
    try:
        import db as _db
        ready = _db.is_open()
    except Exception:  # noqa: BLE001
        ready = False
    return decide(method or request.method, request.url.path, ok, ready)


#: 读端点令牌门（v0.13.192 / P0，方案 AgentHub优化设计方案.md §6.6）。
#: `_is_loopback` 与 `_READ_TOKEN_ALLOW` 由 main.py 注册前注入（同 CSP_REPORT 的
#: 注入模式，避免本模块 import main）。
_is_loopback = lambda host: host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "::ffff:0:0:0:0:0:0:1")  # noqa: E731
_READ_TOKEN_ALLOW: set = set()
READ_TOKEN_DISABLED = False

#: 非回环读请求的 401 体：detail 给人话（为什么 + 下一步），横幅按 detail 渲染，
#: 两个字段给前端程序化判断（main.health() 复用同一判断，见 read_banner_state）。
READ_DENY_BODY = {
    "detail": "读端点需要登录：非本机访问须先在 hub 登录（浏览器）或带 HTTP Basic（脚本）。本机 127.0.0.1 保持匿名（保持一个版本）。",
    "read_auth_required": True,
    "reason": "non-loopback-anonymous",
}


#: 显式信任本地反代时才允许带转发头的请求享受回环匿名（默认不信任：
#: 本地反代会把外网请求伪装成 127.0.0.1，转发头是唯一线索）。
TRUST_PROXY = os.environ.get("HUB_TRUST_PROXY", "") == "1"
_FORWARD_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")


def has_forward_headers(headers) -> bool:
    try:
        return any(headers.get(h) for h in _FORWARD_HEADERS)
    except Exception:
        return False


def read_verdict(client_host: str, path: str, identity: bool,
                 users_ready: bool, forwarded: bool = False) -> Tuple[str, str]:
    """读令牌门纯判定（便于 L0 空 HOME 取证，同 decide 的形态）。返回 (verdict, reason)。

    verdict："allow" / "deny" / "misconfig"。
      · 回环来源 → allow（本地脚本/探针/嵌页零改动，保持一个版本）；
      · 非回环 + 已登录（Cookie/Basic）→ allow；
      · 非回环 + 未登录：用户库不可用 → misconfig（503，与写门同口径），否则 deny（401）。
    """
    if READ_TOKEN_DISABLED:
        return "allow", "HUB_READ_TOKENS=0 整门关闭"
    if _is_loopback(client_host or "") and not (forwarded and not TRUST_PROXY):
        return "allow", "回环来源保持匿名"
    if any(path.startswith(p) for p in _READ_TOKEN_ALLOW):
        return "allow", "读放行前缀"
    if identity:
        return "allow", "登录用户（Cookie 会话 / HTTP Basic）"
    if not users_ready:
        return "misconfig", "用户库不可用，非回环读端点一律拒绝（fail-closed）"
    return "deny", "非本机访问读端点须先登录（Cookie 会话 / HTTP Basic）"


def read_banner_state(client_host: str, path: str, identity: bool, users_ready: bool) -> dict:
    """`/health` 内嵌字段：前端工作台据此渲染红色横幅。只报判定结果，不回显凭据值。"""
    verdict, reason = read_verdict(client_host, path, identity, users_ready)
    if verdict == "allow":
        return {"state": "ok", "reason": None}
    return {"state": "locked" if verdict == "deny" else "misconfig", "reason": reason}


async def read_gate(request, call_next):
    """读端点门中间件。Starlette 后注册者最外层 ⇒ 注册在 write_gate 之前、
    csp.middleware 之后 ⇒ csp 头覆盖它回 401，顺序安全。

    2026-11-07 用户裁定：浏览器身份 = Cookie 会话（用户名+密码登录后由
    /api/users/login 种下），机器身份 = HTTP Basic（同样用户名+密码）。
    **共享 token（x-hub-token / x-term-token / ?token=）已整体删除**，不再有兼容分支。

    放行面：非 GET 方法（写由 write_gate 管）；`/`（嵌页入口，CSP 报告/脚本同源依赖）；
    `/health`（自证+探针）；`/static/`（页面自举，无数据面）；`/api/csp/report`；
    以及 `_READ_TOKEN_ALLOW`（main 注入：`/api/settings/model/catalog` 等无凭据也能读的公共面，
    逐条写理由，同 EXEMPT_PREFIXES 纪律）。其余 GET 按「身份 → 回环」依次判。
    """
    if request.method != "GET":
        return await call_next(request)
    path = request.url.path
    host = request.client.host if request.client else ""
    # 公共面先放行：静态资源每页几十个请求，不该为它们查会话表。
    # /api/meta = 协议能力协商「握手前发现端点」（同 t3code /.well-known/t3/environment
    # 的公开语义）：只回 protocol/capabilities/version，不含凭据与数据面，故与 /health
    # 同级全来源匿名可达——非回环客户端须先读到它才能决定降级，未登录也必须能取。
    if (path in ("/", "/health", "/api/csp/report", "/api/meta") or path.startswith("/static/")):
        return await call_next(request)
    # Cookie / Basic 身份（浏览器与脚本的同一份用户名+密码）
    urow = None
    uperms = None
    try:
        import users as _users_ident
        urow, uperms, _how = _users_ident.identity_of(request)
    except Exception:  # noqa: BLE001 —— 用户库不可用不许把读面全打挂
        urow, uperms = None, None
    if urow is not None:
        request.state.actor = "user:" + urow.get("username", "?")
        request.state.user = urow
        request.state.user_perms = uperms
        return await call_next(request)
    try:
        import db as _db_r
        users_ready = _db_r.is_open()
    except Exception:  # noqa: BLE001
        users_ready = False
    verdict, reason = read_verdict(host, path, False, users_ready, forwarded=has_forward_headers(request.headers))
    if verdict == "allow":
        request.state.actor = "user:reader"
        # 匿名放行（回环 / 公共读前缀）⇒ 没有身份。
        # 2026-11-07：此前这里塞了一个 legacy 全模块伪用户，导致
        # /api/users/whoami 对匿名访客也回 username=legacy ⇒ 登录闸门
        # 把未登录当成已登录，直接放行工作台（刷新后绕过登录页）。
        request.state.user = None
        request.state.user_perms = None
        return await call_next(request)
    status = 503 if verdict == "misconfig" else 401
    print(f"[readgate] {status}：GET {path} 来源={host or '?'} —— {reason}")
    body = dict(READ_DENY_BODY) if verdict == "deny" else {"detail": reason, "read_auth_required": True, "reason": "misconfig"}
    return JSONResponse(body, status_code=status)




def identity_ok(request) -> bool:
    """本请求是否已有登录身份（Cookie 会话 / HTTP Basic）。
    供各模块的「保险带」复用（api_sessions/audit/prefs/cloudcli 都在
    全局 write_gate 之外再显式判一次）：有身份就放行，没有再走旧凭据判定，
    避免这些二级闸门把已登录用户的请求重新打回 401。"""
    try:
        import users as _users
        u, _p, _how = _users.identity_of(request)
        return u is not None
    except Exception:  # noqa: BLE001
        return False


def actor_of(request) -> str:
    """从 request.state 取审计身份；取不到 → "system"（后台循环/内部调用）。

    **绝不抛**：审计身份缺失不许把业务请求打挂（审计是附加价值，不是准入条件）。
    """
    try:
        a = getattr(getattr(request, "state", None), "actor", "")
        return a or "system"
    except Exception:  # noqa: BLE001
        return "system"


async def write_gate(request, call_next):
    """注册进 main.py。Starlette 里**后注册的中间件在最外层**，所以本闸门先于
    api_rate_limit 执行：被拒的请求不该占用限流预算，也不该走到 handler 产生副作用。

    P1-2 在「凭据已过」之后再加一态：`allow` 但落在 ASK 面 ⇒ 回 202 + 预览，**不执行**；
    带有效一次性票据（且参数摘要一致）才放行（Commit）。ASK 面 = 内置高危类别
    （默认开，`HUB_ASK_HIGH_RISK=0` 关）+ `HUB_ASK_PREFIXES` 自定义前缀。
    """
    method = request.method
    path = request.url.path
    # 2026-11-07 用户裁定：写请求只认 Cookie 会话 / HTTP Basic；
    # 共享 token（x-hub-token / x-term-token / ?token=）已整体删除。
    ureq = None
    uperms_req = None
    try:
        import users as _users_ident
        ureq, uperms_req, _how = _users_ident.identity_of(request)
    except Exception:  # noqa: BLE001
        ureq, uperms_req = None, None
    try:
        import db as _db_w
        users_ready = _db_w.is_open()
    except Exception:  # noqa: BLE001
        users_ready = False
    verdict, reason = decide(method, path, ureq is not None, users_ready)
    if verdict in ("allow", "exempt"):
        actor = ("user:exempt" if verdict == "exempt"
                 else ("user:" + ureq["username"] if ureq else "user:anonymous"))
        request.state.actor = actor
        if verdict == "allow":
            # P0-2 干跑（2026-11-09）：只算「若 enforce 会怎样」，绝不改变准入。
            # 现阶段所有会话 scopes=NULL ⇒ 一律 legacy，先取真实分布，P0-3 才切 enforce。
            _scopes_parsed = None
            try:
                import authz
                import users as _users_dry
                _raw = ureq.get("scopes") if ureq else None
                _scopes_parsed = _users_dry.parse_scopes(_raw)
                _tag, _need, _why = authz.dryrun_verdict(method, path, _scopes_parsed)
            except Exception:  # noqa: BLE001 —— 观测面失败绝不打断业务
                _tag, _need, _why = "error", None, "干跑解析异常"
            _dry_log(_tag, _need, method, path, _why)
            # P0-3 enforce（默认关）：HUB_AUTHZ_ENFORCE=1 才生效；强制范围为
            # authz.enforce_verdict 的声明命中（粗/细 scope 任一命中即放行），
            # 未声明 unscoped 端点仍放行。判定异常：关键端点 fail-closed（T1-04，
            # 回滚开关 HUB_AUTHZ_FAILCLOSED=0），其余 fail-open 并计次暴露 healthx。
            _enabled = False
            try:
                import os as _os
                import authz as _authz_e
                _enabled = _os.getenv("HUB_AUTHZ_ENFORCE", "0") == "1"
                # P6 修正（2026-12-08 事故）：enforce 只能管**写方法**。
                # 事故经过：enforce 原本对所有 "allow" 请求都跑（GET 也走 allow 分支），
                # enforce 改为「NULL 一律拒」后，**连 GET /health 都 403** ⇒ 全站不可用
                # （探针、看护、前端轮询全挂）。根因是 here 从未判过方法。
                # 与 `decide()` 的「非写方法 → allow」保持同一口径：读面不受 scope 约束。
                if method.upper() in WRITE_METHODS:
                    _ok, _etag, _eneed, _ewhy = _authz_e.enforce_verdict(
                        method, path, _scopes_parsed, _enabled)
                else:
                    _ok, _etag, _eneed, _ewhy = True, "read", None, "读方法不受 scope 约束"
            except Exception as _exc:  # noqa: BLE001
                # T1-04 分阶段：enforce 开启且关键端点且未回滚 ⇒ fail-closed；
                # 其余情况保持 fail-open（只计数 + 审计）。
                _fc = bool(_enabled and fail_closed_enabled() and is_critical_path(path))
                if _fc:
                    _ok, _etag, _eneed, _ewhy = False, "error_failclosed", None, \
                        "enforce 判定异常（关键端点 fail-closed）"
                else:
                    _ok, _etag, _eneed, _ewhy = True, "error", None, "enforce 判定异常（fail-open）"
                # 只计次 + 结构化审计（无异常正文，避免凭据/路径参数泄露）。
                with _ENFORCE_ERR_LOCK:
                    _ENFORCE_ERRS[type(_exc).__name__] += 1
                try:
                    log.warning(
                        "authz_enforce_error",
                        extra={
                            "event": "authz_enforce_error",
                            "method": method,
                            "path": path,
                            "actor": actor,
                            "exc_type": type(_exc).__name__,
                            "fail_closed": _fc,
                        },
                    )
                except Exception:  # noqa: BLE001 —— 审计面失败绝不打断业务
                    pass
            if not _ok:
                if _etag == "error_failclosed":
                    print(f"[writegate][enforce] 503 {method} {path} —— {_ewhy}")
                    return JSONResponse({"detail": "鉴权判定异常，关键端点已拒绝（fail-closed）",
                                         "tag": "error_failclosed"}, status_code=503)
                print(f"[writegate][enforce] 403 need={_eneed} {method} {path} —— {_ewhy}")
                return JSONResponse({"detail": "该会话没有此操作的 scope 授权",
                                     "required_scope": _eneed}, status_code=403)
            ask = approvals.ask_reason(path, method)
            if ask:
                aid, tk = approvals.split_header(approval_header(request.headers.raw))
                raw = await read_body_raw(request)
                phash = approvals.params_digest(request.url.query, raw)
                ok, why = approvals.verify_and_consume(
                    aid, tk, method, path, actor, params_hash=phash)
                if not ok:
                    snippet = raw[:8192].decode("utf-8", "replace")
                    preview = approvals.build_preview(method, path, actor,
                                                      request.url.query, snippet, len(raw))
                    rec = approvals.create(method, path, actor, ask, preview,
                                           params_hash=phash)
                    print(f"[writegate] 202：{method} {path} ASK（{why}）审批 id={rec['id']}")
                    return JSONResponse({"detail": ask, "requires_approval": True,
                                         "approval": rec, "why": why}, status_code=202)
                # 票据已在中间件校验并消费：给下游 handler 留可核验的凭证标记，
                # 免得 handler 二次 verify_and_consume 撞「已消费」或绕开票据。
                request.state.approval_consumed = {
                    "id": aid, "method": method, "path": path, "actor": actor}
        # 身份注入：Cookie/Basic 已解析出 ureq ⇒ 直接用；exempt 面（自带口令的
        # 设置端点）没有会话身份，但仍要记 state.user 供审计读（admin 语义）。
        try:
            if ureq is not None:
                request.state.user = ureq
                request.state.user_perms = uperms_req
            else:
                request.state.user = {"id": 0, "username": "exempt", "display": "豁免端点",
                                      "is_admin": True, "created_at": "", "updated_at": ""}
                request.state.user_perms = None
        except Exception:  # 审计面失败不得打断业务（与 actor_of 同口径）
            request.state.user = None
            request.state.user_perms = None
        return await call_next(request)
    status = 503 if verdict == "misconfig" else 401
    print(f"[writegate] {status}：{method} {path} 来源={request.client.host if request.client else '?'}"
          f" —— {reason}")
    return JSONResponse({"detail": reason}, status_code=status)


def approval_header(headers: Iterable[Tuple[bytes, bytes]]) -> str:
    """取 `x-hub-approval` 头（P1-2）。没带 → 空串（⇒ 走 ASK 分支）。"""
    want = approvals.APPROVAL_HEADER.encode()
    for k, v in headers:
        if k.lower() == want:
            return v.decode("latin-1")
    return ""


async def read_body_raw(request) -> bytes:
    """读原始 body。Starlette 的 Request.body() 会缓存到 `_body`，
    BaseHTTPMiddleware 的 `_CachedRequest` 会用缓存重放给下游 handler，
    因此 ASK 面先读 body 再 `call_next` 不会抽干 receive。"""
    try:
        return await request.body()
    except Exception:  # noqa: BLE001
        return b""


async def read_body_preview(request, cap: int = 8192) -> Tuple[str, int]:
    """读一段正文做预览，返回 (截断后的文本, **原始字节数**)。"""
    raw = await read_body_raw(request)
    return raw[:cap].decode("utf-8", "replace"), len(raw)
