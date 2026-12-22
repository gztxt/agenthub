#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0 hermetic · Token 监控只读桥（token-monitor 集成）。

守六件事：
  A 导出文件解析口径：today/month/allTime 三段 + 工具/模型行 + 每日/月度趋势，
    坏行跳过、坏数归零，不把「缺字段」读成「有值」。
  B Hub 聚合口径（**v0.111 实测形状**）：`periods` 是跨设备聚合值，限额在顶层
    `limits.providers` —— 按 devices 再求和会重复计数，把限额挂到设备上会永远取空。
  C 隐私：Hub 记录里的 accountKey / 邮箱 / 账号名 / 设备名**一律不进返回值**。
  D 出站准入：指向云元数据端点的 Hub 地址必须在发请求**之前**被拒（零网络可判）。
  E 配置口径：`AH_TOKENMON_EXPORT_DIR` 覆盖默认目录；未配置 Hub 时不伪造可达。
  F 路由声明：两条 GET 必须在 `authz.READ_ROUTE_SCOPES` 里（读表是授权预览的唯一真源）。

零宿主依赖：不读真盘、不打网络、不 import src.main。
"""
import json
import os
import pathlib
import sys
import unittest

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import authz     # noqa: E402
import tokenmon  # noqa: E402

EXPORT_DOC = {
    "generatedAt": "2026-12-21T00:00:00.000Z",
    "app": {"name": "token-monitor", "version": "0.19.0"},
    "snapshot": {
        "today": {"totalTokens": 120, "costUsd": 0.25,
                  "clients": {"codex": 100, "claude-code": 20},
                  "clientCosts": {"codex": 0.2, "claude-code": 0.05},
                  "models": {"gpt-5": 120}, "modelCosts": {"gpt-5": 0.25}},
        "month": {"totalTokens": 5000, "costUsd": 9.5,
                  "clients": {"codex": 4000}, "clientCosts": {"codex": 8}},
        "allTime": {"totalTokens": 90000, "costUsd": 120.0,
                    "clients": {"codex": 80000, "claude-code": 10000},
                    "clientCosts": {"codex": 100, "claude-code": 20}},
    },
    "daily": [
        {"date": "2026-12-20", "tokens": 10, "cost": 0.1},
        {"date": "2026-12-19", "tokens": 5, "cost": 0.05},
        {"date": "", "tokens": 999},                # 坏行：必须被跳过
    ],
    "monthly": [{"month": "2026-12", "tokens": 5000, "cost": 9.5}],
}

#: v0.111 实测形状：periods 已跨设备聚合；限额在顶层 limits.providers；
#: devices 只有身份/元数据（含 hostname，必须被剥离）。
HUB_STATS = {
    "updatedAt": "2026-12-22T03:46:42.048Z",
    "periods": {
        "today": {"totalTokens": 150, "costUsd": 1.5,
                  "clients": {"codex": 100, "claude": 50},
                  "clientCosts": {"codex": 1.0, "claude": 0.5}},
        "month": {"totalTokens": 400, "costUsd": 4.0,
                  "clients": {"codex": 400}, "clientCosts": {"codex": 4.0}},
        "allTime": {"totalTokens": 1100, "costUsd": 11.0,
                    "clients": {"codex": 900, "claude": 200},
                    "clientCosts": {"codex": 9.0, "claude": 2.0},
                    "models": {"gpt-5": 1100}, "modelCosts": {"gpt-5": 11.0}},
    },
    "devices": [
        {"deviceId": "a", "hostname": "mbp", "updatedAt": "2026-12-22T03:40:00.000Z"},
        {"deviceId": "b", "hostname": "srv", "updatedAt": "2026-12-22T03:45:00.000Z"},
    ],
    "limits": {"providers": [
        {"provider": "claude", "status": "ok", "accountKey": "sha256:abc",
         "accountEmail": "someone@example.com", "accountName": "Someone",
         "accountLabel": "工作号", "workspaceKind": "personal",
         "windows": [{"kind": "session", "usedPercent": 40,
                      "remainingPercent": 60, "resetsAt": "2026-12-22T05:00:00.000Z"}]},
        {"provider": "codex", "status": "unavailable", "windows": []},
    ]},
}

#: 旧形状（每设备带 today/month/allTime、限额挂设备）：仅作回退兼容。
HUB_LEGACY = {"devices": [
    {"deviceId": "a", "today": {"totalTokens": 100, "costUsd": 1.0,
                                "clients": {"codex": 100}},
     "month": {"totalTokens": 300, "costUsd": 3.0},
     "allTime": {"totalTokens": 900, "costUsd": 9.0},
     "limits": {"providers": [{"provider": "claude", "status": "ok",
                               "windows": [{"kind": "session", "usedPercent": 10,
                                            "remainingPercent": 90}]}]}},
    {"deviceId": "b", "today": {"totalTokens": 50, "costUsd": 0.5},
     "month": {"totalTokens": 100, "costUsd": 1.0},
     "allTime": {"totalTokens": 200, "costUsd": 2.0}},
]}


class ParseExportTest(unittest.TestCase):
    def test_totals_and_rows(self):
        d = tokenmon.parse_export(EXPORT_DOC)
        self.assertEqual(d["totals"]["allTime"], {"tokens": 90000.0, "cost": 120.0})
        self.assertEqual(d["totals"]["today"]["tokens"], 120.0)
        names = [r["name"] for r in d["tools"]]
        self.assertEqual(names[0], "codex", "工具应按累计用量降序")
        codex = [r for r in d["tools"] if r["name"] == "codex"][0]
        self.assertEqual(codex["allTime"], 80000.0)
        self.assertEqual(codex["cost_allTime"], 100.0)
        self.assertEqual(codex["today"], 100.0)
        self.assertEqual([r["name"] for r in d["models"]], ["gpt-5"])
        self.assertEqual(d["app"]["version"], "0.19.0")

    def test_bad_rows_skipped_and_sorted(self):
        d = tokenmon.parse_export(EXPORT_DOC)
        dates = [r["date"] for r in d["daily"]]
        self.assertEqual(dates, ["2026-12-19", "2026-12-20"], "坏行要跳过、日期要升序")
        self.assertEqual(d["monthly"][0]["month"], "2026-12")

    def test_garbage_input_is_empty_not_crash(self):
        d = tokenmon.parse_export(None)
        self.assertEqual(d["totals"]["today"], {"tokens": 0.0, "cost": 0.0})
        self.assertEqual(d["tools"], [])
        self.assertEqual(d["daily"], [])

    def test_bad_numbers_zeroed(self):
        d = tokenmon.parse_export({"snapshot": {"today": {"totalTokens": "abc", "costUsd": None}}})
        self.assertEqual(d["totals"]["today"], {"tokens": 0.0, "cost": 0.0})


class AggregateHubTest(unittest.TestCase):
    def test_periods_are_aggregated_not_summed_again(self):
        """periods 已是跨设备聚合 ⇒ 再按 devices 求和会把总量翻倍。"""
        d = tokenmon.aggregate_hub_stats(HUB_STATS)
        self.assertEqual(d["updated_at"], "2026-12-22T03:46:42.048Z")
        self.assertEqual(d["device_count"], 2)
        self.assertEqual(d["totals"]["today"]["tokens"], 150.0)
        self.assertEqual(d["totals"]["allTime"]["cost"], 11.0)
        self.assertEqual(d["tools"][0]["name"], "codex")
        self.assertEqual(d["tools"][0]["allTime"], 900.0)
        self.assertEqual([m["name"] for m in d["models"]], ["gpt-5"])

    def test_limits_come_from_top_level_and_skip_unavailable(self):
        d = tokenmon.aggregate_hub_stats(HUB_STATS)
        self.assertEqual([p["provider"] for p in d["limits"]], ["claude"],
                         "unavailable/notConfigured 的 provider 不该进页面（不是「限额为 0」）")
        self.assertEqual(d["limits"][0]["windows"][0]["remaining_percent"], 60.0)

    def test_identity_fields_stripped(self):
        d = tokenmon.aggregate_hub_stats(HUB_STATS)
        raw = json.dumps(d, ensure_ascii=False)
        for bad in ("accountKey", "accountEmail", "accountName", "accountLabel",
                    "workspaceKind", "someone@example.com", "mbp", "srv", "工作号"):
            self.assertNotIn(bad, raw, "身份字段 %s 不该出现在返回值里" % bad)

    def test_legacy_shape_falls_back_to_device_sum(self):
        d = tokenmon.aggregate_hub_stats(HUB_LEGACY)
        self.assertEqual(d["totals"]["today"]["tokens"], 150.0)
        self.assertEqual(d["totals"]["allTime"]["cost"], 11.0)
        self.assertEqual([p["provider"] for p in d["limits"]], ["claude"])

    def test_empty_hub(self):
        d = tokenmon.aggregate_hub_stats({})
        self.assertEqual(d["device_count"], 0)
        self.assertEqual(d["totals"]["today"]["tokens"], 0.0)
        self.assertEqual(d["limits"], [])


class HistoryTest(unittest.TestCase):
    def test_daily_sorted_capped_and_daily_totals_fallback(self):
        rows = tokenmon.aggregate_hub_history({"daily": [
            {"date": "2026-12-20", "tokens": 2}, {"date": "2026-12-19", "tokens": 1}]})
        self.assertEqual([r["date"] for r in rows], ["2026-12-19", "2026-12-20"])
        rows2 = tokenmon.aggregate_hub_history({"dailyTotals": [
            {"date": "2026-12-18", "tokens": 3, "cost": 0.3}]})
        self.assertEqual(rows2[0]["date"], "2026-12-18")

    def test_monthly_rows(self):
        rows = tokenmon.aggregate_hub_monthly({"monthly": [
            {"month": "2026-12", "tokens": 10, "cost": 1},
            {"month": "2026-11", "tokens": 5, "cost": 0.5}]})
        self.assertEqual([r["month"] for r in rows], ["2026-11", "2026-12"])


class ConfigAndGuardTest(unittest.TestCase):
    def test_export_dir_env_override(self):
        old = os.environ.get("AH_TOKENMON_EXPORT_DIR")
        try:
            os.environ["AH_TOKENMON_EXPORT_DIR"] = "~/tm-export"
            p = tokenmon.export_dir()
            self.assertTrue(str(p).endswith("tm-export"), str(p))
        finally:
            if old is None:
                os.environ.pop("AH_TOKENMON_EXPORT_DIR", None)
            else:
                os.environ["AH_TOKENMON_EXPORT_DIR"] = old

    def test_metadata_endpoint_refused_before_network(self):
        old_url, old_sec = os.environ.get("AH_TOKENMON_HUB_URL"), os.environ.get("AH_TOKENMON_HUB_SECRET")
        try:
            os.environ["AH_TOKENMON_HUB_URL"] = "http://169.254.169.254"
            os.environ.pop("AH_TOKENMON_HUB_SECRET", None)
            with self.assertRaises(ValueError) as ctx:
                tokenmon._hub_get("/api/health")
            self.assertIn("出站准入", str(ctx.exception))
        finally:
            if old_url is None:
                os.environ.pop("AH_TOKENMON_HUB_URL", None)
            else:
                os.environ["AH_TOKENMON_HUB_URL"] = old_url
            if old_sec is not None:
                os.environ["AH_TOKENMON_HUB_SECRET"] = old_sec

    def test_hub_not_configured_raises(self):
        old = os.environ.pop("AH_TOKENMON_HUB_URL", None)
        try:
            with self.assertRaises(ValueError):
                tokenmon._hub_get("/api/health")
        finally:
            if old is not None:
                os.environ["AH_TOKENMON_HUB_URL"] = old


class RouteDeclaredTest(unittest.TestCase):
    def test_read_scopes_declared(self):
        for path in ("/api/tokenmon/health", "/api/tokenmon/summary"):
            self.assertIn(("tokenmon", "GET", path), authz.READ_ROUTE_SCOPES,
                          "读路由 %s 未在 authz.READ_ROUTE_SCOPES 声明" % path)


if __name__ == "__main__":
    unittest.main()