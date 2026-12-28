"""实体画像注册表（P1：按本机实际运行情况判定，端口只作端点发现不作存在性判据）

kind 语义：
  agent    编码/对话智能体（claude/pi/jcode/hermes/qwenpaw/cloudcli）
  gateway  模型/消息网关（CCR/ccpocket）——非 Agent，无对话按钮
  service  系统服务（xray/proxy-panel/claude-mem/ai_manager/gotty...）——仅快捷方式
  memory   记忆后端（tdai）
  tool     工具容器（chromium/ollama）

检测三路合并（任一命中即 running）：/proc 进程正则、systemd user 单元、docker 容器。
CLI 型 Agent 无进程时按 which/单元存在 → installed（可拉起终端会话）。
"""
import boundary
import capabilities
import os
import re
import shutil
import time
from pathlib import Path
from typing import Dict, List, Optional

LAN_HOST_NOTE = "loopback 地址由前端按访问主机名改写"

# ── 外框统一注入代理（用户 09-20 选定方案 b）──────────────────────
# qwenpaw 自带 56px 顶栏（实测 h=56、sider=calc(100vh-64px)），跨源 iframe 下 hub 注不进
# 任何样式，而官方也没有 hideHeader/custom_css 钩子。hub 在进程内起一个本地反代，
# HTML 出栈前插一段 <style>（见 src/embed_proxy.py）。默认开；想回直连只需在 .env
# 写 EMBED_UNIFY=0 重启 hub，不必改代码。
EMBED_UNIFY = os.getenv("EMBED_UNIFY", "1") == "1"
EMBED_PROXY_PORT = int(os.getenv("EMBED_PROXY_PORT", "3103"))
QWENPAW_UI = ("http://127.0.0.1:%d" % EMBED_PROXY_PORT) if EMBED_UNIFY else "http://127.0.0.1:8088"

# 跨源嵌页 ⌘/Ctrl+K 桥（PT-20261101-09）：每个 embed 目标一个本地注入代理，
# 端口从 3200 起顺序分配（main.py 启动时填充）。表里没有该 id ⇒ 直连原地址。
# 关掉：EMBED_KEYS=0（只停桥，qwenpaw 的外框注入不受影响）。
EMBED_KEYS = os.getenv("EMBED_KEYS", "1") == "1"
EMBED_KEYS_BASE = int(os.getenv("EMBED_KEYS_BASE", "3200"))
EMBED_PROXY_MAP: Dict[str, str] = {}

# pi-web 的单口令文件（0600，内容即 PI_WEB_PASSWORD）。桥以 username=pi 代填 Basic
# （pi-web 的 middleware 硬编码只认 "pi"）。文件不存在 ⇒ 不注入（上游回 401）。
PI_WEB_SECRET_FILE = os.getenv("PI_WEB_SECRET_FILE", "/home/gztxt/.config/pi-web.secret")


def _panel_url(p: dict) -> Optional[str]:
    """返回面板浏览器 URL；`panel_key_env` 声明的密钥运行时从环境变量注入。

    为什么不把 `?k=...` 写进 PROFILES 源码：源码会被提交/打包/导出，凭据不能落盘。
    注入口：agenthub.service 的 Environment=MAGPIE_WEB_KEY（与 magpie.service 同值）。
    """
    url = p.get("panel")
    if not url:
        return url
    env_name = p.get("panel_key_env")
    if env_name:
        key = os.getenv(env_name, "").strip()
        if key:
            from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
            sp = urlsplit(url)
            q = parse_qsl(sp.query, keep_blank_values=True)
            if not any(k == "k" for k, _ in q):
                q.append(("k", key))
            url = urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(q), sp.fragment))
    return url


def embed_proxy_targets() -> List[Dict[str, object]]:
    """列出需要 ⌘K 桥代注入的 embed 上游（id / host / port）。

    与 `_entries()` 的生成条件**同源**：frame_deny 不出 embed、Basic 面板不出 embed。
    qwenpaw 排除：它的 ui 已经指向外框注入代理 :3103（那个实例另有 CSS 注入）。
    """
    from urllib.parse import urlsplit
    out: List[Dict[str, object]] = []
    # 必须遍历 all_profiles()（含注册表动态卡如 freehand）：旧版只走 PROFILES
    # ⇒ 扫描登记的 agent 永远不起桥，卡片嵌页直指 127.0.0.1:<端口> 被浏览器拒连。
    for p in all_profiles():
        if p.get("frame_deny"):
            continue
        ui = p.get("ui")
        if isinstance(ui, dict):          # 独立宿主（cloudcli :3010）由 discovery 注入 embed
            url = ui.get("url")
        elif isinstance(ui, str):
            url = ui
        else:
            url = None
        if not url and p.get("panel") and (not p.get("panel_auth") or p.get("bridge_secret")):
            url = _panel_url(p)
        # 动态端口（freehand web --daemon 由内核随机分配）：桥的上游地址必须现读
        # $FREEHAND_HOME/web.json，否则按配方里占位的 8199 起桥、永远连不上真后端。
        st = (capabilities.start_for(p["id"]) or {})
        sf = str(st.get("dynamic_port_file") or "")
        if sf:
            try:
                import json as _json
                live = str(_json.loads(Path(sf).read_text(encoding="utf-8")).get("url") or "")
                if live:
                    url = live
            except Exception:  # noqa: BLE001  读不到就回落配方静态地址
                pass
        if not url:
            continue
        sp = urlsplit(url)
        try:
            port = sp.port or (443 if sp.scheme == "https" else 80)
        except ValueError:
            continue
        if port == EMBED_PROXY_PORT:      # 已经在本进程的另一个代理上
            continue
        # `start` 一起带上：桥的监听面要按「上游会怎么绑」判，而 2026-11-02 之前的
        # 判据只看「此刻从 LAN 连不连得上」⇒ 停着的按需 agent 一律被锁在回环。
        out.append({"id": p["id"], "name": p.get("name") or p["id"],
                    "host": sp.hostname or "127.0.0.1", "port": port,
                    "start": ui_start_for(p["id"]),
                    # Basic 面板：桥拿到口令文件才肯出 embed（桥自己当门，见 embed_proxy）
                    # pi-web 走同一机制，但用户名固定 "pi" 且口令文件是本机生成的。
                    "secret": p.get("bridge_secret")
                              or (PI_WEB_SECRET_FILE if p["id"] == "pi" else ""),
                    "basic_user": (p.get("bridge_basic_user")
                                   or ("pi" if p["id"] == "pi" else "hub")),
                    # freehand web 的进程级 Bearer token 落在 $FREEHAND_HOME/web.json，
                    # 桥每次现读并代补 Authorization: Bearer（见 embed_proxy.py）。
                    "bearer_state_file": sf,
                    # 桥上游地址同样现读该状态文件：后端动态端口随重启变化，不能只在
                    # hub startup 固化一次（否则按占位 8199 起桥 ⇒ 502 上游不可达）。
                    "upstream_state_file": sf,
                    # pi-web 的文档页不认 Basic（middleware 只对 /api 取 Authorization），
                    # 必须补一枚服务端算出的会话 Cookie，否则 "/" 恒跳 /login。
                    "session_cookie": "pi_web_session" if p["id"] == "pi" else "",
                    # 上游自带登录、但能离线铸造会话 Cookie 的 agent（codebuddy）
                    "upstream_cookie_file": str(p.get("bridge_cookie_file") or ""),
                    # 2026-11-11 用户裁定：这套规则复用到**所有**原生界面。
                    # 凡是浏览器入口（agent 的 ui / service 的 panel），无论嵌入还是新窗口，
                    # 都必须经 hub 桥 ⇒ 桥自己是唯一鉴权面。因此桥要能在用户实际访问
                    # 的那张网卡上被连到（main.py 据此决定监听面），不能锁死在回环。
                    # 放开的安全前提由 main.py 保证：仅 hub_auth=1 时生效。
                    "browser_entry": True,
                    # 按 Host 判来源的上游：dsh 的 /api 围栏只认 loopback / 绑定地址 /
                    # --trusted-host。别的宿主用 Host 拼绝对跳转地址，跟着改写会把浏览器
                    # 送到上游内网地址 ⇒ 只点名 dsh / freehand，不做成默认。
                    # 2026-11-17：CCR 已下线，其 rewrite_host 配对一并删除。
                    # freehand web 校验 Host 必须等于上游绑定地址，否则 403
                    # `Not this server's host.`（2026-12-22 实测）；桥按现读端口改写 authority。
                    "rewrite_host": p["id"] in {"dsh", "freehand"}})
    return out


def _embed_proxy_url(pid: str, url: str) -> str:
    """把 embed 地址换成本地注入代理，**保留 path/query/fragment**
    （dsh 的 token 在 query、reasonix 的在 fragment；缺了哪段都是 401/白屏）。"""
    base = EMBED_PROXY_MAP.get(pid)
    if not base or not url:
        return url
    from urllib.parse import urlsplit
    sp = urlsplit(url)
    return (base + (sp.path or "/")
            + (("?" + sp.query) if sp.query else "")
            + (("#" + sp.fragment) if sp.fragment else ""))

# CodeBuddy Code 的 CLI：2026-11-09 起官方 native 安装落在 ~/.local/bin（2.181.0，
# 自带自更新）；WorkBuddy 包内 2.137.1 只剩桌面端与 :35431 原生界面在用。
# 终端入口仍写**绝对路径**：服务进程 PATH 不保证含 ~/.local/bin，而 term.py 的
# `which(cmd[0])` 对带目录分隔符的路径原样返回 ⇒ 绝对路径两路都走得通。
# 本地版缺失时回落包内旧版（宁可拉旧版，也不要 400「命令未在本机找到」）。
_LOCAL_CODEBUDDY = os.path.expanduser("~/.local/bin/codebuddy")
_BUNDLED_CODEBUDDY = "/opt/WorkBuddy/resources/app.asar.unpacked/cli/bin/codebuddy"
CODEBUDDY_CLI = os.getenv("CODEBUDDY_CLI") or (
    _LOCAL_CODEBUDDY if os.access(_LOCAL_CODEBUDDY, os.X_OK) else _BUNDLED_CODEBUDDY)

# 进程扫描缓存（一次 discovery 周期复用）
_proc_cache = {"ts": 0.0, "procs": []}

# ── 外部探测缓存（2026-10-05，v0.13.79）──────────────────────────────
# 为什么加：`/api/agents` 实测 57ms 里，`docker ps -a` 独占 16.5ms、`systemctl
# list-units` 独占 5.1ms（主会话 2026-10-05 实测），而前端每 30s 调一次、
# updateBadges 每 60s 又调一次 ⇒ 每分钟白烧 3 次同样的两个子进程。
# 与 `_proc_cache` 同档（3s）：短到用户感知不到状态陈旧，长到足以覆盖一次轮询。
#
# ⚠ **写路径必须绕过**（`force_fresh=True`）：`resources.kill_resource` 用
# `running_systemd_units()` 的结果把关 SIGTERM/SIGKILL（resources.py:325-327）——
# 若那里吃到陈旧缓存，可能**误杀已停的**或**拒杀刚起的**。读路径（列表/面板）
# 无此风险，故默认走缓存、由写路径显式声明要新鲜值。
_UNITSD_TTL_S = float(os.getenv("AGENT_PROBE_TTL", "3"))   # 与 _proc_cache 同档
_unitsds_cache = {"ts": 0.0, "units": None}
_docker_cache = {"ts": 0.0, "states": None}


def _cached(cache: dict, key: str, ttl_s: float, produce):
    """手搓 TTL 缓存（与 _proc_cache 同形）。

    刻意不抽公共类：全仓四种缓存形制（skill/vitals/gwprobe/_gz_cache），
    此刻统一它属于「批 9 延后」的重构范围，先让每处照抄自己那儿的范式。
    """
    import time
    now = time.monotonic()
    if cache[key] is not None and (now - cache["ts"]) < ttl_s:
        return cache[key]
    val = produce()
    cache["ts"] = now
    cache[key] = val
    return val


def list_processes() -> List[dict]:
    """[{pid, comm, cmdline}] —— /proc 只读，cmdline 截 300 字符"""
    import time
    now = time.monotonic()
    if now - _proc_cache["ts"] < 3:
        return _proc_cache["procs"]
    procs = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text().strip()
            cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="ignore")[:300]
            procs.append({"pid": int(entry.name), "comm": comm, "cmdline": cmd})
        except (OSError, ValueError):
            continue
    _proc_cache["ts"] = now
    _proc_cache["procs"] = procs
    return procs


# ── 本机自有地址（2026-10-24）─────────────────────────────────────────
# 为什么需要：卡片地址是**服务端**写死的字面量（dsh 更极端，只能绑一张具体网卡，
# 见 dsh.service 注释），可同一个 hub 会被三种方式访问：局域网 192.168.5.102、
# Tailscale 100.x / fd7a::、MagicDNS 名。服务端不知道浏览器走哪条路，只有前端知道
# `location.hostname`。于是后端把「本机自有地址清单」随 /api/agents 下发，
# 前端把 URL 里命中的自有地址换成当前访问主机名（static/hub/01-core-boot.js:lanUrl）。
# 口径：`ip -o addr show scope global` ⇒ 天然排除回环与 link-local；再排除容器网桥
# （docker0/br-/veth/…）—— 那些地址浏览器到不了，列进来只会制造假候选。
_OWN_ADDRS_CACHE: dict = {"ts": 0.0, "addrs": []}
_OWN_ADDRS_TTL_S = 60.0
_OWN_ADDRS_SKIP_IFACE = ("lo", "docker", "br-", "veth", "virbr", "lxc", "cni", "tun", "flannel")


def own_addrs() -> List[str]:
    """本机对外可达的 IPv4/IPv6 字面量（不含回环 / 链路本地 / 容器网桥）。

    只做「有哪些地址」的事实采集，不判断哪个地址此刻可达 —— 那是前端的事
    （它知道 location.hostname）。取不到就返回空表，前端退回旧行为（不替换）。
    """
    import time
    now = time.monotonic()
    if now - _OWN_ADDRS_CACHE["ts"] < _OWN_ADDRS_TTL_S:
        return _OWN_ADDRS_CACHE["addrs"]
    addrs: List[str] = []
    try:
        import subprocess
        r = subprocess.run(["ip", "-o", "addr", "show", "scope", "global"],
                           capture_output=True, text=True, timeout=3)
        for ln in r.stdout.splitlines():
            parts = ln.split()
            if len(parts) < 4:
                continue
            iface = parts[1].rstrip(":")
            if iface.startswith(_OWN_ADDRS_SKIP_IFACE):
                continue
            # 形如 `2: enp1s0-ovs    inet 192.168.5.102/24 brd … scope global …`
            fam = "inet" if "inet" in parts else ("inet6" if "inet6" in parts else None)
            if fam is None:
                continue
            addr = parts[parts.index(fam) + 1].split("/")[0]
            if addr and addr not in addrs:
                addrs.append(addr)
    except Exception:  # noqa: BLE001  ip 不在 / 超时 ⇒ 空表降级，不让 discovery 挂
        addrs = []
    _OWN_ADDRS_CACHE["ts"] = now
    _OWN_ADDRS_CACHE["addrs"] = addrs
    return addrs


def running_systemd_units(*, force_fresh: bool = False) -> set:
    """在跑的 systemd user 单元名集合（去 .service 后缀）。

    `force_fresh=True` 绕过缓存 —— **只有写路径该用**（见 `_unitsds_cache` 上方的
    警告：kill 路径拿陈旧值会误杀/拒杀）。读路径别传，保持零成本。
    """
    def _produce() -> set:
        import subprocess
        try:
            r = subprocess.run(["systemctl", "--user", "list-units", "--type=service",
                                "--state=running", "--plain", "--no-legend"],
                               capture_output=True, text=True, timeout=8)
            return {ln.split()[0].removesuffix(".service") for ln in r.stdout.splitlines() if ln.strip()}
        except Exception:  # noqa: BLE001
            return set()

    if force_fresh:
        return _produce()
    return _cached(_unitsds_cache, "units", _UNITSD_TTL_S, _produce)


# ── dsh Web UI 的带 token 地址（2026-10-23）─────────────────────────
# dsh web 的浏览器鉴权 token 是**进程级随机**：`packages/client/connection/src/browser-auth.ts`
# 里 `processLaunchToken()` 用 `randomBytes(32)` 生成，只在启动横幅打印一次，前端用
# `?token=` 换一个 HttpOnly、SameSite=Strict、最长 1 天的 cookie。推论三条：
#   ① token 不能写进本文件 —— 既是「凭据不落配置」，也会在每次 restart 后立刻失效；
#   ② 只能每次从服务日志取**最新一条**（每次启动都会多一条）；
#   ③ 取不到就退化为裸地址（服务没跑 / journal 滚掉），卡片仍出但打开会 401 ——
#      明确降级，不做「看起来能用其实打不开」。
# 直接读 journal 而不调 dshctl --url：后者要跑一遍完整脚本（实测 1~3s），
# 而 discovery 是每请求路径；缓存 30s，与 _UNITSD_TTL_S 同量级。
#
# ★ 必须按 **MESSAGE 来自哪个 PID** 过滤（2026-10-30 用户报障「dsh web authentication
#   required; reopen the URL printed by dsh web」）。旧实现只取日志里**最后一条**带
#   token 的行，而服务重启后横幅要等 4~8s 才打印（实测 12:49:17 Started → 12:49:21
#   才出 token）；这段窗口里"最后一条"仍是**上一个进程**的 token。浏览器拿死 token
#   去换 cookie 得到 401，页面上就是那句 "authentication required"，且这条死 URL 会被
#   缓存 30s、嵌页 `dataset.src` 不变就不再重载 ⇒ 用户只能自己重进一次。
#   判据：`journalctl -o json` 的 `_PID` 与 `systemctl show -p MainPID` **逐值相等**。
_DSH_URL_CACHE = {"ts": 0.0, "url": None, "state": "unknown", "pid": None}
_DSH_URL_TTL_S = 30.0
_DSH_URL_TTL_PENDING_S = 1.0   # 刚重启时按秒重试，别把「还没打印」缓存 30s


def _dsh_main_pid() -> Optional[int]:
    """dsh.service 当前主进程 PID；未运行 / systemctl 不可用 → None。"""
    import subprocess
    try:
        r = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value",
                            "dsh.service"], capture_output=True, text=True, timeout=5)
    except Exception:  # noqa: BLE001
        return None
    out = (r.stdout or "").strip()
    if not out.isdigit() or int(out) <= 0:
        return None
    return int(out)


_DSH_TOKEN_RE = r"https?://\S+\?token=[A-Za-z0-9._-]+"
_DSH_PENDING_MAX_S = 120.0   # 进程起了这么久还没打印横幅 ⇒ 当「读不到」而不是「还在起」


def _dsh_proc_age_s(pid: int) -> Optional[float]:
    """进程已运行秒数（/proc/<pid>/stat 的 starttime + /proc/uptime，不启子进程）。"""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            rest = f.read().rpartition(b")")[2].split()
        start_ticks = int(rest[19])                       # 第 22 字段（去掉 pid/comm 后第 20 项）
        with open("/proc/uptime", "r") as f:
            up = float(f.read().split()[0])
        hz = float(os.sysconf("SC_CLK_TCK"))
        return up - start_ticks / hz
    except Exception:  # noqa: BLE001
        return None


def _dsh_scan(pid: Optional[int] = None) -> "tuple[Optional[str], str]":
    """→ (带 token 的地址, state)。state 三档：

    - `ok`      找到**当前主进程**打印的地址（唯一可用于鉴权的地址）
    - `pending` 进程在跑但横幅还没打印（刚重启的那几秒）
    - `unknown` 取不到（unit 没跑 / journal 被 vacuum / 格式变了）—— 明确降级

    为什么用 `_PID=` 就地过滤而不是"读最近 N 行再挑"：dsh 的 Bot 会把日志刷得很密，
    固定 200 行的窗口随时可能把**本次启动**的横幅挤出窗口，于是"挑最后一条"挑到的是
    上一个进程的 token。`journalctl -u <unit> _PID=<MainPID>` 直接按字段过滤，
    窗口大小与日志密度都无关。
    """
    import subprocess
    if pid is None:
        pid = _dsh_main_pid()
    if pid is None:
        return None, "unknown"
    try:
        out = subprocess.run(
            ["journalctl", "--user", "-u", "dsh.service", "_PID=%d" % pid,
             "-n", "400", "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=8,
        ).stdout or ""
    except Exception:  # noqa: BLE001  取不到只降级，不能让整条 discovery 挂掉
        return None, "unknown"
    hits = re.findall(_DSH_TOKEN_RE, out)
    if hits:
        return hits[-1], "ok"
    age = _dsh_proc_age_s(pid)
    if age is not None and age <= _DSH_PENDING_MAX_S:
        return None, "pending"
    return None, "unknown"


def _dsh_token() -> "tuple[Optional[str], str]":
    import time
    now = time.monotonic()
    hit = _DSH_URL_CACHE
    ttl = _DSH_URL_TTL_S if hit["state"] == "ok" else _DSH_URL_TTL_PENDING_S
    if now - hit["ts"] < ttl:
        # 命中 `ok` 也必须复核 PID：服务重启后 30s 内缓存里还躺着**旧进程**的地址，
        # 直接吐出去就是那条必然 401 的死链接。pid 没变才能真正复用它。
        if hit["url"] is None or _dsh_main_pid() == hit["pid"]:
            return hit["url"], hit["state"]
    pid = _dsh_main_pid()
    url, state = _dsh_scan(pid)
    hit["ts"] = now
    hit["url"] = url
    hit["state"] = state
    hit["pid"] = pid
    return url, state


def _dsh_web_url() -> Optional[str]:
    """当前 dsh 进程的带 token 地址；拿不到（含"刚重启还没打印"）→ None。

    **绝不返回上一个进程的 token**：那是一个必然 401 的死地址，比裸地址更坏
    （裸地址至少一眼能看出没鉴权，死 token 会伪装成"地址是对的"）。
    """
    return _dsh_token()[0]


def dsh_token_state() -> str:
    """`ok` / `pending` / `unknown`，供 `/ui-status` 判「能不能现在就嵌」。见 _dsh_scan。"""
    return _dsh_token()[1]


def invalidate_ui_url(agent_id: str) -> None:
    """进程级 token 的地址缓存作废（dsh 的 30s 缓存 + capabilities 的 10s 缓存）。"""
    if agent_id == "dsh":
        _DSH_URL_CACHE["ts"] = 0.0
        _DSH_URL_CACHE["url"] = None
        _DSH_URL_CACHE["state"] = "unknown"
        _DSH_URL_CACHE["pid"] = None
    try:
        capabilities.invalidate_url(agent_id)
    except Exception:  # noqa: BLE001  缓存失效失败不该拦住启动流程
        pass


def docker_states(*, force_fresh: bool = False) -> Dict[str, str]:
    """{容器名: running|exited}"""
    def _produce() -> Dict[str, str]:
        import json as _json
        import subprocess
        out: Dict[str, str] = {}
        try:
            r = subprocess.run(["docker", "ps", "-a", "--format", "{{json .}}"],
                               capture_output=True, text=True, timeout=10)
            for ln in r.stdout.splitlines():
                try:
                    c = _json.loads(ln)
                    out[c.get("Names") or c.get("Name") or "?"] = \
                        "running" if "running" in (c.get("State") or "").lower() else "exited"
                except _json.JSONDecodeError:
                    continue
        except Exception:  # noqa: BLE001
            pass
        return out
    if force_fresh:
        return _produce()
    return _cached(_docker_cache, "states", _UNITSD_TTL_S, _produce)


# ── 原生界面启动器（v0.13.152；v0.13.156 起改由能力矩阵派生）──────────
# 为什么需要：2026-10-24「所有 agent 按需拉起」之后，各卡的原生界面常态是停着的。
# v0.13.151 把按钮复还了，但点开只有「目标界面未响应」覆盖层 —— **没有拉起的地方**，
# 用户只能自己去终端敲 systemctl（2026-10-25 报障「要使用原生界面 都没有拉起的地方」）。
#
# ⚠ v0.13.156：**这张表不再手工维护**。地址/端口/探针/起法收敛到
# `capabilities.UI_RECIPES` 一条记录，因为「手写 ui」「手写 UI_START」「手写 modelcfg」
# 三张表任何一张漏写都只表现为「又少一个按钮」，且不报错 —— 用户 10-25 第三次报同一事
# 就是这个机制。这里保留 `UI_START` 这个名字只为兼容旧调用点（api_agents / 测试）。
UI_START: Dict[str, dict] = {
    pid: r["start"] for pid, r in capabilities.UI_RECIPES.items() if r.get("start")
}


def ui_start_for(pid: str) -> Optional[dict]:
    """该 agent 的原生界面怎么起（无 Web UI / 常驻豁免的 agent 返回 None）。"""
    return capabilities.start_for(pid)


PROFILES: List[dict] = [
    # ── Agents ────────────────────────────────────────────────
    {"id": "claude", "name": "Claude Code", "kind": "agent",
     "detect": {"proc": [r"(^|/)claude( |$)", r"claude\.js", "@anthropic-ai/claude-code"]},
     "cli": "claude", "port": None,
     "ui": None,
     "terminal": {"cmd": "claude", "cwd": "/fs/1000/ftp/技术文档"},
     "chat": {"adapter": "claude"},
     "desc": "Anthropic 编码 Agent（CLI/TUI）；对话经 CCR；"
              "（v0.13.80 起 CloudCLI 独立原生界面已拆出为 cloudcli 子菜单，"
              "claude 卡保留纯终端+对话）"},
    {"id": "cloudcli", "name": "CloudCLI", "kind": "agent",
     "detect": {"systemd": ["cloudcli"]},
     "cli": None, "port": 3010,
     "ui": {"url": "http://127.0.0.1:3010", "port": 3010, "unit": "cloudcli", "label": "CloudCLI"},
     "terminal": None, "chat": None,
     # 2026-10-24 用户令「所有 agent 参考 omp 不长驻 按需拉起」：cloudcli 四单元
     # （cloudcli + lan/ts4/ts6 三个 socat 转发）已 stop+disable。停着时 dict ui 的
     # 端口探测不出按钮（discovery 既有机制）；启动命令写在这里当零代码入口。
     # 项目清单直读 auth.db 与服务活死解耦，照常可用。
     "desc": "Claude Code 的 Web 原生宿主 :3010（按需拉起，不长驻）：启动 "
             "systemctl --user start cloudcli；手机/Tailscale 访问另起 "
             "cloudcli-lan/ts4/ts6 三个转发单元；会话列表+项目直达面板读 auth.db，"
             "与服务活死解耦"},
    {"id": "pi", "name": "Pi Agent", "kind": "agent",
     "detect": {"proc": [r"next-server", r"(^|/)pi( |$)"], "systemd": ["pi-web"]},
     "cli": None, "port": 30141, "ui": "http://127.0.0.1:30141",
     # 2026-11-11 用户裁定「不要搞两套登录」：pi 的登录统一到 hub。
     # pi-web 自身口令停用、只绑回环（见 pi-web.service）；浏览器入口（嵌入/新窗口）
     # 一律走 hub 桥，身份只认 hub 会话 ⇒ 全链只有一个登录页。
     # 2026-11-11 第二批：该规则已推广到**所有**原生界面（见 embed_proxy_targets 的
     # browser_entry / main.py 的监听面），pi 不再是特例。
     "terminal": {"cmd": "pi", "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     # 2026-10-24 按需拉起，**2026-10-28 用户又改回常驻**（PT-20261028-02）：
     # 报障「pi 无法用 IP:30141 直接拉起，必须先到 agenthub 点，hub 挂了就全挂」
     # ⇒ `~/bin/agent-hub-watchdog.sh` 看护清单加回 pi-web|:30141 与 pi-web-relay|:8084，
     # idle 杀清单删 pi-web。现状：两单元 enabled + Linger=yes + 常驻（≈310MB）。
     # 卡片文字必须与 ps/ss 现状一致，不要再写「不长驻 / watchdog 已摘除」——那是 10-24 的旧态。
     "desc": "Pi Coding Agent：CLI（v0.85.1，默认交互 TUI）终端会话按需拉起；"
             "原生 Web 界面 :30141 **常驻**（2026-10-28 用户令改回，watchdog 看护中，"
             "IP:30141 可直接打开；2026-10-24 的按需方案已废止）"},
    # oh-my-pi（omp）：Pi 的 coding-first 分支。2026-10-24 用户令接入（按需拉起、不常驻）。
    # 与现役 pi 三处全不同 ⇒ 可并存零迁移：包名 `@oh-my-pi/pi-coding-agent`（现役是
    # `@earendil-works/pi-coding-agent`）、配置根 `~/.omp/`（现役 `~/.pi/`）、命令 `omp`。
    # 终端入口必须**绝对路径**：`~/.local/bin/omp` 是 /bin/sh 包装脚本（exec 绝对路径的
    # bun 1.3.14）—— omp 本体 shebang `#!/usr/bin/env bun`，服务 PATH 里没有 bun，
    # 与 pi 当年 `#!/usr/bin/env node` 撞系统 node v20 同族（见 child_env 注释）；
    # 包装后解释器不依赖 PATH。安装态 `/vol1/omp/npm-global`（独立 npm 前缀）。
    # detect 两条并存：包装脚本直调（`(^|/)omp`）+ 经 bun 跑 dist/cli.js
    # （`@oh-my-pi/pi-coding-agent`）。⚠ 不能只写 `pi-coding-agent`：pi-web 的包名是
    # `@earendil-works/pi-coding-agent`，漏了厂商前缀会把 pi-web 进程误判成 omp 在跑。
    # 无 ui/port：omp 不带 Web UI（有 RPC/ACP 模式，但 hub 终端卡只拉 TUI）；
    # 无常驻进程/unit，单进程 RSS 约 379 MB ⇒ 只按需拉起。
    # ★ 2026-10-24 用户令「所有 agent 参考 omp 不长驻 按需拉起」——本卡是全军口径的
    #   样板：终端入口 + 无 resident backend。cloudcli/pi/dsh/qwenpaw 四卡已按此整改，
    #   codebuddy 的 workbuddy 两单元经用户明示豁免（小程序通道+桌面 Electron 依赖）。
    {"id": "omp", "name": "oh-my-pi (omp)", "kind": "agent",
     "detect": {"proc": [r"(^|/)omp( |$)", r"@oh-my-pi/pi-coding-agent"]},
     "cli": None, "port": None, "ui": None,
     "terminal": {"cmd": "/home/gztxt/.local/bin/omp", "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "oh-my-pi：Pi 的 coding-first 分支（v18.12.6），TUI 按需拉起；模型走 "
             "~/.omp/agent/models.yml（provider ccr → CCR :3456）。增量能力："
             "LSP/DAP、浏览器/桌面自动化、子代理治理"},
    # dsh 自带 Web UI（上游 v1.6.0 起 dshctl 可托管为 systemd 单元）。
    # 2026-10-23：原来只有 B 档动态卡（ui 硬编码 None）⇒ 只能开终端，
    # 用户要"原生界面"又只能在嵌入式终端里手敲 `dsh web`，两次会撞 3080。
    # 现改为静态卡：ui 走 loopback，entries 里再用 _dsh_web_url() 换成带 token 的实时地址。
    # 动态发现那边不会重复出卡 —— _dynamic_cli_agents 的 covered 含本卡 id。
    # 2026-10-24 01:15（用户第三次报障，指出「调研显示可以使用终端」后**改判**）：
    # 上次的「没有 CLI 交互会话」只对了半句 —— DSH **本体不带**终端前端，但终端前端是
    # **外置插件形态**：`dsh plugin --profile tui add @tomowang/dsh-tui` 装好后
    # `dsh --profile tui` 就是全屏 TUI（MIT；peerDeps 钉 ^0.2.1-rc.2，与本机 0.2.1-rc.2 同版）。
    # 实测 2026-10-24 01:14：TUI 起界面 → bash 工具跑 `date -u +%FT%TZ` →
    # 回来 `2026-10-23T17:14:09Z`（文本+真工具调用双证据）。
    # ⇒ 恢复 term entry，命令**必须**是 `dsh --profile tui`：
    #   · 裸 `dsh` 仍会变成 `dsh web`（启动器 `case "${1:-web}"`）⇒ 抢 3080 后的端口、
    #     争写 `~/.dsh`（判例 252 §四.2），这条禁令不变；
    #   · 用绝对路径：服务 PATH 不保证含 ~/.local/bin（同 codex/CODEBUDDY_CLI 的做法）。
    # 前端 NO_TERM 同步清空（判例 253 的机制保留，只去掉 dsh 成员）。
    {"id": "dsh", "name": "DSH", "kind": "agent",
     "detect": {"systemd": ["dsh"], "proc": [r"(^|/)dsh( |$)"]},
     # 2026-11-12（用户令「agenthub 自适应」）：卡片种子地址改用**回环**。
     # 为什么：dsh 只绑一张具体网卡（拒绝通配），而该网卡地址由启动器每次按默认
     # 路由现算（2026-11-12 改，见 dshctl/dshctl.sh 的 dsh_detect_lan_ip）。把
     # `192.168.5.102` 写进卡片 = 换网段后既不在 own_addrs 里（lanUrl 不再改写）、
     # 桥的上游也指向失效地址，而 hub 自己不会因为换网自动重启。
     # 回环是唯一恒定的入口：dsh-lo（127.0.0.1:3080 → 现算上游）常驻转发，且
     # 01-core-boot.js 的 lanUrl 把 127.0.0.1 改写成 location.hostname ⇒ 局域网/
     # tailnet/本机三种访问都能落到各自的前端单元上。dsh 的 /api 围栏也认回环
     # （实测 Host: 127.0.0.1:3080 换 cookie 后 /api/config 回 404 = 已过围栏）。
     "cli": "dsh", "port": 3080, "ui": "http://127.0.0.1:3080",
     # 2026-10-30 改判：**不再** pin_host。dsh 拒绝通配地址、只 bind 一张具体网卡
     # （地址自 2026-11-12 起由启动器按默认路由现算，不再写死），原先用 ui_pin_host
     # 冻结地址来躲「127.0.0.1 访问 hub 时被改写成回环地址 ⇒ ERR_CONNECTION_REFUSED」
     # ——副作用是 tailnet 用户永远拿到局域网字面量，而 tailnet 侧没有该子网路由
     # ⇒ ERR_CONNECTION_TIMED_OUT（2026-10-30 用户报障）。
     # 正确形态是**三网各一层 socat**（dsh-lo / dsh-ts4 / dsh-ts6，全部 PartOf=dsh.service），
     # 让 lanUrl 的改写结果在任何网络都能落地：只有能连上的地址才配被改写。
     "ui_pin_host": False,
     "terminal": {"cmd": "/home/gztxt/.local/bin/dsh --profile tui",
                  "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "DeepSeek Harness：Web UI :3080 按需启动 systemctl --user start dsh"
             "（2026-10-24 起不长驻；dsh-ts4/ts6 转发单元 enabled 且 WantedBy=dsh.service，"
             "start dsh 会自动带起，**不要**单独 start）；token 进程级随机，由卡片实时注入，"
             "取不到时打开会 401"
             "+ 外置 TUI 终端（dsh --profile tui，@tomowang/dsh-tui）按需拉起"},
    {"id": "jcode", "name": "JCode", "kind": "agent",
     "detect": {"proc": [r"(^|/)jcode( |$)"]},
     "cli": "jcode", "port": None, "ui": None,
     "terminal": {"cmd": "jcode", "cwd": "/fs/1000/ftp/技术文档"},
     "chat": {"adapter": "jcode"},
     "desc": "编码 Agent（CLI/TUI），可终端拉起或经 CCR 对话"},
    {"id": "codex", "name": "Codex CLI", "kind": "agent",
     "detect": {"proc": [r"(^|/)codex( |$)"]},
     "cli": "codex", "port": None, "ui": None,
     # v0.13.82：必须带 --no-alt-screen。codex 的 TUI 默认发 \x1b[?1049h 进备用屏，
     # 而 xterm.js 的备用屏**按设计没有 scrollback** ⇒ 它自己的窗口永远没法向上滚动
     # 查看历史。pty 字节级实测（TERM=xterm-256color，codex 0.160.0）：
     # 默认 ?1049h 命中 1 次；加此开关后归零（同时鼠标捕获序列也一并消失）。
     # 官方 `codex --help` 原文："Disable alternate screen mode. Runs the TUI in
     # inline mode, preserving terminal scrollback history."
     # ⚠️ 已知不足（上游仍 open，故不能靠它单独收口）：#14277/#10331/#20063/#23651
     # 报告即便关掉备用屏，codex 在普通屏做整屏重画时仍可能丢 scrollback。
     # v0.13.83：前端改为**从根上吞掉 ?1049h**（03-agents-cards.js 的 termAltScreenBlock），
     # 备用屏这件事已不靠这个 flag 收口。此处**继续保留**——它让 codex 自己的输出落进主屏
     # scrollback（官方 flag 原文就是这句），且少一层无谓的「发了又被吞」。上面那条
     # 上游不足依然成立，与本 flag 无关。
     # 2026-12-06：cmd 由裸名改**绝对路径** ~/.local/bin/codex（wrapper）。原因：裸名经
     # profiles.which() → shutil.which 命中 child_env PATH 里**前置的 v24.22.3/bin/codex**
     # （0.172.0），而用户在终端里敲 codex 走的是 wrapper → ~/.npm-global/bin/codex
     # （0.170.0）⇒ hub 与终端跑的是**两个版本**。改绝对路径后与终端口径一致。
     # ⚠️ 依赖：wrapper 的 REAL 默认 ~/.npm-global/bin/codex（可用 CODEX_REAL_BIN 覆盖）。
     #    删掉 npm-global 那份会让 hub 的 codex 一起失效（wrapper exit 127）。
     "terminal": {"cmd": "/home/gztxt/.local/bin/codex --no-alt-screen", "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "OpenAI Codex CLI（TUI），经 CCR :3456（~/.codex/config.toml 托管 profile）→ 原生终端会话"},
    {"id": "hermes", "name": "Hermes", "kind": "agent",
     "detect": {"proc": [r"(^|/)hermes( |$)", "hermes"]},
     "cli": "hermes", "port": None, "ui": None,
     "terminal": {"cmd": "hermes", "cwd": "/home/gztxt"},
     "chat": None,
     "desc": "TUI Agent + 浏览器 Dashboard（`hermes dashboard` :9119）→ 原生终端会话 / 原生界面"},
    {"id": "grok", "name": "Grok CLI", "kind": "agent",
     "detect": {"proc": [r"(^|/)grok( |$)", r"(^|/)grok-native( |$)"]},
     "cli": "grok", "port": None, "ui": None,
     "terminal": {"cmd": "grok", "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "xAI Grok CLI（native TUI）；默认模型经本机网关 :3425（magpie）" +
             "（~/.grok/config.toml [models].default）→ 原生终端会话"},
    {"id": "agy", "name": "Antigravity CLI", "kind": "agent",
     "detect": {"proc": [r"(^|/)agy( |$)", r"magpie agy run"]},
     "cli": "agy", "port": None, "ui": None,
     # 2026-12-05：终端入口走 ~/.local/bin/agy-magpie（wrapper），不能直接 cmd="agy"。
     # term.py 用 execvpe 不经 shell，~/.bashrc 里的 magpie agy() 函数不会生效；且 hub
     # 服务 PATH 不含 ~/.local/bin，magpie agy run 找不到 agy。wrapper 前置 PATH 后 exec
     # magpie agy run（自带 GEMINI_API_KEY/GOOGLE_GEMINI_BASE_URL + --settings + --model），
     # agy 走本机 :3425，无需 Google 登录。精简 PATH 实测 --version 回 1.5.24。
     "terminal": {"cmd": "/home/gztxt/.local/bin/agy-magpie", "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "Antigravity CLI（agy 1.5.24）；TUI 即原生界面，终端经 magpie agy run 走本机网关 :3425"
             "（无需 Google 登录）→ 原生终端会话"},
    {"id": "qwenpaw", "name": "QwenPaw", "kind": "agent",
     "detect": {"proc": [r"qwenpaw app"]},
     "cli": None, "port": 8088, "ui": QWENPAW_UI,
     # 探活真实后端（不是注入代理 :3103）：前端「未响应」覆盖层与启动按钮
     # 都靠它判活，代理常驻会把停着的 qwenpaw 显示成活的。
     "ui_probe": "http://127.0.0.1:8088",
     "terminal": None, "chat": None,
     # 2026-10-24 按需拉起：qwenpaw + qwenpaw-ipv4（IPv4 socat 前端）两单元
     # stop+disable。ui 探针用画像 port 8088 而非注入代理 3103——代理在 hub
     # 进程内常驻，后端停了仍能连上，拿它判活会把死服务显示成活的。
     "desc": "QwenPaw 助理框架（本 Agent 宿主），WebUI :8088 按需启动 "
             "systemctl --user start qwenpaw（2026-10-24 起不长驻；"
             "IPv4 前端另起 qwenpaw-ipv4）" +
             ("；经 hub 注入代理 :%d 统一外框" % EMBED_PROXY_PORT if EMBED_UNIFY else "；直连（注入已关）")},
    {"id": "codebuddy", "name": "CodeBuddy Code", "kind": "agent",
     "detect": {"proc": [r"(^|/)codebuddy( |$)"]},
     "cli": None, "port": 35431, "ui": "http://127.0.0.1:35431",
     # 2026-11-11「所有原生界面复用 hub 登录」：:35431 自带一个 Login 密码页
     # （Tip: password is displayed when the server starts）。它的
     # `?password=xxx` 会种 gateway_session，且该值由口令确定性推导 ⇒ 生成一次
     # 存 ~/.config/codebuddy-web.secret（0600，内容即完整 Cookie），桥逐请求代发，
     # 用户不再看到第二套登录。口令变更需重跑生成（见 agent-knowledge/337）。
     "bridge_cookie_file": os.path.expanduser("~/.config/codebuddy-web.secret"),
     # 终端入口走 CODEBUDDY_CLI（默认 ~/.local/bin/codebuddy，2.181.0）：绝对路径
     # 对服务进程 PATH 与 term.py 的 `which(cmd[0])` 都是最稳口径。
     "terminal": {"cmd": CODEBUDDY_CLI, "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "WorkBuddy 包内捆绑 CLI（`codebuddy --serve`）的遥控 Web 界面 :35431" +
             "（" + LAN_HOST_NOTE + "）→ 原生会话；终端会话走 ~/.local/bin/codebuddy"
             "（2.181.0，自更新）；"
             "⚠ workbuddy-daemon/headless 两单元 2026-10-24 用户裁定**豁免**"
             "「不长驻」（小程序通道与桌面 Electron 依赖它们，停了手机端断）"},
    # QoderWake：Qoder 云端 Agent 的本地宿主。2026-10-24 用户报「不是所有 agent 都
    # 按需拉起」后实测抓出：`qoderwake __daemon`（PID 1359，845MB）+
    # `qodercli-wake --sdk`（PID 16085，205MB）两个进程长驻，QoderWake.service
    # enabled + Restart=always ⇒ 本仓画像此前**零登记**，10-24 全军整改没覆盖它。
    # 本卡按方案2补登：静态卡 id 取 `qoder`（压掉 B 档 CLI watchlist 的同 id
    # 动态卡，covered 机制见 _dynamic_cli_agents）；AGENT_PROBE 里 qoder 的
    # verify_argv（qodercli -p）会自动注入，无需重写。
    # detect 双路：unit 名大小写敏感（QoderWake 精确匹配，见 detect_status）；
    # proc 两条覆盖 daemon 与 SDK 唤醒进程（daemon 拉起的子进程，unit 停了它也没了）。
    # 终端入口绝对路径：qodercli 在 ~/.local/bin，服务 PATH 不保证含（同 dsh 做法）。
    {"id": "qoder", "name": "QoderWake", "kind": "agent",
     "detect": {"systemd": ["QoderWake"],
                "proc": [r"(^|/)qoderwake( |$)", "qodercli-wake"]},
     "cli": "qodercli", "port": 19820, "ui": "http://127.0.0.1:19820",
     "terminal": {"cmd": "/home/gztxt/.local/bin/qodercli",
                  "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "Qoder 云端 Agent 本地宿主：Web UI :19820 按需启动 "
             "systemctl --user start QoderWake（2026-10-24 起不长驻；原 "
             "enabled+Restart=always，daemon 845MB + qodercli-wake 205MB "
             "长驻且 hub 无登记）；CLI qodercli（v1.1.65）终端按需拉起；"
             "云端 agent API 走 openapi.qoder.sh"},

    # opencode：上游自带 Web 界面（v1 是 `opencode web`，**v2 是 `opencode serve`**），但此前只有 B 档动态终端卡
    # （ui 硬编码 None）⇒ 卡片上没有原生界面按钮（2026-10-25 用户报障
    # 「应该是有原生界面的都要显示原生界面按钮」横扫时补登）。改为静态卡：
    # ui/port 钉 :4096（命令见 UI_START，绑定 0.0.0.0 与 pi-web 同口径）。
    # 动态卡由 covered 机制压掉（id/cli 同名）。
    #
    # ⚠️ 2026-12-14 修（ac6f847 只改子命令名，界面仍然打不开）：
    #   ① `web` → `serve` 这一半是对的，但仅此不够 —— v2 `serve` 强制要服务端口令，
    #      默认每次启动**随机生成**（`OPENCODE_SERVER_PASSWORD=` 空值无效，2026-12-10 实测），
    #      只印在启动横幅 ⇒ 桥代发不了、嵌页稳定 401，重启一次就失效。
    #   ② 起法改为 `scripts/opencode-ui-start.sh`：固定口令文件（0600，不落 git）
    #      + 显式导出 + 起后自证（首页 200 且 Basic 打 /api/info 200）。
    #   ③ 桥侧配对：`bridge_secret` 指向同一口令文件、`bridge_basic_user="opencode"`
    #      （v2 的 Basic 用户名固定 opencode；实测 `opencode:<pw>`=200、`hub:<pw>`=401）。
    #      这也是「所有原生界面复用 hub 登录」这批的同一模式（proxy-panel/pi 同构）。
    {"id": "opencode", "name": "OpenCode", "kind": "agent",
     "detect": {"proc": [r"(^|/)opencode( |$)", r"opencode serve"]},
     "cli": "opencode", "port": 4096, "ui": "http://127.0.0.1:4096",
     "bridge_secret": os.path.expanduser("~/.config/opencode-ui.secret"),
     "bridge_basic_user": "opencode",
     "terminal": {"cmd": "opencode", "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "OpenCode v2.5.0：TUI 终端按需拉起；原生 Web 界面 :4096 由卡片「启动原生界面」"
             "按需起（`opencode serve --hostname 0.0.0.0 --port 4096`，服务端口令取自"
             " `~/.config/opencode-ui.secret`，不长驻）；默认模型走本机 magpie 网关 :3425"},

    # PicoClaw（2026-11-24 用户令接入）：Go 写的超轻量 Agent（Sipeed，MIT），
    # 本机安装态 /vol1/tools/picoclaw-0.3.1（`~/.local/bin/picoclaw` 软链，免 sudo 自更新），
    # 数据根 ~/.picoclaw（config v3 + workspace/skills 已接 技术文档/skills），
    # 默认模型走本机 magpie 网关 :3425（model_list 里的 `magpie` 一项，零新增凭据）。
    # 两条入口：
    #   · 终端 = `picoclaw agent`（自带上屏 TUI，按需拉起，不常驻；
    #     ⚠ 必须绝对路径：hub 服务 PATH 不含 ~/.local/bin，与 omp/codex 同款坑）。
    #   · 原生界面 = 上游 picoclaw-launcher :18800（dashboard 自带密码登录）。
    #     直接嵌会弹第二套登录 ⇒ 走 scripts/picoclaw-ui-start.sh 服务端登录一次 +
    #     bridge_cookie_file 注入会话 Cookie，用户侧只认 hub。
    # 无 systemd 单元（符合「agent 不长驻」军规）；gateway :18790 只接通道时才有，
    # 卡上不绑它（绑了会在通道常开时把卡片误亮成「界面在跑」）。
    {"id": "picoclaw", "name": "PicoClaw", "kind": "agent",
     "detect": {"proc": [r"(^|/)picoclaw( |$)", r"picoclaw-launcher"]},
     "cli": "picoclaw", "port": 18800, "ui": "http://127.0.0.1:18800",
     "terminal": {"cmd": "/vol1/tools/picoclaw-0.3.1/picoclaw agent",
                  "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     # 与 codebuddy 同款：桥把这枚 Cookie 注给上游，dashboard 不再二次登录。
     # 值随 launcher 进程变化 ⇒ 每次经卡片拉起都会由脚本重写（见 UI_RECIPES.start）。
     "bridge_cookie_file": "/home/gztxt/.config/picoclaw-dashboard.cookie",
     "desc": "PicoClaw：超轻量 Go Agent（v0.3.1）。终端 `picoclaw agent` 按需拉起；"
             "原生 Web 控制台 :18800 由卡片「启动原生界面」拉起"
             "（scripts/picoclaw-ui-start.sh，服务端登录后经 hub 桥嵌入，不长驻；"
             "绑 0.0.0.0，白名单 局域网 192.168.5.0/24 / VPN 100.64.0.0/10 / 172.16.0.0/22，"
             "非白名单源 403）；默认模型走本机 magpie :3425"},

    # nanobot（2026-11-24 用户令接入）：HKUDS 的 Python 个人 Agent（MIT，PyPI 包 nanobot-ai），
    # 安装态 /vol1/tools/nanobot-0.4.2/venv（python3.12；`~/.local/bin/nanobot` 软链），
    # 数据根 ~/.nanobot（config.json + memory + logs），workspace 指本工作区。
    # 模型走本机 magpie :3425 —— providers 里是**自定义 provider** `magpie`
    # （apiBase=http://127.0.0.1:3425/v1，无需鉴权，零新增凭据），
    # 模型名 `magpie/workbuddy/deepseek-v4.1-flash`：nanobot 只剥自己那段前缀
    # （registry.create_dynamic_spec 的 strip_model_prefixes），送到网关的仍是
    # `workbuddy/deepseek-v4.1-flash`。
    # 两条入口：
    #   · 终端 = `nanobot agent`（自带 TUI/对话，按需拉起，不常驻；绝对路径：hub 服务
    #     PATH 不含 ~/.local/bin 与 /vol1，与 picoclaw/omp 同款坑）。
    #   · 原生界面 = gateway 自带的 WebUI :18880（同进程还监听 gateway health :18796）。
    #     登录态是 URL fragment 的 bootstrapSecret ⇒ 起法走 scripts/nanobot-ui-start.sh，
    #     地址由 capabilities 的 url_token_fmt 拼成 `#/?bootstrapSecret=…`。
    # 无 systemd 单元（符合「agent 不长驻」军规）；gateway --background 由启动脚本按需拉起。
    {"id": "nanobot", "name": "nanobot", "kind": "agent",
     "detect": {"proc": [r"nanobot-gateway", r"venv/bin/nanobot( |$)"]},
     "cli": "nanobot", "port": 18880, "ui": "http://127.0.0.1:18880",
     "terminal": {"cmd": "/vol1/tools/nanobot-0.4.2/venv/bin/nanobot agent",
                  "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "nanobot：HKUDS 的轻量 Python Agent（v0.4.2，MIT）。终端 `nanobot agent` "
             "按需拉起；原生 WebUI :18880 由卡片「启动原生界面」拉起"
             "（scripts/nanobot-ui-start.sh → gateway --background，bootstrapSecret 经 hub 桥代注，"
             "不长驻；gateway health :18796）；默认模型走本机 magpie :3425"
             "（magpie/workbuddy/deepseek-v4.1-flash）"},

    # ZCode（2026-10-25 用户报「有原生界面就要修复」）：官方 CLI 发行包自带
    # `zcode --web`（Web client + Agent 同一命令）；本机 `~/.local/bin/zcode` 是
    # **源码 CLI 入口** dist/zcode.cjs，不含 --web 分流 ⇒ 扫描判 tui_only，卡片只剩终端。
    # 修复用源码仓自带的官方 runner 按发行包布局搭出 dist/zcode-web（web/server/agent
    # 三个链接 + 官方 bin/zcode.mjs），实测 `--web` 起服务后 / 返 200 text/html。
    # 静态卡压掉扫描登记的同 id 卡（_registry_profiles 的 seen 含 PROFILES id）。
    # detect 双路：runner（UI 起）与 zcode.cjs（TUI 会话）都算 running。
    {"id": "zcode", "name": "ZCode", "kind": "agent",
     "detect": {"proc": [r"zcode-web/bin/zcode\.mjs", r"zcode\.cjs"]},
     "cli": "zcode", "port": 3030, "ui": "http://127.0.0.1:3030",
     "terminal": {"cmd": "/home/gztxt/.local/bin/zcode",
                  "cwd": "/fs/1000/ftp/技术文档"},
     "chat": None,
     "desc": "ZCode（Z.AI 编码 Agent）：原生 Web 界面 :3030 由卡片「启动原生界面」"
             "按需起（官方 `zcode --web` 等价入口，源码仓 runner，不长驻）；"
             "TUI 终端同命令按需拉起；模型走自定义 provider"},

    # ── Gateways（非 Agent，仅快捷方式）──────────────────────
    # 2026-11-17 用户令：CCR 彻底下线，网关位由 magpie 接替。
    # magpie = 跨 agent 统一模型控制面 + 本地网关 :3425（用户级 systemd magpie.service，
    # magpie serve 纯 gateway），面板经 magpie web（需 MAGPIE_WEB_KEY）或 CLI 管理。
    {"id": "magpie", "name": "magpie Gateway", "kind": "gateway",
     "detect": {"proc": [r"magpie serve", r"/magpie-bin/magpie"], "systemd": ["magpie"]},
     # 2026-11-17：magpie serve --web 同进程提供网关 :3425 + web 面板 :3430。
     # 2026-12-17：key 不再写进源码；运行时从 MAGPIE_WEB_KEY 环境变量注入（panel_key_env）。
     "cli": "/vol1/magpie-bin/magpie", "port": 3425, "ui": None,
     "panel": "http://127.0.0.1:3430/", "panel_key_env": "MAGPIE_WEB_KEY",
     "desc": "跨 agent 统一模型网关 :3425 + web 面板 :3430（magpie serve --web，用户级常驻；provider 待手动添加）"},
    # 2026-11-17：Agent2API 面板只绑回环 :3065（AGENT2API_HOST=127.0.0.1）。不给画像则 hub
    # 无 embed entry、前端只能直连回环 ⇒ 远程浏览器指向用户自己机器 ERR_CONNECTION_REFUSED。
    # 补 panel 让 hub 桥（绑 0.0.0.0、hub 会话把门）自动建入口；插在 magpie 之后 ⇒ 桥端口顺延，
    # magpie 的 :3207 不变。面板自带独立登录，嵌入后在框内登录即可。
    {"id": "agent2api", "name": "Agent2API Gateway", "kind": "gateway",
     "detect": {"systemd": ["agent2api"]},
     "cli": None, "port": 3065, "ui": None, "panel": "http://127.0.0.1:3065/",
     "desc": "Agent2API 订阅/积分共享网关 :3065（用户级常驻，面板独立登录；小浣熊/CodeArts 等订阅在此聚合）"},
    # 2026-11-20 用户令：CCPocket Bridge 彻底下线删除。
    # 实测证据：服务 active 但 --public-ws-url 写死 ws://fnos.gztxt.asia:8765，
    # 而该域名已过期（dig 无解析）⇒ 手机侧连不上，是本机「服务活着、对外地址死」
    # 的典型形态。处置：unit stop+disable+rm、:8765 已关、健康探针同步摘除
    # （~/bin/service-health-check.sh 第 7 段），画像不再出卡。
    # ── Services / Memory / Tools（仅快捷方式）────────────────
    # 2026-11-07 用户裁定：xray / openrung 不再单独出卡，两个面板已并入 proxy-panel
    # （:8083 一个页面管订阅、节点池、双线切换、OpenRung 启停）。
    {"id": "proxy-panel", "name": "Proxy Panel", "kind": "service",
     "detect": {"proc": [r"proxy-panel/server.py"], "systemd": ["proxy-panel"]},
     "cli": None, "port": 8083, "ui": None, "panel": "http://127.0.0.1:8083",
     # 2026-11-02：server.py 回 401 + `WWW-Authenticate: Basic`，而浏览器**不在跨源
     # iframe 里弹**认证框 ⇒ 嵌页只显示上游的 `auth required`（用户报障「3208 没有登录
     # 框、直接报错」）。`bridge_secret` 指向面板口令文件 ⇒ 桥自己做登录页并在登录后
     # 代补 Authorization（见 src/embed_proxy.py 的 LOGIN_HTML 段），所以这里仍出 embed。
     "panel_auth": "basic",
     "bridge_secret": os.path.expanduser("~/.config/proxy-panel.secret"),
     "desc": "代理面板（融合）：xray 订阅/测速/节点池 + 双线切换（Xray ↔ OpenRung）+ OpenRung 启停 :8083"},
    {"id": "tdai", "name": "TDAI Memory", "kind": "memory",
     "detect": {"docker": ["tdai-memory-core"], "proc": []},
     "cli": None, "port": 8420, "ui": None, "panel": None,
     "desc": "向量记忆核心 :8420（API only，无 Web UI）"},
    # 2026-11-20 用户令：ollama / chromium / ai_manager 三卡删除。
    # 判据（当轮实测）：ollama :11434 down、chromium :3000 stopped 且容器未运行、
    # ai_manager 是 Trim NAS 系统自带 root 进程（/usr/trim/bin/ai_manager，PID 2666），
    # hub 无 port/panel/cli ⇒ 卡上只有状态，点不开也管不了。
    # ⚠ 删的是**卡片**不是服务：三个进程若在跑，照旧跑；hub 只是不再登记。

    # 2026-11-13 用户令「安装 filebrowser + 加文件管理子菜单」。
    # 单登录=hub：上游跑 noauth（无登录页）且只绑 127.0.0.1:8082，open/embed 都经
    # hub 桥把门（未登录 302 到 :3102/?next=…），不允许出现第二套登录。
    # 只读 + 路径白名单：根圈死在 /fs/1000/ftp/技术文档，id=1 用户写权限全削
    # （裁决：任意路径读写绕过 writeauth 边界）。
    # 不设 panel_auth/bridge_secret ⇒ embed_proxy_targets 自动建桥目标、entries_for
    # 同出 open+embed。kind=file 由前端 NAV_SUB_KINDS 的「文件管理」子分组收。
    # 常驻 service（非 agent，不受「agent 不长驻」军规）：面板按钮带 probe_port，
    # 停了按钮会消失，故 filebrowser.service 为 enable + Restart=always 常驻。
    {"id": "filebrowser", "name": "文件管理", "kind": "file",
     "detect": {"systemd": ["filebrowser"], "proc": [r"(^|/)filebrowser( |$)"]},
     "cli": None, "port": 8082, "ui": None,
     "panel": "http://127.0.0.1:8082",
     "desc": "filebrowser v2.63.23 只读文件浏览 :8082（noauth 无登录页，入口经 hub 桥"
             "统一 hub 登录；根=/fs/1000/ftp/技术文档，写权限已削；常驻 service）"},
]

# 系统 Shell 终端卡（①"使用原生终端"；env 可关）
SHELL_PROFILE = {"id": "shell", "name": "系统终端 (bash)", "kind": "tool",
                 "detect": {"always_running": True},
                 "cli": None, "port": None, "ui": None,
                 "terminal": {"cmd": "bash", "cwd": "/home/gztxt"},
                 "chat": None,
                 "desc": "hub 原生 pty 终端（白名单=bash，可用 TERM_ALLOW_BASH=0 关闭）"}


# ── B 档动态发现（2026-09-14；2026-09-21 改多候选名）──────────────
# CLI watchlist 单一真相源（scanner.py 引用此处）；已安装但未进 PROFILES
# 的 CLI 自动补 agent 卡片（终端入口）。
#
# 2026-09-21 修正：原扁平名单与本机实际安装名系统性错配 —— 实装的是
# qodercli / fcc-opencode / fcc-aider / fcc-muse ...，而名单写 qoder / opencode /
# aider，which() 每次落空（grok 也是这样，装了却永不出现）。改为
# 「id → 候选名列表」：同一 Agent 允许多个可执行名（含 fcc- 前缀的
# free-claude-code 包装），逐个 which，首个命中即用；names[0] 作为卡片 id。
# 注意：不做 ~/.local/bin/fcc-* 盲枚举 —— fcc-server / fcc-desktop 等不是
# 【2026-09-25 注】free-claude-code 包已卸载（PT-20260924-15），下方 aliases 里的 `fcc-*` 入口壳
#   在本机已不存在，保留仅为历史命名兼容（不影响检测：`which` 打不到即跳过）。
# Agent，盲枚举会把网关和桌面端也变成卡片。
CLI_ALIASES: Dict[str, dict] = {
    "claude":   {"display": "Claude Code", "names": ["claude"]},
    "codex":    {"display": "Codex CLI",   "names": ["codex", "fcc-codex"]},
    "pi":       {"display": "Pi Agent",    "names": ["pi", "fcc-pi"]},
    "jcode":    {"display": "JCode",       "names": ["jcode"]},
    "hermes":   {"display": "Hermes",      "names": ["hermes", "fcc-hermes"]},
    "openclaw": {"display": "OpenClaw",    "names": ["openclaw"]},
    "qoder":    {"display": "Qoder CLI",   "names": ["qodercli", "qoder"]},
    "opencode": {"display": "OpenCode",    "names": ["opencode", "fcc-opencode"]},
    "aider":    {"display": "Aider",       "names": ["aider", "fcc-aider"]},
    "muse":     {"display": "Muse",        "names": ["muse", "fcc-muse"]},
    "cline":    {"display": "Cline",       "names": ["cline", "fcc-cline"]},
    "dsh":      {"display": "DSH",         "names": ["dsh", "fcc-dsh"]},
    "gemini":   {"display": "Gemini CLI",  "names": ["gemini"]},
    "kimi":     {"display": "Kimi CLI",    "names": ["kimi"]},
    # 实装于 ~/.local/bin/cursor-agent（软链到 ~/.local/share/cursor-agent/versions/<ver>），
    # 不在服务进程 PATH 里 —— 靠 profiles.which() 的 ~/.local/bin 兜底才命中（实测）。
    # 用 cid "cursor" + names 以实装名 cursor-agent 打头（cwd 走动态候选默认，未单独写终端的会自动取项目目录）。
    "cursor":   {"display": "Cursor Agent", "names": ["cursor-agent", "cursor"]},
}

# 扁平候选名（scanner.py 的 cli_installed 报告用，保持同名兼容）
CLI_WATCHLIST = [n for s in CLI_ALIASES.values() for n in s["names"]]
CLI_DISPLAY = {s["names"][0]: s["display"] for s in CLI_ALIASES.values()}


# ── 探针声明（vitals.py 消费；2026-09-21 加）─────────────────────
# aliases      ：该 Agent 在本机可能的可执行名（含 fcc-* 入口壳），逐个 which
# verify_argv  ：一次性真实请求（{p} 换成短提示）。**烧 token**，只在显式「体检」时跑；
#                慢周期只跑 --version/--help 这类不碰模型的探针。
# 服务型 Agent（pi :30141、qwenpaw :8088）不在此表 —— 它们的存在性证据是自有端口应声。
# 未声明 verify_argv 的 Agent 不做 L4，停在 L2（可用但标「未实测应答」）。
#
# {m} = 本次真请求指定的模型（留空则不注入）。2026-09-22 用户口径：测试模型统一用
# Agnes-2.0-flash，但只有走 CCR 的两个 CLI 认它（实测 claude 14s 真答「好」、jcode 9s 出字）；
# grok/qodercli 传 agnes 直接报 "unknown model id"，codex 报 429 —— 它们的 agnes 路由在本机
# 根本不存在，硬塞只会把「模型标识不对」读成「Agent 坏了」。故这三个保留各自默认模型。
AGENT_PROBE: Dict[str, dict] = {
    "claude": {"verify_argv": ["claude", "-p", "{p}", "--model", "{m}"]},
    # 2026-12-22 用户令：L4 探针**不再调用 jcode**（当天 15,976 tokens 全部来自探针），
    # 改由 omp（oh-my-pi）执行：`omp -p` 非交互，实测 `--model workbuddy/hy4flash-dev`
    # 数秒内回「好」（rc=0）。代价如实标注：jcode 因此失去「实测应答」判据（skipped），
    # 不伪造 answered —— 健康页会把 jcode 显示为「未实测应答」，那是准确的。
    "omp":    {"verify_argv": ["omp", "-p", "--model", "{m}", "{p}"]},
    "codex":  {"aliases": ["codex", "fcc-codex"],
               # --skip-git-repo-check 必需：cwd（技术文档根）不在 codex 信任目录里，
               # 缺这个参数 codex 会 rc=1 报「Not inside a trusted directory」——
               # 那是探针自摆一道，不是 Agent 坏了（2026-09-21 实测踩到并已修正）。
               "verify_argv": ["codex", "exec", "--skip-git-repo-check", "{p}"]},
    "hermes": {"aliases": ["hermes", "fcc-hermes"],
               "verify_argv": ["hermes", "-z", "{p}", "--cli"]},
    "grok":   {"aliases": ["grok", "fcc-grok"], "verify_argv": ["grok", "-p", "{p}"]},
    # qoder 卡片 id 是 qoder，实际可执行名 qodercli（WorkBuddy 21:51 的多候选名修正）
    "qoder":  {"aliases": ["qodercli", "qoder"], "verify_argv": ["qodercli", "-p", "{p}"]},
    # opencode：一次性非交互真请求 `opencode run -m <provider/model> "<提示>"`。
    # 2026-11-17：CCR 已下线，原 `ccr/alibaba/qwen3.8-flash` 随 CCR 一并移除。
    # magpie 0 模型（provider 待用户手动添加），暂不写死 rt_model ⇒ 回落系统默认 RT_MODEL；
    # 用户配好 magpie provider 后如需专用验证模型，再按 `provider/model` 形状补回。
    "opencode": {"aliases": ["opencode", "fcc-opencode"],
                 "verify_argv": ["opencode", "run", "-m", "{m}", "{p}"]},
}


def boundary_claims(p: dict) -> Dict[str, dict]:
    """画像声明的**纳管边界**（P0-5）：有终端入口 ⇒ `exec` 声明为强制，其余只观测。

    声明不等于成立 —— 强制的真伪由 `boundary.NEGATIVE_PROOFS` 里登记的负向测试兑换；
    换不出负向测试的 enforced 声明会被 `boundary.classify_claims` 自动降级为观测，
    文字上只能说「未观察到写操作」。这里只做**数据驱动**的声明，不手抄 agent 名单。"""
    return boundary.claims_for_profile(p)


def _enrich(p: dict) -> dict:
    """把 AGENT_PROBE + CLI_ALIASES 的候选名/探针注入画像（不新增条目，只补字段），
    并挂上 P0-5 的纳管边界四维（`boundary`）——四维必须**每个画像都有**（含无探针的）。"""
    spec = dict(AGENT_PROBE.get(p.get("id"), {}))
    alias = CLI_ALIASES.get(p.get("id"))
    if alias:
        spec.setdefault("aliases", alias["names"])
    out = dict(p)
    for k, v in spec.items():
        out.setdefault(k, v)
    out.setdefault("boundary", boundary.cell_for_profile(out))
    # 能力矩阵（v0.13.156）：终端/原生界面/模型的声明在**这里**统一贴到画像上，
    # 三条注册路径（静态卡 / CLI_ALIASES 动态卡 / agentscan 注册表）共用同一个出口。
    return capabilities.annotate(out)


_cli_dyn_cache: Dict[bool, dict] = {}


def _dynamic_cli_agents(gate: bool = True) -> List[dict]:
    """CLI_ALIASES 中实测已安装（候选名逐个 which）且注册表未收录的 CLI → 动态 agent 画像。

    2026-09-21 第二道闸门：`which()` 命中只代表「有个同名文件能执行」，不代表该 Agent
    真的存在。fcc-* 入口壳会 rc=0 地打印「Could not find X command: muse」后退出，
    单靠 which 一口气冒出 5 张假卡。改为再问 vitals：判为 not_installed 的不进菜单。
    vitals 没结论（首次启动、探针未跑完）时**保留卡片**，宁多不误删。
    结果缓存 30s，避免每次 discovery 都扫盘。"""
    import time
    now = time.monotonic()
    cache = _cli_dyn_cache.setdefault(gate, {"ts": 0.0, "items": []})
    if now - cache["ts"] < 30:
        return cache["items"]
    covered = {p["id"] for p in PROFILES}
    covered |= {p.get("cli") for p in PROFILES if p.get("cli")}
    out: List[dict] = []
    for cid, spec in CLI_ALIASES.items():
        if cid in covered:
            continue
        hit = None
        for name in spec["names"]:
            if name in covered:
                continue
            path = which(name)
            if path:
                hit = (name, path)
                break
        if not hit:
            continue
        name, path = hit
        if gate:                                  # vitals ↔ profiles 互引，延迟导入断开环
            try:
                import vitals
                if not vitals.vitals.show_in_menu(cid):
                    continue
            except Exception:  # noqa: BLE001  判定层挂了不能把菜单清空
                pass
        out.append({
            "id": cid, "name": spec["display"],
            "kind": "agent",
            "detect": {"proc": [rf"(^|/){re.escape(name)}( |$)"]},
            "cli": name, "port": None, "ui": None,
            "terminal": {"cmd": name, "cwd": "/fs/1000/ftp/技术文档"},
            "chat": None, "dynamic": True,
            "desc": f"CLI Agent（自动发现：{path}）→ 原生终端会话"})
    cache["ts"] = now
    cache["items"] = out
    return out


def invalidate_cli_cache() -> None:
    """强制下一次重算候补卡（清掉 _dynamic_cli_agents 的 30s 缓存）。

    判定刚翻案（not_installed → usable）时，30s 缓存会把「刚装好」再压 30 秒，
    表现为「点了扫描还是没出来」。只在重判后调用，不改变缓存本身的降频意图。"""
    _cli_dyn_cache.clear()


def _registry_profiles() -> List[dict]:
    """扫描登记进 `custom_agents(kind='agent')` 的条目 → 画像（v0.13.155）。

    **为什么并进 all_profiles 而不是让 discovery 自己拼接**：菜单、模型设置、体检、
    发布清单、资源页全部消费 `all_profiles()`。注册表并在这里，新装的 agent 才算
    「所有模块一起对齐」（用户 2026-10-25 口径）；并在下游任何一处都是漏一处。
    形状的唯一实现是 `agentscan.registered_profiles()`，这里只做去重与异常兜底。
    """
    try:
        import agentscan
        items = agentscan.registered_profiles()
    except Exception:  # noqa: BLE001  DB 未就绪/注册表坏了都不能把菜单搞空
        return []
    seen = {str(p.get("id")) for p in PROFILES} | set(CLI_ALIASES)
    return [p for p in items if p.get("id") not in seen]


def all_profiles(include_blocked: bool = False) -> List[dict]:
    """include_blocked=True：被判定为假卡的候补也要给出。
    体检必须覆盖它们，否则「今日判为未安装」会被永久固化：被摘掉的卡再也不会被
    重新探测，用户装好了也不会自动回来。菜单（discovery）走带门版的默认值。"""
    out = list(PROFILES) + _dynamic_cli_agents(gate=not include_blocked) + _registry_profiles()
    if os.getenv("TERM_ALLOW_BASH", "1") != "0":
        out.append(SHELL_PROFILE)
    return [_enrich(p) for p in out]


def get_profile(pid: str) -> Optional[dict]:
    for p in all_profiles(include_blocked=True):   # 体检/终端拉起床都可能点名一张被摘的卡
        if p["id"] == pid:
            return p
    return None


def _nvm_bins() -> List[Path]:
    """`~/.nvm/versions/node/*/bin`（多版本按目录名倒序，新版优先）。

    为什么必须补这一路（2026-09-27 实测，不是假想）：hub 跑在 systemd 用户单元里，
    其 `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin` —— 没有
    nvm。而 `pi`（v0.85.1）这个 npm 全局 CLI 只存在于 `~/.nvm/versions/node/v24.18.0/bin`，
    于是生产进程里 `which('pi')` 落空 ⇒ vitals 判 not_installed ⇒ **整张卡被拦**，
    本机项目页候选框里当然也没有它（交互 shell 里能 which 到，纯属 PATH 假象）。
    只补搜索目录、不改进程 PATH，不影响其它工具链。"""
    root = Path.home() / ".nvm" / "versions" / "node"
    if not root.is_dir():
        return []
    return sorted((d / "bin" for d in root.iterdir() if (d / "bin").is_dir()),
                  key=lambda p: p.parent.name, reverse=True)


def extra_path_dirs() -> List[str]:
    """终端子进程 PATH 需要**前置**的目录（目前 = nvm node bin，新版优先 + bun bin）。

    为什么光有 which() 兜底还不够（2026-09-27 实测）：`which` 只解决"hub 自己找
    不找得到这个 CLI"，解决不了"CLI 起来之后自己再找解释器"。`pi` 的 shebang 是
    `#!/usr/bin/env node`，服务 PATH 里没有 nvm ⇒ 内核把它交给**系统 node v20.20.2**，
    而 pi v0.85.1 的 bundle 用了 `node:fs` 的 `globSync`（Node 22+ 才有）⇒ 启动就
    `SyntaxError: ... does not provide an export named 'globSync'`，终端里是一屏 JS
    堆栈。交互 shell 里 PATH 含 nvm（v24.18.0）⇒ 一切正常，所以「本机跑没事、
    hub 里必崩」。前置目录而不是改 node 软链、也不改 systemd 单元配置。

    2026-10-24 补 bun（同族第二例）：omp（oh-my-pi）shebang 是 `#!/usr/bin/env bun`。
    omp 卡当前用 /bin/sh 包装脚本绕过了这层（见 PROFILES 里 omp 卡注释），这里仍补：
    终端里手敲 `bun`/`bunx`、以及将来任何 bun 系 CLI 都受益。
    ⚠ 只加 `~/.bun/bin`（本机 1.3.14，满足 omp `engines.bun>=1.3.14`）；
      `/var/apps/bunjs/target/bin` 那枚 1.3.9 **不加**——它会抢答案。"""
    dirs = [str(d) for d in _nvm_bins()]
    bun = _bun_bin()
    if bun:
        dirs.append(str(bun))
    kimi = _kimi_code_bin()
    if kimi:
        dirs.append(str(kimi))
    return dirs


def cli_env() -> Dict[str, str]:
    """起 CLI 子进程（终端 / 原生界面 / 派发适配器）共用的 env —— **唯一口径**。

    2026-10-29：这段逻辑原在 `api_agents._ui_spawn_env()`，派发侧的 CLI 适配器
    也需要同一份 PATH（否则 hub 进程里找不到 nvm/local 里的 CLI，而交互 shell 里
    一切正常 ⇒ 开发环境假绿）。两处各写一份必然漂移，故收在这里。

    PATH 必须**前置** `extra_path_dirs()`：这些 CLI 的 shebang 是
    `#!/usr/bin/env node|bun`，追加在尾部仍会拿到系统 node。
    """
    env = dict(os.environ)
    extra = extra_path_dirs() + [
        str(Path.home() / ".npm-global" / "bin"),
        str(Path.home() / ".local" / "bin"), "/usr/local/bin"]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env


def _kimi_code_bin() -> Optional[Path]:
    """`~/.kimi-code/bin` 存在才返回（Moonshot Kimi CLI，默认 ~/.local/bin 外）。

    与 `_nvm_bins()` / `_bun_bin()` 同构成函数：L0 测试要能 patch 掉它才能钉
    「没有 kimi 的机器上 PATH 原样」这条不变量。只认 `~/.kimi-code/bin`。
    """
    d = Path.home() / ".kimi-code" / "bin"
    return d if d.is_dir() else None


def _bun_bin() -> Optional[Path]:
    """`~/.bun/bin` 存在才返回（2026-10-24：omp 等 bun 系 CLI 的解释器目录）。

    与 `_nvm_bins()` 同构成函数而非内联 `Path.home()`：L0 测试要能 patch 掉它
    才能钉「没有 bun 的机器上 PATH 原样」这条不变量（见 test_term_child_env.py）。
    只认 `~/.bun/bin`（本机 bun 1.3.14，满足 omp `engines.bun>=1.3.14`）——
    `/var/apps/bunjs/target/bin` 的 1.3.9 不满足，故意不收。"""
    bun_bin = Path.home() / ".bun" / "bin"
    return bun_bin if bun_bin.is_dir() else None


#: which 结果 TTL 缓存（2026-11-28，PT-20261128-02 影子画像实测）：
#: 单请求对同一批 CLI 名重复解析 ~27 次（fallback 目录扫描 ~0.2ms/次，1971 次调用
#: 占 0.35s/30s）。TTL 2s：新装/改装 CLI 最迟 2s 可见。
#: **测试契约**：patch 探测目录（_nvm_bins/_bun_bin/Path.home）前必须先
#: `_which_cache_clear()`——test_term_child_env / test_profiles_codebuddy 的 setUp 已接。
_WHICH_TTL_S = 2.0
_which_cache: Dict[str, tuple[float, Optional[str]]] = {}


def _which_cache_clear() -> None:
    """测试/运维钩子：清空 which 结果缓存（改 PATH 或 patch 探测目录后调用）"""
    _which_cache.clear()


def which(name: str) -> Optional[str]:
    """which + 常见用户 bin 目录兜底（服务进程 PATH 可能不含 ~/.local/bin、~/.npm-global/bin、nvm）

    带 2s TTL 缓存（见上方 `_WHICH_TTL_S` 注释）；测试 patch 探测目录前先清缓存。
    """
    now = time.monotonic()
    hit = _which_cache.get(name)
    if hit is not None and now - hit[0] < _WHICH_TTL_S:
        return hit[1]
    p = shutil.which(name)
    if p:
        _which_cache[name] = (now, p)
        return p
    for d in (Path.home() / ".local/bin", Path.home() / ".npm-global/bin",
              Path("/usr/local/bin"), Path.home() / "bin",
              Path.home() / ".kimi-code" / "bin") + tuple(_nvm_bins()):
        f = d / name
        if f.is_file() and os.access(f, os.X_OK):
            _which_cache[name] = (now, str(f))
            return str(f)
    _which_cache[name] = (now, None)
    return None


def detect_status(p: dict, procs: List[dict], units: set, dockers: Dict[str, str]) -> str:
    """running / installed / stopped —— 进程、systemd、docker 三路 + CLI 存在性"""
    det = p.get("detect", {})
    if det.get("always_running"):
        return "running"
    for rx in det.get("proc", []):
        pat = re.compile(rx)
        for pr in procs:
            # MainThread 这类通用 comm 需 cmdline 佐证
            if rx == "MainThread":
                if ".ccr" in pr["cmdline"] or "claude-code-router" in pr["cmdline"]:
                    return "running"
                continue
            if pat.search(pr["comm"]) or pat.search(pr["cmdline"]):
                return "running"
    for u in det.get("systemd", []):
        if u in units:
            return "running"
    for d in det.get("docker", []):
        if dockers.get(d) == "running":
            return "running"
    # 未运行 → 是否有"可拉起/已安装"证据
    if p.get("cli") and which(p["cli"]):
        return "installed"
    if det.get("systemd") or det.get("docker"):
        return "stopped"
    if p.get("terminal"):
        return "stopped"
    return "stopped"


def panel_port(p: dict) -> Optional[int]:
    """面板 URL 里的端口（discovery 活性验证用）"""
    src = p.get("panel")
    if isinstance(src, str):
        m = re.search(r":(\d{2,5})", src)
        if m:
            return int(m.group(1))
    return None


def entries_for(p: dict, status: str) -> List[dict]:
    """卡片按钮 = 画像驱动（②服务/工具仅快捷方式；Agent 才有 term/chat）
    dict 形态的 ui（独立宿主如 cloudcli）由 discovery 注入 embed。
    面板类入口带 probe_port，由 discovery 按端口活性过滤（死面板不出按钮）。
    ⚠ agent 的 string ui **不带** probe_port（v0.13.151 改判，见下）：按需拉起下
    stopped 是常态而非故障，端口探活过滤会把每个 Web UI agent 的原生界面按钮
    在正常状态下删掉（2026-10-25 用户报障「dsh的原生界面按钮也没有了」）。"""
    es = []
    kind = p["kind"]
    if kind == "agent":
        ui = p.get("ui")
        # 原生界面拉起（v0.13.152）：start 交给前端「目标界面未响应」覆盖层里的
        # 「启动原生界面」按钮；health_url 用于**探活真实后端**——qwenpaw 的 ui 是
        # hub 注入代理 :3103（进程内常驻），拿代理探活会把停着的后端显示成活的。
        start = ui_start_for(p["id"])
        health = p.get("ui_probe")

        def _ui_entry(etype: str, label: str, url: str, pin: bool = True) -> dict:
            e = {"type": etype, "label": label, "url": url}
            if start:
                e["start"] = start
            if health:
                e["health_url"] = health
            # 绑定具体网卡的 agent（dsh）：地址原样给出，前端不得按访问名改写。
            if pin and p.get("ui_pin_host"):
                e["pin_host"] = True
            return e
        if isinstance(ui, str):
            # dsh 的访问 token 是进程级随机、只在启动横幅出现一次（见 _dsh_web_url）：
            # 每次现取最新一条，取不到则保留裸地址（打开会 401，属明确降级）。
            if p["id"] == "dsh":
                ui = _dsh_web_url() or ui
            # frame_deny = 控制台自设 X-Frame-Options: DENY，iframe 必被浏览器拒 → 仅新窗口
            # v0.13.151 改判（2026-10-25）：v0.13.149 曾给这两个入口带 probe_port、
            # 由 discovery 按端口活性过滤（「死面板不出按钮」扩展到 agent ui）。它与
            # 同日「全 agent 按需拉起」直接冲突：服务停了才是按需态，过滤后 dsh/pi 等
            # 卡只剩终端，用户点不到原生界面（判例：用户报障 + 快照 10-24 23:1x 那条
            # 「不是故障，是设计态」的结论被本次报障推翻）。停着的服务由前端
            # probeEmbed 出「目标界面未响应」覆盖层（含切模式/重试），按钮本身必须在。
            # probe_port 只保留给 panel 类入口（services 的面板，与 agent 按需政策无关）。
            if not p.get("frame_deny"):
                # 桥接代理下地址变成 127.0.0.1:<本地端口>（代理监听 0.0.0.0），
                # 已不再需要 pin_host 冻结原网卡地址。
                es.append(_ui_entry("embed", "嵌入会话",
                                    _embed_proxy_url(p["id"], ui),
                                    pin=False))
            # 2026-11-11 用户裁定「把这套规则复用到所有原生界面的 agent」：
            # 嵌入与新窗口**都**走 hub 桥。直连上游地址会绕过 hub 鉴权（无鉴权面板直接
            # 敞开、带 Basic/自有登录的面板弹第二套登录框）。没有桥的 id（如 qwenpaw，
            # 它的 ui 本身就是 hub 的 hub_auth 注入代理 :3103）原样保留，语义等价。
            es.append(_ui_entry("open", "新窗口", _embed_proxy_url(p["id"], ui),
                                pin=False))
        if p.get("terminal") and status in ("running", "installed", "stopped"):
            es.append({"type": "term", "label": "终端", "agent": p["id"]})
        if p.get("chat"):
            es.append({"type": "chat", "label": "对话", "agent": p["id"]})
    else:
        if p.get("panel"):
            # 同 agent 口径：新窗口也走桥（没桥的 id 原样保留，不静默改地址）。
            # 典型收益：proxy-panel 的 401+WWW-Authenticate 不再弹原生 Basic 框，
            # 由桥按 hub_session 把门并代补 Authorization。
            _purl = _panel_url(p)
            es.append({"type": "open", "label": "打开面板",
                       "url": _embed_proxy_url(p["id"], _purl),
                       "probe_port": panel_port(p)})
            # Basic 鉴权面板默认不生成 embed：浏览器禁止跨源 iframe 内弹认证框，嵌入必然 401 白屏。
            # 例外（2026-11-02）：画像声明了 `bridge_secret` ⇒ 由 hub 的桥自出登录页并代补
            # Authorization，此时嵌页可用（proxy-panel 即此路径）。
            if not p.get("panel_auth") or p.get("bridge_secret"):
                es.append({"type": "embed", "label": "嵌入会话",
                           "url": _embed_proxy_url(p["id"], _purl),
                           "probe_port": panel_port(p)})
        if p.get("terminal"):
            es.append({"type": "term", "label": "终端", "agent": p["id"]})
    es.append({"type": "detail", "label": "详情"})
    return es
