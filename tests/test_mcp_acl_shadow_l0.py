#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic：P2 C2 —— ACL **检测与拦截分开**（`effect=enforce|shadow` 灰度）。

【这条判据治什么】
手册 C2：实时阻断必须确定/可解释/可回放，且新规则要能**先影子运行**再上任。
旧 `mcpgw` 只有「拦/不拦」两种结果 ⇒ 加一条 deny 规则就是**当场生效**，
没人能先看「它命中过谁、会拒掉什么」—— 规则一上线就可能把正常调用打死。

【本文件守五条】
1. **shadow 对生死零影响**：影子 deny 规则**不得**让调用被拒。
2. **但必须留证**：命中影子规则时记一条 `mcp_acl_shadow` 的 `would_deny`（可查「本应拒绝」）。
3. **enforce 照样拦**：实际规则仍按原语义 403（shadow 只会多说话，不会少拦）。
4. **旧行不变**：`effect` 缺列/空值/NULL 一律折算 `enforce`（灰度是**选择进入**的）。
5. 写入口校验：`effect` 只认 `enforce|shadow`，别的 400。
6. T-16 全局盘点（`MCP_ACL_MODE` 默认 `shadow`）：**零命中放行时多记一条**
   `mcp_acl_shadow/would_deny`（`kind=no_rule_hit`），决定不变；命中规则不记全局
   `would_deny`；`acl_shadow_report()` 只聚合生成建议基线文本，不写规则库；
   `enforce` 仅为第二阶段预留（显式设置才可能拒绝零命中）；
   云元数据端点硬拒（`outbound`）不受全局模式影响。

分层口径：临时 db + 替身 session，不起服务、不连网、零 SKIP。
"""
import asyncio
import json
import pathlib
import sys
import tempfile
import types
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import db       # noqa: E402
import mcpgw    # noqa: E402


class _FakeContent:
    def __init__(self, text="ok"):
        self.type = "text"
        self.text = text


class _FakeResult:
    def __init__(self):
        self.content = [_FakeContent()]
        self.is_error = False


class _FakeSession:
    async def call_tool(self, tool, args):
        return _FakeResult()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0c2-"))
        self._saved_conn = db._conn
        db.init_db(self.tmp / "t.db")
        mcpgw.ensure_schema()
        db.execute("INSERT INTO mcp_servers(id,name,transport,command,args,env,url,enabled,"
                   "description,created_at,updated_at)"
                   " VALUES('s1','srv','stdio','echo','[]','{}',NULL,1,'','t','t')")
        self._saved = (mcpgw._session_for, mcpgw._check_rate)
        self._saved_mode = mcpgw.MCP_ACL_MODE
        # T-16 第二阶段（2026-12-16）生产 .env 已 = enforce；用例基线仍按第一阶段
        # shadow 钉（否则 import 顺序不同会让同一批用例在 shadow/enforce 间漂）。
        # enforce 用例在用例内自己切。
        mcpgw.MCP_ACL_MODE = "shadow"
        mcpgw._check_rate = lambda *a, **k: None

        async def session_for(server):
            return types.SimpleNamespace(aclose=_noop), _FakeSession()
        mcpgw._session_for = session_for
        self.addCleanup(self._restore)

    def _restore(self):
        mcpgw._session_for, mcpgw._check_rate = self._saved
        mcpgw.MCP_ACL_MODE = self._saved_mode
        db._conn = self._saved_conn

    def _rule(self, *, allow, effect, agent="a1", pattern="*"):
        db.execute("INSERT INTO mcp_acl(agent_id,server_id,tool_pattern,allow,effect)"
                   " VALUES(?,NULL,?,?,?)", (agent, pattern, 1 if allow else 0, effect))

    def _call(self, tool="any_tool", agent="a1"):
        body = mcpgw.CallIn(agent_id=agent, server="s1", tool=tool, args={})
        return asyncio.run(mcpgw.mcp_call(body))

    def _shadow_events(self):
        return db.query("SELECT * FROM profile_events WHERE source='mcp_acl_shadow'")


async def _noop():
    return None


class TestShadowDoesNotBlock(_Base):
    def test_shadow_deny_does_not_block(self):
        self._rule(allow=False, effect="shadow")
        out = self._call()                      # 不抛即通过
        self.assertTrue(out["ok"])

    def test_shadow_deny_records_would_deny(self):
        self._rule(allow=False, effect="shadow")
        self._call()
        ev = self._shadow_events()
        self.assertEqual(1, len(ev))
        self.assertEqual("would_deny", ev[0]["status"])
        d = json.loads(ev[0]["detail"])
        self.assertIn("shadow", d["actual"])

    def test_enforce_deny_still_blocks(self):
        self._rule(allow=False, effect="enforce")
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            self._call()
        self.assertEqual(403, cm.exception.status_code)

    def test_shadow_allow_rule_blocks_nothing_and_records_nothing(self):
        """影子 allow 规则不会造成「本应拒绝」，故不该留 would_deny。"""
        self._rule(allow=True, effect="shadow")
        self._call()
        self.assertEqual([], self._shadow_events())

    def test_enforce_deny_wins_over_shadow_allow(self):
        self._rule(allow=False, effect="enforce")
        self._rule(allow=True, effect="shadow")
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            self._call()
        self.assertEqual(403, cm.exception.status_code, "影子规则不得把实际拒掉变成放行")


class TestLegacyRowsStayEnforced(_Base):
    def test_null_effect_is_treated_as_enforce(self):
        self._rule(allow=False, effect="enforce")
        db.execute("UPDATE mcp_acl SET effect=NULL")
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            self._call()          # 旧行/空值必须仍是 enforce

    def test_missing_column_rows_default_enforce(self):
        self.assertEqual("enforce", mcpgw._acl_effect({}))
        self.assertEqual("enforce", mcpgw._acl_effect({"effect": ""}))
        self.assertEqual("shadow", mcpgw._acl_effect({"effect": "shadow"}))


class TestWriteValidation(_Base):
    def test_bad_effect_rejected(self):
        from fastapi import HTTPException
        from starlette.requests import Request  # noqa: F401  仅为类型存在性
        body = mcpgw.AclIn(agent_id="a1", tool_pattern="*", server_id="s1",
                           allow=False, effect="nonsense")
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(mcpgw.add_acl(body, _fake_request()))
        self.assertEqual(400, cm.exception.status_code)

    def test_shadow_rule_can_be_added(self):
        body = mcpgw.AclIn(agent_id="a1", tool_pattern="*", server_id="s1",
                           allow=False, effect="shadow")
        asyncio.run(mcpgw.add_acl(body, _fake_request()))
        rows = db.query("SELECT effect FROM mcp_acl")
        self.assertEqual(["shadow"], [r["effect"] for r in rows])


class TestGlobalShadowInventory(_Base):
    """T-16 第一阶段：全局 `MCP_ACL_MODE=shadow` 只盘点、不改决定。"""

    def test_default_mode_is_shadow(self):
        """环境未设/空/乱填 ⇒ shadow（T-16 生产翻 enforce 走 .env，不改代码默认）。

        不再断言模块级 `mcpgw.MCP_ACL_MODE`：它取 import 时刻的 `os.getenv`，
        而 `.env` 由 config 在之后 load_dotenv（import 顺序不同值不同）——
        生产翻的是 .env 那个键，归一化函数的默认仍是 shadow。
        """
        import os
        from unittest.mock import patch
        env = {k: v for k, v in os.environ.items() if k != "MCP_ACL_MODE"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual("shadow", mcpgw._acl_global_mode())
        self.assertEqual("shadow", mcpgw._acl_global_mode(""))
        self.assertEqual("shadow", mcpgw._acl_global_mode("nonsense"))
        self.assertEqual("enforce", mcpgw._acl_global_mode(" Enforce "))
        self.assertEqual("allow", mcpgw._acl_global_mode("allow"))

    def test_unset_zero_hit_decision_matches_legacy_word_for_word(self):
        """开关未设（默认 shadow）时，零命中的决定三元组与旧版逐字一致，只多盘点。"""
        decision = mcpgw._acl_check("a1", "s1", "any_tool")
        self.assertTrue(decision["allowed"])
        self.assertEqual("无规则行：默认放行（首次接入零摩擦）", decision["reason"])
        self.assertEqual([], decision["rules"])
        self.assertEqual("shadow", decision["acl_mode"])
        self.assertFalse(decision["rule_hit"])
        self.assertTrue(decision["would_deny"])
        self.assertTrue(decision["global_would_deny"])

    def test_zero_hit_allowed_but_inventory_would_deny(self):
        out = self._call()
        self.assertTrue(out["ok"])
        ev = self._shadow_events()
        self.assertEqual(1, len(ev))
        self.assertEqual("would_deny", ev[0]["status"])
        self.assertEqual("s1/any_tool", ev[0]["subject"])
        d = json.loads(ev[0]["detail"])
        self.assertEqual("s1", d["server_id"])
        self.assertEqual("s1", d["server"])
        self.assertEqual("any_tool", d["tool"])
        self.assertEqual("a1", d["agent_id"])
        self.assertFalse(d["rule_hit"])
        self.assertTrue(d["would_deny"])
        self.assertTrue(d["global_would_deny"])
        self.assertEqual("no_rule_hit", d["kind"])
        self.assertEqual("shadow", d["acl_mode"])

    def test_rule_hit_records_no_would_deny(self):
        self._rule(allow=True, effect="enforce")
        out = self._call()
        self.assertTrue(out["ok"])
        self.assertEqual([], self._shadow_events())
        decision = mcpgw._acl_check("a1", "s1", "any_tool")
        self.assertTrue(decision["rule_hit"])
        self.assertFalse(decision["would_deny"])
        self.assertFalse(decision["global_would_deny"])

    def test_allow_mode_zero_hit_no_inventory(self):
        mcpgw.MCP_ACL_MODE = "allow"
        out = self._call()
        self.assertTrue(out["ok"])
        self.assertEqual([], self._shadow_events())

    def test_enforce_mode_is_reserved_not_default(self):
        """enforce 分支存在但只在显式设置时生效；默认 shadow 已由上两条钉住。"""
        from fastapi import HTTPException
        mcpgw.MCP_ACL_MODE = "enforce"
        with self.assertRaises(HTTPException) as cm:
            mcpgw._acl_check("a1", "s1", "any_tool")
        self.assertEqual(403, cm.exception.status_code)
        self.assertIn("MCP_ACL_MODE=enforce", cm.exception.detail)
        # 已有 allow 规则命中时 enforce 不误伤
        self._rule(allow=True, effect="enforce")
        self.assertTrue(mcpgw._acl_check("a1", "s1", "any_tool")["allowed"])

    def test_enforce_zero_hit_denies_with_event(self):
        """T-16 第二阶段：enforce 下零命中 ⇒ 403 且落 `mcp_acl_enforce` 事件。"""
        from fastapi import HTTPException
        mcpgw.MCP_ACL_MODE = "enforce"
        body = mcpgw.CallIn(agent_id="a1", server="s1", tool="any_tool", args={})
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(mcpgw.mcp_call(body))
        self.assertEqual(403, cm.exception.status_code)
        rows = db.query("SELECT * FROM profile_events WHERE source='mcp_acl_enforce'")
        self.assertEqual(1, len(rows))
        self.assertEqual("denied", rows[0]["status"])
        d = json.loads(rows[0]["detail"])
        self.assertEqual("s1", d["server_id"])
        self.assertEqual("a1", d["agent_id"])
        self.assertEqual("any_tool", d["tool"])
        self.assertFalse(d["rule_hit"])
        self.assertEqual("enforce", d["acl_mode"])

    def test_enforce_rule_hit_still_allowed_no_deny_event(self):
        """已有规则命中的 server（现网 ekko 形态）在 enforce 下不被误伤、不落拒绝事件。"""
        mcpgw.MCP_ACL_MODE = "enforce"
        self._rule(allow=True, effect="enforce")
        out = self._call()
        self.assertTrue(out["ok"])
        self.assertEqual(
            [], db.query("SELECT * FROM profile_events WHERE source='mcp_acl_enforce'"))

    def test_cloud_metadata_hard_reject_unaffected(self):
        from fastapi import HTTPException
        db.execute("INSERT INTO mcp_servers(id,name,transport,command,args,env,url,enabled,"
                   "description,created_at,updated_at)"
                   " VALUES('smeta','meta','http',NULL,'[]','{}',"
                   "'http://169.254.169.254/latest/meta-data/',1,'','t','t')")
        body = mcpgw.CallIn(agent_id="a1", server="smeta", tool="any_tool", args={})
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(mcpgw.mcp_call(body))
        self.assertEqual(400, cm.exception.status_code)
        self.assertEqual([], self._shadow_events())


class TestAclShadowReport(_Base):
    def test_report_from_db_inventory_and_baseline(self):
        self._call(tool="t1")
        self._call(tool="t1")
        self._call(tool="t2")
        report = mcpgw.acl_shadow_report()
        self.assertEqual("shadow", report["mode"])
        self.assertEqual(3, report["total_records"])
        self.assertEqual(
            [("s1", "t1", 2), ("s1", "t2", 1)],
            [(r["server_id"], r["tool"], r["count"]) for r in report["no_rule_hit"]])
        self.assertEqual(1, len(report["baseline_lines"]))
        line = report["baseline_lines"][0]
        self.assertIn("server_id=s1", line)
        self.assertIn("tool_pattern=*", line)
        self.assertIn("allow=1", line)
        # 报告只给文本，不写规则库
        self.assertEqual([], db.query("SELECT * FROM mcp_acl"))

    def test_report_pure_records_dedupes_baseline_per_server(self):
        records = [
            {"server_id": "s2", "tool": "x", "agent_id": "a1",
             "rule_hit": False, "would_deny": True},
            {"server": "s2", "tool": "y", "agent_id": "a1",
             "rule_hit": False, "would_deny": True},
            {"server_id": "s3", "tool": "z", "rule_hit": False, "would_deny": True},
            # 命中规则的逐规则 shadow 不进零命中清单
            {"server_id": "s9", "tool": "w", "rule_hit": True, "would_deny": True,
             "rules": [7]},
            # db 行形态：subject + JSON detail 字符串
            {"subject": "s4/old", "status": "would_deny",
             "detail": json.dumps({"agent_id": "a1", "rule_hit": False,
                                   "would_deny": True})},
        ]
        report = mcpgw.acl_shadow_report(records)
        self.assertEqual(["s2", "s3", "s4"], report["servers"])
        self.assertEqual(3, len(report["baseline_lines"]))
        self.assertEqual(4, len(report["no_rule_hit"]))
        by_server = {r["server_id"]: r for r in report["no_rule_hit"]}
        self.assertNotIn("s9", by_server)
        self.assertEqual("old", by_server["s4"]["tool"])
        for line in report["baseline_lines"]:
            self.assertIn("tool_pattern=*", line)


class _FakeReq:
    def __init__(self):
        self.headers = {}
        self.client = types.SimpleNamespace(host="127.0.0.1")
        self.state = types.SimpleNamespace(actor="test")


def _fake_request():
    return _FakeReq()


if __name__ == "__main__":
    unittest.main()