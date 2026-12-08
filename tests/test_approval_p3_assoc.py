# -*- coding: utf-8 -*-
"""P3（2026-12-08）：审批记录带回来源、端点收身份、批准人记真实身份。

背景（2026-12-08 子代理审计实测）：
- `approvals.create()` 签名只有 (method,path,actor,reason,preview)，记录里
  **没有 task/run/session 任何关联字段** ⇒ 事后无法回答「这条审批是哪个任务触发的」
- `POST /api/approvals/{aid}/approve` **无身份校验**，`by` 写死
  `user:approve-endpoint` ⇒ 审计上分不清谁批的
- `GET /api/approvals` 对任何人回全量 ⇒ preview 里别人请求的片段横向可见

本批三条改动的最小可验证面（不改变既有 19 例行为）。
"""
import unittest


class FakeReq:
    """最小 Request 替身：只提供 state.user。"""

    class _State:
        pass

    def __init__(self, user=None):
        self.state = FakeReq._State()
        self.state.user = user


class ApprovalP3Assoc(unittest.TestCase):
    def setUp(self):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
        import approvals
        self.a = approvals
        approvals.reset()

    def tearDown(self):
        self.a.reset()

    # ── create 的 link 字段 ──
    def test_create_without_ctx_has_empty_link(self):
        """存量调用点（writeauth 拿不到 task 上下文）必须仍能建审批。"""
        rec = self.a.create("POST", "/api/x", "user:t", "ask")
        self.assertEqual(rec["link"], {})

    def test_create_records_agent_and_task(self):
        rec = self.a.create("POST", "/api/x", "user:t", "ask",
                            ctx={"agent": "claude", "task_id": "t_1", "run_id": "r_1"})
        self.assertEqual(rec["link"]["agent"], "claude")
        self.assertEqual(rec["link"]["task_id"], "t_1")
        self.assertEqual(rec["link"]["run_id"], "r_1")

    def test_create_drops_falsy_ctx_values(self):
        """空字符串/None 不该变成 link 里的假值。"""
        rec = self.a.create("POST", "/api/x", "user:t", "ask",
                            ctx={"agent": "", "task_id": None, "run_id": "r_1"})
        self.assertEqual(rec["link"], {"run_id": "r_1"})

    def test_link_survives_in_public_view(self):
        """对外视图（不含 ticket）必须带 link —— 面板要靠它筛。"""
        rec = self.a.create("POST", "/api/x", "user:t", "ask", ctx={"agent": "grok"})
        pub = self.a.public(rec["id"])
        self.assertIn("link", pub)
        self.assertEqual(pub["link"]["agent"], "grok")
        self.assertNotIn("ticket", pub)

    def test_link_survives_approve(self):
        rec = self.a.create("POST", "/api/x", "user:t", "ask", ctx={"agent": "claude"})
        out = self.a.approve(rec["id"], by="user:alice")
        self.assertEqual(out["approval"]["link"]["agent"], "claude")

    # ── 端点身份 ──
    def test_approve_requires_login(self):
        import asyncio
        rec = self.a.create("POST", "/api/x", "user:t", "ask")
        with self.assertRaises(Exception) as ctx:
            asyncio.run(self.a.approve_one(rec["id"], FakeReq(user=None)))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 401)

    def test_deny_requires_login(self):
        import asyncio
        rec = self.a.create("POST", "/api/x", "user:t", "ask")
        with self.assertRaises(Exception) as ctx:
            asyncio.run(self.a.deny_one(rec["id"], FakeReq(user=None)))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 401)

    def test_approve_records_real_actor(self):
        """批准人必须是真实用户名，不再是写死的 user:approve-endpoint。"""
        import asyncio
        rec = self.a.create("POST", "/api/x", "user:t", "ask")
        out = asyncio.run(self.a.approve_one(rec["id"], FakeReq(user={"username": "alice", "is_admin": 0})))
        self.assertEqual(out["approval"]["by"], "user:alice")

    def test_deny_records_real_actor(self):
        import asyncio
        rec = self.a.create("POST", "/api/x", "user:t", "ask")
        out = asyncio.run(self.a.deny_one(rec["id"], FakeReq(user={"username": "bob", "is_admin": 0})))
        self.assertEqual(out["approval"]["by"], "user:bob")

    # ── 列表可见面 ──
    def test_list_admin_sees_all(self):
        import asyncio
        self.a.create("POST", "/api/x", "user:alice", "ask")
        self.a.create("POST", "/api/y", "user:bob", "ask")
        out = asyncio.run(self.a.list_approvals(FakeReq(user={"username": "root", "is_admin": 1}), limit=50))
        self.assertEqual(out["count"], 2)

    def test_list_normal_user_sees_only_own(self):
        """普通用户只能看见自己 actor 的审批（preview 是别人的请求内容）。"""
        import asyncio
        self.a.create("POST", "/api/x", "user:alice", "ask")
        self.a.create("POST", "/api/y", "user:bob", "ask")
        out = asyncio.run(self.a.list_approvals(FakeReq(user={"username": "alice", "is_admin": 0}), limit=50))
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["pending"][0]["actor"], "user:alice")

    def test_list_filter_by_agent(self):
        import asyncio
        self.a.create("POST", "/api/x", "user:alice", "ask", ctx={"agent": "claude"})
        self.a.create("POST", "/api/y", "user:alice", "ask", ctx={"agent": "grok"})
        out = asyncio.run(self.a.list_approvals(
            FakeReq(user={"username": "root", "is_admin": 1}), 50, agent="grok"))
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["pending"][0]["link"]["agent"], "grok")


if __name__ == "__main__":
    unittest.main()
