#!/usr/bin/env python3
"""term_recordings 保留期清理（默认 dry-run，只报告不删除）。

背景：进程内 retention_loop 每小时跑 sweep，保留期默认 30 天
（2026-11-05 用户裁定，TERM_RECORD_RETENTION_DAYS 可覆盖）。
本脚本用于维护窗口手动评估/执行更短保留期（如 7 天）。

纪律：
- 默认 dry-run；--apply 才删除，且分批（每批 BATCH 行）避免长事务
- 单写者：--apply 前应停 hub 或确认无终端会话，避免与进程内写者争锁；
  脚本用 busy_timeout 等待，删后不 VACUUM（回收空间需维护窗口单独做）
- 数据目录 AGENTHUB_DATA_DIR，默认 <repo>/data
零第三方依赖。
"""
import argparse
import os
import sqlite3
import time
from pathlib import Path

BATCH = 20000
REPO = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("AGENTHUB_DATA_DIR", REPO / "data"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--apply", action="store_true", help="真删除（默认 dry-run）")
    args = ap.parse_args()
    db_path = DATA_DIR / "agents.db"
    cutoff = time.time() - args.days * 86400
    mode = "rw" if args.apply else "ro"
    conn = sqlite3.connect(f"file:{db_path}?mode={mode}", uri=True, timeout=30)
    total = conn.execute("SELECT COUNT(*) FROM term_recordings").fetchone()[0]
    expired = conn.execute(
        "SELECT COUNT(*) FROM term_recordings WHERE ts < ?", (cutoff,)).fetchone()[0]
    print(f"term_recordings total={total} older_than_{args.days}d={expired}")
    if not args.apply:
        print("dry-run: 未删除。执行删除加 --apply（先停 hub 或确认无终端会话）")
        return 0
    deleted = 0
    while True:
        cur = conn.execute(
            "DELETE FROM term_recordings WHERE rowid IN "
            "(SELECT rowid FROM term_recordings WHERE ts < ? LIMIT ?)",
            (cutoff, BATCH))
        conn.commit()
        deleted += cur.rowcount
        if cur.rowcount < BATCH:
            break
    print(f"deleted={deleted}（空间回收需维护窗口 VACUUM）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
