"""心跳探针：子进程 CPU ticks / IO 字节双信号判挂住。

拆分阶段3 自 tasks_runner.py 逐字搬运（只搬运不改行为）。
HEARTBEAT_STALL_S 为 import 期 env 值常量：赋值 patch 须指本模块
（门面 re-export 赋值不传导）。
"""
import os

# 心跳判据：连续这么多秒 CPU ticks 无增长即判挂住（区别于总时长 TASK_TIMEOUT_S）。
HEARTBEAT_STALL_S = int(os.getenv("TASK_HEARTBEAT_STALL_S", "120"))


def _proc_cpu_ticks(pid: int):
    """读子进程累计 CPU ticks（utime+stime）。进程已消失/字段异常 ⇒ None。

    判据是**增量**不是绝对值：本轮 ticks − 上轮 ticks > 0 才算有心跳。这把
    「CPU 低但真在跑」（等网络 I/O）与「CPU 零增长且已停」（挂住）区分开。
    """
    try:
        with open("/proc/%d/stat" % int(pid), "r") as fh:
            # comm 字段可能含空格/括号 ⇒ 从最后一个 ')' 后切，后面依次是
            # state(0) ppid(1) pgrp(2) … utime(11) stime(12)。
            fields = fh.read().rsplit(")", 1)[1].split()
        return int(fields[11]) + int(fields[12])
    except Exception:  # noqa: BLE001 — 进程消失是常态，不是错误
        return None


def _proc_io_bytes(pid: int):
    """读子进程累计 IO 字节（read_bytes+write_bytes）。读不到 ⇒ None。

    T-10 第二信号：长 IO 任务（写大文件 / 大量网络/磁盘交互）CPU ticks 可能
    长时间不动，但字节数在涨——只看 ticks 就会误杀。判据同样是**增量**。

    为什么用 `read_bytes+write_bytes` 而不是 `rchar/wchar`：后者含 page cache
    命中与管道，几乎总是增长，会变成「永不判死」的假信号；前者只算真正落到
    块层的 IO，与「在干活」相关度高得多。
    """
    try:
        out = {}
        with open("/proc/%d/io" % int(pid), "r") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                if k in ("read_bytes", "write_bytes"):
                    out[k] = int(v.strip())
        if not out:
            return None
        return int(out.get("read_bytes", 0)) + int(out.get("write_bytes", 0))
    except Exception:  # noqa: BLE001 — 内核未开 taskstats/进程消失都算「读不到」
        return None


#: 心跳双信号判定（纯函数，便于 L0 用假时钟钉方向）。
#:
#: 返回 True 表示「判定挂住」。两个条件必须**同时**成立：
#:   ① 距 last_progress_at 已超 stall_s（时间维度）；
#:   ② 本轮 ticks 与 IO 字节都没增长（信号维度，任一增长就算有动静）。
#: 单调条件 ⇒ 长 IO（ticks 静默但 IO 涨）不误杀；忙循环（ticks 涨）不误杀；
#: 真挂住（两者都静默）才杀。
#: 信号为 None（采不到）时**不据此判死** —— 不知道不等于有问题。
def heartbeat_is_stalled(silent_s: float, stall_s: float,
                         ticks_grew, io_grew) -> bool:
    if silent_s < stall_s:
        return False
    if ticks_grew is True or io_grew is True:
        return False
    if ticks_grew is None or io_grew is None:
        # 任一信号采不到 ⇒ 不据此判死。与旧实现同口径（旧代码 `ticks is None: continue`）：
        # 「不知道」不等于「有问题」，宁可漏杀不可误杀（误杀会打断还在干活的长任务）。
        return False
    return True
