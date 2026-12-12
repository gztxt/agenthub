#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L0：T-23 模型死 ID 闸门升格（apply 拒写 + health 降级 + 兜底不补死 ID）。

判据（与任务单逐条对应）：
1. 配置模型 ∉ 网关清单 ⇒ apply 409（hub 写手既有口径），且 magpie 写手同闸；
2. health 降级是纯函数：`model_gate.missing` 非空 ⇒ degraded（接线在 main.py，
   不在本单文件面 —— 见 work/wave5/T-23-report.md 的 BLOCKED 段）；
3. 兜底清单只补「在册但响应截断」的 ID：登记表死 ID 不再从 sqlite 补回
   （三个同源点：api_models._fallback_catalog 生产者、api_models._merge_catalog
   消费端、modelcfg._fetch_catalog_ids 的 sqlite 并集）；
4. 写死 ID 集中登记表（modelgate 常量单一真源）；登记表外新增写死标签 ⇒ 本测试红。

全程 hermetic：清单一律打桩，零网络、零落盘。
"""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

_REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

import api_models  # noqa: E402
import modelcfg  # noqa: E402
import modelgate  # noqa: E402

ALIVE_CATALOG = {"checked": True, "ids": {"alibaba/qwen3.8-max"},
                 "names": {}, "contexts": {}, "size": 1, "error": ""}


def _spec(current=""):
    return {"read": lambda: {"current": current}, "write": lambda m: []}


class TestApplyGateHub(unittest.TestCase):
    def test_dead_id_apply_409_no_write(self):
        """注入死 ID ⇒ apply 409（hub 写手现行错误类/口径，不自造）。"""
        with mock.patch.object(modelcfg, "catalog_ids", return_value=dict(ALIVE_CATALOG)), \
                mock.patch.object(modelcfg, "_spec_or_raise", return_value=_spec()):
            with self.assertRaises(modelcfg.ModelCfgError) as cm:
                modelcfg.apply_model("jcode", "dead/gone-model")
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("不在 CCR 当前清单", cm.exception.args[0])
        self.assertIn("dead/gone-model", cm.exception.args[0])

    def test_catalog_unavailable_fail_open(self):
        """清单取不到 ⇒ 不误拦（维持现口径）。"""
        cat = {"checked": False, "ids": set(), "names": {}, "contexts": {},
               "size": 0, "error": "URLError: refused"}
        with mock.patch.object(modelcfg, "catalog_ids", return_value=cat):
            # 不抛即放行
            modelcfg._assert_model_in_catalog("jcode", "whatever/model-x")

    def test_native_mode_not_catalog_checked(self):
        """qoder 是 native 模式（原生名天然不在 CCR 清单）⇒ 闸门不问清单。"""
        with mock.patch.object(modelcfg, "catalog_ids",
                               side_effect=AssertionError("不该问清单")) as _m:
            modelcfg._assert_model_in_catalog("qoder", "Qwen3.8-Max")


class TestApplyGateMagpie(unittest.TestCase):
    def test_magpie_writer_same_gate_409_and_not_called(self):
        """magpie 写手路径同闸：不在册 ⇒ 409，且 magpie 子进程根本不被调用。"""
        env = dict(os.environ)
        env["MODELCFG_WRITER"] = "magpie"
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(modelcfg, "validate_model", lambda m: m), \
                mock.patch.object(modelcfg, "catalog_ids", return_value=dict(ALIVE_CATALOG)), \
                mock.patch.object(modelcfg, "_apply_via_magpie",
                                  return_value={"writer": "magpie"}) as via:
            with self.assertRaises(modelcfg.ModelCfgError) as cm:
                modelcfg.apply_model("pi", "dead/gone-model")
            via.assert_not_called()
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("不在 CCR 当前清单", cm.exception.args[0])

    def test_magpie_writer_catalog_unavailable_passes_through(self):
        """清单取不到时 magpie 路径照常委派（fail-open 与 hub 同口径）。"""
        env = dict(os.environ)
        env["MODELCFG_WRITER"] = "magpie"
        cat = {"checked": False, "ids": set(), "size": 0, "error": "down"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(modelcfg, "validate_model", lambda m: m), \
                mock.patch.object(modelcfg, "catalog_ids", return_value=cat), \
                mock.patch.object(modelcfg, "_apply_via_magpie",
                                  return_value={"writer": "magpie"}):
            out = modelcfg.apply_model("pi", "whatever/model-x")
        self.assertEqual(out["writer"], "magpie")

    def test_magpie_private_path_rejects_registered_dead_id(self):
        """直接调 magpie 私有路径：登记表死 ID ⇒ 409，subprocess 不被调用。"""
        with mock.patch.object(modelcfg, "_spec_or_raise",
                               return_value=_spec("old")) as _s, \
                mock.patch("subprocess.run") as run:
            with self.assertRaises(modelcfg.ModelCfgError) as cm:
                modelcfg._apply_via_magpie("pi", "agnes/agnes-2.5-flash")
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("登记表", cm.exception.args[0])
        run.assert_not_called()


class TestHealthDegradePure(unittest.TestCase):
    CATALOG = ["alibaba/qwen3.8-max", "alibaba/deepseek-v4.1-flash"]

    def test_missing_nonempty_is_degraded(self):
        res = modelgate.check(catalog=self.CATALOG,
                              configured={"memory": "agnes/agnes-2.5-flash"})
        self.assertEqual(res["missing"], {"memory": "agnes/agnes-2.5-flash"})
        self.assertTrue(modelgate.health_degraded(res))
        self.assertEqual(modelgate.health_status(res), "degraded")
        self.assertTrue(res["degraded"])

    def test_missing_empty_is_not_degraded(self):
        res = modelgate.check(catalog=self.CATALOG,
                              configured={"manager": "alibaba/qwen3.8-max"})
        self.assertFalse(modelgate.health_degraded(res))
        self.assertEqual(modelgate.health_status(res), "ok")
        self.assertFalse(res["degraded"])

    def test_unknown_catalog_is_not_degraded(self):
        """清单取不到（unknown）≠ 死 ID 确定 ⇒ 不降级（fail-open 口径）。"""
        res = modelgate.check(catalog=[], configured={"manager": "alibaba/qwen3.8-max"})
        self.assertEqual(res["state"], "unknown")
        self.assertFalse(modelgate.health_degraded(res))
        self.assertFalse(res["degraded"])

    def test_pure_function_none_and_empty(self):
        self.assertFalse(modelgate.health_degraded(None))
        self.assertFalse(modelgate.health_degraded({}))
        self.assertFalse(modelgate.health_degraded({"missing": {}}))
        self.assertTrue(modelgate.health_degraded({"missing": {"a": "x/y"}}))


class TestFallbackDoesNotResurrectDead(unittest.TestCase):
    def test_merge_catalog_filters_dead_fallback_keeps_alive_and_gateway(self):
        primary = {"models": [{"id": "商汤/x", "name": "x", "owner": "商汤"}],
                   "groups": {"商汤": ["商汤/x"]}, "count": 1, "source": "ccr"}
        fallback = {"models": [
            {"id": "agnes/agnes-2.5-flash", "name": "a", "owner": "agnes"},
            {"id": "alibaba/y", "name": "y", "owner": "alibaba"},
        ], "groups": {"agnes": ["agnes/agnes-2.5-flash"], "alibaba": ["alibaba/y"]},
            "count": 2}
        m = api_models._merge_catalog(primary, fallback)
        ids = [x["id"] for x in m["models"]]
        self.assertEqual(ids, ["商汤/x", "alibaba/y"],
                         "已截断而漏掉的在册 ID 照补，登记表死 ID 不补回")
        self.assertNotIn("agnes", m["groups"])

    def test_gateway_direct_dead_id_not_filtered_from_primary(self):
        """网关直返的 ID 不因登记表被误杀（在册即活；过滤只作用于兜底补入）。"""
        e = {"id": "agnes/agnes-2.5-flash", "name": "a", "owner": "agnes"}
        primary = {"models": [e], "groups": {"agnes": ["agnes/agnes-2.5-flash"]},
                   "count": 1}
        m = api_models._merge_catalog(primary, {"models": [], "count": 0})
        self.assertEqual([x["id"] for x in m["models"]], ["agnes/agnes-2.5-flash"])

    def test_drop_known_dead(self):
        got = modelcfg._drop_known_dead(
            {"agnes/agnes-2.5-flash", "alibaba/y", "minimax-m3:free"})
        self.assertEqual(got, {"alibaba/y"})

    def test_fetch_catalog_ids_sqlite_union_filters_dead(self):
        """modelcfg 清单兜底同源点：网关截断时 sqlite 并集补活 ID、滤死 ID。"""
        def _resp(ids):
            r = mock.MagicMock()
            r.read.return_value = json.dumps({"data": [{"id": i} for i in ids]}).encode()
            r.__enter__.return_value = r
            return r

        sqlite = {"alibaba/a", "alibaba/b", "agnes/agnes-2.5-flash"}
        with mock.patch.object(modelcfg, "_fetch_catalog_from_sqlite",
                               return_value=(sqlite, "")), \
                mock.patch.object(modelcfg, "_catalog_contexts", return_value={}), \
                mock.patch("urllib.request.urlopen", return_value=_resp(["alibaba/a"])):
            ids, _names, _ctx, err = modelcfg._fetch_catalog_ids()
        self.assertEqual(ids, {"alibaba/a", "alibaba/b"},
                         "截断漏掉的在册 ID 照补，已下线 agnes 不许借兜底复活进清单")
        self.assertTrue(err, "走的是截断并集分支，err 须留痕")

    def test_fallback_catalog_producer_filters_dead(self):
        """生产者点：_fallback_catalog 本身就不吐登记表死 ID。"""
        with tempfile.TemporaryDirectory() as td:
            dbp = pathlib.Path(td) / "config.sqlite"
            conn = sqlite3.connect(dbp)
            conn.execute("CREATE TABLE app_config (key TEXT PRIMARY KEY, value_json TEXT)")
            cfg = {"Providers": [
                {"id": "provider-agnes-1234abcd", "name": "agnes",
                 "account": {"enabled": True}, "models": ["agnes-2.5-flash"]},
                {"id": "provider-alibaba-b600d5a733", "name": "alibaba",
                 "account": {"enabled": True}, "models": ["qwen3.8-max"]},
            ]}
            conn.execute("INSERT INTO app_config VALUES ('default', ?)",
                         (json.dumps(cfg),))
            conn.commit()
            conn.close()
            with mock.patch.object(api_models, "_CCR_CONFIG_DB", dbp), \
                    mock.patch.object(api_models, "_ccr_display_names", return_value={}):
                fb, err = api_models._fallback_catalog()
        self.assertEqual(err, "")
        self.assertEqual([m["id"] for m in fb["models"]], ["alibaba/qwen3.8-max"])


class TestRegistry(unittest.TestCase):
    def test_configured_labels_all_registered(self):
        """登记表外新增写死 ID ⇒ 本断言红（先登记，再合并）。"""
        got = modelgate.configured_models()
        self.assertTrue(got, "闸门收集为空等于没盖住任何写死点")
        unregistered = sorted(k for k in got
                              if not modelgate.is_registered_hardcoded_label(k))
        self.assertEqual(unregistered, [],
                         f"未登记的写死模型标签：{unregistered}（登记表在 modelgate.HARDCODED_MODEL_LABELS）")

    def test_fixed_labels_registered(self):
        for label in ("manager", "memory", "memory_fallback",
                      "vitals_rt", "judge", "refscout", "cli_default"):
            self.assertIn(label, modelgate.HARDCODED_MODEL_LABELS)
            self.assertTrue(modelgate.is_registered_hardcoded_label(label))

    def test_unregistered_label_would_be_caught(self):
        """谓词本身要能判「表外」—— 否则上面的比对永远绿（假门）。"""
        self.assertFalse(modelgate.is_registered_hardcoded_label("totally_new_source"))
        self.assertTrue(modelgate.is_registered_hardcoded_label("tier/t2/0"))
        self.assertTrue(modelgate.is_registered_hardcoded_label("agent_probe/codex"))

    def test_known_dead_exact_semantics(self):
        self.assertTrue(modelgate.is_known_dead("agnes/agnes-2.5-flash"))
        self.assertTrue(modelgate.is_known_dead("ccr/agnes/agnes-3.0-pro"))
        self.assertTrue(modelgate.is_known_dead("minimax-m3:free"))
        self.assertTrue(modelgate.is_known_dead("qwen3.8-flash"))
        self.assertFalse(modelgate.is_known_dead("alibaba/qwen3.8-flash"),
                         "带正确前缀的在册形态不许被裸死条目后缀误杀")
        self.assertFalse(modelgate.is_known_dead("alibaba/qwen3.8-max"))
        self.assertFalse(modelgate.is_known_dead(""))
        self.assertFalse(modelgate.is_known_dead(None))


if __name__ == "__main__":
    unittest.main()
