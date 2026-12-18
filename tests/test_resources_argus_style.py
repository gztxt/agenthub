"""L0：v0.13.253 资源页 Argus 式增强的静态契约。

不启动服务、不碰真实进程：只读源码/模板/构建产物的真文本，
钉住关键新字段、单一匹配真源、PID 复用防护与前端控件（防「改了分片忘重建」）。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
os.environ.setdefault("TERM_TOKEN", "unit-test-token-not-production")

import resources  # noqa: E402

RES_PY = REPO / "src" / "resources.py"
RES_JS = REPO / "static" / "hub" / "11-resources.js"
HUB_JS = REPO / "static" / "hub.js"
TPL = REPO / "templates" / "index.html"


class TestResourcesBackendContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.py = RES_PY.read_text(encoding="utf-8")

    def test_extended_process_fields_present(self):
        for key in ("ppid", "state", "threads", "fd_count", "io_read_bytes",
                    "io_write_bytes", "exe", "cwd", "start_ticks", "start_time"):
            self.assertIn('"%s"' % key, self.py, "缺少扩展字段 %s" % key)
        self.assertIn("total_processes", self.py)
        self.assertIn("total_threads", self.py)

    def test_single_matcher_and_no_duplicate_mainthread_guard(self):
        self.assertEqual(self.py.count("def _proc_matches("), 1)
        self.assertEqual(self.py.count('rx == "MainThread"'), 1)
        self.assertEqual(self.py.count("pat = _proc_re(rx)"), 1)

    def test_kill_has_start_ticks_and_identity_guard(self):
        kill = self.py.split("async def kill_resource(", 1)[1]
        self.assertIn("start_ticks: Optional[int]", kill)
        self.assertIn("_pid_start_ticks", kill)
        self.assertIn("_read_proc_identity", kill)
        self.assertIn("409", kill)
        self.assertIn("identity-mismatch", kill)
        self.assertIn("force_fresh=True", kill, "kill 写路径必须绕过 TTL 缓存")
        self.assertIn("ruid != os.getuid()", self.py, "UID 护栏不得丢失")

    def test_details_read_off_event_loop(self):
        self.assertIn("asyncio.to_thread(_read_proc_details", self.py)


class TestResourcesFrontendContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = RES_JS.read_text(encoding="utf-8")
        cls.hub = HUB_JS.read_text(encoding="utf-8")
        cls.tpl = TPL.read_text(encoding="utf-8")

    def test_template_has_controls(self):
        for dom_id in ("resSearch", "resSort", "resAutoBtn", "resList", "resHint", "resSummary"):
            self.assertIn('id="%s"' % dom_id, self.tpl, "模板缺少 #%s" % dom_id)

    def test_js_has_argus_style_features(self):
        for fn in ("resEnsureControls", "resToggleAuto", "resRenderList",
                   "resOrderProcesses", "resFormatBytes", "killAgentAll", "resToggleDetail"):
            self.assertIn("function %s(" % fn, self.js, "资源页缺少 %s" % fn)
        for attr in ("data-kill-all", "data-detail", "data-start"):
            self.assertIn(attr, self.js)
        self.assertIn("start_ticks", self.js)
        self.assertNotIn("setInterval", self.js,
                         "资源页不得新增 setInterval（预算 11 已满，应并进 pollPageBits）")

    def test_auto_refresh_reuses_unified_poll(self):
        poll = (REPO / "static" / "hub" / "06-manager-tasks.js").read_text(encoding="utf-8")
        seg = poll.split("function pollPageBits(", 1)[1].split("\n}", 1)[0]
        self.assertIn("resState.auto", seg)
        self.assertIn("page-resources", seg)
        self.assertIn("loadResources(true)", seg)
        self.assertIn("if (document.hidden) return;", seg)

    def test_bundle_rebuilt_from_shard(self):
        """分片改了但忘跑 build_hubjs.sh ⇒ 线上仍是旧资源页（本仓既有事故形状）。"""
        for fn in ("resRenderList", "resToggleAuto", "killAgentAll", "resToggleDetail"):
            self.assertIn("function %s(" % fn, self.hub,
                          "static/hub.js 未包含 %s ⇒ 忘记跑 scripts/build_hubjs.sh" % fn)

    def test_new_detail_outputs_escaped(self):
        for needle in ("escapeHtml(proc.exe || \"—\")",
                       "escapeHtml(proc.cwd || \"—\")",
                       "escapeHtml(proc.state || \"—\")",
                       "escapeHtml(proc.cmdline)"):
            self.assertIn(needle, self.js, "新详情输出缺少 escapeHtml: %s" % needle)


class TestKillStartTicksGuard(unittest.TestCase):
    """行为测（mock profiles/_kill_pid，不碰真进程）：PID 复用与身份复核防线。"""

    PROF = {"id": "demo", "kind": "agent",
            "detect": {"proc": ["node"], "systemd": [], "docker": []}}
    PROCS = [{"pid": 123, "comm": "node", "cmdline": "node /bin/claude"}]

    def _call(self, *, start_ticks=None, cur_ticks=111, identity=None):
        import asyncio
        calls = {"kill": 0}

        def fake_kill(pid, sig):
            calls["kill"] += 1
            return True

        async def go():
            with patch.object(resources.profiles, "get_profile", return_value=self.PROF), \
                 patch.object(resources.profiles, "list_processes", return_value=self.PROCS), \
                 patch.object(resources.profiles, "running_systemd_units", new=lambda **kw: set()), \
                 patch.object(resources.profiles, "docker_states", new=lambda **kw: {}), \
                 patch.object(resources.profiles, "detect_status", return_value="running"), \
                 patch.object(resources, "_pid_start_ticks", return_value=cur_ticks), \
                 patch.object(resources, "_read_proc_identity",
                              return_value=identity or {
                                  "comm": "node", "cmdline": "node /bin/claude",
                                  "start_ticks": 111}), \
                 patch.object(resources, "_kill_pid", side_effect=fake_kill), \
                 patch.object(resources.hublog, "log", return_value=None):
                return await resources.kill_resource(
                    agent_id="demo", pid=123, signal_name="SIGTERM", start_ticks=start_ticks)
        return go(), calls

    def test_start_ticks_mismatch_refuses_409(self):
        coro, calls = self._call(start_ticks=999, cur_ticks=111)
        import asyncio
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(coro)
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(calls["kill"], 0, "start_ticks 不匹配仍调了 _kill_pid ⇒ 误杀真实进程")

    def test_start_ticks_match_kills(self):
        coro, calls = self._call(start_ticks=111, cur_ticks=111)
        import asyncio
        out = asyncio.run(coro)
        self.assertEqual(out["killed"], [123])
        self.assertEqual(calls["kill"], 1)

    def test_target_already_exited_is_success(self):
        coro, calls = self._call(start_ticks=111, cur_ticks=None)
        import asyncio
        out = asyncio.run(coro)
        self.assertEqual(out["killed"], [123])
        self.assertEqual(calls["kill"], 0, "进程已消失不该再 kill（目标状态已达成）")

    def test_fresh_identity_mismatch_refuses(self):
        coro, calls = self._call(
            start_ticks=None, cur_ticks=111,
            identity={"comm": "other", "cmdline": "/usr/bin/other", "start_ticks": 222})
        import asyncio
        out = asyncio.run(coro)
        self.assertFalse(out["ok"])
        self.assertEqual(out["failed"], [123])
        self.assertEqual(calls["kill"], 0, "新鲜 comm/cmdline 不再匹配仍 kill ⇒ 误杀")


if __name__ == "__main__":
    unittest.main()
