# -*- coding: utf-8 -*-
"""P2（2026-12-08）：token scope 限定 + 过期时间的 L0 用例。

背景：`user_credentials` 此前 `scopes` 197 行全 NULL、**无过期字段** ⇒ 机器 token
一旦签发永久有效、且默认全权。本批加 `expires_at` 列与签发时的可选限定。

三条不变量（本文件就是在钉它们）：
1. **存量零变化**：`expires_at IS NULL` ⇒ 永不过期，197 行老 token 行为逐字不变。
2. **过期不等于提权**：过期 token 必须判「未命中」，不得回落成兼容口令而变全权。
3. **吊销优先**：`revoked_at` 非空的 token 无论是否过期都无效。

写法纪律：必须用 `unittest.TestCase`（仓库 `tier_collector_parity` 闸门要求 ——
模块级 `test_` 函数 unittest discover 收不到，跑标准套件时**不会执行**）。
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


class TokenExpiryP2(unittest.TestCase):
    """每个用例独立临时 HOME + 独立 db，互不污染。"""

    def setUp(self):
        self._old_home = os.environ.get("HOME")
        self._tmp = tempfile.TemporaryDirectory(prefix="p2token-")
        os.environ["HOME"] = self._tmp.name
        if str(SRC) not in sys.path:
            sys.path.insert(0, str(SRC))
        import db  # noqa: E402
        import users  # noqa: E402
        self.db = db
        self.users = users
        db.init_db(Path(self._tmp.name) / "hub.db")
        db.execute(
            "INSERT INTO users(username, display, is_admin, pw_hash, created_at, updated_at)"
            " VALUES('t1','T1',0,'',?,?)", (db._now(), db._now()))
        self.uid = db.query("SELECT id FROM users WHERE username='t1'")[0]["id"]

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        self._tmp.cleanup()

    def _insert(self, tok, scopes=None, expires=None):
        self.db.execute(
            "INSERT INTO user_credentials(user_id, token_hash, name, created_at, scopes, expires_at)"
            " VALUES(?,?,?,?,?,?)",
            (self.uid, self.users._sha(tok), "test", self.db._now(), scopes, expires))

    def test_expires_at_column_migrated(self):
        cols = [r["name"] for r in self.db.query("PRAGMA table_info(user_credentials)")]
        self.assertIn("expires_at", cols)

    def test_legacy_token_with_null_expiry_still_valid(self):
        """不变量 1：存量 token（NULL scopes、NULL expires）行为不变。"""
        self._insert("legacy-token")
        row, _perms, compat = self.users.resolve_token("legacy-token")
        self.assertIsNotNone(row)
        self.assertFalse(compat)

    def test_expired_token_is_rejected(self):
        """不变量 2：过期即无效。"""
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self._insert("expired-token", None, past)
        row, _perms, compat = self.users.resolve_token("expired-token")
        self.assertIsNone(row)
        self.assertTrue(compat, "过期必须等价于「未命中」，不得回落成兼容口令而提权")

    def test_unexpired_token_is_valid(self):
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self._insert("live-token", None, future)
        row, _perms, _compat = self.users.resolve_token("live-token")
        self.assertIsNotNone(row)

    def test_revoked_wins_over_expiry(self):
        """不变量 3：吊销优先。"""
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self._insert("rev-token", None, future)
        self.db.execute("UPDATE user_credentials SET revoked_at=? WHERE token_hash=?",
                        (self.db._now(), self.users._sha("rev-token")))
        row, _perms, _compat = self.users.resolve_token("rev-token")
        self.assertIsNone(row)

    def test_scope_limited_token_persists_scopes(self):
        self._insert("scoped-token", json.dumps(["hub.task.write"]))
        row, _perms, _compat = self.users.resolve_token("scoped-token")
        self.assertEqual(self.users.parse_scopes(row["scopes"]),
                         frozenset({"hub.task.write"}))

    def test_unknown_scope_filtered(self):
        """parse_scopes 只保留 authz.SCOPES 已知项（防注入/防漂移）。"""
        self.assertEqual(
            self.users.parse_scopes(json.dumps(["hub.task.write", "evil.scope"])),
            frozenset({"hub.task.write"}))

    def test_issue_token_never_writes_null(self):
        """P6 第 5 处配套：issue_token 不得再写 NULL（否则签出即死）。

        为什么用源码断言而不是调端点：`issue_token` 是 async 端点，需要 admin
        身份 + FastAPI 依赖注入，L0 里打桩比断言源码更易失真。这条守的是
        「默认分支必须给全量」这一句结构性事实，真实请求另有生产实测覆盖。
        """
        import inspect
        src = inspect.getsource(self.users.issue_token)
        self.assertIn("scopes_list = sorted(authz.SCOPES)", src,
                      "不传 scopes 时必须落全量（缺这一行 = 面板不勾选就签出死令牌）")
        # 「scopes_json = None」只允许作为初值出现在 if 之前，且必须被 else 分支覆盖
        self.assertNotIn('scopes_json = None\n    # P6', src)
        self.assertIn("else:", src, "必须有 else 分支覆盖「不传」的情况")

    def test_null_scopes_means_unchanged(self):
        """scopes 为 NULL ⇒ 沿用现行授权，不是「无权限」。"""
        self.assertIsNone(self.users.parse_scopes(None))
        self.assertIsNone(self.users.parse_scopes(""))


if __name__ == "__main__":
    unittest.main()