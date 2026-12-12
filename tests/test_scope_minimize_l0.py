#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-24 提权面收敛 L0 闸门（2026-12-11）。

钉住四条验收（缺一即 T-24 未闭合）：
1. 新签发机器 token 默认最小 scope（read-only = 空写 scope，且非 NULL）；
2. Basic 无配置映射 ⇒ read-only + 自有面（user_perms 原样，不转写 scope）；
3. Basic 有映射 ⇒ 按映射（模板名 / 显式数组，未知项过滤）；
4. 盘点清单产出且**不含任何降级动作**（纯读，DB 逐字未变）。

纪律（Wave-5 真回归的防线）：
  · env 改动一律 setUp 保存 / tearDown 还原，模块顶层零 os.environ 副作用；
  · 临时 HOME + init_db 到临时文件，绝不读生产 agents.db；
  · 用 unittest.TestCase 类内方法（模块级 test_ 函数 unittest discover 收不到）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class ScopeMinimizeL0(unittest.TestCase):
    """每个用例独立临时库 + 独立 env 快照，互不污染。"""

    _ENV_KEYS = ("HUB_BASIC_SCOPE_MAP", "HUB_TOKEN_SCOPE_TEMPLATE",
                 "HUB_SESSION_SCOPE_TEMPLATE")

    def setUp(self):
        self._old_home = os.environ.get("HOME")
        self._tmp = tempfile.TemporaryDirectory(prefix="t24scope-")
        os.environ["HOME"] = self._tmp.name
        self._env_saved = {k: os.environ.get(k) for k in self._ENV_KEYS}
        for k in self._ENV_KEYS:
            os.environ.pop(k, None)

        import db
        import users
        import authz
        import authfix
        self.db, self.users, self.authz = db, users, authz
        # conftest 全局把 users.identity_of 换成全量替身（authfix.install）。
        # Basic 链路要测真实实现，必须走 authfix 保存的未打替身版本。
        self.real_identity_of = authfix.real_identity_of
        db.init_db(Path(self._tmp.name) / "hub.db")
        self.uid = db.execute_insert(
            "INSERT INTO users(username, display, is_admin, pw_hash, created_at, updated_at)"
            " VALUES('agent1','Agent',0,?,?,?)",
            ("", db._now(), db._now()))
        self.admin_id = db.execute_insert(
            "INSERT INTO users(username, display, is_admin, pw_hash, created_at, updated_at)"
            " VALUES('boss','Boss',1,?,?,?)",
            ("", db._now(), db._now()))

    def tearDown(self):
        for k, v in self._env_saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        self._tmp.cleanup()

    def _admin_req(self):
        class _State:
            user = {"id": 99, "username": "boss", "is_admin": True}
            actor = "user:boss"

        class _Req:
            state = _State()

        return _Req()

    def _basic_req(self, name="agent1", pw="Pw12345678"):
        import base64
        raw = base64.b64encode(("%s:%s" % (name, pw)).encode()).decode()
        headers = {"authorization": "Basic " + raw}

        class _Req:
            pass

        r = _Req()
        r.headers = headers
        return r

    # ── 1. 新 token 默认最小 scope ─────────────────────────────────────
    def test_01_new_token_defaults_to_minimal_scope(self):
        """不传 scopes ⇒ 空写 scope；显式 NULL 也不是默认形态（签出即死）。"""
        import asyncio
        import json
        r = asyncio.run(self.users.issue_token("agent1", self._admin_req(), None))
        self.assertEqual(r["scopes"], [], "默认必须是最小集，不再是全量")
        row = self.db.query(
            "SELECT scopes FROM user_credentials WHERE token_hash=?",
            (self.users._sha(r["token"]),))[0]
        self.assertIsNotNone(row["scopes"], "默认不得写 NULL（enforce 下签出即死）")
        self.assertEqual(json.loads(row["scopes"]), [])

    def test_01b_explicit_admin_template_still_full(self):
        """显式选 admin 档才得全量——保留历史语义，集成者可确认 admin 行为不变。"""
        import asyncio
        os.environ["HUB_TOKEN_SCOPE_TEMPLATE"] = "admin"
        r = asyncio.run(self.users.issue_token("agent1", self._admin_req(), None))
        self.assertEqual(set(r["scopes"]), set(self.authz.SCOPES))

    # ── 2. Basic 无映射 ⇒ 只读 + 自有面 ────────────────────────────────
    def test_02_basic_without_mapping_is_readonly_plus_own_perms(self):
        import json
        self.db.execute("UPDATE users SET pw_hash=? WHERE id=?",
                        (self.users.hash_password("Pw12345678"), self.uid))
        self.db.execute(
            "INSERT INTO user_perms(user_id, module) VALUES(?, 'github')", (self.uid,))
        u, perms, how = self.real_identity_of(self._basic_req())
        self.assertEqual(how, "basic")
        self.assertEqual(json.loads(u["scopes"]), [], "无映射 ⇒ 零写 scope")
        self.assertEqual(perms, {"github"}, "自有面（user_perms）必须原样保留")

    # ── 3. Basic 有映射 ⇒ 按映射 ───────────────────────────────────────
    def test_03_basic_mapping_by_template_and_by_explicit_array(self):
        import json
        self.db.execute("UPDATE users SET pw_hash=? WHERE id=?",
                        (self.users.hash_password("Pw12345678"), self.uid))
        os.environ["HUB_BASIC_SCOPE_MAP"] = json.dumps({"agent1": "agent-manage"})
        u, _, how = self.real_identity_of(self._basic_req())
        self.assertEqual(how, "basic")
        self.assertEqual(json.loads(u["scopes"]),
                         ["hub.agent.write", "hub.task.write"])

        # 显式数组：只收 authz.SCOPES 已知项，防注入
        os.environ["HUB_BASIC_SCOPE_MAP"] = json.dumps(
            {"agent1": ["hub.memory.write", "evil.scope"]})
        u, _, _ = self.real_identity_of(self._basic_req())
        self.assertEqual(json.loads(u["scopes"]), ["hub.memory.write"])

    # ── 4. 盘点清单产出且不含降级动作 ──────────────────────────────────
    def test_04_audit_reports_without_any_downgrade(self):
        import json
        full = json.dumps(sorted(self.authz.SCOPES))
        fixtures = {
            "api-full": (self.uid, full),
            "session-null": (self.uid, None),
            "api-min": (self.uid, json.dumps([])),
            "boss-full": (self.admin_id, full),
        }
        for name, (uid, scopes) in fixtures.items():
            self.db.execute(
                "INSERT INTO user_credentials(user_id, token_hash, name, created_at, scopes)"
                " VALUES(?,?,?,?,?)",
                (uid, self.users._sha(name), name, self.db._now(), scopes))
        before = self.db.query("SELECT name, scopes FROM user_credentials ORDER BY name")

        out = self.users.audit_full_scope_accounts()
        by = {r["credential"]: r for r in out}
        self.assertIn("api-full", by)
        self.assertIn("session-null", by)
        self.assertIn("boss-full", by)
        self.assertNotIn("api-min", by, "最小集凭据不该进盘点")
        self.assertEqual(by["api-full"]["suggested_template"], "read-only")
        self.assertEqual(by["boss-full"]["suggested_template"], "admin")
        self.assertIsNone(by["session-null"]["current_scopes"])
        self.assertIn("NULL", by["session-null"]["reason"])
        for r in out:
            self.assertEqual(
                set(r), {"username", "credential", "current_scopes",
                         "suggested_template", "reason"})
            self.assertNotIn("update", str(r).lower())
            self.assertNotIn("revoke", str(r).lower())

        after = self.db.query("SELECT name, scopes FROM user_credentials ORDER BY name")
        self.assertEqual(after, before, "盘点必须纯读——不得改任何一行")

    # ── 5. 兼容：会话默认仍全量（既有登录用例钉死）──────────────────────
    def test_05_session_default_stays_full_for_compat(self):
        with mock.patch("db.execute") as ex, \
             mock.patch("db._now", return_value="t"):
            self.users.issue_session({"id": 7})
        raw = ex.call_args[0][1][-1]
        self.assertEqual(self.users.parse_scopes(raw),
                         frozenset(self.authz.SCOPES))


if __name__ == "__main__":
    unittest.main()
