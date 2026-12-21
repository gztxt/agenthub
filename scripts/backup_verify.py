#!/usr/bin/env python3
"""SQLite 一致性备份 / 校验 / 还原脚本（T0-03）。

只依赖标准库。用 sqlite3 backup API 取一致性快照（正确处理 WAL），
备份后做 PRAGMA integrity_check；还原前校验源快照并保留目标原文件（.bak-*）。

用法：
  python scripts/backup_verify.py backup  [--src DIR] [--dest DIR] [--dbs agents.db,catalog.db]
  python scripts/backup_verify.py verify  [--src DIR]
  python scripts/backup_verify.py restore [--src DIR] [--dest DIR] [--dbs ...]

默认 --src 为仓库 data/，--dest 为 work/backups/<UTC时间戳>/。
"""
import argparse
import datetime as _dt
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_SRC = REPO / "data"
DEFAULT_DBS = ("agents.db", "catalog.db")


def _ts():
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def _backup_one(src: Path, dst: Path) -> int:
    if not src.exists():
        raise FileNotFoundError(str(src))
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    s = sqlite3.connect("file:%s?mode=ro" % src, uri=True)
    try:
        d = sqlite3.connect(str(dst))
        try:
            s.backup(d)
            d.commit()
        finally:
            d.close()
    finally:
        s.close()
    c = sqlite3.connect("file:%s?mode=ro" % dst, uri=True)
    try:
        row = c.execute("PRAGMA integrity_check").fetchone()
        ok = row and row[0] == "ok"
        if not ok:
            raise RuntimeError("integrity_check failed for %s: %r" % (dst, row))
        n = c.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    finally:
        c.close()
    return int(n)


def _write_state(src: Path, state: dict) -> None:
    """T6-05：把最近一次备份结果写到 <src>/backup_state.json（供 /api/alerts 的备份失败告警读取）。
    写失败只打印一行：状态文件不是备份本身，绝不能反过来把成功的备份弄失败。"""
    try:
        p = Path(src) / "backup_state.json"
        p.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print("WARN 写 backup_state.json 失败（不影响备份）：%s: %s"
              % (type(e).__name__, str(e)[:120]))


def cmd_backup(args):
    src = Path(args.src)
    dest = Path(args.dest) if args.dest else REPO / "work" / "backups" / _ts()
    names = [x.strip() for x in args.dbs.split(",") if x.strip()]
    try:
        dest.mkdir(parents=True, exist_ok=True)
        tables = {}
        for name in names:
            n = _backup_one(src / name, dest / name)
            tables[name] = n
            print("backed up %s -> %s (tables=%d)" % (name, dest / name, n))
        (dest / "BACKUP-INFO.txt").write_text(
            "created=%s\nsrc=%s\ndbs=%s\n"
            % (_dt.datetime.now().isoformat(), src, ",".join(names)),
            encoding="utf-8")
        _write_state(src, {"status": "ok",
                           "at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                           "dest": str(dest), "dbs": names, "tables": tables})
        return 0
    except Exception as e:
        _write_state(src, {"status": "failed",
                           "at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                           "error": "%s: %s" % (type(e).__name__, str(e)[:300]),
                           "dest": str(dest), "dbs": names})
        raise


def cmd_verify(args):
    src = Path(args.src)
    names = [x.strip() for x in args.dbs.split(",") if x.strip()] if args.dbs else DEFAULT_DBS
    rc = 0
    for name in names:
        p = src / name
        if not p.exists():
            print("MISSING %s" % p)
            rc = 2
            continue
        c = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
        try:
            row = c.execute("PRAGMA integrity_check").fetchone()
        finally:
            c.close()
        ok = row and row[0] == "ok"
        print("%s %s (%s)" % ("OK" if ok else "FAIL", p, row[0] if row else "?"))
        if not ok:
            rc = 1
    return rc


def cmd_restore(args):
    src = Path(args.src)
    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)
    names = [x.strip() for x in args.dbs.split(",") if x.strip()] if args.dbs else DEFAULT_DBS
    for name in names:
        s = src / name
        if not s.exists():
            raise FileNotFoundError(str(s))
        t = dest / name
        if t.exists():
            bak = t.with_name(t.name + ".bak-" + _ts() + "-restore")
            shutil.copy2(t, bak)
            print("backed up existing %s -> %s" % (t, bak))
        # 通过 SQLite 连接还原（比裸 copy 更能处理 WAL 残留）
        cs = sqlite3.connect("file:%s?mode=ro" % s, uri=True)
        cd = sqlite3.connect(str(t))
        try:
            cs.backup(cd)
            cd.commit()
        finally:
            cd.close()
            cs.close()
        print("restored %s -> %s" % (s, t))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("backup", "verify", "restore"):
        sp = sub.add_parser(name)
        sp.add_argument("--src", default=None)
        sp.add_argument("--dest", default=None)
        sp.add_argument("--dbs", default=None)
    a = p.parse_args(argv)
    if a.cmd == "backup":
        a.src = a.src or str(DEFAULT_SRC)
        a.dbs = a.dbs or ",".join(DEFAULT_DBS)
        return cmd_backup(a)
    if a.cmd == "verify":
        a.src = a.src or str(DEFAULT_SRC)
        return cmd_verify(a)
    if a.cmd == "restore":
        a.src = a.src or str(DEFAULT_SRC)
        a.dest = a.dest or str(DEFAULT_SRC)
        return cmd_restore(a)
    return 2


if __name__ == "__main__":
    sys.exit(main())
