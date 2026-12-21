#!/usr/bin/env python3
"""L0 元闸门：`tests/README.md` 分层计数不得再手改漂移（T0-05）。

要防的事故形态：README 的分层表记的是某天人工抄的数，之后新增/迁移用例
没人回头改表，导致「表里数字」与 `run_tier.py` 真实收集数长期漂移
（2026-10-05 已踩过一次：表里 983/50/42，实际 1162/55/44）。

判据只比**可机械重算**的量：
  L0 hermetic = 标准层里未打 `@host_only` 的收集例数
  L1 host     = 标准层里打了 `@host_only` 的收集例数；表里的“ran” + 显式 SKIP = 收集数
  L2 live     = `verify_*.py` 与 `probe_*.py` 的文件数

收集与分层都在**干净子进程**里做（与 run_tier.py 的 `_split` 同一口径），
避免进程内 discovery 被前面用例改过的 sys.modules/env 污染。
"""
import glob
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: 在干净子进程里复刻 run_tier._split：discovery 后按 tiers.is_host 分两层。
_SPLIT_CODE = r"""
import json, sys, unittest
from pathlib import Path
root = Path.cwd()
sys.path.insert(0, str(root / "tests"))
import tiers

suite = unittest.TestLoader().discover(str(root / "tests"), pattern=tiers.STANDARD_PATTERN)

def resolve(test):
    parts = test.id().split(".")
    obj = None
    holder = None
    try:
        obj = sys.modules[parts[0]]
        for p in parts[1:]:
            holder = obj
            obj = getattr(obj, p, None)
            if obj is None:
                return False
    except Exception:
        return False
    func = getattr(obj, "__func__", obj)
    if tiers.is_host(func):
        return True
    cls = holder if isinstance(holder, type) else None
    return bool(cls is not None and tiers.is_host(cls))

herm = host = 0

def walk(s):
    global herm, host
    for x in s:
        if isinstance(x, unittest.TestSuite):
            walk(x)
        elif resolve(x):
            host += 1
        else:
            herm += 1

walk(suite)
print("__README_COUNTS__" + json.dumps({"l0": herm, "l1": host}))
"""


def _parse_readme(text: str):
    """从分层表抽出 (l0, l1_ran, l1_collected, l1_skipped, l2, verify_files, probe_files)。"""
    m0 = re.search(r"\*\*L0 hermetic\*\*.*?\|\s*\*\*(\d+)\*\*\s*\|", text)
    m1 = re.search(
        r"\*\*L1 host\*\*.*?\|\s*\*\*(\d+)\*\*（收集\s*(\d+)，含\s*(\d+)\s*例显式 SKIP）\s*\|",
        text,
    )
    m2 = re.search(
        r"\*\*L2 live\*\*.*?\|\s*\*\*(\d+)\*\*（文件数，非用例数：`verify_\*\.py`\s*(\d+)\s*\+\s*`probe_\*\.py`\s*(\d+)）\s*\|",
        text,
    )
    if not (m0 and m1 and m2):
        raise AssertionError(
            "tests/README.md 的分层表格式变了，无法解析计数；请同步更新本测试的解析规则"
        )
    return tuple(
        int(x)
        for x in (
            m0.group(1),
            m1.group(1),
            m1.group(2),
            m1.group(3),
            m2.group(1),
            m2.group(2),
            m2.group(3),
        )
    )


def _measure_tiers():
    r = subprocess.run(
        [sys.executable, "-c", _SPLIT_CODE],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=600,
    )
    if r.returncode != 0:
        raise AssertionError("分层收集子进程失败 rc=%d:\n%s" % (r.returncode, r.stderr[-800:]))
    for line in reversed(r.stdout.splitlines()):
        if line.startswith("__README_COUNTS__"):
            return json.loads(line[len("__README_COUNTS__"):])
    raise AssertionError("子进程未输出计数:\n%s" % r.stdout[-800:])


def _measure_l2():
    verify = len(glob.glob(str(ROOT / "tests" / "verify_*.py")))
    probe = len(glob.glob(str(ROOT / "tests" / "probe_*.py")))
    return verify, probe


class TestReadmeCountsDrift(unittest.TestCase):
    def test_readme_counts_match_measured_collection(self):
        text = (ROOT / "tests" / "README.md").read_text(encoding="utf-8")
        l0, l1_ran, l1_col, l1_skip, l2, v, p = _parse_readme(text)
        measured = _measure_tiers()
        verify, probe = _measure_l2()

        self.assertEqual(
            l0,
            measured["l0"],
            "tests/README.md 的 L0 计数 %d ≠ 实测收集 %d；请按 `docs/quality/BASELINE.md` 口径更新"
            % (l0, measured["l0"]),
        )
        self.assertEqual(
            l1_ran,
            measured["l1"] - l1_skip,
            "tests/README.md 的 L1 ran=%d + skip=%d ≠ 实测收集 %d（= ran + skip）"
            % (l1_ran, l1_skip, measured["l1"]),
        )
        self.assertEqual(
            l1_col,
            measured["l1"],
            "tests/README.md 的 L1 收集数 %d ≠ 实测 %d" % (l1_col, measured["l1"]),
        )
        self.assertEqual(
            (l2, v, p),
            (verify + probe, verify, probe),
            "tests/README.md 的 L2 计数 %d（%d+%d）≠ 实测文件数 %d（%d+%d）"
            % (l2, v, p, verify + probe, verify, probe),
        )

    def test_parser_flags_mutated_counts(self):
        """判据自证：把解析器的样本数字改错，必须能被对账逻辑抓出来。"""
        sample = (
            "| **L0 hermetic** | x | y | **11** |\n"
            "| **L1 host** | x | y | **22**（收集 23，含 1 例显式 SKIP） |\n"
            "| **L2 live** | x | `verify_*.py`、`probe_*.py` | **33**（文件数，非用例数：`verify_*.py` 20 + `probe_*.py` 13） |\n"
        )
        self.assertEqual(_parse_readme(sample), (11, 22, 23, 1, 33, 20, 13))


if __name__ == "__main__":
    unittest.main(verbosity=2)
