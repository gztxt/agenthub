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
        self.assertEqual(d["totals"]["week"]["tokens"], 15.0,
                         "export totals 也要含 week，与四时段 rows 对齐")
        self.assertIn("week", d["snapshot"], "export 单源时 agent_periods 才能取到 week")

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

    def test_export_agent_pairs_and_week_breakdown(self):
        """导出文件带 clientModels 时 agents 非空；week 明细与周总量同源。"""
        doc = json.loads(json.dumps(EXPORT_DOC))
        doc["snapshot"]["allTime"]["clientModels"] = {"codex": {"gpt-5": 80000}}
        doc["daily"] = [
            {"date": "2026-12-20", "tokens": 10, "cost": 0.1,
             "perClient": {"codex": {"tokens": 10, "cost": 0.1}},
             "perModel": {"gpt-5": {"tokens": 10, "cost": 0.1}}},
            {"date": "2026-12-19", "tokens": 5, "cost": 0.05,
             "perClient": {"codex": {"tokens": 5, "cost": 0.05}},
             "perModel": {"gpt-5": {"tokens": 5, "cost": 0.05}}},
        ]
        d = tokenmon.parse_export(doc)
        self.assertEqual(len(d["agents"]), 1)
        self.assertEqual((d["agents"][0]["agent"], d["agents"][0]["model"]), ("codex", "gpt-5"))
        self.assertEqual(d["agents"][0]["tokens"], 80000.0)
        codex = [r for r in d["tools"] if r["name"] == "codex"][0]
        self.assertEqual(codex["week"], 15.0)
        self.assertEqual(codex["cost_week"], 0.15, "week_from_daily 已从 perClient 提取 cost")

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


class DashboardComparisonTest(unittest.TestCase):
    """2026-12-22 看板重排：周维度 / 两源对比去重口径（L0 纯函数，无 IO）。"""

    def test_week_from_daily_aggregates_per_client_model(self):
        daily = [
            {"date": "2026-12-16", "tokens": 10, "cost": 1.0,
             "perClient": {"claude": {"tokens": 10, "cost": 1.0}},
             "perModel": {"gpt": {"tokens": 10, "cost": 1.0}}},
            {"date": "2026-12-22", "tokens": 20, "cost": 2.0,
             "perClient": {"claude": {"tokens": 15, "cost": 1.5}, "codex": {"tokens": 5, "cost": 0.5}},
             "perModel": {"gpt": {"tokens": 20, "cost": 2.0}}},
            {"date": "2026-12-01", "tokens": 999, "cost": 9.0,
             "perClient": {"claude": {"tokens": 999, "cost": 9.0}}},
        ]
        w = tokenmon.week_from_daily(daily)
        self.assertEqual(w["days"], 2, "12-01 超出最后一天往前 7 个自然日")
        self.assertEqual(w["tokens"], 30.0)
        self.assertEqual(w["cost"], 3.0)
        self.assertEqual(w["clients"], {"claude": 25, "codex": 5})
        self.assertEqual(w["models"], {"gpt": 30})

    def test_magpie_overview_dedupes_dates_and_splits_windows(self):
        ov = {"source": "magpie_usage", "rows_ok": True, "total_calls": 4, "total_errors": 1,
              "rows": [
                  {"date": "2026-12-15", "agent_name": "Pi Agent", "model": "gpt",
                   "total_tokens": 50, "cost_usd": 5, "requests": 1},
                  {"date": "2026-12-22", "agent_name": "Pi Agent", "model": "gpt",
                   "total_tokens": 10, "cost_usd": 1, "requests": 1},
                  {"date": "2026-12-22", "agent_name": "Claude Code", "model": "gpt",
                   "total_tokens": 20, "cost_usd": 2, "requests": 2},
              ]}
        m = tokenmon.aggregate_magpie_overview(ov, days=7)
        self.assertEqual(m["totals"]["week"]["tokens"], 30.0, "12-15 超出近 7 个自然日")
        self.assertEqual(m["totals"]["allTime"]["tokens"], 80.0, "allTime 明确是窗口内合计")
        self.assertEqual(m["scope_note"].count("非生涯累计"), 1)
        # 测试数据里最新日期是 2026-12-22，而真实今天已过 ⇒ today/month 按窗口末日标注，
        # 不能把不含真实今日的窗口当成「今日/本月」实时值。
        self.assertTrue(m["today_stale"])
        self.assertEqual(m["totals"]["month"]["tokens"], 80.0, "陈旧窗口 month=窗口内自然月")
        m1 = tokenmon.aggregate_magpie_overview(ov, days=1)
        self.assertEqual(m1["totals"]["today"]["tokens"], 30.0)
        self.assertEqual(m1["totals"]["allTime"]["tokens"], 30.0, "窗口外的旧行不许混入总量")
        agent = [r for r in m1["agents"] if r["name"] == "Pi Agent"][0]
        self.assertEqual(agent["today"], 10.0)
        self.assertEqual(agent["week"], 10.0)
        self.assertEqual(agent["allTime"], 10.0, "agent 行不得重复累加")
        self.assertEqual((agent["month"], agent["cost_today"], agent["cost_month"]),
                         (10.0, 1.0, 1.0), "by_agent 各时段 tokens/cost 必须同口径")
        mod = [r for r in m1["models"] if r["name"] == "gpt"][0]
        self.assertEqual((mod["today"], mod["week"], mod["month"], mod["allTime"]),
                         (30.0, 30.0, 30.0, 30.0))
        self.assertEqual((mod["cost_today"], mod["cost_week"], mod["cost_month"], mod["cost_allTime"]),
                         (3.0, 3.0, 3.0, 3.0), "by_model 缺 cost_<scope> 会让前端显示 $0")

    def test_magpie_month_excludes_prior_month_and_today_is_latest_date(self):
        """magpie 30 天窗跨月时 month 只算自然月，today 取最新数据日并标 stale。"""
        ov = {"source": "magpie_usage", "rows_ok": True, "rows": [
            {"date": "2026-11-25", "agent_name": "Pi Agent", "model": "gpt",
             "total_tokens": 900, "cost_usd": 9, "requests": 1},
            {"date": "2026-12-01", "agent_name": "Pi Agent", "model": "gpt",
             "total_tokens": 100, "cost_usd": 1, "requests": 1},
        ]}
        m = tokenmon.aggregate_magpie_overview(ov, days=30)
        self.assertEqual(m["totals"]["today"]["tokens"], 100.0)
        self.assertEqual(m["totals"]["month"]["tokens"], 100.0, "month 只算自然月 2026-12")
        self.assertEqual(m["totals"]["allTime"]["tokens"], 1000.0, "allTime 是 30 天窗内合计")
        self.assertEqual(m["month_key"], "2026-12")
        self.assertEqual(m["today_date"], "2026-12-01")
        self.assertTrue(m["today_stale"], "最新数据日不是真实今日 ⇒ 标注 stale，不冒充实时今日")

    def test_comparison_declares_no_double_count(self):
        """两源记录重叠 ⇒ 对比结论必须显式禁止相加，不造假的合并总数。"""
        src = _REPO / "src" / "tokenmon.py"
        body = src.read_text(encoding="utf-8")
        self.assertIn('"policy": "no_double_count"', body)
        self.assertIn('"deduped": False', body)
        self.assertIn('禁止相加', body)

    def test_agent_pairs_single_pass_no_double_count(self):
        """clientModels 按四时段单遍累加：allTime 不翻倍、cost 来自 clientModelCosts。"""
        periods = {
            "today": {"clientModels": {"claude": {"gpt-5": 10}},
                      "clientModelCosts": {"claude": {"gpt-5": 0.1}}},
            "month": {"clientModels": {"claude": {"gpt-5": 40}},
                      "clientModelCosts": {"claude": {"gpt-5": 0.4}}},
            "allTime": {"clientModels": {"claude": {"gpt-5": 100}},
                        "clientModelCosts": {"claude": {"gpt-5": 1.0}}},
        }
        rows = tokenmon._agent_pairs(periods)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["agent"], r["model"]), ("claude", "gpt-5"))
        self.assertEqual((r["today"], r["month"], r["allTime"]), (10.0, 40.0, 100.0),
                         "顶层 clientModels 与 periods.allTime 同源，严禁叠加")
        self.assertEqual((r["cost_allTime"], r["cost"]), (1.0, 1.0))
        self.assertEqual((r["cost_today"], r["cost_month"]), (0.1, 0.4),
                         "各时段成本取各自 clientModelCosts，不回退累计")
        self.assertEqual(r["tokens"], 100.0, "默认排序列 tokens 与累计口径一致，不能恒 0")

    def test_agent_pairs_ignores_daily_injected_period(self):
        """历史 daily 不是时段，perClient 字段名的汇总值不得被当成模型名累加。"""
        periods = {
            "allTime": {"clientModels": {"claude": {"gpt-5": 100}}},
            "_daily": {"clientModels": {"claude": {"tokens": 100, "cost": 1.0, "messages": 5}}},
        }
        self.assertEqual([k for k, _ in tokenmon._period_maps(periods)], ["allTime"])
        rows = tokenmon._agent_pairs(periods)
        self.assertEqual([r["model"] for r in rows], ["gpt-5"])
        self.assertEqual(rows[0]["allTime"], 100.0)

    def test_aggregate_hub_stats_allows_doc_daily_without_crash(self):
        """/api/history.daily 若被注入 periods._daily，不能把汇总对象当模型解析并双计。"""
        stats = json.loads(json.dumps(HUB_STATS))
        stats["daily"] = [{"date": "2026-12-22", "tokens": 10,
                           "perClient": {"codex": {"tokens": 10, "cost": 0.1}}}]
        d = tokenmon.aggregate_hub_stats(stats)
        self.assertEqual(d["totals"]["allTime"]["tokens"], 1100.0)
        self.assertEqual([m["name"] for m in d["models"]], ["gpt-5"])

    def test_agent_pairs_truncation_marked(self):
        old = tokenmon.MAX_ROWS
        try:
            tokenmon.MAX_ROWS = 2
            models = {"m%d" % i: i + 1 for i in range(5)}
            rows = tokenmon._agent_pairs({"allTime": {"clientModels": {"c": models}}})
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(r.get("truncated") for r in rows))
            self.assertEqual(rows[0]["model"], "m4", "截断前先按累计降序")
        finally:
            tokenmon.MAX_ROWS = old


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