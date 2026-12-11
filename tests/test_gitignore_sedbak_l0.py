#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T-03 —— .gitignore 须覆盖 sed 备份件（凭据备份误提交面）。

背景：`sed -i` 改 `.env` 会留下 `.env.sedbak` / `.env.sedbak2` /
`.env.sedbak-<时间戳>`，与现役 `.env` 含同一批 token，却不匹配既有的
`*.bak-*` 规则（后缀是 sedbak 不是 bak），曾可被误收进提交。

判定方法：只读仓内 `.gitignore` 文本，抽出含 `sedbak` 的模式行，
用 `fnmatch.fnmatchcase` 对**基名**（无斜杠模式在 gitignore 里匹配
任意层级的文件名）判定，**不依赖 git 二进制**，也不读真实 `.env`。
用例在临时目录里造空文件跑（hermetic，可在任何 cwd 执行）。

正反两向都要钉：
  命中（不许误收）：.env.sedbak、.env.sedbak2、.env.sedbak-20260101
  不误伤：.env、.env.example、data/backups/x.bak
"""
import fnmatch
import pathlib
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]


def _sedbak_patterns() -> list[str]:
    """从 .gitignore 抽出 sedbak 模式行（去注释/空行/取反行）。"""
    lines = (_REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    pats = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        if "sedbak" in line:
            pats.append(line.lstrip("/"))
    return pats


def _ignored_by_sedbak(relpath: str, patterns: list[str]) -> bool:
    """无斜杠的 gitignore 模式按基名匹配（fnmatch 不特殊处理点文件，
    与 git wildmatch 对前导点的一致行为一致）。"""
    name = relpath.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


class SedbakGitignoreL0(unittest.TestCase):
    def setUp(self):
        self.patterns = _sedbak_patterns()
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: _rmtree(self.tmp))

    def _touch(self, relpath: str) -> str:
        p = self.tmp / relpath
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")
        return relpath

    def test_has_generic_sedbak_pattern_not_hardcoded_single_file(self):
        # A1：须有通配模式兜住整类命名，而不是只写死一个文件名。
        self.assertTrue(self.patterns, ".gitignore 无任何 sedbak 模式")
        self.assertTrue(
            any("sedbak" in p and "*" in p for p in self.patterns),
            f"无通用 sedbak 通配模式，现有: {self.patterns}")

    def test_sedbak_files_are_ignored(self):
        for name in (".env.sedbak", ".env.sedbak2", ".env.sedbak-20260101"):
            self._touch(name)
            self.assertTrue(
                _ignored_by_sedbak(name, self.patterns),
                f"{name} 应被 sedbak 规则忽略")

    def test_sedbak_files_are_ignored_at_any_depth(self):
        rel = self._touch("sub/dir/.env.sedbak")
        self.assertTrue(_ignored_by_sedbak(rel, self.patterns))

    def test_does_not_swallow_legit_files(self):
        # 不误伤：真凭据本体、样板、既有 .bak 备份都不归新规则管。
        for name in (".env", ".env.example", "x.bak"):
            self._touch(name)
            self.assertFalse(
                _ignored_by_sedbak(name, self.patterns),
                f"{name} 不应被 sedbak 规则判为忽略")
        # data/backups/x.bak：按同一匹配函数（基名）亦须为 False。
        rel = self._touch("data/backups/x.bak")
        self.assertFalse(_ignored_by_sedbak(rel, self.patterns))


def _rmtree(path: pathlib.Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
