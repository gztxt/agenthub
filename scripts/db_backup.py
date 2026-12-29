#!/usr/bin/env python3
"""AgentHub DB 定时备份 + 完整性探针（2026-12-29 主库损坏事故后新增）。

- 在线一致性备份 agents.db / catalog.db（sqlite3 backup API，不停服）
- 备份后对副本跑 quick_check，失败即非零退出（timer 失败可见）
- 保留最近 KEEP 份，目录由 AGENTHUB_BACKUP_DIR 指定，默认 /vol1/backups/agenthub-db
- 数据目录由 AGENTHUB_DATA_DIR 指定，默认 <repo>/data
零第三方依赖。
"""
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

KEEP = int(os.environ.get("AGENTHUB_BACKUP_KEEP", "7"))
REPO = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("AGENTHUB_DATA_DIR", REPO / "data"))
BACKUP_DIR = Path(os.environ.get("AGENTHUB_BACKUP_DIR", "/vol1/backups/agenthub-db"))
DBS = ["agents.db", "catalog.db"]


def backup_one(name: str, ts: str) -> Path:
    src_path = DATA_DIR / name
    dst_path = BACKUP_DIR / f"{name}.{ts}.bak"
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(dst_path)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    chk = sqlite3.connect(f"file:{dst_path}?mode=ro", uri=True)
    result = chk.execute("pragma quick_check").fetchone()[0]
    chk.close()
    if result != "ok":
        raise RuntimeError(f"{name} backup quick_check failed: {result}")
    return dst_path


def prune(name: str) -> None:
    files = sorted(BACKUP_DIR.glob(f"{name}.*.bak"))
    for old in files[:-KEEP]:
        old.unlink()


def main() -> int:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    for name in DBS:
        if not (DATA_DIR / name).exists():
            print(f"skip {name}: not found in {DATA_DIR}")
            continue
        out = backup_one(name, ts)
        prune(name)
        print(f"ok {out} {out.stat().st_size} bytes quick_check=ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
