"""资源监控（v0.13.52 起；v0.13.253 Argus 式增强）：列出本机所有 Agent 的进程资源占用，支持一键结束。

背景：用户要求在系统菜单添加「资源」子菜单，列出所有 Agent 的运行资源情况，
并在 Agent 名称后添加 kill 按钮，可直接结束占用资源的进程以节省本机资源。

设计：
- GET /api/resources：聚合 /proc + systemd + docker 三路发现，按 Agent 画像归类，
  返回每个 Agent 的进程列表（PID、CPU%、RSS、线程数、FD 数、IO、exe/cwd、ppid、
  start_ticks/start_time、state、命令行）与汇总（总 CPU、总内存、总线程、总 FD）。
- POST /api/resources/kill {agent_id, pid?, signal?, start_ticks?}：结束指定 Agent 的进程。
  - 仅限 kind=agent/gateway/service/tool/memory 的画像（不含 shell 等工具卡）。
  - signal 默认 SIGTERM，可选 SIGKILL（强制）。
  - 仅允许杀当前用户拥有的进程（os.getuid() 校验），防止越权。
  - 可选 start_ticks（来自列表的 /proc/<pid>/stat 第 22 字段）在杀前核对，防 PID 复用；
    未传时也对 /proc 命中目标做一次新鲜 comm/cmdline 复核，目标已消失视为成功。
  - 采集侧与结束侧共用唯一匹配函数 `_proc_matches` / `_match_procs`，杜绝两份逻辑漂移。
  - 记审计日志（hublog）。
- 复用 profiles.list_processes / running_systemd_units / docker_states 与 detect_status，
  保证与 /api/agents 的「running」判定一致。
- 无需鉴权（与 /api/agents 同口径：列表只读，写动作才要 token）；kill 由前端确认后调用。

v0.13.253（借鉴 Ray-lea/Argus 的进程页/进程树/详情思路，Linux 原生实现，不搬其 AGPL 代码）：
① 进程行新增 ppid/threads/fd_count/io/exe/cwd/start_ticks/start_time/state；
② kill 前按新采样复核身份（PID 复用防护：start_ticks + MainThread 佐证）；
③ 采集侧与结束侧的匹配逻辑收口到 `_proc_matches` 单一真源；
④ `/proc` 详情读取走 `asyncio.to_thread`，不阻塞事件循环（P0-5）。
"""

import asyncio
import os
import re
import signal
import subprocess
import time
from functools import lru_cache
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException

import profiles
import hublog

@lru_cache(maxsize=256)
def _proc_re(rx: str):
    """进程匹配正则预编译并缓存。原实现每次遍历进程都 __import__("re").compile(rx)，
    资源采集与「结束进程」两处各有一个循环，进程数上百时是纯浪费（且两处重复编译）。"""
    return re.compile(rx)


router = APIRouter(tags=["resources"])

# 进程信息采样间隔（秒）：/proc 统计 CPU% 需要两次采样
SAMPLE_INTERVAL = 0.15

#: 用户态 HZ（starttime 换算 epoch 用）。Linux 上通常 100；取不到就退回 100。
try:
    CLK_TCK = os.sysconf("SC_CLK_TCK")
except (AttributeError, ValueError, OSError):
    CLK_TCK = 100


def _proc_matches(rx: str, comm: str, cmdline: str) -> bool:
    """**唯一**的进程匹配口径（采集侧与 kill 侧都必须走这里，不许再复制第二份）。

    MainThread 这类通用 comm 需 cmdline 佐证：要求 cmdline 里确实带 `.ccr` 或
    `claude-code-router`，否则任何 Electron 应用（WorkBuddy 等）都会被误杀。
    """
    pat = _proc_re(rx)
    if not (pat.search(comm) or pat.search(cmdline)):
        return False
    if rx == "MainThread":
        if ".ccr" not in cmdline and "claude-code-router" not in cmdline:
            return False
    return True


def _match_procs(procs: List[dict], proc_patterns: List[str]) -> List[dict]:
    """按画像的 proc 模式过滤进程列表；采集侧与 kill 侧共用（P0-4 口径漂移的根治）。"""
    matched: List[dict] = []
    for pr in procs:
        comm = pr.get("comm", "") or ""
        cmdline = pr.get("cmdline", "") or ""
        for rx in proc_patterns:
            if _proc_matches(rx, comm, cmdline):
                matched.append(pr)
                break
    return matched


def _parse_proc_stat(pid: int, line: str) -> Optional[dict]:
    """解析一行 /proc/<pid>/stat。

    comm 字段在括号内，可能包含空格和括号，不能简单 split ⇒ 用最后一个 ')' 定界。
    comm 之后的字段索引（0 基）：0=state(3) 1=ppid(4) 11=utime(14) 12=stime(15)
    17=num_threads(20) 19=starttime(22) 21=rss(24)。
    """
    rparen = line.rfind(")")
    if rparen == -1:
        return None
    fields = line[rparen + 2:].split()
    if len(fields) < 22:
        return None
    try:
        return {
            "pid": pid,
            "state": fields[0],
            "ppid": int(fields[1]),
            "utime": int(fields[11]),
            "stime": int(fields[12]),
            "threads": int(fields[17]),
            "starttime": int(fields[19]),
            "rss_pages": int(fields[21]),
        }
    except (IndexError, ValueError):
        return None


def _read_all_proc_stats(pids: List[int]) -> Dict[int, dict]:
    """批量读取多个 PID 的 /proc/<pid>/stat，返回 {pid: 解析后的 dict}。"""
    result: Dict[int, dict] = {}
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", "r") as f:
                line = f.read()
        except OSError:
            continue
        parsed = _parse_proc_stat(pid, line)
        if parsed is not None:
            result[pid] = parsed
    return result


def _read_all_cmdlines(pids: List[int]) -> Dict[int, str]:
    """批量读取多个 PID 的 cmdline。"""
    result = {}
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read().replace(b"\0", b" ").decode(errors="ignore")[:300]
            result[pid] = cmdline
        except OSError:
            result[pid] = ""
    return result


def _get_cpu_total() -> int:
    """读取 /proc/stat 第一行的总 CPU 时间。"""
    try:
        with open("/proc/stat", "r") as f:
            line = f.readline()
        parts = line.split()[1:]
        return sum(int(x) for x in parts[:10])
    except (OSError, IndexError, ValueError):
        return 0


def _read_boot_time() -> int:
    """系统启动时刻（epoch 秒），来自 /proc/stat 的 btime 行；读不到返回 0。"""
    try:
        with open("/proc/stat", "r") as f:
            for line in f:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except (OSError, IndexError, ValueError):
        pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段
    return 0


def _redact_home(path: Optional[str]) -> Optional[str]:
    """把当前用户 home 前缀折叠成 `~`（对齐 Argus 对用户目录的脱敏口径）。"""
    if not path:
        return path
    home = os.path.expanduser("~")
    if home and home != "/" and (path == home or path.startswith(home + "/")):
        return "~" + path[len(home):]
    return path


def _read_proc_details(pids: List[int]) -> Dict[int, dict]:
    """批量读取进程详情（fd 数、磁盘 IO、exe、cwd）；任一项无权限/已退出则降级为 None。

    在 `asyncio.to_thread` 里调用：`/proc/<pid>/fd` 可能有大量条目，不能占用事件循环。
    """
    out: Dict[int, dict] = {}
    for pid in pids:
        d: Dict[str, Any] = {
            "fd_count": None,
            "io_read_bytes": None,
            "io_write_bytes": None,
            "exe": None,
            "cwd": None,
        }
        try:
            d["fd_count"] = len(os.listdir(f"/proc/{pid}/fd"))
        except OSError:
            pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段
        try:
            with open(f"/proc/{pid}/io", "r") as f:
                for line in f:
                    if line.startswith("read_bytes:"):
                        d["io_read_bytes"] = int(line.split()[1])
                    elif line.startswith("write_bytes:"):
                        d["io_write_bytes"] = int(line.split()[1])
        except (OSError, IndexError, ValueError):
            pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段
        try:
            d["exe"] = _redact_home(os.readlink(f"/proc/{pid}/exe"))
        except OSError:
            pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段
        try:
            d["cwd"] = _redact_home(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段
        out[pid] = d
    return out


def _pid_start_ticks(pid: int) -> Optional[int]:
    """读取 /proc/<pid>/stat 的 starttime（第 22 字段）；进程不存在返回 None。"""
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            line = f.read()
    except OSError:
        return None
    parsed = _parse_proc_stat(pid, line)
    return parsed["starttime"] if parsed else None


def _read_proc_identity(pid: int) -> Optional[dict]:
    """杀前复核用：读取当前进程的 comm/cmdline/start_ticks；进程不存在返回 None。"""
    try:
        with open(f"/proc/{pid}/comm", "r") as f:
            comm = f.read().strip()
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmdline = f.read().replace(b"\0", b" ").decode(errors="ignore")[:300]
    except OSError:
        return None
    ticks = _pid_start_ticks(pid)
    if ticks is None:
        return None
    return {"comm": comm, "cmdline": cmdline, "start_ticks": ticks}


async def _run_cli(argv: List[str], timeout: float = 5.0):
    """在**线程池**里跑一条外部命令（P0-5：绝不阻塞事件循环）。

    `subprocess.run` 会同步等子进程退出，最长到 timeout 秒。调用方里有三处在
    async 函数体内直接调它（systemctl show ×N、docker inspect ×N），而
    `subprocess` 内部偶尔会等在 event loop 上；一台 docker 卡住就是整个 hub 的
    WebSocket 帧停摆 5 秒 —— 表现为「我什么都没点，终端突然卡了一下」。
    统一收口到这里：asyncio.to_thread 把阻塞搬进工作线程，事件循环全程可调度。
    返回 CompletedProcess；抛出的异常由调用方原有的 try/except 处置（语义不变）。
    """
    return await asyncio.to_thread(
        subprocess.run, argv, capture_output=True, text=True, timeout=timeout)


async def _sample_processes(pids: List[int]) -> Dict[int, dict]:
    """批量采样多个 PID，返回 {pid: {cpu_percent, rss_mb, cmdline, ...}}。

    async 而非 def（P0-5）：内部有一次必须的采样间隔 sleep，走 await 才能让出事件循环。
    """
    if not pids:
        return {}
    # 第一次采样
    stats1 = _read_all_proc_stats(pids)
    if not stats1:
        return {}
    cmdlines = _read_all_cmdlines(list(stats1.keys()))
    total1 = _get_cpu_total()
    btime = _read_boot_time()
    # P0-5：这里是唯一必须**真睡**的地方（CPU 占用率按两次采样差值算），
    # 但调用链 list_resources() 是 async —— 早先直接 time.sleep 会把整个事件循环
    # 按住 150ms：同期所有 WebSocket 帧停摆、/health 不回、其它终端看起来「卡住」。
    # 改成 await asyncio.sleep(...)：同样睡 150ms，但让出控制权给别人。
    # 这条 sleep 与 SAMPLE_INTERVAL 必须保持同一口径，否则 cpu_pct 会系统性偏。
    await asyncio.sleep(SAMPLE_INTERVAL)
    # 第二次采样
    stats2 = _read_all_proc_stats(list(stats1.keys()))
    total2 = _get_cpu_total()
    total_delta = total2 - total1
    details = await asyncio.to_thread(_read_proc_details, list(stats1.keys()))

    result = {}
    ncpu = os.cpu_count() or 1
    for pid, s1 in stats1.items():
        s2 = stats2.get(pid)
        if not s2:
            continue
        # PID 复用防护：两次采样之间 starttime 变了 ⇒ 不是同一个进程，丢弃。
        if s2["starttime"] != s1["starttime"]:
            continue
        proc_delta = (s2["utime"] + s2["stime"]) - (s1["utime"] + s1["stime"])
        cpu_pct = 0.0
        if total_delta > 0:
            cpu_pct = (proc_delta / total_delta) * 100 * ncpu
        rss_mb = (s2["rss_pages"] * 4096) / (1024 * 1024)
        d = details.get(pid, {})
        result[pid] = {
            "cpu_percent": round(cpu_pct, 1),
            "rss_mb": round(rss_mb, 1),
            "cmdline": cmdlines.get(pid, ""),
            "ppid": s2["ppid"],
            "state": s2["state"],
            "threads": s2["threads"],
            "start_ticks": s2["starttime"],
            "start_time": int(btime + s2["starttime"] / CLK_TCK) if btime else None,
            "fd_count": d.get("fd_count"),
            "io_read_bytes": d.get("io_read_bytes"),
            "io_write_bytes": d.get("io_write_bytes"),
            "exe": d.get("exe"),
            "cwd": d.get("cwd"),
        }
    return result


def _kill_pid(pid: int, sig: int = signal.SIGTERM) -> bool:
    """尝试杀掉进程，返回是否成功。仅允许杀当前用户自己的进程。
    如果进程已不存在，视为成功（目标状态已达成）。"""
    try:
        # 先检查进程归属（/proc/<pid>/status 中的 Uid）
        with open(f"/proc/{pid}/status", "r") as f:
            for line in f:
                if line.startswith("Uid:"):
                    parts = line.split()
                    # Uid: real effective saved filesystem
                    ruid = int(parts[1])
                    if ruid != os.getuid():
                        return False
                    break
        os.kill(pid, sig)
        return True
    except (ProcessLookupError, FileNotFoundError):
        # 进程已不存在（kill 时或读取 /proc 时），目标已达成
        return True
    except (OSError, PermissionError):
        # 其他错误（如无权限、进程归属不匹配已在上面处理）
        return False


async def _collect_agent_resources() -> List[dict]:
    """聚合所有画像的进程资源信息。"""
    # P0-5（2026-10-05 补）：这三个探测都同步跑外部命令（/proc 遍历、
    # systemctl 8s timeout、docker 10s timeout），在 async 里裸调会卡住事件循环 ——
    # 一台 docker 卡住就是整个 hub 的 WebSocket 帧停摆，正是本文件 :104-107 记的形状。
    # list_processes 另有 3s 缓存兜底，但首次仍付全额；units/docker 走各自的 TTL 缓存。
    procs = profiles.list_processes()
    units, dockers = await asyncio.gather(
        asyncio.to_thread(profiles.running_systemd_units),
        asyncio.to_thread(profiles.docker_states))

    # 先按画像匹配 PID，再批量采样（避免对 400+ 进程逐个 sleep）
    all_profiles = profiles.all_profiles(include_blocked=True)
    procs_by_pid = {pr["pid"]: pr for pr in procs}
    profile_pids: Dict[str, List[int]] = {}
    for p in all_profiles:
        if p["kind"] not in ("agent", "gateway", "service", "tool", "memory"):
            continue
        status = profiles.detect_status(p, procs, units, dockers)
        if status != "running":
            continue
        matched_pids: List[int] = []
        det = p.get("detect", {})
        proc_patterns = det.get("proc", [])
        systemd_units = det.get("systemd", [])
        docker_names = det.get("docker", [])

        # 1. /proc 匹配（唯一匹配函数，和 kill 侧同口径）
        matched_pids.extend(pr["pid"] for pr in _match_procs(procs, proc_patterns))

        # 2. systemd 单元：通过 systemctl show 获取 MainPID
        for unit in systemd_units:
            if unit in units:
                try:
                    r = await _run_cli(
                        ["systemctl", "--user", "show", unit, "--property=MainPID", "--value"])
                    mp = int(r.stdout.strip())
                    if mp > 0:
                        matched_pids.append(mp)
                except Exception:
                    pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段

        # 3. docker 容器：通过 docker inspect 获取 PID
        for dname in docker_names:
            if dockers.get(dname) == "running":
                try:
                    r = await _run_cli(
                        ["docker", "inspect", dname, "--format", "{{.State.Pid}}"])
                    dp = int(r.stdout.strip())
                    if dp > 0:
                        matched_pids.append(dp)
                except Exception:
                    pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段

        if matched_pids:
            # 去重
            profile_pids[p["id"]] = list(set(matched_pids))

    # 批量采样所有需要的 PID
    all_pids = sorted({pid for pids in profile_pids.values() for pid in pids})
    sampled = await _sample_processes(all_pids)

    # 构建结果
    results = []
    for p in all_profiles:
        if p["kind"] not in ("agent", "gateway", "service", "tool", "memory"):
            continue
        if p["id"] not in profile_pids:
            continue
        matched = []
        for pid in profile_pids[p["id"]]:
            if pid in sampled:
                # 找到原始 proc 信息
                base = procs_by_pid.get(
                    pid, {"pid": pid, "comm": "", "cmdline": sampled[pid]["cmdline"]})
                matched.append({**base, **sampled[pid]})

        if matched:
            total_cpu = sum(m["cpu_percent"] for m in matched)
            total_rss = sum(m["rss_mb"] for m in matched)
            total_threads = sum(int(m.get("threads") or 0) for m in matched)
            fd_vals = [m.get("fd_count") for m in matched if m.get("fd_count") is not None]
            io_read = [m.get("io_read_bytes") for m in matched if m.get("io_read_bytes") is not None]
            io_write = [m.get("io_write_bytes") for m in matched if m.get("io_write_bytes") is not None]
            results.append({
                "agent_id": p["id"],
                "agent_name": p["name"],
                "kind": p["kind"],
                "status": "running",
                "processes": matched,
                "summary": {
                    "cpu_percent": round(total_cpu, 1),
                    "rss_mb": round(total_rss, 1),
                    "count": len(matched),
                    "threads": total_threads,
                    "fd_count": sum(fd_vals) if fd_vals else None,
                    "io_read_bytes": sum(io_read) if io_read else None,
                    "io_write_bytes": sum(io_write) if io_write else None,
                }
            })
    # 按总内存降序
    results.sort(key=lambda x: -x["summary"]["rss_mb"])
    return results


@router.get("/api/resources")
async def list_resources():
    """返回所有运行中 Agent 的资源占用列表。"""
    t0 = time.monotonic()
    data = await _collect_agent_resources()
    return {
        "ok": True,
        "agents": data,
        "total_agents": len(data),
        "total_cpu": round(sum(a["summary"]["cpu_percent"] for a in data), 1),
        "total_rss_mb": round(sum(a["summary"]["rss_mb"] for a in data), 1),
        "total_processes": sum(a["summary"]["count"] for a in data),
        "total_threads": sum(int(a["summary"].get("threads") or 0) for a in data),
        "took_ms": round((time.monotonic() - t0) * 1000, 1)
    }


@router.post("/api/resources/kill")
async def kill_resource(
    agent_id: str = Body(...),
    pid: Optional[int] = Body(None),
    signal_name: str = Body("SIGTERM"),
    start_ticks: Optional[int] = Body(None),
):
    """结束指定 Agent 的进程。
    - agent_id: 画像 id
    - pid: 可选，指定杀某个 PID；不传则杀该 Agent 下所有进程
    - signal_name: SIGTERM(默认) 或 SIGKILL
    - start_ticks: 可选，列表返回的 /proc/<pid>/stat starttime；传了就核对，防 PID 复用误杀
    """
    # 校验 agent_id 存在且 kind 允许
    prof = profiles.get_profile(agent_id)
    if not prof or prof["kind"] not in ("agent", "gateway", "service", "tool", "memory"):
        raise HTTPException(404, "Agent not found or not killable")

    sig = signal.SIGTERM
    if signal_name.upper() == "SIGKILL":
        sig = signal.SIGKILL

    # 收集目标进程
    # ⚠ **写路径必须用 force_fresh=True 绕过 TTL 缓存**（2026-10-05）：下一行的
    # `status != "running"` 直接把关 SIGTERM/SIGKILL。若这里吃到最多 3s 的陈旧值：
    #   · 单元刚停 → 缓存说 running → **误杀一个已经不在的进程组**
    #   · 单元刚起 → 缓存说 stopped → **拒杀一个真在跑的**（409）
    # 读路径（列表/面板）承担不了这个后果，所以新鲜度由本行显式声明。
    procs = profiles.list_processes()
    units, dockers = await asyncio.gather(
        asyncio.to_thread(profiles.running_systemd_units, force_fresh=True),
        asyncio.to_thread(profiles.docker_states, force_fresh=True))
    status = profiles.detect_status(prof, procs, units, dockers)
    if status != "running":
        raise HTTPException(409, "Agent not running")

    det = prof.get("detect", {})
    proc_patterns = det.get("proc", [])
    systemd_units = det.get("systemd", [])
    docker_names = det.get("docker", [])

    # /proc 匹配 —— 与 _collect_agent_resources() 共用 _match_procs（单一真源）。
    # 旧实现在 kill 侧少了 MainThread 的 cmdline 佐证，而采集侧有 ⇒ 同一进程在
    # 「列资源」时被正确排除，在「点结束」时却被匹配上。后果是**误杀**：CCR 画像里
    # 带 MainThread 模式时，任何 comm=MainThread 的进程（实测含 WorkBuddy 桌面端
    # 等 Electron 应用）只要 cmdline 里出现 ccr 字样就中枪。资源页越点越危险。
    proc_target_pids = {pr["pid"] for pr in _match_procs(procs, proc_patterns)}

    # systemd
    unit_target_pids: set = set()
    for unit in systemd_units:
        if unit in units:
            try:
                r = await _run_cli(
                    ["systemctl", "--user", "show", unit, "--property=MainPID", "--value"])
                mp = int(r.stdout.strip())
                if mp > 0:
                    unit_target_pids.add(mp)
            except Exception:
                pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段

    # docker
    docker_target_pids: set = set()
    for dname in docker_names:
        if dockers.get(dname) == "running":
            try:
                r = await _run_cli(
                    ["docker", "inspect", dname, "--format", "{{.State.Pid}}"])
                dp = int(r.stdout.strip())
                if dp > 0:
                    docker_target_pids.add(dp)
            except Exception:
                pass  # 容忍：/proc 进程瞬时消失或字段缺失，资源探针降级为缺字段

    # 去重（排序保证返回顺序稳定）
    owned_pids = proc_target_pids | unit_target_pids | docker_target_pids
    target_pids = sorted(owned_pids)

    # 如果指定了 pid，过滤
    if pid is not None:
        if pid not in owned_pids:
            raise HTTPException(404, "PID not belong to this agent")
        if start_ticks is not None:
            cur = await asyncio.to_thread(_pid_start_ticks, pid)
            if cur is None:
                # 目标已不存在：按既有语义「目标状态已达成」视为成功
                hublog.log("resource_kill",
                           f"killed pid={pid} agent={agent_id} signal={signal_name} (already exited)")
                return {"ok": True, "agent_id": agent_id, "signal": signal_name,
                        "killed": [pid], "failed": []}
            if cur != start_ticks:
                raise HTTPException(409, "PID 身份已变化（start_ticks 不匹配），拒绝结束")
        target_pids = [pid]

    if not target_pids:
        raise HTTPException(409, "No processes to kill")

    killed = []
    failed = []
    for tp in target_pids:
        # 杀前新鲜身份复核：/proc 命中目标必须仍匹配同一 Agent 模式（PID 复用/进程换壳防线）。
        # systemd/docker 目标由 force_fresh 的单元/容器状态 + UID 校验把关。
        if tp in proc_target_pids:
            cur = await asyncio.to_thread(_read_proc_identity, tp)
            if cur is None:
                killed.append(tp)
                hublog.log("resource_kill",
                           f"killed pid={tp} agent={agent_id} signal={signal_name} (already exited)")
                continue
            if not any(_proc_matches(rx, cur["comm"], cur["cmdline"]) for rx in proc_patterns):
                failed.append(tp)
                hublog.log("resource_kill_failed",
                           f"identity-mismatch pid={tp} agent={agent_id} signal={signal_name}")
                continue
            if pid == tp and start_ticks is not None and cur["start_ticks"] != start_ticks:
                failed.append(tp)
                hublog.log("resource_kill_failed",
                           f"start-ticks-mismatch pid={tp} agent={agent_id} signal={signal_name}")
                continue
        if _kill_pid(tp, sig):
            killed.append(tp)
            hublog.log("resource_kill", f"killed pid={tp} agent={agent_id} signal={signal_name}")
        else:
            failed.append(tp)
            hublog.log("resource_kill_failed", f"failed pid={tp} agent={agent_id} signal={signal_name}")

    return {
        "ok": len(failed) == 0,
        "agent_id": agent_id,
        "signal": signal_name,
        "killed": killed,
        "failed": failed
    }
