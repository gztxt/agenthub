#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T7-05 运维与发布——发布 runbook + 备份/恢复演练（真实 CLI 往返）。

守的不变量：
1. `docs/operations/RELEASE-RUNBOOK.md` 覆盖 安装 / 升级 / 迁移 / 回滚 / SQLite 恢复 / 发布说明 /
   健康检查 / 备份恢复演练 八段，且引用既有脚本（hub-restart.sh、post-restart-verify.sh、
   backup_verify.py、quality_gate.sh、l2_shadow_smoke.sh）与健康面（/health 字段、/api/alerts 9 条规则）；
2. 演练（临时目录，不碰生产 data/）：`backup_verify.py backup` → `verify` → 篡改目标库 → `restore`
   → 目标库行数恢复、`PRAGMA integrity_check=ok`、生成 `.bak-<ts>-restore` 回滚点、`backup_state.json` 落 `status=ok`；
3. 损坏的备份 `verify` 必须非零退出（闸门不是空转）；缺库 `verify` 退出码 2 + `MISSING`；
4. 发布说明单一真相源：`src/main.py::VERSION` == `CHANGELOG.md` 顶部 `## v<VERSION>`；
5. 运维脚本（hub-restart.sh / post-restart-verify.sh）`bash -n` 通过且含关键判据。

零宿主依赖：临时目录 sqlite、subprocess 调仓内脚本、读文档。**不允许 SKIP**。
"""
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
_RUNBOOK = _REPO / "docs" / "operations" / "RELEASE-RUNBOOK.md"
_BV = _REPO / "scripts" / "backup_verify.py"


class _ReleaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0drill-"))
        self.prod = self.tmp / "prod"
        self.prod.mkdir()
        c = sqlite3.connect(str(self.prod / "agents.db"))
        c.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, v TEXT)")
        c.executemany("INSERT INTO items(v) VALUES(?)", [("row-%d" % i,) for i in range(20)])
        c.commit()
        c.close()
        c = sqlite3.connect(str(self.prod / "catalog.db"))
        c.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, title TEXT)")
        c.executemany("INSERT INTO docs(title) VALUES(?)", [("d%d" % i,) for i in range(5)])
        c.commit()
        c.close()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _cli(self, *args):
        return subprocess.run([sys.executable, str(_BV)] + list(args),
                              capture_output=True, text=True, cwd=str(self.tmp))

    def _rows(self, db_path, table="items"):
        c = sqlite3.connect(str(db_path))
        try:
            return c.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        finally:
            c.close()

    def _integrity(self, db_path):
        c = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        try:
            return c.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            c.close()

    # ── Runbook ─────────────────────────────────────────────────────────

    def test_runbook_covers_all_sections_and_tools(self):
        s = _RUNBOOK.read_text(encoding="utf-8")
        for kw in ("## 1. 安装", "## 2. 升级", "## 3. 迁移", "## 4. 回滚",
                   "## 5. SQLite 恢复", "## 6. 发布说明", "## 7. 健康检查", "## 8. 备份恢复演练"):
            self.assertIn(kw, s, "RELEASE-RUNBOOK.md 缺章节 %r" % kw)
        for kw in ("scripts/hub-restart.sh", "scripts/post-restart-verify.sh",
                   "scripts/backup_verify.py", "scripts/quality_gate.sh",
                   "scripts/l2_shadow_smoke.sh", "scripts/shadow_start.sh",
                   "tests/test_db_migration_l0.py", "tests/test_changelog_drift.py",
                   "tests/test_release_drill_l0.py", "RESTORE-RUNBOOK.md", "CI-GATES.md",
                   "backup_state.json", "running_matches_head", "code_stale",
                   "needs_restart", "code_fp_boot", "code_fp_worktree", "db_ok",
                   "无进展任务", "agent 反复失败", "记忆后端不可用", "DB 锁", "积压",
                   "authz 异常", "预算超支", "备份失败", "运行版本"):
            self.assertIn(kw, s, "RELEASE-RUNBOOK.md 缺 %r" % kw)

    def test_changelog_top_matches_main_version(self):
        main_src = (_REPO / "src" / "main.py").read_text(encoding="utf-8")
        m = re.search(r'^VERSION\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"', main_src, re.M)
        self.assertIsNotNone(m, "main.py 找不到 VERSION")
        ver = m.group(1)
        cl = (_REPO / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
        top = next(ln.strip() for ln in cl if ln.strip().startswith("## v"))
        self.assertTrue(top.startswith("## v" + ver + " "),
                        "CHANGELOG 顶部 %r 与 main.VERSION %s 不一致（test_changelog_drift 会拦）"
                        % (top[:40], ver))
        self.assertTrue((_REPO / "tests" / "test_changelog_drift.py").is_file())

    def test_ops_scripts_syntax_and_markers(self):
        for name in ("hub-restart.sh", "post-restart-verify.sh"):
            p = _REPO / "scripts" / name
            r = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, "%s bash -n 失败：%s" % (name, r.stderr))
        hr = (_REPO / "scripts" / "hub-restart.sh").read_text(encoding="utf-8")
        for kw in ("--check", "--reason", "term_sessions", "COOLDOWN", "restart.log"):
            self.assertIn(kw, hr)
        prv = (_REPO / "scripts" / "post-restart-verify.sh").read_text(encoding="utf-8")
        for kw in ("OK   ", "FAIL ", "SUMMARY"):
            self.assertIn(kw, prv)

    # ── 备份 / 校验 / 还原 演练（真实 CLI） ─────────────────────────────

    def test_backup_verify_restore_roundtrip(self):
        bk = self.tmp / "backup-1"
        r = self._cli("backup", "--src", str(self.prod), "--dest", str(bk),
                      "--dbs", "agents.db,catalog.db")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("backed up agents.db", r.stdout)
        self.assertTrue((bk / "agents.db").is_file())
        self.assertTrue((bk / "catalog.db").is_file())
        info = (bk / "BACKUP-INFO.txt").read_text(encoding="utf-8")
        self.assertIn("dbs=agents.db,catalog.db", info)
        import json
        st = json.loads((self.prod / "backup_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["dbs"], ["agents.db", "catalog.db"])
        self.assertEqual(st["tables"], {"agents.db": 1, "catalog.db": 1})
        self.assertEqual(self._rows(bk / "agents.db"), 20)

        rv = self._cli("verify", "--src", str(bk), "--dbs", "agents.db,catalog.db")
        self.assertEqual(rv.returncode, 0, rv.stdout + rv.stderr)
        self.assertIn("OK", rv.stdout)
        self.assertEqual(rv.stdout.count("(ok)"), 2)

        # 篡改目标库（模拟事故后需要恢复）
        c = sqlite3.connect(str(self.prod / "agents.db"))
        c.execute("DELETE FROM items")
        c.execute("INSERT INTO items(v) VALUES('mutated')")
        c.commit()
        c.close()
        self.assertEqual(self._rows(self.prod / "agents.db"), 1)

        rr = self._cli("restore", "--src", str(bk), "--dest", str(self.prod),
                       "--dbs", "agents.db,catalog.db")
        self.assertEqual(rr.returncode, 0, rr.stdout + rr.stderr)
        self.assertIn("backed up existing", rr.stdout)
        self.assertIn("restored", rr.stdout)
        baks = list(self.prod.glob("agents.db.bak-*-restore"))
        self.assertEqual(len(baks), 1, "还原前必须把目标另存回滚点")
        self.assertEqual(self._rows(baks[0]), 1, "回滚点保存的是被替换前的（篡改后）目标")
        self.assertEqual(self._rows(self.prod / "agents.db"), 20)
        self.assertEqual(self._integrity(self.prod / "agents.db"), "ok")
        self.assertEqual(self._rows(self.prod / "catalog.db", "docs"), 5)

    def test_corrupted_backup_verify_fails(self):
        bk = self.tmp / "backup-bad"
        r = self._cli("backup", "--src", str(self.prod), "--dest", str(bk), "--dbs", "agents.db")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (bk / "agents.db").write_bytes(b"this is not a sqlite database " * 200)
        rv = self._cli("verify", "--src", str(bk), "--dbs", "agents.db")
        self.assertNotEqual(rv.returncode, 0, "损坏的备份 verify 必须非零退出")
        out = rv.stdout + rv.stderr
        self.assertTrue(("FAIL" in out) or ("Error" in out) or ("error" in out),
                        "损坏备份应报错：%r" % out[:200])

    def test_verify_missing_db_exits_2(self):
        empty = self.tmp / "empty-src"
        empty.mkdir()
        rv = self._cli("verify", "--src", str(empty), "--dbs", "agents.db")
        self.assertEqual(rv.returncode, 2)
        self.assertIn("MISSING", rv.stdout)


if __name__ == "__main__":
    unittest.main()
