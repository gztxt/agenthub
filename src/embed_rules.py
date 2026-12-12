"""embed_rules.py — embed 桥纯函数块（T-31 自 embed_proxy.py 抽出）。

含两块：① Chromium <99 的 CSS @layer 压平（623-730 原块）；② listen_host
判定（原 1226-1389 块的纯判定 + 无状态探测叶子）。`embed_proxy.py`
re-export 全部名字保持导入面；`EmbedProxy` 类与泵/隧道等有状态部分不动。
`listen_host_for` 的两个运行时探测以参数注入（默认本模块叶子函数），
embed_proxy 侧保留同名包装，把模块全局的探测函数传进去 —— 既有测试
通过给 `embed_proxy._upstream_*` 赋值打桩的口径因此不变。
"""
from __future__ import annotations

import re

__all__ = [
    "_LAYER_TOKEN", "_CSS_HREF", "_CHROME_UA",
    "_needs_layer_flatten", "_bust_css_urls",
    "_css_skip_string", "_css_skip_comment", "_css_match_brace",
    "_flatten_layers", "_is_upgrade", "_is_compat_stylesheet",
    "_LOOPBACK_HOSTS", "_BIND_FLAGS",
    "_lan_ip", "_start_binds_wide", "_host_is_wide",
    "listen_host_for", "_listen_addrs",
    "_upstream_binds_wide", "_upstream_lan_reachable",
]

# ── Chromium <99 的 CSS 兼容：拆掉 @layer 外壳（2026-11-21）──────────────
# 病根（实测用户手机 WebView）：pi-web 0.17/0.18 用 Tailwind v4 出 CSS，**全部布局
# 工具类**（.flex / .h-full / .min-h-0 / .flex-1 / .overflow-y-auto…）都写在
# `@layer utilities{…}` 里。CSS 规范要求「不认识的 at-rule 连整块一起丢弃」，
# 而 @layer 是 Chrome 99 才有 ⇒ 老 WebView 把 utilities 层整段扔掉：
#   聊天记录容器没有 overflow、没有 flex-1/min-h-0，高度由内容撑开；
#   外层 body 又是 overflow:hidden ⇒ **会话内容永远划不动**（用户报障原文），
#   而同一份页面在桌面 Chrome 里完全正常。
# 版本证据（2026-11-20 18:20 本机日志）：页面报 `structuredClone is not defined`
# （Chrome 98 才有）⇒ WebView < 98；2026-11-21 日志里 `interactive-widget` 不被识别
# （Chrome 108 才有）⇒ < 108。两条独立证据都指向没有 @layer 的老引擎。
#
# 修法：只对「确实不支持 @layer」的 Chromium 生效——
#   1) `_bust_css_urls` 给文档里的 /_next/static/css/*.css 加 `?hubcss=1`：
#      Next 对这些资源发的是 `max-age=1y, immutable`，不换 URL 的话浏览器根本
#      不会回来请求，补丁永远到不了（缓存里那份仍是坏的）；
#   2) `_stylesheet` 对带该标记的 CSS 去掉 @layer 外壳（层序 = 源码顺序，
#      与作者写的顺序一致：properties → theme → base → utilities → 自定义 CSS）。
# 新浏览器请求里没有 hubcss=1 ⇒ 一个字节都不经过这里，零回归。
_LAYER_TOKEN = re.compile(rb"@layer\b", re.I)
_CSS_HREF = re.compile(rb'(?i)(href=")(/_next/static/css/[^"?]+\.css)(")')
_CHROME_UA = re.compile(rb"Chrome/(\d+)")


def _needs_layer_flatten(header: bytes) -> bool:
    """请求来自 Chromium <99（没有 @layer）⇒ 需要兼容改写。认不出引擎就不动。"""
    m = _CHROME_UA.search(header)
    if not m:
        return False
    try:
        return int(m.group(1)) < 99
    except ValueError:
        return False


def _bust_css_urls(body: bytes) -> bytes:
    """给 <link href="/_next/static/css/…"> 加 ?hubcss=1（只改这一种路径）。"""
    return _CSS_HREF.sub(rb"\1\2?hubcss=1\3", body)


def _css_skip_string(b: bytes, i: int, n: int) -> int:
    q = b[i:i + 1]
    i += 1
    while i < n:
        ch = b[i:i + 1]
        if ch == b"\\":
            i += 2
            continue
        if ch == q:
            return i + 1
        i += 1
    return n


def _css_skip_comment(b: bytes, i: int, n: int) -> int:
    j = b.find(b"*/", i + 2)
    return n if j < 0 else j + 2


def _css_match_brace(b: bytes, i: int, n: int) -> int:
    """b[i] == '{'，返回配对 '}' 的下标（跳过字符串与注释里的花括号）。"""
    depth = 0
    while i < n:
        if b[i:i + 2] == b"/*":
            i = _css_skip_comment(b, i, n)
            continue
        ch = b[i:i + 1]
        if ch in (b'"', b"'"):
            i = _css_skip_string(b, i, n)
            continue
        if ch == b"{":
            depth += 1
        elif ch == b"}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def _flatten_layers(css: bytes) -> bytes:
    """去掉 @layer 外壳，规则按源码顺序保留；`@layer a, b;` 这种声明直接删。

    只删「层」这一层抽象，不动任何选择器/声明——老引擎丢掉的正是这一层。
    幂等：没有 @layer 的 CSS 原样返回（同一对象）。
    """
    if b"@layer" not in css.lower():
        return css
    out = bytearray()
    i, n = 0, len(css)
    while i < n:
        if css[i:i + 2] == b"/*":
            j = _css_skip_comment(css, i, n)
            out += css[i:j]
            i = j
            continue
        ch = css[i:i + 1]
        if ch in (b'"', b"'"):
            j = _css_skip_string(css, i, n)
            out += css[i:j]
            i = j
            continue
        m = _LAYER_TOKEN.match(css, i)
        if m:
            j = m.end()
            # 跳层名（`@layer utilities{` / `@layer a, b;`）：到第一个 { 或 ; 为止。
            while j < n and css[j:j + 1] not in (b"{", b";"):
                j += 1
            if j < n and css[j:j + 1] == b"{":
                end = _css_match_brace(css, j, n)
                out += _flatten_layers(css[j + 1:end])
                i = min(end + 1, n)
                continue
            k = css.find(b";", j)          # 声明式 `@layer a, b;`
            i = n if k < 0 else k + 1
            continue
        out += ch
        i += 1
    return bytes(out)


def _is_upgrade(header: bytes) -> bool:
    return b"upgrade:" in header.lower() or b"upgrade" in header.lower().split(b"\r\n", 1)[0]


def _is_compat_stylesheet(head_line: bytes, header: bytes) -> bool:
    """带 ?hubcss=1 的 .css 请求（只有老 Chromium 的文档会被 _bust_css_urls 改成这样）。"""
    if not head_line.upper().startswith(b"GET ") or _is_upgrade(header):
        return False
    parts = head_line.split(b" ")
    if len(parts) < 2:
        return False
    path, _, query = parts[1].partition(b"?")
    return path.lower().endswith(b".css") and b"hubcss=1" in query


def _lan_ip() -> str:
    """本机默认路由出口 IP（UDP connect 不发包，只让内核选路）。取不到返回空串。"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


#: 回环/未声明地址的字面量（比较前统一 strip("[]").lower()）
_LOOPBACK_HOSTS = {"", "127.0.0.1", "localhost", "::1"}
#: 起法里表达「监听地址」的旗标（opencode --hostname / zcode --host / reasonix --addr）
_BIND_FLAGS = ("--host", "--hostname", "--host-ip", "--addr", "--address",
               "--bind", "--listen")


def _start_binds_wide(start) -> bool:
    """起法里是否声明了「上游对局域网开放」。

    两条来源，按可信度排：
    ① `start["bind"]` —— 给 unit 式起法的显式声明。unit 的 ExecStart 在画像里读不到
       （pi-web 实际就是 `--hostname 0.0.0.0 --port 30141`），不声明就只能退回运行时
       探测；而按需拉起的 agent 在 hub 启动那一刻通常停着 ⇒ 探测必假死 ⇒ 桥永久锁
       回环（2026-11-02 pi 报障的同因，dsh 已于 v0.13.18x 改判）。
    ② `start["cmd"]` 里的监听旗标：`--host 0.0.0.0` / `--addr 0.0.0.0:8787` /
       `--host=192.168.5.102` 都算「上游自己就要对局域网开放」。
    """
    start = start or {}
    if _host_is_wide(str(start.get("bind") or "")):
        return True
    cmd = start.get("cmd") or []
    for i, a in enumerate(cmd):
        s = a if isinstance(a, str) else ""
        val = ""
        for flag in _BIND_FLAGS:
            if s == flag and i + 1 < len(cmd):
                val = str(cmd[i + 1])
            elif s.startswith(flag + "="):
                val = s.split("=", 1)[1]
        if val and _host_is_wide(val):
            return True
    return False


def _host_is_wide(val: str) -> bool:
    """`0.0.0.0` / `::` / `*` / 具体网卡（`192.168.x.x`、`host:port`）⇒ True。"""
    raw = (val or "").strip().lower()
    if raw.startswith("["):               # [::] / [::]:8080 / [::1]:8080
        raw = raw[1:].split("]", 1)[0]
    elif raw not in {"::"}:
        raw = raw.split(":", 1)[0]        # host:port 只取主机段
    if raw in {"0.0.0.0", "::", "*"}:
        return True
    return bool(raw) and raw not in _LOOPBACK_HOSTS


def listen_host_for(port: int, default: str = "0.0.0.0", *,
                    upstream_host: str = "", start=None,
                    binds_wide_probe=None, lan_reachable_probe=None) -> str:
    """桥监听地址 = 上游**会**有的可达面（不外扩暴露面）。

    2026-11-02 改判：旧实现只看「此刻从本机 LAN IP 连不连得上上游」，而按需拉起的
    agent 常态是停着的 —— hub 启动那一刻连不上就把桥**永久**锁在回环。实测后果：
    hub 于 2026-11-01 23:51 启动（dsh 已停），桥 :3202 绑 127.0.0.1，局域网访问
    `http://192.168.5.102:3202/` 恒 ERR_CONNECTION_REFUSED，而 `/ui-status` 判的是
    上游 3080（活着）⇒ 前端认为「就绪」、不挂覆盖层，用户看到的是一张裸的拒绝连接页。
    同批被绑死的还有 opencode/zcode/qoder/cloudcli（都是启动时停着的）。

    所以静态可达面优先、运行时探测兜底：
    ① 声明地址是具体网卡/通配（dsh 写死 192.168.5.102）⇒ 上游本来就是 LAN 可达；
    ② 起法里显式 `--host 0.0.0.0` 之类（opencode/zcode/reasonix）⇒ 同上；
    ③ 两者都没有（claude-mem / qoder 这类只绑回环的面板）⇒ 才连一次实测，
       连不上就保持 127.0.0.1，绝不把无鉴权面板经桥抬到局域网。
    探测拿不到 LAN IP 一律按回环处理：宁可 LAN 用不了，也不静默扩面。

    `binds_wide_probe` / `lan_reachable_probe`：运行时探测注入点，默认 None =
    用本模块的 `_upstream_binds_wide` / `_upstream_lan_reachable`。embed_proxy
    的同名包装把其模块全局里的探测传进来，使既有打桩口径不变（T-31）。
    """
    host = (upstream_host or "").strip().strip("[]").lower()
    if host in {"0.0.0.0", "::", "*"}:
        return default
    if host not in _LOOPBACK_HOSTS:
        return default
    if _start_binds_wide(start):
        return default
    # 静态监听面优先于运行时探测：上游 socket 绑在通配地址 ⇒ 它本来就对 LAN 开放，
    # 与「此刻 LAN IP 是否就绪」无关。探测只作最后兜底。
    # 反例（2026-11-06 报障「基础设施里面板端口变 3208 且打不开」）：主机 22:33:59 重启、
    # hub 22:34:26 起，比网络就绪早 ⇒ `_lan_ip()` 返空 ⇒ proxy-panel(:8083, 实绑 `*:8083`)
    # 被判成只绑回环，桥 :3208 永久锁 127.0.0.1，而前端把回环换成当前主机
    # （static/hub.js 的 lanUrl）⇒ 局域网访问恒 ERR_CONNECTION_REFUSED。
    binds_wide = binds_wide_probe or _upstream_binds_wide
    if binds_wide(port):
        return default
    lan_reachable = lan_reachable_probe or _upstream_lan_reachable
    return default if lan_reachable(port) else "127.0.0.1"


def _listen_addrs(port: int) -> set:
    """该端口此刻处于 LISTEN 的本地地址（/proc/net/tcp{,6} 的十六进制原文）。"""
    addrs = set()
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path, encoding="ascii", errors="replace") as fh:
                next(fh, None)
                for line in fh:
                    fields = line.split()
                    # sl local_address rem_address st ...
                    if len(fields) < 4 or fields[3] != "0A":
                        continue
                    addr, _, raw_port = fields[1].partition(":")
                    try:
                        if int(raw_port, 16) != port:
                            continue
                    except ValueError:
                        continue
                    addrs.add(addr.upper())
        except OSError:
            continue
    return addrs


def _upstream_binds_wide(port: int) -> bool:
    """上游是否绑在通配地址（0.0.0.0 / ::）。

    读内核监听表而不是连一次：监听面是 socket 的静态属性，开机早期网络栈未就绪
    也照样能读准。这条判据只回答「上游本来会不会被 LAN 访问到」，不放宽任何面板。
    """
    return bool(_listen_addrs(port) & {"00000000", "0" * 32})


def _upstream_lan_reachable(port: int) -> bool:
    """此刻从本机 LAN IP 能不能连上上游端口（只给 listen_host_for 的兜底分支用）。"""
    ip = _lan_ip()
    if not ip:
        return False
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        s.connect((ip, port))
        return True
    except OSError:
        return False
    finally:
        s.close()
