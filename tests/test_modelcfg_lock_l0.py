# -*- coding: utf-8 -*-
"""L0 T-06：模型配置双写手互斥（flock + 写后回读 + 巡检防互踩）。

钉五条：
  T06-1 双进程同写同一文件不交错损坏（子进程夹具用 flock 锁互斥）；
  T06-2 抢不到锁抛明确错（「配置正被另一写手占用」）且不落备份；
  T06-3 回读不一致抛 ModelCfgError 且不记账（hub_model / model_writes 不变）；
  T06-4 repair_drift 外部改动首轮跳过、次轮恢复写回（两轮计数钉住）；
  T06-5 dry_run 路径零写入（无备份、文件字节不变、计数不增长）。
"""
import fcntl
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "tests"))

os.environ.setdefault("HUB_MODEL_CATALOG", "off")

import db  # noqa: E402
import modelcfg  # noqa: E402
import modelcfg_verify  # noqa: E402
import modelcfg_writers  # noqa: E402

_L0_TMP = pathlib.Path(os.getenv("HUB_L0_TMP",
                                 os.path.join(tempfile.gettempdir(),
                                              "hub-l0test-fixtures")))


def _mktmp(prefix: str) -> pathlib.Path:
    _L0_TMP.mkdir(parents=True, exist_ok=True)
    return pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=str(_L0_TMP)))


CLAUDE_JSON = {
    "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:3425",
            "ANTHROPIC_MODEL": "old/model-a",
            "CCR_CLAUDE_CODE_MODEL": "old/model-a",
            "CODEXL_CLAUDE_CODE_MODEL": "old/model-a"},
    "model": "old/model-a",
}


class _HomeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = _mktmp("modelcfg-lock-")
        self.home = self.tmp / "home"
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        os.environ.pop("MODELCFG_WRITER", None)
        db.init_db(self.tmp / "modelcfg.db")
        self._write(".claude/settings.json", json.dumps(CLAUDE_JSON))
        self._write(".jcode/config.toml",
                    '[provider]\ndefault_model = "old/model-a"\n\n'
                    '[providers.ccr]\ndefault_model = "old/model-a"\n')
        self._write(".codex/config.toml",
                    '# BEGIN CCR managed profile\nmodel = "old/model-a"\n'
                    '# END CCR managed profile\n')
        self._write(".pi/agent/settings.json",
                    json.dumps({"defaultProvider": "x", "defaultModel": "old/model-a"}))
        self._write(".pi/agent/models.json",
                    json.dumps({"providers": {"ccr-free": {"api": "openai-completions",
                                                          "models": []}}}))
        self._write(".grok/config.toml",
                    '[model.ccr-hub]\nmodel = "old/model-a"\n\n[models]\ndefault = "ccr-hub"\n')
        self._write(".hermes/config.yaml", "model:\n  default: old/model-a\n  provider: p\n")
        self._write(".config/opencode/opencode.json",
                    json.dumps({"model": "ccr/old/model-b",
                               "provider": {"ccr": {"models": {"old/model-b": {}}}}}))
        self._write(".qoder/settings.json", json.dumps({"model": {"name": "Qwen3.8-Flash"}}))
        self._write(".cursor/cli-config.json",
                    json.dumps({"model": {"modelId": "old/model-a"}}))
        self._write(".codebuddy/models.json", json.dumps({"models": []}))
        self._write(".workbuddy/models.json", json.dumps([]))
        self._write(".kimi-code/config.toml",
                    'default_model = "ccr/old/model-a"\n\n[providers.ccr]\ntype = "x"\n')
        for name in ("web", "tui", "headless"):
            self._write(".dsh/profiles/%s/cordis.patch.yml" % name,
                        "- id: llm-deepseek\n  config:\n    models: []\n"
                        "- id: agent-default-model\n  config:\n    model: old/model-a\n")
        modelcfg_verify._DRIFT_SKIP_COUNTS.clear()
        modelcfg_verify._DRIFT_LAST_SIG.clear()

    def tearDown(self):
        if self.old_home is not None:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, rel: str, text: str) -> pathlib.Path:
        p = self.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def _read(self, rel: str) -> str:
        return (self.home / rel).read_text(encoding="utf-8")

    def _backups(self, rel: str):
        p = self.home / rel
        return sorted(p.parent.glob(p.name + ".bak-*-hub-modelcfg-*"))


class TestLockAndReadback(_HomeFixture):
    def test_lock_exclusion_raises_clear_error(self):
        """T06-2：锁被占满时抛「配置正被另一写手占用」，且零备份（锁在备份之前）。"""
        target = self.home / ".claude/settings.json"
        lockp = target.with_name(target.name + ".hub.lock")
        fd = os.open(str(lockp), os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            with self.assertRaises(modelcfg.ModelCfgError) as cm:
                modelcfg.apply_model("claude", "new/model-z")
            self.assertIn("配置正被另一写手占用", str(cm.exception))
            self.assertEqual(self._backups(".claude/settings.json"), [])
            self.assertEqual(json.loads(self._read(".claude/settings.json"))["model"],
                             "old/model-a")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        # 释放后可正常写（锁文件保留复用，不 unlink 竞态）
        modelcfg.apply_model("claude", "new/model-z")
        self.assertEqual(json.loads(self._read(".claude/settings.json"))["model"],
                         "new/model-z")
        self.assertTrue(lockp.exists())

    def test_readback_mismatch_no_bookkeeping(self):
        """T06-3：写完文件被换回旧值（回读不一致）⇒ 抛错且不记账。"""
        real_write = modelcfg._atomic_write

        def corrupting(p, text):
            real_write(p, text)
            p.write_text(json.dumps(CLAUDE_JSON), encoding="utf-8")

        with mock.patch.object(modelcfg, "_atomic_write", side_effect=corrupting):
            with self.assertRaises(modelcfg.ModelCfgError) as cm:
                modelcfg.apply_model("claude", "new/model-z")
        self.assertIn("回读不一致", str(cm.exception))
        self.assertEqual(modelcfg.hub_model("claude"), "", "回读失败仍记了 hub 值")
        self.assertIsNone(modelcfg.last_write("claude"), "回读失败仍记了 model_writes 账")

    def test_happy_path_still_books(self):
        """正常路径回归：写后回读通过才记账，hub_model 与 model_writes 都落。"""
        modelcfg.apply_model("claude", "new/model-z")
        self.assertEqual(modelcfg.hub_model("claude"), "new/model-z")
        self.assertIsNotNone(modelcfg.last_write("claude"))

    def test_dry_run_zero_writes(self):
        """T06-5：dry_run 零写入——文件字节、备份集、漂移计数都不变。"""
        self._env_only_rewrite()
        before = self._read(".claude/settings.json")
        baks_before = self._backups(".claude/settings.json")
        out = modelcfg.repair_drift(dry_run=True)
        self.assertEqual([x["id"] for x in out["repaired"]], ["claude"])
        self.assertEqual(self._read(".claude/settings.json"), before)
        self.assertEqual(self._backups(".claude/settings.json"), baks_before)
        self.assertEqual(modelcfg_verify._DRIFT_SKIP_COUNTS.get("claude", 0), 0)

    def _env_only_rewrite(self) -> None:
        modelcfg.apply_model("claude", "new/model-z")
        d = json.loads(self._read(".claude/settings.json"))
        for k in ("ANTHROPIC_MODEL", "CCR_CLAUDE_CODE_MODEL", "CODEXL_CLAUDE_CODE_MODEL"):
            d["env"][k] = "alibaba/qwen3.8-flash[1m]"
        (self.home / ".claude/settings.json").write_text(
            json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


class TestDriftAntiClobber(_HomeFixture):
    def test_external_change_skips_first_round_repairs_second(self):
        """T06-4：巡检间外部再改（签名变）⇒ 本轮跳过并记明确原因；次轮（签名未再变）照常写回。

        「在上次巡检后被外部改动」的前提是已有基线：首轮 repair 只记基线签名放行
        （无从判断何时改的），外部再改一手才触发跳过 —— 与既有 CCR 重写修复语义兼容。
        """
        self._env_only_rewrite()
        # 基线轮：记录签名（首轮无基线，放行写回既有漂移）
        base_out = modelcfg.repair_drift()
        self.assertEqual([x["id"] for x in base_out["repaired"]], ["claude"])
        # 外部写手在下轮巡检前动了文件：改值并推 mtime，使签名与基线不同
        self._env_only_rewrite()
        p = self.home / ".claude/settings.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        d["env"]["ANTHROPIC_MODEL"] = "external/model-w"
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        time.sleep(0.02)
        os.utime(p, None)
        out1 = modelcfg.repair_drift()
        self.assertEqual(out1["repaired"], [])
        self.assertEqual(len(out1["skipped"]), 1)
        self.assertIn("疑似外部写手刚改动，本轮跳过", out1["skipped"][0]["reason"])
        self.assertEqual(modelcfg_verify._DRIFT_SKIP_COUNTS.get("claude"), 1)
        # 文件未被写回：外部值原样保留
        self.assertIn("external/model-w", p.read_text(encoding="utf-8"))
        out2 = modelcfg.repair_drift()
        self.assertEqual([x["id"] for x in out2["repaired"]], ["claude"])
        self.assertEqual(json.loads(p.read_text(encoding="utf-8"))
                         ["env"]["ANTHROPIC_MODEL"], "new/model-z")
        self.assertEqual(modelcfg_verify._DRIFT_SKIP_COUNTS.get("claude", 0), 0)

    def _env_only_rewrite(self) -> None:
        modelcfg.apply_model("claude", "new/model-z")
        d = json.loads(self._read(".claude/settings.json"))
        for k in ("ANTHROPIC_MODEL", "CCR_CLAUDE_CODE_MODEL", "CODEXL_CLAUDE_CODE_MODEL"):
            d["env"][k] = "alibaba/qwen3.8-flash[1m]"
        (self.home / ".claude/settings.json").write_text(
            json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


class TestTwoProcessNoInterleave(_HomeFixture):
    def test_two_processes_same_file_no_corruption(self):
        """T06-1：双进程同写同一文件——flock 互斥使两次写串行，终文件是某一次完整写。"""
        script = textwrap.dedent("""
            import json, os, sys
            sys.path.insert(0, %r)
            os.environ["HOME"] = %r
            os.environ["HUB_MODEL_CATALOG"] = "off"
            os.environ["MODELCFG_WRITER"] = "hub"
            import modelcfg
            import db as _db
            import pathlib as _pl
            _db.init_db(_pl.Path(%r) / "sub.db")
            modelcfg.apply_model("claude", sys.argv[1])
            print("OK")
        """) % (str(_REPO / "src"), str(self.home), str(self.tmp))
        procs = []
        for model in ("new/model-a", "new/model-b"):
            procs.append(subprocess.Popen(
                [str(_REPO / "venv/bin/python"), "-c", script, model],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        results = [p.communicate(timeout=60) for p in procs]
        # 允许一成功一失败（409 抢锁）或两成功串行；不允许半截损坏
        oks = sum(1 for out, _e in results if "OK" in out)
        self.assertGreaterEqual(oks, 1)
        final = json.loads(self._read(".claude/settings.json"))
        self.assertIn(final["model"], ("new/model-a", "new/model-b", "old/model-a"))
        self.assertEqual(final["env"]["ANTHROPIC_MODEL"], final["model"])
        self.assertEqual(final["env"]["CCR_CLAUDE_CODE_MODEL"], final["model"])


if __name__ == "__main__":
    unittest.main()
