"""单 socket 真双栈启动器（2026-09-29，批 1-4 授权）。

为什么不用 `--host ::`：
    CPython 的 `asyncio.start_server` 在自建 socket 时**硬写** `IPV6_V6ONLY=1`，
    与 `net.ipv6.bindv6only` 无关。所以 `--host ::` 得到的永远是 IPv6-only 监听。
    本机 2026-09-29 18:0x 实测（端口 39999 对照）：
        plain socket bind('::')    -> IPv4 连通 / IPv6 连通
        asyncio.start_server('::')  -> IPv4 errno 111 / IPv6 连通
    代价：3102/3103 全部 IPv4 拒连，手机与局域网打不开（本次回归的实际成因）。

这里怎么做：
    1) 自建 AF_INET6 socket，**显式** V6ONLY=0（不依赖 sysctl，sysctl 被改也不影响）；
    2) bind("::", PORT) + listen 后，把**已建好的 fd** 交给 `uvicorn.run(fd=...)`；
    3) uvicorn 走 `config.py` 的 `elif self.fd is not None: socket.fromfd(...)` 分支
       （不使用 bind_socket），`asyncio` 因为拿到了现成 socket 也不会再碰 V6ONLY
       ⇒ v4/v6 共用同一个监听，不需要第二个进程、第二份 lifespan。

端口真值：只读 .env 的 PORT（与 src/config.py 同一个文件），环境变量优先。
本文件只负责监听，不含任何业务逻辑；业务入口仍是 src.main:app。

DUAL_HOST 兼容：默认 `::` 为真双栈；显式给 IPv4 地址（如 `127.0.0.1`，
无 IPv6 的云电脑/容器常见）则按 AF_INET 单栈绑定，IPv6 地址按 AF_INET6
绑定（`::` 时 V6ONLY=0，其余 IPv6 地址 V6ONLY=1 只绑该地址）。
"""
import ipaddress
import os
import socket
from pathlib import Path

import uvicorn

ENV_FILE = Path(__file__).resolve().parent / ".env"  # 相对脚本目录，干净安装不读错仓
BACKLOG = 2048  # 与 uvicorn 默认一致，避免突发连接被截断


def _port() -> int:
    """端口只认 .env 的 PORT（唯一真值），环境变量可覆盖。"""
    if os.getenv("PORT"):
        return int(os.environ["PORT"])
    try:
        with open(ENV_FILE, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PORT="):
                    return int(line.split("=", 1)[1].strip())
    except OSError:
        pass
    return 3102


def _bind_socket(host: str, port: int) -> tuple[socket.socket, str]:
    """按 host 地址族建监听 socket，返回 (socket, listen_mode)。

    `::` → AF_INET6 + V6ONLY=0 真双栈（默认，行为不变）；
    IPv4 字面量 → AF_INET；其它 IPv6 字面量 → AF_INET6 + V6ONLY=1；
    主机名 → getaddrinfo 首选结果的地址族。
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        family, sockaddr = infos[0][0], infos[0][4]
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind(sockaddr)
        return sock, "ipv6" if family == socket.AF_INET6 else "ipv4"
    if ip.version == 4:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return sock, "ipv4"
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # `::` 时这一行是全部要点：显式 0 = 接受 IPv4-mapped 连接。
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0 if ip.is_unspecified else 1)
    sock.bind((host, port))
    return sock, "dualstack" if ip.is_unspecified else "ipv6"


def main() -> None:
    host = os.getenv("DUAL_HOST", "::")
    port = _port()
    sock, mode = _bind_socket(host, port)
    sock.listen(BACKLOG)
    sock.set_inheritable(True)
    print(f"[Agent Hub] 监听 {host}:{port}（mode={mode}）", flush=True)
    # 2026-12-13（T-35）：给 /health 留一枚「我是真双栈入口」的章。
    # 必须在这里设、不能靠猜 HOST 的值 —— `--host ::` 也会被 asyncio 硬写成
    # IPv6-only（见文件头实测），只看 HOST 无法区分「双栈」与「v6 单栈」。
    if mode == "dualstack":
        os.environ["HUB_LISTEN_MODE"] = "dualstack"
    else:
        os.environ["HUB_LISTEN_MODE"] = mode
    uvicorn.run("src.main:app", fd=sock.fileno(), log_level="info")


if __name__ == "__main__":
    main()
