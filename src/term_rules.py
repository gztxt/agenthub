"""term_rules.py — 终端 URL 扫描纯函数块（T-31 自 term.py 抽出）。

只放纯函数与常量：无会话状态、无 IO、无 env 读取。`term.py` 顶部
re-export 全部名字，保持 `from term import X` / `term.X` 既有导入面不变。
`LINK_BYPASS_ENABLED` 总开关与 `_scan_auth_urls` 会话泵留 term.py 不动
（前者被 tests/test_term_touch_authurl.py::test_g3 按源码文本钉住）。
"""
import os
import re
import signal
from typing import List, Optional, Tuple
from urllib.parse import urlparse

__all__ = [
    "URL_SCAN_MAX", "URL_MIN_LEN",
    "AUTH_CUES_PRE", "AUTH_CUES_POST", "DEFAULT_AUTH_CUES",
    "AUTH_CUE_BACK_LINES", "AUTH_CUE_FWD_LINES", "AUTH_CHUNK_MAX",
    "strip_ansi", "_normalize_url", "_url_lines", "_join_wrapped_urls",
    "url_has_auth_cue", "auth_cue_for",
    "_scan_login_urls", "_scan_page_urls", "_scan_urls",
    "describe_exit",
]

URL_SCAN_MAX = 16384      # 扫描窗口上限（16KB）。够覆盖一屏多行，不会无界增长
URL_MIN_LEN = 20          # 短于此不像真的登录 URL（避免把 http://x 这类噪声弹出去）
#: 登录线索词（**准入条件**），分**方向**两类。取证来源：本机实测的真实 OAuth 提示
#: （`claude setup-token` v2.1.292）原文 —— "Browser didn't open? Use the url
#: below to sign in (c to copy)"；其余取自各 CLI 的 device-flow / OAuth 惯用文案。
#:
#: ★ 形状要求：**不许出现"光秃秃的单词"**（`auth` / `login` / `oauth` / `signin` /
#: `authenticate` 这类）。理由可证：这类词在技术文档与代码讨论里随处可见
#: （"the auth module"、"authenticate with the API"），一旦入表就等于把误报装回去。
#: 故一律要求带分隔（空格/连字符/冒号）的**短语**。
#: `tests/test_term_touch_authurl.py::test_e5` 把这条钉成可断言判据。
#:
#: ★★ 方向（v0.13.87 第二轮实测逼出来的）：线索词**自己就说明了 URL 在它的哪一侧**
#: —— "use the url **below**" 说的是"URL 在下面"。第一版不分方向、只看邻近窗口，
#: 于是影子实例里出现了可证伪的误报：`echo ... gateway http://127.0.0.1:3456/v1`
#: 的输出（URL 在**上**），被**下一行**那句 "Use the url below to sign in" 追认成登录。
#: 分方向后这个形状天然不成立 —— 前置线索不认它上方的 URL。
#: 故：PRE 表 = 线索必须在 URL **之前**（含同行）；POST 表 = 线索必须在 URL **之后**。
AUTH_CUES_PRE: List[str] = [
    "use the url below", "use this url", "sign in", "sign-in",
    "log in", "log in at", "login at", "log-in at",
    "please authenticate", "authenticate at", "to authenticate",
    "please authorize", "authorize access", "device code", "device auth",
    "verification code", "enter the code", "copy the code", "open this url",
]
#: 跟在 URL **之后**的线索（"打开上面这条"的语气）。
AUTH_CUES_POST: List[str] = [
    "press enter to open", "continue in your browser", "open_url:",
]
#: 兼容旧名字：`url_has_auth_cue` 未指定方向时按 PRE 表判（这是绝大多数提示的形状）。
DEFAULT_AUTH_CUES: List[str] = AUTH_CUES_PRE
#: 页面通道的正文判据：URL 必须与一句**讲人话**的行内文本同处一行。
#: 只认 ≥3 个字母/汉字的词 ⇒ "-> / --" 之类的符号行不会被当成人话。
_PAGE_TEXT_RE = re.compile(r"[A-Za-z\u4e00-\u9fff]{3,}")
# ANSI/VT 转义序列：CSI（含私有参数 ?>）、OSC（到 BEL 或 ST）、单字符 ESC 序列。
# OSC 尤其要紧 —— 很多 CLI 用 OSC 把超链接写进输出（OSC 8 ; url ; text ST），
# 不剥掉就会把 "8;;https://..." 当成 URL 弹出去。
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"      # OSC ... BEL / ST
    r"|\x1b\[[0-?]*[ -/]*[@-~]"                # CSI（含 ?private）
    r"|\x1b[@-Z\\-_]"                          # 两字符转义
)
# URL 尾随标点：终端输出里 URL 常直接跟句号/括号，去掉才是真 URL。
_URL_TRAIL = "()[]{}<>.,;:!?'\""
_URL_RE = re.compile(r"https?://[^\s\x1b\x07<>\"'`\\]+")
# 「合法 URL 字符」整行：用于判断下一行是否只是上一行 URL 的折行续接。
_URL_CONT_CHARS = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "-._~:/?#[]@!$&'()*+,;=%")


def strip_ansi(text: str) -> str:
    """剥掉 ANSI/VT 转义序列（纯函数，供单测直接喂值）。

    不剥会有两个真后果：① OSC 8 超链接协议里的 URL 被当正文扫出来（弹一堆假链接）；
    ② 光标定位/清行序列（\\x1b[2J、\\x1b[H）混在 URL 里，URL 就拼不完整。
    """
    return _ANSI_RE.sub("", text)


def _normalize_url(raw: str) -> Optional[str]:
    """清洗并校验单个 URL；不合格返回 None（调用方据此不播）。

    只放行 http/https —— pty 输出里的 file://、javascript: 之类一律不往浏览器送。
    两头都要剥标点：输出里 URL 经常被夹在 " (...)" 或 "<...>" 里，只 rstrip 的话
    前面那个 '(' 会留在串首，urlparse 直接解析不出 scheme ⇒ 整条被丢掉。
    """
    u = raw.strip().strip(_URL_TRAIL)
    if len(u) < URL_MIN_LEN:
        return None
    try:
        p = urlparse(u)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    return u


#: 登录线索的判定窗口（URL 所在行**之前/之后**各看几行）。
#: ★ 三层收紧都是实测逼出来的：
#:   ① v0.13.87 第一版把线索词与**整个 16KB 滚动窗口**比 ⇒ 真登录提示出现后，屏上
#:      **先前的**文档链接被追认为"登录"（影子实例实测连播 3 条误报）。真提示的线索
#:      就在 URL 邻近几行（claude setup-token 实测：上一段 2 行内），故窗口收到 ±10/3 行。
#:   ② v0.13.87 第二轮：只收窗口还不够 —— 线索词自带方向（"use the url below" =
#:      URL 在下面），不分方向时"上一行的普通地址 + 下一行的登录话术"这个形状照样误报。
#:      故最终判据是 `auth_cue_for()` 的方向表（见 AUTH_CUES_PRE/POST）。
#:   ③ v0.13.88：±10 行本身仍是**滚动窗口**的行数，一次线索播出即等于给其后 10 行
#:      上了毒（用户二次报障的实证）。收到 3，且窗口只取**本轮 PTY 读到的那一块**
#:      （`sess.last_chunk`），不再看整段 scrollback —— 换一块输出就清零。
AUTH_CUE_BACK_LINES = 3
AUTH_CUE_FWD_LINES = 3
#: 登录通道参与判定的**当前块**字节上限：单次 PTY 读可能有几十 KB，全喂给正则
#: 既废算力也没意义（线索必须紧邻 URL，取尾部即含最新输出）。
AUTH_CHUNK_MAX = 8192

#: 折行拼接的**反例排除**：shell 提示符行（`user@host:/path$`）的字符恰好全在
#: URL 续接字符集里，会被误当成上一行 URL 的续接（实测把提示符粘进 URL 尾巴，
#: 生成一个 404 链接）。这不是本批新增的缺陷，但本批重写该函数时有责任把它钉住。
_PROMPT_LINE_RE = re.compile(r"^[\w.\-]+@[\w.\-]+:.*[$#%>]$")


def _url_lines(buf: str) -> "List[Tuple[int, str, str]]":
    """逐行产出 `(行号, URL, 该行原文)`（纯函数）。

    保留**行号与整行原文**是 v0.13.87 的关键：登录线索词与正文判据都必须在
    「URL 邻近几行」这个范围内判定，只拿到裸 URL 就判不了 —— 原来只看「整个滚动
    窗口里有没有 URL」，与上下文无关，这正是误报的成因。
    """
    out: List[Tuple[int, str, str]] = []
    for idx, line in enumerate(buf.split("\n")):
        for m in _URL_RE.finditer(line):
            out.append((idx, m.group(0), line))
    return out


def _join_wrapped_urls(buf: str) -> "List[Tuple[int, str]]":
    """跨行拼接：终端按列宽硬折，长 URL 会被劈成两行（返回 `(行号, 候选)`）。

    正则逐行匹配只能拿到半截 ⇒ 半截 URL 打不开。做法：行内匹配到开头后，
    若后续行**整行都是合法 URL 字符**，就续接到上一行。提示符形状的行排除（见
    `_PROMPT_LINE_RE`）。
    """
    out: List[Tuple[int, str]] = []
    lines = buf.split("\n")
    for i in range(len(lines) - 1):
        head, nxt = lines[i].strip(), lines[i + 1].strip()
        if not head or not nxt:
            continue
        if not _URL_RE.search(head):
            continue
        if nxt.startswith("http"):
            continue
        if not all(ch in _URL_CONT_CHARS for ch in nxt):
            continue
        if _PROMPT_LINE_RE.match(nxt):        # 提示符不是 URL 的续接
            continue
        out.append((i, head + nxt))
    return out


def url_has_auth_cue(window: str, **kw) -> bool:
    """该窗口里有没有登录线索词（纯函数，保留给诊断/测试；播报判据见下）。

    方向不在这里判 —— 走 `auth_cue_for()`。本函数是「窗口里有没有任意线索」的
    粗判，用于排障时回答"这扇输出到底像不像在催登录"。
    """
    if "cues" in kw:
        cues = kw["cues"] or AUTH_CUES_PRE
        return any(k in window for k in cues)
    return any(k in window for k in AUTH_CUES_PRE + AUTH_CUES_POST)


def auth_cue_for(lines: List[str], idx: int, **kw) -> str:
    """返回**命中**的线索词（空串 = 没命中）。方向敏感，这是登录通道的真闸门。

    方向规则（v0.13.87 第二轮实测）：
      · PRE 表 —— 线索必须在 URL **之前**（含同行）：`lines[max(0,idx-BACK):idx]`
      · POST 表 —— 线索必须在 URL **之后**：`lines[idx+1 : idx+1+FWD]`
    为什么非要分方向：线索词自己就说明了 URL 在哪一侧，"use the url below" 说的是
    "URL 在下面"。不分方向时，影子实例实测出现：`gateway http://127.0.0.1:3456/v1`
    这条**在上一行**的普通地址，被**下一行**那句 "Use the url below to sign in"
    追认成登录链接（可证伪的误报）。
    """
    cues_pre = kw.get("cues_pre") or AUTH_CUES_PRE
    cues_post = kw.get("cues_post") or AUTH_CUES_POST
    back = "\n".join(lines[max(0, idx - AUTH_CUE_BACK_LINES):idx]).lower()
    fwd = "\n".join(lines[idx + 1:idx + 1 + AUTH_CUE_FWD_LINES]).lower()
    for k in cues_pre:
        if k in back:
            return k
    for k in cues_post:
        if k in fwd:
            return k
    return ""


def _scan_login_urls(buf: str, **kw) -> List[str]:
    """登录通道：URL 邻近**方向正确**的窗口里必须有线索词才认（v0.13.87）。

    返回**已归一化**的 URL 列表（跨行拼回来的那条也在内），调用方直接播。
    同行线索算 PRE（URL 与线索同处一行时，两种语气都说得通）。

    v0.13.88：`buf` 的**来源**是本通道判据的一部分 —— 泵只把**本轮那块**输出传进来
    （见 pump 里的 `sess.last_chunk`），不再传整段 scrollback。原因是可证伪的：
    传整段时，一次真登录提示会把其后 10 行输出整段毒化（用户二次报障）。
    """
    lines = buf.split("\n")
    cands: List[Tuple[int, str]] = [(i, u) for i, u, _l in _url_lines(buf)]
    cands += _join_wrapped_urls(buf)
    out: List[str] = []
    for idx, raw in cands:
        u = _normalize_url(raw)
        if not u or u in out:
            continue
        if not auth_cue_for(lines, idx, **kw):
            continue
        out.append(u)
    return out


def _scan_page_urls(buf: str) -> List[str]:
    """页面通道：URL 与一句**人话**同处一行 ⇒ 这是「用户想让你打开的页面」，不是登录。

    判据刻意与登录通道完全不同（v0.13.87）：无线索词要求，但要同行有 ≥3 字的正文词。
    这样既覆盖 `See https://github.com/openai/codex for details`（agent 给的参考页），
    又不会把「一整屏机器输出里的裸 URL」刷成弹窗 —— 后者的行里没有正文词。
    """
    out: List[str] = []
    for _idx, raw, line in _url_lines(buf):
        body = _URL_RE.sub("", line)
        if not _PAGE_TEXT_RE.search(body):
            continue
        u = _normalize_url(raw)
        if u and u not in out:
            out.append(u)
    return out


def _scan_urls(buf: str) -> List[str]:
    """所有候选 URL（登录 + 页面两条通道的并集，归一化后去重）。

    v0.13.87 起**仅供诊断/单测**，不再直接决定播报 —— 播报判据在
    `_scan_login_urls`（线索词准入）与 `_scan_page_urls`（正文词准入）里。
    保留本函数是因为「pty 里到底出现了哪些 URL」是排障时要看的第一手证据。
    """
    out: List[str] = []
    for _idx, raw, _line in _url_lines(buf):
        u = _normalize_url(raw)
        if u and u not in out:
            out.append(u)
    for _idx, raw in _join_wrapped_urls(buf):
        u = _normalize_url(raw)
        if u and u not in out:
            out.append(u)
    return out


# 内存耗尽时 bun/JSC 会**主动** abort：ASSERTION FAILED: MemoryExhaustion →
# JSC::LocalAllocator::allocateSlowCase 调 __builtin_trap() → ud2 → SIGILL。
# 内核只记一行 `trap invalid opcode`，终端上原本只显示「[会话结束]」⇒ 用户无从得知
# 是内存问题（2026-09-25 排查 opencode 菜单秒退时实测：dmesg + objdump + ulimit -v
# 三步才定性，全程 hub 没有任何提示）。SIGKILL 同理：可能是 OOM-killer 也可能是 hub 强杀。
_MEM_SUSPECT_SIGNALS = frozenset({signal.SIGILL, signal.SIGSEGV, signal.SIGBUS,
                                  signal.SIGABRT, signal.SIGKILL})


def describe_exit(status: Optional[int], hub_killed: bool = False) -> str:
    """把 waitpid 的 status 解成人话（纯函数，供单测直接喂值）。

    hub_killed：本进程是不是 hub 自己动的手（用户点 × / 空闲 TTL / 服务退出）。
    SIGKILL 与 SIGTERM 是**歧义信号** —— 既可能是内核 OOM-killer，也可能是我们自己发的。
    知道是自己发的就如实说，绝不把"用户主动关会话"渲染成"内存不足"吓人。

    返回**纯文本**片段（不含 ANSI，调用方自己包样式）；无信息时返回空串，
    调用方据此回落到原来的「[会话结束]」，绝不编造原因。
    """
    if status is None:
        return ""
    try:
        if os.WIFSIGNALED(status):
            sig = os.WTERMSIG(status)
            try:
                name = signal.Signals(sig).name
            except ValueError:
                name = f"signal {sig}"
            if hub_killed and sig in (signal.SIGTERM, signal.SIGKILL):
                return f"由 hub 主动终止（{name}）"
            hint = "（疑似内存不足）" if sig in _MEM_SUSPECT_SIGNALS else ""
            return f"被信号 {name}({sig}) 终止{hint}"
        if os.WIFEXITED(status):
            code = os.WEXITSTATUS(status)
            return "正常退出" if code == 0 else f"退出码 {code}"
    except (ValueError, OSError):
        return ""
    return ""
