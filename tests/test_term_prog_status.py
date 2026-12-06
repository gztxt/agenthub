"""L0：agent 自报进度端点 + 续聊高危标记（2026-12-06，借鉴 Rex 的 program status / trust rule）。

为什么全部用文本断言：本仓大量测试跑在空 HOME / 无 db 的 L0 环境，
`import term` 会拉 FastAPI 与 profiles，一旦环境缺件就是假红。这里锁的是
**契约形状**（路由、鉴权头、字段不出圈），实现细节交给集成层。
"""
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _src(name):
    return (SRC / name).read_text(encoding="utf-8")


class TestProgStatusEndpoint(unittest.TestCase):
    def setUp(self):
        self.t = _src("term.py")

    def test_route_registered(self):
        self.assertIn('@router.post("/api/term/status")', self.t,
                      "进度上报端点没有注册（前端与 reporter 都指向它）")

    def test_requires_token_and_loopback(self):
        seg = self.t.split("async def report_status", 1)[1]
        self.assertIn("x-hub-term-token", seg, "端点没读 per-session token")
        self.assertIn("loopback only", seg, "端点没限定回环来源")
        self.assertIn("hmac.compare_digest", seg,
                      "token 比较必须常数时间，别用 ==")

    def test_state_enum_matches_protocol(self):
        """枚举必须与 Rex Program Status Protocol 同口径，否则前端分档会漏档。"""
        for s in ("idle", "working", "blocked", "finished", "failed"):
            self.assertIn('"%s"' % s, self.t, "缺状态 %s" % s)

    def test_activity_does_not_leak_msg(self):
        """免 token 的聚合端点只许给枚举，msg/title 是 agent 写的自由文本。"""
        seg = self.t.split("async def term_activity", 1)[1].split("\n@router.", 1)[0]
        self.assertNotIn('"msg"', seg, "/api/term/activity 泄露了 msg（免 token 端点）")

    def test_env_injected_into_child_only(self):
        self.assertIn('env["HUB_TERM_TOKEN"]', self.t)
        self.assertIn('env["HUB_TERM_SID"]', self.t)
        # child_env 是纯函数且有单测锁 PATH；令牌必须由 Session 追加，不能塞进它
        self.assertNotIn("HUB_TERM_TOKEN", _src("term.py").split("def child_env", 1)[1].split("def ", 1)[0])

    def test_writegate_exempt_has_reason(self):
        w = _src("writeauth.py")
        self.assertIn('"/api/term/status"', w, "写闸门没登记该端点 ⇒ 匿名 POST 会被 401")
        self.assertIn("per-session 随机 token", w, "豁免必须写明鉴权理由（本仓纪律）")


class TestResumeRisk(unittest.TestCase):
    def setUp(self):
        self.s = _src("sessions_store.py")

    def test_risk_table_exists(self):
        self.assertIn("def resume_risk", self.s)
        self.assertIn("RISKY_FLAGS", self.s)

    def test_agy_wrapper_registered(self):
        """agy 的模板是干净的，危险 flag 在 wrapper 里 —— 这里必须显式登记。"""
        self.assertIn('"agy"', self.s)
        self.assertIn("agy-magpie", self.s)

    def test_history_exposes_risk(self):
        t = _src("term.py")
        self.assertIn("risk=sessions_store.resume_risk", t,
                      "历史下拉拿不到 risk ⇒ 前端那行 ⚠ 永远不会出现")


class TestReporterScript(unittest.TestCase):
    SCRIPT = ROOT / "scripts" / "term_status_report.py"

    def test_exists_and_documented(self):
        self.assertTrue(self.SCRIPT.is_file(), "reporter 脚本不存在")
        body = self.SCRIPT.read_text(encoding="utf-8")
        self.assertIn("HUB_TERM_TOKEN", body)
        self.assertIn("OSC 7501", body, "要说清为什么不用转义序列（判例复现时需要）")

    def test_no_token_is_silent_success(self):
        """不在 hub 终端里时（cron / 手工 shell）必须安静退出 0。"""
        env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp"}
        r = subprocess.run([sys.executable, str(self.SCRIPT), "working"],
                           capture_output=True, text=True, timeout=10, env=env)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")


if __name__ == "__main__":
    unittest.main()
