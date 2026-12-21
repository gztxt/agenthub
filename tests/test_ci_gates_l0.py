#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：T7-04 CI/CD 与质量闸门（ci.yml + quality_gate/frontend_lint/security_scan/deps_lock）。

守的不变量：
1. `.github/workflows/ci.yml`：默认 CI 跑 L0 hermetic（零跳过）+ 收集器对账 + 静态质量闸门
   （`quality_gate.sh --fast`）；`workflow_dispatch` 可选 `l1-isolated`（`run_tests.sh host`）与
   `l2-shadow-probe`（`l2_shadow_smoke.sh 3290`），跑在自托管 runner 上；
2. `scripts/quality_gate.sh` / `scripts/l2_shadow_smoke.sh` 过 `bash -n` 且包含必需步骤
   （影子脚本按 `shadow.pid` 精确 kill，禁用 `pkill`）；
3. 前端 lint：对真实仓库跑 `node --check` 全过（checked≥20, failed=0），坏样本被检出；
4. 安全扫描：对真实仓库 0 发现；自造样本（运行期拼出的假凭据 / eval / shell=True）被检出，
   且输出**不回显凭据值**；
5. 依赖锁定：真实 requirements.txt 全部 `==` 锁定（9 条），样本里的 `>=` / 无版本行被检出；
6. `bash scripts/quality_gate.sh --fast` 真实执行退出码 0（三项静态闸门 + 跳过 L0 提示）；
7. `docs/quality/CI-GATES.md` 记录全部闸门与命令。

零宿主依赖：读文件 / 临时目录 / subprocess 调仓内脚本，不起服务、不 import src.main。**不允许 SKIP**。
"""
import contextlib
import importlib.util
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
_CI = _REPO / ".github" / "workflows" / "ci.yml"
_GATE = _REPO / "scripts" / "quality_gate.sh"
_SHADOW = _REPO / "scripts" / "l2_shadow_smoke.sh"
_DOC = _REPO / "docs" / "quality" / "CI-GATES.md"


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, str(_REPO / rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _CiGatesCase(unittest.TestCase):
    def test_ci_has_l0_and_static_gates(self):
        s = _CI.read_text(encoding="utf-8")
        for kw in ("l0-hermetic", "bash scripts/quality_gate.sh --fast",
                   "bash scripts/run_tests.sh hermetic-clean",
                   "python -m unittest discover -s tests -t . --collect-only",
                   "python -m pytest tests --collect-only",
                   "actions/setup-node@v4"):
            self.assertIn(kw, s, "ci.yml 缺 %r" % kw)
        self.assertNotIn("continue-on-error: true", s)

    def test_ci_has_isolated_l1_and_l2_dispatch_jobs(self):
        s = _CI.read_text(encoding="utf-8")
        for kw in ("workflow_dispatch:", "inputs.run_l1 == true", "inputs.run_l2 == true",
                   "runs-on: [self-hosted, linux, agenthub]", "l1-isolated:",
                   "l2-shadow-probe:", "bash scripts/run_tests.sh host",
                   "bash scripts/l2_shadow_smoke.sh 3290"):
            self.assertIn(kw, s, "ci.yml 缺 %r" % kw)

    def test_shell_scripts_syntax_and_content(self):
        for p in (_GATE, _SHADOW):
            r = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, "bash -n 失败 %s: %s" % (p.name, r.stderr))
        g = _GATE.read_text(encoding="utf-8")
        for kw in ("scripts/check_deps_lock.py", "scripts/frontend_lint.py",
                   "scripts/security_scan.py", "scripts/run_tests.sh hermetic",
                   '"$FAST" = "1"'):
            self.assertIn(kw, g, "quality_gate.sh 缺 %r" % kw)
        sh = _SHADOW.read_text(encoding="utf-8")
        for kw in ("scripts/shadow_start.sh", "shadow.pid", "kill", "/health",
                   "/api/meta", "/api/contract", "/api/events/timeline", "trap cleanup EXIT"):
            self.assertIn(kw, sh, "l2_shadow_smoke.sh 缺 %r" % kw)
        code_lines = [ln for ln in sh.splitlines() if not ln.lstrip().startswith("#")]
        self.assertNotIn("pkill", "\n".join(code_lines), "禁止 pkill -f，按精确 PID 停")

    def test_frontend_lint_real_repo_and_bad_sample(self):
        r = subprocess.run([sys.executable, "scripts/frontend_lint.py"],
                           cwd=str(_REPO), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("failed=0", r.stdout)
        import re
        m = re.search(r"checked=(\d+)", r.stdout)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(int(m.group(1)), 20)
        node = shutil.which("node")
        self.assertTrue(node, "需要 node（CI 由 actions/setup-node 提供）")
        mod = _load("fe_lint_mod", "scripts/frontend_lint.py")
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0lint-"))
        try:
            bad = tmp / "bad.js"
            bad.write_text("function ( { const = ;", encoding="utf-8")
            ok, err = mod.check_file(node, bad)
            self.assertFalse(ok)
            self.assertTrue(err)
            good = tmp / "good.js"
            good.write_text("function ok(x) { return x + 1; }\n", encoding="utf-8")
            self.assertEqual(mod.check_file(node, good), (True, ""))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_security_scan_repo_clean_and_samples(self):
        mod = _load("sec_scan_mod", "scripts/security_scan.py")
        real = mod.scan()
        self.assertTrue(real["ok"], "真实仓库有安全扫描发现：%r" % (real["findings"][:5],))
        self.assertEqual(real["findings"], [])
        self.assertGreaterEqual(real["scanned"], 100)
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0sec-"))
        try:
            (tmp / "src").mkdir()
            fake_token = "ghp" + "_" + "A" * 36
            (tmp / "src" / "leak.py").write_text(
                "TOKEN = '%s'\n\ndef bad(x):\n    eval(x)\n    exec(x)\n"
                "    import os\n    os.system('ls')\n"
                "    import subprocess\n    subprocess.run(['ls'], shell=True)\n"
                "    import pickle\n    pickle.loads(x)\n" % fake_token,
                encoding="utf-8")
            res = mod.scan(roots=["src"], repo=str(tmp))
            self.assertFalse(res["ok"])
            rules = sorted({f["rule"] for f in res["findings"]})
            self.assertEqual(rules, ["dangerous_call:eval", "dangerous_call:exec",
                                     "dangerous_call:os.system", "dangerous_call:pickle.loads",
                                     "secret_pattern", "subprocess:shell=True"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = mod.main(["--repo", str(tmp), "--root", "src"])
            out = buf.getvalue()
            self.assertEqual(rc, 1)
            self.assertIn("leak.py", out)
            self.assertNotIn(fake_token, out, "扫描输出不得回显凭据值")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_check_deps_lock_real_and_samples(self):
        mod = _load("deps_lock_mod", "scripts/check_deps_lock.py")
        real = mod.check()
        self.assertTrue(real["ok"], real)
        self.assertEqual(real["bad"], [])
        self.assertGreaterEqual(real["pinned"], 9)
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0pin-"))
        try:
            bad = tmp / "req-bad.txt"
            bad.write_text("# c\nfastapi>=0.1\nrequests\nflask==2.0.0\nextra==1.0 ; python_version>'3'\n",
                           encoding="utf-8")
            r = mod.check(str(bad))
            self.assertFalse(r["ok"])
            self.assertEqual(r["pinned"], 1)
            self.assertEqual(len(r["bad"]), 3)
            good = tmp / "req-good.txt"
            good.write_text("\ufeff# bom\nfastapi==0.141.1\nuvicorn==0.52.4\n", encoding="utf-8")
            self.assertTrue(mod.check(str(good))["ok"])
            empty = tmp / "req-empty.txt"
            empty.write_text("# nothing\n", encoding="utf-8")
            self.assertFalse(mod.check(str(empty))["ok"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_quality_gate_fast_runs_end_to_end(self):
        env = dict(os.environ)
        env["HUB_VENV"] = sys.executable
        r = subprocess.run(["bash", "scripts/quality_gate.sh", "--fast"],
                           cwd=str(_REPO), capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout
        for kw in ("[check_deps_lock]", "[frontend_lint]", "[security_scan]", "跳过 L0"):
            self.assertIn(kw, out)

    def test_ci_gates_doc_and_new_test_files_exist(self):
        doc = _DOC.read_text(encoding="utf-8")
        for kw in ("L0 hermetic", "L1 host", "影子 L2", "API 契约测试", "DB 迁移测试",
                   "前端 lint", "安全静态扫描", "依赖锁定", "quality_gate.sh",
                   "l2_shadow_smoke.sh", "security_scan.py", "frontend_lint.py",
                   "check_deps_lock.py"):
            self.assertIn(kw, doc, "CI-GATES.md 缺 %r" % kw)
        self.assertTrue((_REPO / "tests" / "test_api_contract_l0.py").is_file())
        self.assertTrue((_REPO / "tests" / "test_db_migration_l0.py").is_file())


if __name__ == "__main__":
    unittest.main()
