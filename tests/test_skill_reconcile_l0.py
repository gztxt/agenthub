#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-32 技能三真相对账 L0 闸门（2026-12-13）。

三面：磁盘 `SKILL.md` 的 frontmatter（内容权威）/ `skill_assets` 表（治理权威）/
`catalog` 的 `x_skill`（只投影）。判据（缺一即 T-32 未闭合）：

1. 盘上有、台账没有 ⇒ `disk_only` 点名；
2. 台账有、盘上没了 ⇒ `assets_only` 点名；
3. **改一处 frontmatter 后必须点名**：version 不一致进 `version_mismatch`（带两侧值）；
4. 台账存的摘要与盘上不一致 ⇒ `digest_mismatch`；
5. 投影差集只报告、**不影响 `ok`**（投影滞后是重扫能解决的运维问题，不是语义冲突）；
6. 对账**只读**：跑一遍不许往 `skill_assets` 写任何行（无静默修正）。

纪律：临时 db + 合成条目，不扫真实技能目录、不写生产库。
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import db            # noqa: E402
import skill_assets as sa  # noqa: E402


def _item(name, version="", scope="", digest=None, path="/x/skills/" + "n"):
    return {"name": name, "fm_version": version, "fm_scope": scope,
            "pkg_digest": digest, "realpath": path, "path": path, "route": "user"}


def _asset(slug, version="1.0.0", digest=None):
    return {"slug": slug, "owner": "o", "version": version, "scope": "global",
            "status": "draft", "digest": digest, "path": None}


class TestDiskFace(unittest.TestCase):
    def test_slug_is_lowercased_and_trimmed(self):
        face = sa.disk_face([_item("  Docx-CN  ", version="1.2.0", scope="global")])
        self.assertEqual(list(face), ["docx-cn"])
        self.assertEqual(face["docx-cn"]["version"], "1.2.0")
        self.assertEqual(face["docx-cn"]["scope"], "global")

    def test_empty_name_is_skipped(self):
        self.assertEqual(sa.disk_face([_item(""), _item(None), "junk"]), {})

    def test_realpath_wins_over_path(self):
        it = _item("a", path="/link/a")
        it["realpath"] = "/real/a"
        self.assertEqual(sa.disk_face([it])["a"]["path"], "/real/a")


class TestReconcile(unittest.TestCase):
    def test_clean_when_both_faces_agree(self):
        disk = sa.disk_face([_item("a", version="1.0.0", digest="d1")])
        out = sa.reconcile(disk, [_asset("a", digest="d1")])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["disk_only"], [])
        self.assertEqual(out["assets_only"], [])

    def test_disk_only_is_named(self):
        disk = sa.disk_face([_item("new-skill")])
        out = sa.reconcile(disk, [_asset("old-skill")])
        self.assertFalse(out["ok"])
        self.assertEqual(out["disk_only"], ["new-skill"])
        self.assertEqual(out["assets_only"], ["old-skill"])

    def test_version_mismatch_names_both_sides(self):
        # T-32 验收项：人为改一处 frontmatter 的 version ⇒ 必须点名
        disk = sa.disk_face([_item("docx-cn", version="1.2.0")])
        out = sa.reconcile(disk, [_asset("docx-cn", version="1.0.0")])
        self.assertFalse(out["ok"])
        self.assertEqual(out["version_mismatch"],
                         [{"slug": "docx-cn", "disk": "1.2.0", "assets": "1.0.0"}])

    def test_missing_version_on_either_side_is_not_mismatch(self):
        # frontmatter 没写 version ≠ 与台账冲突：那是「未声明」，不是「不一致」
        disk = sa.disk_face([_item("a", version="")])
        self.assertTrue(sa.reconcile(disk, [_asset("a", version="1.0.0")])["ok"])

    def test_digest_mismatch_is_named(self):
        disk = sa.disk_face([_item("a", digest="newdigest0000")])
        out = sa.reconcile(disk, [_asset("a", digest="olddigest0000")])
        self.assertFalse(out["ok"])
        self.assertEqual(out["digest_mismatch"],
                         [{"slug": "a", "assets": "olddigest000",
                           "disk": "newdigest000"}])

    def test_catalog_diff_does_not_flip_ok(self):
        # 投影滞后可以靠重扫解决，不该让健康面永久红
        disk = sa.disk_face([_item("a", path="/real/a")])
        out = sa.reconcile(disk, [_asset("a")], catalog_paths=["/other/z/SKILL.md"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["catalog"]["counts"]["catalog_only"], 1)
        self.assertEqual(out["catalog"]["counts"]["disk_not_projected"], 1)

    def test_no_catalog_key_when_not_requested(self):
        disk = sa.disk_face([_item("a")])
        self.assertNotIn("catalog", sa.reconcile(disk, [_asset("a")], None))

    def test_authority_is_spelled_out(self):
        # 权威口径必须写在返回值里，别只活在注释里
        out = sa.reconcile({}, [])
        self.assertEqual(out["authority"]["content"], "disk frontmatter")
        self.assertEqual(out["authority"]["governance"], "skill_assets")
        self.assertEqual(out["authority"]["catalog"], "projection-only")


class TestReconcileLiveIsReadOnly(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0skillrec-"))
        self._saved = db._conn
        db.init_db(self.tmp / "t.db")
        sa.ensure_schema()
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved

    def _count(self):
        return db.query("SELECT COUNT(*) AS n FROM skill_assets")[0]["n"]

    def test_does_not_write_any_row(self):
        before = self._count()
        out = sa.reconcile_live([_item("ghost")])
        self.assertIn("disk_only", out)
        self.assertEqual(out["disk_only"], ["ghost"])
        self.assertEqual(self._count(), before,
                         "对账写了库 ⇒ 差异被自动对齐，谁跟谁不一致就再也没人看见")

    def test_asset_rows_are_read_back(self):
        sa.upsert("known", "o", "1.0.0", "global")
        out = sa.reconcile_live([_item("known", version="1.0.0")])
        self.assertIn("assets", out)
        self.assertEqual(out["assets"], 1)


class TestWiring(unittest.TestCase):
    def _text(self, rel):
        return (_REPO / rel).read_text(encoding="utf-8")

    def test_scan_exposes_fm_version_and_scope(self):
        t = self._text("src/skill_scan.py")  # 断环F: 扫描迁 skill_scan
        self.assertIn('"fm_version"', t)
        self.assertIn('"fm_scope"', t)

    def test_status_reports_reconcile(self):
        self.assertIn("assets_reconcile", self._text("src/skill.py"))

    def test_adapter_is_projection_only(self):
        # 适配器不许写 skill_assets：投影只读，写口只有一个（upsert/transition）
        t = self._text("src/catalog/adapters/skills.py")
        for bad in ("skill_assets.upsert", "skill_assets.transition",
                    "INSERT INTO skill_assets", "UPDATE skill_assets"):
            self.assertNotIn(bad, t)


if __name__ == "__main__":
    unittest.main()