"""profiles_data —— 画像纯数据地基（断环阶段 C）。

PROFILES / CLI_ALIASES / AGENT_PROBE 等静态声明与 env 派生常量从 profiles.py
逐字迁入；零内部依赖。agentscan/capabilities/vitals 改指本模块后，
profiles 簇的延迟 import 环边消除。profiles 门面 re-export 同一对象，
可变容器禁止 rebinding（赋值不传导，patch 须打本模块）。
"""
import os
from typing import Dict, List


# 2026-12-29 可移植性A：工作区根 env 可覆盖，默认保本机现值
import os as _os_portab
_WS = _os_portab.getenv("AGENTHUB_WORKSPACE", "/fs/1000/ftp/技术文档")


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


# CodeBuddy Code 的 CLI：2026-11-09 起官方 native 安装落在 ~/.local/bin（2.181.0，
# 自带自更新）；WorkBuddy 包内 2.137.1 只剩桌面端与 :35431 原生界面在用。
# 终端入口仍写**绝对路径**：服务进程 PATH 不保证含 ~/.local/bin，而 term.py 的
# `which(cmd[0])` 对带目录分隔符的路径原样返回 ⇒ 绝对路径两路都走得通。
# 本地版缺失时回落包内旧版（宁可拉旧版，也不要 400「命令未在本机找到」）。
_LOCAL_CODEBUDDY = os.path.expanduser("~/.local/bin/codebuddy")
_BUNDLED_CODEBUDDY = "/opt/WorkBuddy/resources/app.asar.unpacked/cli/bin/codebuddy"
CODEBUDDY_CLI = os.getenv("CODEBUDDY_CLI") or (
    _LOCAL_CODEBUDDY if os.access(_LOCAL_CODEBUDDY, os.X_OK) else _BUNDLED_CODEBUDDY)


PROFILES: List[dict] = [
    # ── Agents ────────────────────────────────────────────────
    {"id": "claude", "name": "Claude Code", "kind": "agent",
     "detect": {"proc": [r"(^|/)claude( |$)", r"claude\.js", "@anthropic-ai/claude-code"]},
     "cli": "claude", "port": None,
     "ui": None,
     "terminal": {"cmd": "claude", "cwd": _WS},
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
     "terminal": {"cmd": "pi", "cwd": _WS},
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
     "terminal": {"cmd": "/home/gztxt/.local/bin/omp", "cwd": _WS},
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
                  "cwd": _WS},
     "chat": None,
     "desc": "DeepSeek Harness：Web UI :3080 按需启动 systemctl --user start dsh"
             "（2026-10-24 起不长驻；dsh-ts4/ts6 转发单元 enabled 且 WantedBy=dsh.service，"
             "start dsh 会自动带起，**不要**单独 start）；token 进程级随机，由卡片实时注入，"
             "取不到时打开会 401"
             "+ 外置 TUI 终端（dsh --profile tui，@tomowang/dsh-tui）按需拉起"},
    {"id": "jcode", "name": "JCode", "kind": "agent",
     "detect": {"proc": [r"(^|/)jcode( |$)"]},
     "cli": "jcode", "port": None, "ui": None,
     "terminal": {"cmd": "jcode", "cwd": _WS},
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
     "terminal": {"cmd": "/home/gztxt/.local/bin/codex --no-alt-screen", "cwd": _WS},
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
     "terminal": {"cmd": "grok", "cwd": _WS},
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
     "terminal": {"cmd": "/home/gztxt/.local/bin/agy-magpie", "cwd": _WS},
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
     "terminal": {"cmd": CODEBUDDY_CLI, "cwd": _WS},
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
                  "cwd": _WS},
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
     "terminal": {"cmd": "opencode", "cwd": _WS},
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
                  "cwd": _WS},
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
                  "cwd": _WS},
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
                  "cwd": _WS},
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
