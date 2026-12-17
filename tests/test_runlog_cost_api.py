#!/usr/bin/env python3
"""L0 hermetic：`GET /api/runlog/cost` 的鉴权 / 入参校验 / fail-closed（src/runlog.py）。

2026-12-17 改判：数据源从已停更的 CCR `usage.sqlite` 切到 **magpie 用量账本**
（`magpie_client.usage_rows()` → `magpie usage --csv`，经 `magpie_usage.group_summary`）。
三道钉子保持不变：
  ① 鉴权与 /api/runlog 同口径（GET 但按写方法判；账单＝数据外流面），
     且**无凭据不回显凭据**、用户库不可用必须 503（fail-closed，不是放行）；
  ② `group_by` 只收白名单，`logical_model` 明确 400（2026-09-07 判例）；
  ③ 账本拿不到必须 **503 + ok:false**，绝不回 `{rows:[],total:0}` 那种「静默 0」。
"""
import asyncio
import os
import pathlib
import shutil
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

import db  # noqa: E402
import magpie_client  # noqa: E402
import magpie_usage  # noqa: E402
import runlog  # noqa: E402
from fastapi import HTTPException  # noqa: E402


class _Req:
    def __init__(self, token="", path="/api/runlog/cost"):
        self.method = "GET"
        self.url = types.SimpleNamespace(path=path, query="")
        self.headers = types.SimpleNamespace(
            raw=[(b"x-hub-token", token.encode())] if token else [])
        self.client = types.SimpleNamespace(host="127.0.0.1")
        self.state = types.SimpleNamespace(actor="user:term-token")


def _row(agent, model, provider, tin, tout, cost, missing, age_min=1):
    t = datetime.now(timezone.utc) - timedelta(minutes=age_min)
    return {
        "time": t.isoformat(), "_t": t.timestamp(),
        "agent": agent, "requested_model": model, "provider": provider,
        "model": model.split("/", 1)[-1], "served_model": model.split("/", 1)[-1],
        "input_tokens": float(tin), "output_tokens": float(tout),
        "cache_read_tokens": 0.0, "cache_write_tokens": 0.0,
        "cost_usd": 0.0 if missing else float(cost),
        "credits": 0.0, "duration_ms": 100.0, "ttft_ms": 0.0,
        "status": "200", "error": "false", "error_message": "",
        "_cost_missing": bool(missing),
    }


class _Unset:
    pass


_UNSET = _Unset()


class TestRunlogCostApi(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="l0runlogcost-"))
        self._saved_conn = db._conn
        db.init_db(self.tmp / "hub.db")
        self.rows = [
            _row("pi", "alibaba/deepseek-v4.1-flash", "alibaba", 60, 40, 0.5, False),
            _row("Local Gateway", "openrouter/m:free", "openrouter", 10, 10, 0.0, True),
        ]
        self.addCleanup(self._restore)

    def _restore(self):
        db._conn = self._saved_conn
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _patch(self, rows=_UNSET, why=""):
        use = self.rows if rows is _UNSET else rows
        return mock.patch.object(magpie_client, "usage_rows",
                                 lambda days=7, ttl=None, home=None: (use, why))

    def _call(self, token="good", **kw):
        args = {"request": _Req(token), "group_by": "client,model", "window": 0, "limit": 100}
        args.update(kw)
        return asyncio.run(runlog.runlog_cost(**args))

    def _env(self, term="good", passcode=""):
        return mock.patch.dict(os.environ, {"TERM_TOKEN": term, "HUB_PASSCODE": passcode})

    # ① 鉴权 --------------------------------------------------------------
    def test_no_token_is_401_and_silent(self):
        with self._env():
            with self.assertRaises(HTTPException) as cm:
                self._call(token="")
        self.assertEqual(cm.exception.status_code, 401)
        self.assertNotIn("good", str(cm.exception.detail))

    def test_legacy_token_is_not_a_credential(self):
        """共享 token 兼容面已删除：真实解析器看到 x-hub-token 仍判匿名。"""
        import authfix
        req = types.SimpleNamespace(headers={"x-hub-token": "bad"})
        u, _p, how = authfix.real_identity_of(req)
        self.assertIsNone(u)
        self.assertEqual(how, "anonymous")

    def test_userdb_down_is_503_not_allowed(self):
        with mock.patch.object(db, "is_open", lambda: False):
            with self.assertRaises(HTTPException) as cm:
                self._call(token="")
        self.assertEqual(cm.exception.status_code, 503, "fail-closed：用户库不可用不等于放行")

    # 正常路径 ------------------------------------------------------------
    def test_authorized_returns_aggregate(self):
        with self._env(), self._patch():
            d = self._call()
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["mode"], "magpie_usage")
        self.assertEqual(d["attribution"], magpie_usage.ATTRIBUTION)
        self.assertEqual(d["total"]["requests"], 2)
        self.assertEqual(d["total"]["null_cost"], 1, "NULL cost 必须显式回")
        self.assertEqual(d["group_by"], ["client", "model"])

    def test_group_by_is_whitelisted(self):
        with self._env(), self._patch():
            d = self._call(group_by="provider")
        self.assertEqual(d["group_by"], ["provider"])
        self.assertEqual(d["count"], 2)

    # ② 入参校验 ----------------------------------------------------------
    def test_logical_model_group_by_is_400(self):
        with self._env():
            with self.assertRaises(HTTPException) as cm:
                self._call(group_by="logical_model")
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIn("logical_model", str(cm.exception.detail))

    def test_empty_group_by_is_400(self):
        with self._env():
            with self.assertRaises(HTTPException) as cm:
                self._call(group_by=" , ")
        self.assertEqual(cm.exception.status_code, 400)

    # ③ fail-closed -------------------------------------------------------
    def test_missing_ledger_is_503_not_zeros(self):
        with self._env(), self._patch(rows=None, why="magpie down"):
            with self.assertRaises(HTTPException) as cm:
                self._call()
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("unavailable", str(cm.exception.detail))

    def test_existing_runlog_still_authorized_by_shared_helper(self):
        """/api/runlog 与 /api/runlog/cost 共用 _require_read —— 防「改一处漏一处」。"""
        with self._env():
            with self.assertRaises(HTTPException) as cm:
                asyncio.run(runlog.runlog_query(
                    **{"request": _Req("", path="/api/runlog"), "source": None,
                       "subject": None, "status": None, "window": 0,
                       "limit": 10, "before_id": None}))
        self.assertEqual(cm.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main(verbosity=2)
