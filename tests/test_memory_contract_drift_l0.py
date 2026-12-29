"""记忆层口径漂移闸门（T5-01，2026-12-20）。

判据：`src/memory_consts.py::MEMORY_LAYERS` 是层标签的单一真源，`docs/CONTRACTS.md` §2
的表格必须与它逐项一致；两边都要保留「外部 Wiki 仍是权威，不建第二 Wiki」。
只读源码文本 / AST，不 import `src.memory`（L0 hermetic）。
"""
import ast
import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
MEMORY_PY = _REPO / "src" / "memory_consts.py"
CONTRACTS_MD = _REPO / "docs" / "CONTRACTS.md"


def _memory_layers_from_source():
    tree = ast.parse(MEMORY_PY.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "MEMORY_LAYERS":
                    return ast.literal_eval(node.value)
    raise AssertionError("src/memory_consts.py 里找不到 MEMORY_LAYERS 字面量")


def _contracts_section2():
    text = CONTRACTS_MD.read_text(encoding="utf-8")
    m = re.search(r"^## 2\. 记忆层.*?(?=^## 3\.)", text, re.M | re.S)
    assert m, "docs/CONTRACTS.md 找不到 §2 记忆层章节"
    return m.group(0)


def _contracts_layers():
    section = _contracts_section2()
    rows = {}
    for line in section.splitlines():
        m = re.match(r"^\|\s*(M\d)\s*\|\s*([^|]+?)\s*\|", line)
        if m:
            rows[m.group(1)] = m.group(2)
    return rows


class MemoryLayerContractDrift(unittest.TestCase):
    def test_memory_layers_matches_contracts_table(self):
        code = _memory_layers_from_source()
        doc = _contracts_layers()
        self.assertEqual(doc, code,
                         "docs/CONTRACTS.md §2 的 M1/M2/M3 名字与 "
                         "src/memory_consts.py::MEMORY_LAYERS 不一致（文档漂移）")

    def test_layer_names_are_canonical_long_terms(self):
        self.assertEqual(_memory_layers_from_source(), {
            "M1": "短期工作记录",
            "M2": "长期知识经验",
            "M3": "稳定用户与环境画像",
        })

    def test_wiki_authority_statement_present_on_both_sides(self):
        section = _contracts_section2()
        memory_doc = ast.get_docstring(ast.parse(
            (_REPO / "src" / "memory.py").read_text(encoding="utf-8"))) or ""
        for label, text in (("docs/CONTRACTS.md §2", section),
                            ("src/memory.py docstring", memory_doc)):
            self.assertIn("外部 Wiki 仍是权威", text, f"{label} 缺 Wiki 权威声明")
            self.assertIn("不建第二 Wiki", text, f"{label} 缺「不建第二 Wiki」声明")


if __name__ == "__main__":
    unittest.main()
