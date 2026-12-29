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
import agentscan
import boundary
import capabilities
import os
import re
import time
import vitals
from pathlib import Path
from typing import Dict, List, Optional

import profiles_data as _data  # noqa: F401  地基句柄（身份断言/调试）
import profiles_registry as _reg
from profiles_data import (  # noqa: F401  门面 re-export（同一对象，禁 rebinding）
    _BUNDLED_CODEBUDDY, _LOCAL_CODEBUDDY, _WS, AGENT_PROBE, CLI_ALIASES,
    CLI_DISPLAY, CLI_WATCHLIST, CODEBUDDY_CLI, EMBED_KEYS, EMBED_KEYS_BASE,
    EMBED_PROXY_MAP, EMBED_PROXY_PORT, EMBED_UNIFY, LAN_HOST_NOTE,
    PI_WEB_SECRET_FILE, PROFILES, QWENPAW_UI, SHELL_PROFILE)
from profiles_registry import (  # noqa: F401  门面 re-export（同一函数对象）
    _WHICH_TTL_S, _bun_bin, _kimi_code_bin, _nvm_bins, _which_cache,
    _which_cache_clear, cli_env, extra_path_dirs, which)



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
            path = _reg.which(name)
            if path:
                hit = (name, path)
                break
        if not hit:
            continue
        name, path = hit
        if gate:                                  # vitals 已改指 profiles_registry，顶层 import 无环
            try:
                if not vitals.vitals.show_in_menu(cid):
                    continue
            except Exception:  # noqa: BLE001  判定层挂了不能把菜单清空
                pass
        out.append({
            "id": cid, "name": spec["display"],
            "kind": "agent",
            "detect": {"proc": [rf"(^|/){re.escape(name)}( |$)"]},
            "cli": name, "port": None, "ui": None,
            "terminal": {"cmd": name, "cwd": _WS},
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


# capabilities.matrix 的画像来源注入（断环 C：capabilities 不再延迟 import profiles；
# lambda 现查本模块全局，patch profiles.all_profiles 仍传导到 matrix）
capabilities.register_all_profiles(lambda **kw: all_profiles(**kw))


def get_profile(pid: str) -> Optional[dict]:
    for p in all_profiles(include_blocked=True):   # 体检/终端拉起床都可能点名一张被摘的卡
        if p["id"] == pid:
            return p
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
    if p.get("cli") and _reg.which(p["cli"]):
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
