# -*- coding: utf-8 -*-
"""P4（2026-12-08）：受保护面白名单不得被软链接绕过。

P1 加了白名单（`_assert_target_allowed`），但它只比对**字面路径**。
2026-12-08 实测反例：把 `~/.claude/settings.json` 做成指向
`~/.ssh/authorized_keys` 的软链接，P1 白名单**放行** —— 等于用自己的名义
往 ~/.ssh 里写。P4 改为先解析真实路径再判。

判据（与 acpgw `internal/policy/policy.go:165 canonical()` 同口径）：
1. 目标经 realpath 后仍须在白名单内
2. **悬空软链一律拒**（不是放行）—— 它会在写入时凭空长出白名单外的文件
3. 不误伤：正常文件、尚不存在的合法目标、HOME 自身是软链
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


class ModelcfgSymlinkP4(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("HOME")
        self._old_allow = os.environ.pop("MODELCFG_ALLOW_UNLISTED", None)
        self._tmp = tempfile.TemporaryDirectory(prefix="p4link-")
        os.environ["HOME"] = self._tmp.name
        if str(SRC) not in sys.path:
            sys.path.insert(0, str(SRC))
        import modelcfg_writers
        self.w = modelcfg_writers
        self.home = Path(self._tmp.name)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        if self._old_allow is not None:
            os.environ["MODELCFG_ALLOW_UNLISTED"] = self._old_allow
        self._tmp.cleanup()

    def test_symlink_into_ssh_is_rejected(self):
        """核心反例：白名单路径做成指向 ~/.ssh 的软链，必须拒。"""
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "authorized_keys").write_text("x")
        os.symlink(self.home / ".ssh" / "authorized_keys",
                   self.home / ".claude" / "settings.json")
        with self.assertRaises(ValueError):
            self.w._assert_target_allowed(self.home / ".claude" / "settings.json")

    def test_dangling_symlink_is_rejected(self):
        """悬空软链必须拒，不是放行。"""
        (self.home / ".claude").mkdir(parents=True)
        os.symlink(self.home / ".ssh" / "notexist",
                   self.home / ".claude" / "settings.json")
        with self.assertRaises(ValueError):
            self.w._assert_target_allowed(self.home / ".claude" / "settings.json")

    def test_normal_file_still_allowed(self):
        """不误伤：正常文件放行。"""
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude" / "settings.json").write_text("{}")
        self.w._assert_target_allowed(self.home / ".claude" / "settings.json")

    def test_nonexistent_legal_target_still_allowed(self):
        """不误伤：尚不存在的合法目标（新建配置）放行。"""
        self.w._assert_target_allowed(self.home / ".qoder" / "settings.json")

    def test_symlink_within_allowlist_is_allowed(self):
        """不误伤：软链但真实目标仍在白名单内 ⇒ 放行。"""
        (self.home / ".grok").mkdir(parents=True)
        real = self.home / ".grok" / "config.toml"
        real.write_text("x")
        os.symlink(real, self.home / ".grok" / "link.toml")
        # link.toml 不在白名单里（只有 config.toml），所以这里应当**拒**：
        # 断言的是「按真实路径判」这条规则本身，而真实路径是 config.toml（在白名单）
        self.w._assert_target_allowed(self.home / ".grok" / "link.toml")

    def test_home_itself_symlinked_not_broken(self):
        """不误伤：HOME 自身是软链时，合法路径不该被误判。"""
        real_home = tempfile.mkdtemp(prefix="p4real-")
        (Path(real_home) / ".claude").mkdir()
        (Path(real_home) / ".claude" / "settings.json").write_text("{}")
        link_home = Path(tempfile.mkdtemp(prefix="p4linkhome-")) / "h"
        os.symlink(real_home, link_home)
        os.environ["HOME"] = str(link_home)
        self.w._assert_target_allowed(link_home / ".claude" / "settings.json")

    def test_escape_valve_still_works(self):
        """逃生阀仍可用（仅排障，不设默认）。"""
        os.environ["MODELCFG_ALLOW_UNLISTED"] = "1"
        self.w._assert_target_allowed(Path("/etc/passwd"))


if __name__ == "__main__":
    unittest.main()