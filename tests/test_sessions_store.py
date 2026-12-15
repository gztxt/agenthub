"""sessions_store 单测 —— 已分层（口径见 tests/tiers.py 与 tests/README.md）：
   L0 hermetic = 只依赖纯函数/tempfile，干净机器（含 CI runner）上结论必须一致；
   L1 host     = 断了本机真实仓库形态（~/.grok ~/.claude ~/.jcode ~/.qoder ~/.hermes
                 ~/.codex 与 /fs 真目录），换机显式 SKIP + 理由，绝不静默通过。
   跑法：
     bash scripts/run_tests.sh hermetic   # 只跑 L0，以零跳过为闸
     bash scripts/run_tests.sh all        # L0 + L1
     venv/bin/python -m unittest tests.test_sessions_store -v
   历史：本文件原口径是「真磁盘只读断言（无网络、无进程、无 mock）」—— 口径不变，
   只是把离不开本机的那部分显式标出来，不让它们冒充全绿。"""
import hashlib
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))   # tiers.py
import tiers                                   # noqa: E402
from src import sessions_store as ss      # noqa: E402

CWD = "/fs/1000/ftp/技术文档"


def _first_live(items):
    """取第一条「记录里的目录现在还在盘上」的历史条目，没有则 None。

    本机历史里会混进指向临时目录的会话：子代理在 /tmp 影子树上起过真 pty，
    那些 claude/grok/qoder/jcode 会话被各自 app 落进了自己的 sessions 目录，
    而影子树随后被清理掉。此时 session_cwd() 的**正确**行为是回退 fallback，
    而不是等于记录里那个已死的目录 —— 原先三个用例无条件比等于，与同文件
    test_missing_recorded_dir_falls_back 断言的回退分支直接矛盾（09-23 实测
    被一次正常清理踩爆 6 例）。
    """
    return next((i for i in items if i.get("cwd") and Path(i["cwd"]).is_dir()), None)
# 【偏差 D3】计划这一例写错了 cwd：7491a32f… 实测只存在于
# ~/.qoder/projects/-home-gztxt-agent-hub/7491a32f-….jsonl（cwd=/home/gztxt/agent-hub），
# 而 CWD 目录下 qoder 实测 0 条 *.jsonl（仅 4 个无正文骨架）⇒ known_ids("qoder", CWD) 为空，
# 与同文件的 test_qoder_empty_state_has_note 在计划里直接互斥（双校验必拒 CWD 那份）。
# 处理：按真实 cwd 断言，不放宽 resume_argv「id_re + 实盘存在」这道安全闸。
QODER_CWD = "/home/gztxt/agent-hub"


class TestMask(unittest.TestCase):
    def test_kv_secret_masked(self):
        out = ss.mask_title("入口 ?ccr_web_token=ccr-web-fixed-token-gztxt-2026 打不开")
        self.assertIn("<masked>", out)
        self.assertNotIn("ccr-web-fixed-token-gztxt-2026", out)

    def test_uuid_title_not_mangled(self):
        t = "排查 session 01a0c91d-eb84-7130-9767-479821ef336c 无响应"
        self.assertNotIn("<masked>", ss.mask_title(t))      # 含 '-' 的 UUID 刻意不糊（避免误伤）

    def test_plain_chinese_untouched(self):
        t = "agent hub 宽屏 左侧菜单 1.不要有滚动条"
        self.assertEqual(ss.mask_title(t), t)

    def test_title_length_capped(self):
        self.assertLessEqual(len(ss.mask_title("长" * 400)), 120)


class TestTable(unittest.TestCase):
    def test_agent_set(self):
        """v0.13.93：codebuddy 接入（原为 8 个，测试名 test_only_seven_agents）。
           2026-10-24：dsh 接入（终端前端是外置 TUI 插件，见判例 254）。
           2026-12-05：agy（Antigravity CLI）接入，仓库是 conversation_summaries.db。
           2026-12-15：freehand 接入（仓库在 tools/freehand/home，见 TestFreehandStore）。
           加一张卡要同时动后端这张表**与**前端 TERM_HIST_AGENTS —— 漏一边的表现是
           「菜单里有这张卡、点开却没有历史下拉」（cursor 就是这个症状，
           因为前端白名单不含它 ⇒ 根本不发历史请求）。"""
        self.assertEqual(set(ss.SESSION_STORES),
                         {"grok", "claude", "qoder", "jcode", "hermes", "codex", "opencode",
                          "cursor", "codebuddy", "dsh", "omp", "pi", "prime-agent",
                          "agy", "freehand"})

    def test_hist_agents_front_back_same_set(self):
        """hub.js 的 TERM_HIST_AGENTS 与后端 SESSION_STORES 必须同集合——
           注释里写着"同集合"却无人核对，opencode 就是漏这刀漏出来的。"""
        hub = (tiers.repo_root() / "static" / "hub.js").read_text(encoding="utf-8")
        m = re.search(r"const TERM_HIST_AGENTS = \[([^\]]*)\]", hub)
        self.assertIsNotNone(m, "hub.js 里找不到 TERM_HIST_AGENTS")
        front = {x.strip().strip("'\"") for x in m.group(1).split(",") if x.strip()}
        self.assertEqual(front, set(ss.SESSION_STORES), "前后端历史白名单漂移")

    def test_supports_negative(self):
        for a in ("shell", "qwenpaw", "ccr"):
            self.assertFalse(ss.supports(a))

    def test_every_agent_declares_history_disposition(self):
        """每个已知 agent 必须二选一：SESSION_STORES 有适配器（能列历史），或
        NO_HISTORY_STORES 有显式声明（为什么没有）。第三种状态（静默落空）就是
        prime-agent（2026-11-29）与 freehand（2026-12-15）「菜单有卡、历史空白」
        反复复发的原因：加卡时只补了签名/界面，没人提醒还有历史这一面。
        已知集合口径与 test_registry_capability_matrix 的 UI_TUI_ONLY 闸门同源：
        静态画像 ∪ CLI_ALIASES ∪ 签名表（签名表里的排除项 fast-anything 除外——
        它是【非 Agent·排除】签名，本就不出卡）。"""
        from src import profiles, agentscan
        ids = {p["id"] for p in profiles.PROFILES if p.get("kind") == "agent"}
        ids |= set(profiles.CLI_ALIASES)
        try:
            ids |= {s["id"] for s in agentscan.signatures()}
        except Exception:
            pass
        ids.discard("fast-anything")
        missing = sorted(ids - set(ss.SESSION_STORES) - set(ss.NO_HISTORY_STORES))
        self.assertFalse(missing,
                         "已知 agent 未声明历史处置（补 SESSION_STORES 适配器，或加入 "
                         "NO_HISTORY_STORES 并写原因）: %s" % missing)
        stale = sorted(set(ss.NO_HISTORY_STORES) - ids - {"fast-anything"})
        self.assertFalse(stale, "NO_HISTORY_STORES 里有已不存在的 agent（删声明）: %s" % stale)
        overlap = sorted(set(ss.SESSION_STORES) & set(ss.NO_HISTORY_STORES))
        self.assertFalse(overlap, "同时在两张表里（接入的从 NO_HISTORY_STORES 删）: %s" % overlap)

    def test_id_regexes(self):
        st = ss.SESSION_STORES
        self.assertTrue(st["jcode"]["id_re"].match("session_seedling_1790072132294_70768ccd3fd9f542"))
        self.assertFalse(st["jcode"]["id_re"].match("sheep"))            # 动物名不唯一，禁用
        self.assertTrue(st["hermes"]["id_re"].match("20260921_221812_fa76f1"))
        self.assertTrue(st["grok"]["id_re"].match("01a0c91d-eb84-7130-9767-479821ef336c"))
        self.assertFalse(st["grok"]["id_re"].match("01a0c91d-eb84-7130-9767-479821ef336c; rm -rf /"))
        # v0.13.83 cursor：**实测证伪**留在这里当回归——我一度按「32 位无连字符 hex」
        # 写形状门，真机 61 条**全被拒**（提交时报 400「session_id 形状非法」）。
        # 真值是标准带连字符 UUID，故它复用 UUID_RE（与 grok/claude/codex 同一支）。
        self.assertTrue(st["cursor"]["id_re"].match("4a0d0eb5-8712-4d5a-bf0d-83215584ce28"))
        self.assertFalse(st["cursor"]["id_re"].match("4a0d0eb587124d5abf0d83215584ce28"))   # 无连字符 ⇒ 拒
        self.assertFalse(st["cursor"]["id_re"].match("4a0d0eb5-8712-4d5a-bf0d-83215584ce28; rm -rf /"))
        # freehand：会话 id 是目录名 <YYYYMMDD>-<HHMMSS>-<6hex>（2026-12-15 实测 8/8 同形）。
        self.assertTrue(st["freehand"]["id_re"].match("20261215-171548-d9aab7"))
        self.assertFalse(st["freehand"]["id_re"].match("20261215-171548-d9aab7; rm -rf /"))
        self.assertFalse(st["freehand"]["id_re"].match("../tools/freehand/home/sessions"))
        # v0.13.93 codebuddy：73/73 全是标准带连字符 UUID。
        # 2026-11-01 改判（L1 抓到）：CLI 允许 `--session-id` 自定义，实测 `cb-par-test`
        # 这类短名会落成 <id>.jsonl，只认 UUID 就「列得出来却点不动」⇒ 形状门放宽为
        # 「首字符字母数字 + 其后字母数字._-」，路径分隔符与 shell 元字符仍拒。
        # 同时钉住 resume argv 的**首元素是绝对路径**：该 CLI 只在 WorkBuddy 包内、不在 PATH，
        # 写 "codebuddy" 会被 term.py 的 which() 判失败、会话拉不起来（profiles.py 同款理由）。
        self.assertTrue(st["codebuddy"]["id_re"].match("373e4969-47e2-4aa4-bf59-a0ad09279726"))
        self.assertTrue(st["codebuddy"]["id_re"].match("cb-par-test"))
        self.assertFalse(st["codebuddy"]["id_re"].match("../etc/passwd"))
        self.assertFalse(st["codebuddy"]["id_re"].match("cb-par-test; rm -rf /"))
        self.assertFalse(st["codebuddy"]["id_re"].match(""))
        self.assertEqual(st["codebuddy"]["resume"][1:], ["--resume", "{id}"])
        self.assertTrue(st["codebuddy"]["resume"][0].startswith("/"),
                        "codebuddy CLI 必须在 PATH 之外 ⇒ resume argv 必须写绝对路径")
        # 2026-10-24 dsh：id 是**裸 uuid**（TUI 退出提示 `--resume <uuid>`，不带 session- 前缀）。
        # 命令必须带 `--profile tui`：裸 dsh 会变成 `dsh web`（判例 252 §四.2 / 254）。
        self.assertTrue(st["dsh"]["id_re"].match("d76224bf-cad5-44ff-8a9d-4a69e563feb3"))
        self.assertFalse(st["dsh"]["id_re"].match("session-d76224bf-cad5-44ff-8a9d-4a69e563feb3"),
                         "带 session- 前缀的是仓库文件名，不是 resume id")
        self.assertEqual(st["dsh"]["resume"], ["dsh", "--profile", "tui", "--resume", "{id}"])
        # 2026-11-29 prime-agent：会话文件名就是裸 UUID（resume id 同形）。
        # 实测 `prime-agent --resume <uuid>` 在目录不符时直接报
        # "belongs to a different project" ⇒ 续聊必须用记录里的 cwd
        # （见 `_session_cwd_recorded` 的 prime 分支）。
        self.assertTrue(st["prime-agent"]["id_re"].match("01a22700-e4c0-7345-b107-cf8cfb153050"))
        self.assertFalse(st["prime-agent"]["id_re"].match(
            "01a22700-e4c0-7345-b107-cf8cfb153050; rm -rf /"))
        self.assertEqual(st["prime-agent"]["resume"],
                         ["prime-agent", "--resume", "{id}"])

    def test_compress_path_matches_codebuddy_bucket(self):
        """`_compress_path` 是 dist 里 PathUtils.compressPath 的 Python 等价：
           `/ \\ :` → `-`、去首尾 `-`、合并连续 `-`。桶名对不上 ⇒ resume 定位不到会话，
           所以这层等价必须被钉死（改错一位 = 全库条目静默不可续）。"""
        self.assertEqual(ss._compress_path("/fs/1000/ftp/技术文档"), "fs-1000-ftp-技术文档")
        self.assertEqual(ss._compress_path("/home/gztxt"), "home-gztxt")
        self.assertEqual(ss._compress_path("/tmp//a///b/"), "tmp-a-b")
        self.assertEqual(ss._compress_path("/mnt/vol2/项目 目录"), "mnt-vol2-项目 目录")
        # ⚠️ 只替换 `/ \ :` 三种分隔符，**空格不动**（实测 dist 源码的正则就是
        # /[/\\:]/g）。我一度按「非字母数字全换」写期望值，被这一例当场证伪。
        self.assertEqual(ss._compress_path("C:\\Users\\gztxt\\x"), "C-Users-gztxt-x")
        self.assertEqual(ss._compress_path(""), "")

    def test_history_filter_excludes_subagents_and_other_cwd(self):
        """历史下拉只保留「本工作目录 + 非子代理」的会话。
        2026-11-09 实测：/tmp 影子测试会话与 agent-* 子代理记录会混进 workspace 历史，
        点「续聊」会在错误 cwd 起会话。"""
        items = [
            {"id": "agent-35c86453", "cwd": "/work/a"},
            {"id": "sub-abc", "cwd": "/work/a"},
            {"id": "373e4969-47e2-4aa4-bf59-a0ad09279726", "cwd": "/tmp/shadow"},
            {"id": "01a1bf56-9b70-74f9-aa09-9ca45c4f4bec", "cwd": "/work/a"},
            {"id": "11111111-1111-1111-1111-111111111111", "cwd": "/work/b"},
        ]
        got = ss._filter_history_items(items, "/work/a")
        self.assertEqual([i["id"] for i in got],
                         ["01a1bf56-9b70-74f9-aa09-9ca45c4f4bec",
                          "11111111-1111-1111-1111-111111111111"],
                         "子代理会话与 /tmp 影子会话必须剔除；跨工程目录保留（09-22 裁定）")

    def test_codebuddy_first_user_shape(self):
        """行形状是 `type=='message' and role=='user'`（**不是** claude 的 `type=='user'`）。
           这条钉死「为什么不能复用 `_first_user_text`」：喂它 claude 形状能出标题，
           喂 codebuddy 形状恒空 —— 后者正是必须单设 role 版抽取器的理由。"""
        cb = [{"type": "message", "role": "user",
               "content": [{"type": "input_text", "text": "修一下 hub 的历史下拉"}]},
              {"type": "message", "role": "assistant",
               "content": [{"type": "output_text", "text": "好"}]}]
        self.assertEqual(ss._codebuddy_first_user(cb), "修一下 hub 的历史下拉")
        self.assertEqual(ss._first_user_text(cb), "",
                         "通用抽取器对 codebuddy 形状恒空（这正是要单设 role 版的原因）")
        # 注入块要跳过，不能拿 system-reminder / 命令回显当标题
        self.assertEqual(ss._codebuddy_first_user(
            [{"type": "message", "role": "user",
              "content": [{"type": "input_text", "text": "<system-reminder>噪音</system-reminder>"}]},
             {"type": "message", "role": "user",
              "content": [{"type": "input_text", "text": "<user_query>真问题</user_query>"}]}]),
            "真问题")


class TestDshStore(unittest.TestCase):
    """DSH 历史（2026-10-24，判例 254）：投影缓存格式 / 空会话过滤 / 裸 uuid / resume 模板。

    全部 hermetic：把 ss.DSH_SESSIONS 指到临时目录，不碰本机 ~/.dsh。
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._orig = ss.DSH_SESSIONS
        ss.DSH_SESSIONS = self.root
        ss._CACHE.clear()

    def tearDown(self):
        ss.DSH_SESSIONS = self._orig
        ss._CACHE.clear()
        self._tmp.cleanup()

    def _write(self, sid, *, title=None, first=None, cwd="/fs/1000/ftp/技术文档", age=0.0):
        import json as _json
        import os
        import time as _time
        rows = {"title": {"val": title}}
        if first is not None:
            rows["titleInput"] = {"val": {"first": {"text": first}}}
        doc = {"version": 7, "record": {"identity": {"createdAt": 1, "cwd": cwd}, "rows": rows}}
        p = self.root / f"session-{sid}.json"
        p.write_text(_json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        if age:
            t = _time.time() - age
            os.utime(p, (t, t))
        return p

    def test_items_bare_uuid_title_and_cwd(self):
        a = "11111111-1111-1111-1111-111111111111"
        b = "22222222-2222-2222-2222-222222222222"
        self._write(a, title="正式标题", cwd="/fs/1000/ftp/技术文档")
        self._write(b, title=None, first="第一条用户输入", cwd="/fs/1000/ftp/技术文档/dsh-src")
        d = ss.list_history("dsh", "/fallback", 8)
        self.assertEqual([i["id"] for i in d["items"]], [b, a], "裸 uuid + 按缓存 mtime 倒序")
        self.assertEqual(d["items"][0]["title"], "第一条用户输入", "无 title 时退首条用户输入")
        self.assertEqual(d["items"][0]["cwd"], "/fs/1000/ftp/技术文档/dsh-src")

    def test_empty_session_is_skipped(self):
        a = "11111111-1111-1111-1111-111111111111"
        self._write(a, title=None, first=None)      # 只起界面没提问
        d = ss.list_history("dsh", "/fallback", 8)
        self.assertEqual(d["items"], [])
        self.assertEqual(d["note"], "")

    def test_limit_and_resume_argv(self):
        sid = "33333333-3333-3333-3333-333333333333"
        for n in range(3):
            self._write(f"4444444{n}-4444-4444-4444-444444444444", title=f"会话{n}", age=10 - n)
        self._write(sid, title="要续的那条", age=1)
        d = ss.list_history("dsh", "/fallback", 2)
        self.assertEqual(len(d["items"]), 2)
        argv = ss.resume_argv("dsh", sid, "/fallback")
        self.assertEqual(argv, ["dsh", "--profile", "tui", "--resume", sid])
        self.assertEqual(ss.title_for("dsh", sid), "要续的那条")

    def test_unknown_id_rejected(self):
        with self.assertRaises(ValueError):
            ss.resume_argv("dsh", "session-33333333-3333-3333-3333-333333333333", "/fallback")


class TestOmpPiStore(unittest.TestCase):
    """omp / pi 历史三处口径（2026-10-30 修，用户报障「omp 16 条里 12 条未命名会话」）。

    三条判据都是在真机上量过才立的（见 _t_omp/_t_pi docstring）：
      ① 标题：omp 开机写 `{"type":"title","title":""}`，真标题后补；空串必须回落首句提问
      ② cwd：session 行自带 cwd，不能拿请求参数的画像目录顶替
      ③ ts：取文件 mtime（最后活动），不是 session 行的开始时刻 —— 否则与 mtime 排序矛盾
    全部 hermetic：把 OMP_SESSIONS / PI_SESSIONS 指到临时目录。
    """

    SID = "01a185ad-6ab8-7000-9e2a-be60715e65c0"

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._orig = (ss.OMP_SESSIONS, ss.PI_SESSIONS)
        ss.OMP_SESSIONS = self.root / "omp"
        ss.PI_SESSIONS = self.root / "pi"
        ss.OMP_SESSIONS.mkdir()
        ss.PI_SESSIONS.mkdir()
        ss._CACHE.clear()

    def tearDown(self):
        ss.OMP_SESSIONS, ss.PI_SESSIONS = self._orig
        ss._CACHE.clear()
        self._tmp.cleanup()

    def _write(self, kind, *, title, first, cwd, started_ago=86400.0, age=0.0):
        """按实测格式落一份 jsonl：title 行 → session 行（带 cwd）→ 一条 user 消息。"""
        import json as _json
        import os
        import time as _time
        rows = [{"type": "title", "v": 1, "title": title,
                 "updatedAt": "2026-10-29T03:21:37.208Z", "pad": ""},
                {"type": "session", "version": 3, "id": self.SID,
                 "timestamp": _time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                                             _time.gmtime(_time.time() - started_ago)),
                 "cwd": cwd},
                {"type": "message", "id": "m1", "parentId": None,
                 "message": {"role": "user",
                             "content": [{"type": "text", "text": first}]}}]
        bucket = (self.root / kind) / "--bucket--"
        bucket.mkdir(exist_ok=True)
        p = bucket / ("2026-10-29T03-21-37-208Z_" + self.SID + ".jsonl")
        p.write_text("\n".join(_json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                     encoding="utf-8")
        if age:
            t = _time.time() - age
            os.utime(p, (t, t))
        return p

    def _assert_common(self, agent):
        import time as _time
        d = ss.list_history(agent, "/fallback/画像目录", 8)
        it = d["items"][0]
        self.assertEqual(it["title"], "首句就在这里", "空 title 必须回落到首句用户提问")
        self.assertEqual(it["cwd"], "/fs/1000/ftp/技术文档/agenthub",
                         "cwd 必须取 session 行自带的那个，不是请求参数的画像目录")
        self.assertLess(abs(it["ts"] - int(_time.time())), 120,
                        "ts 必须是文件 mtime（最后活动），不能是 session 开始时刻")

    def test_omp_title_falls_back_and_cwd_ts_are_truthful(self):
        self._write("omp", title="", first="首句就在这里",
                    cwd="/fs/1000/ftp/技术文档/agenthub")
        self._assert_common("omp")

    def test_pi_title_falls_back_and_cwd_ts_are_truthful(self):
        self._write("pi", title="", first="首句就在这里",
                    cwd="/fs/1000/ftp/技术文档/agenthub")
        self._assert_common("pi")

    def test_pi_resume_argv_uses_session_flag(self):
        """pi 的续接选项是 `--session <id>`；无参的 `--resume` 只会弹选择器。

        2026-12-02 实测（hub 终端 80×24）：`pi --resume <uuid>` 忽略 uuid、打开
        Resume Session 选择器并在 6~8s 内全量重绘 700+ 屏（列表停在 Loading），
        hub 里表现就是「pi 起不来」；`pi --session <uuid>` 9 行内直接进会话。
        """
        self._write("pi", title="", first="首句就在这里",
                    cwd="/fs/1000/ftp/技术文档/agenthub")
        self.assertEqual(ss.resume_argv("pi", self.SID, "/fallback"),
                         ["pi", "--session", self.SID])

    def test_omp_real_title_wins(self):
        self._write("omp", title="它自己起的标题", first="首句就在这里",
                    cwd="/fs/1000/ftp/技术文档/agenthub")
        d = ss.list_history("omp", "/fallback", 8)
        self.assertEqual(d["items"][0]["title"], "它自己起的标题",
                         "omp 有真标题时不许被首句覆盖")


class TestPrimeStore(unittest.TestCase):
    """prime-agent 平铺仓库（L0 hermetic）：``<uuid>.jsonl``，无 cwd 桶、无时间戳前缀。

    2026-11-29 用户报障「agents 没有正确加载 prime 的历史会话记录」。
    根因不是读盘失败，而是**压根没有这一家**：后端 `SESSION_STORES` 无 prime-agent
    ⇒ `/api/term/history/prime-agent` 返回 400「无历史会话仓库」；前端
    `TERM_HIST_AGENTS` 也不含它 ⇒ 点 agent 行根本不发历史请求。
    本类钉住接入后的三处口径（标题 / cwd / mtime）与子代理排除。
    """

    SID = "01a22700-e4c0-7345-b107-cf8cfb153050"
    #: 记录里写一个非临时目录：`_filter_history_items` 会按 `_is_temp_path` 丢掉临时目录
    #: 条目（除非与请求 cwd 同一工作区）——用临时目录当记录值会让本类测到过滤而不是适配器。
    REC_PROJ = "/fs/1000/ftp/技术文档/agenthub"

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "sessions"
        self.root.mkdir(parents=True)
        self._orig = ss.PRIME_SESSIONS
        ss.PRIME_SESSIONS = self.root
        ss._CACHE.clear()

    def tearDown(self):
        ss.PRIME_SESSIONS = self._orig
        ss._CACHE.clear()
        self._tmp.cleanup()

    def _write(self, sid=None, *, first="首句就在这里", cwd=None, depth=0,
               title="", age=0.0):
        """按实测格式落一份平铺 jsonl：session 行（cwd/rlmDepth）→ 一条 user 消息。"""
        import json as _json
        import os
        import time as _time
        sid = sid or self.SID
        rows = [{"type": "session", "version": 3, "id": sid,
                 "timestamp": "2026-11-29T10:59:23.283Z",
                 "cwd": cwd or self.REC_PROJ, "rlmDepth": depth},
                {"type": "message", "id": "m1", "parentId": None,
                 "message": {"role": "user",
                             "content": [{"type": "text", "text": first}]}}]
        if title:
            rows.insert(0, {"type": "title", "title": title})
        p = self.root / f"{sid}.jsonl"
        p.write_text("\n".join(_json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                     encoding="utf-8")
        if age:
            t = _time.time() - age
            os.utime(p, (t, t))
        return p

    def test_flat_uuid_file_title_cwd_ts(self):
        import time as _time
        self._write()
        d = ss.list_history("prime-agent", "/fallback/画像目录", 8)
        self.assertEqual(d["note"], "")
        it = d["items"][0]
        self.assertEqual(it["id"], self.SID)
        self.assertEqual(it["title"], "首句就在这里", "prime 不写 title 行 ⇒ 回落首句提问")
        self.assertEqual(it["cwd"], self.REC_PROJ,
                         "cwd 必须取 session 行自带的那个，不是请求参数的画像目录")
        self.assertLess(abs(it["ts"] - int(_time.time())), 120,
                        "ts 必须是文件 mtime（最后活动），不能是 session 开始时刻")

    def test_title_line_wins(self):
        self._write(title="它自己起的标题")
        self.assertEqual(ss.list_history("prime-agent", "/fallback", 8)["items"][0]["title"],
                         "它自己起的标题")

    def test_subagent_session_excluded(self):
        self._write(sid="01a22700-0000-7000-8000-000000000001", depth=1)
        d = ss.list_history("prime-agent", "/fallback", 8)
        self.assertEqual(d["items"], [], "rlmDepth>0 的子代理会话不是用户的交互会话")
        self.assertIn("暂无", d["note"])

    def test_non_uuid_filename_ignored(self):
        (self.root / "notes.jsonl").write_text("{}\n", encoding="utf-8")
        self.assertEqual(ss.list_history("prime-agent", "/fallback", 8)["items"], [])

    def test_resume_argv_and_recorded_cwd(self):
        self._write(cwd=str(self.root))
        self.assertEqual(ss.resume_argv("prime-agent", self.SID, "/fallback"),
                         ["prime-agent", "--resume", self.SID])
        self.assertEqual(ss.session_cwd("prime-agent", self.SID, "/fallback"), str(self.root))
        self.assertTrue(ss._exists_on_disk("prime-agent", self.SID))
        self.assertFalse(ss._exists_on_disk(
            "prime-agent", "01a22700-0000-7000-8000-000000000002"))


class TestResumeArgv(unittest.TestCase):
    @tiers.host_only          # 需要盘上真 id 才能断言（L1）
    def test_good_ids(self):
        self.assertEqual(ss.resume_argv("grok", "01a0c91d-eb84-7130-9767-479821ef336c", CWD),
                         ["grok", "--resume", "01a0c91d-eb84-7130-9767-479821ef336c"])
        self.assertEqual(ss.resume_argv("qoder", "7491a32f-ccfb-4602-bd84-22c521fd45ee", QODER_CWD),
                         ["qodercli", "-w", QODER_CWD, "-r", "7491a32f-ccfb-4602-bd84-22c521fd45ee"])
        # v0.13.82：codex 必须带 --no-alt-screen（否则续聊进来的 TUI 进备用屏，
        # 而 xterm.js 的备用屏没有 scrollback ⇒ 它的窗口永远没法上翻看历史）。
        # --no-alt-screen 是顶层选项，放子命令之前；实测两种位置都被 codex 接受。
        self.assertEqual(ss.resume_argv("codex", "01a0bffd-7df4-7692-953d-210230d73610", CWD),
                         ["codex", "--no-alt-screen", "resume", "01a0bffd-7df4-7692-953d-210230d73610"])

    def test_injection_rejected(self):
        for bad in ["x; rm -rf /", "--resume=evil", "$(id)", "../etc/passwd", "a" * 300, ""]:
            with self.assertRaises(ValueError):
                ss.resume_argv("grok", bad, CWD)

    def test_unsupported_agent(self):
        with self.assertRaises(ValueError):
            ss.resume_argv("cloudcli", "01a0c91d-eb84-7130-9767-479821ef336c", CWD)


class TestCursorTitleSource(unittest.TestCase):
    """v0.13.96：cursor 标题取哪一源（L0 hermetic —— 只用 tempfile + mock，不读真盘）。

    事故（2026-10-08 实测）：`_t_cursor` 与 `_title_of_session` 都写「meta.title 优先」，
    而本机 99 条 meta 里 5 条有 title、**无一例外全是 Cursor 服务端生成的英文**
    （`Cursor Startup Garbled Characters` / `Top Image Bar Sticky Issue` / `Initial Greeting` …），
    对应会话的用户原话却是中文（`cursor启动会带入乱码字符`）⇒ 侧栏历史里那几条**整排显示英文**。
    meta.title 来自服务端会话列表、离线读不到也不可控，不能当主口径（D2：问题原文优先）。

    放在 L0 而不是 TestRealStores：判据是「同一个函数在两种源下各给什么」，
    与本机仓库形态无关 —— 放进 L1 会让干净机器上这条闸门静默跳过，等于没闸门。"""

    def test_cursor_title_prefers_user_text_over_english_meta_title(self):
        import tempfile
        from unittest import mock

        sid = "11111111-2222-4333-8444-555555555555"
        with tempfile.TemporaryDirectory() as td:
            # 转录：首句用户提问（中文）。行形状 = cursor 实测的 role 键 + message.content
            tr = Path(td) / "tr" / f"{sid}.jsonl"
            tr.parent.mkdir(parents=True)
            tr.write_text(json.dumps({"role": "user", "message": {"content": [
                {"type": "text", "text": "<user_query>\ncursor启动会带入乱码字符\n</user_query>"}]}},
                ensure_ascii=False) + "\n", encoding="utf-8")
            transcripts = {sid: tr}
            en_meta = {"title": "Cursor Startup Garbled Characters"}      # 服务端英文标题

            # 正对照：两条源都在 ⇒ 取中文原文（**修复前正是这条会红**）
            self.assertEqual(ss._cursor_title(sid, en_meta, transcripts), "cursor启动会带入乱码字符",
                             "有中文原文时必须用原文，不得被服务端英文标题盖掉（D2）")
            # 负对照：转录缺失 ⇒ 回落 meta.title（否则标题开天窗）
            self.assertEqual(ss._cursor_title(sid, en_meta, {}), "Cursor Startup Garbled Characters",
                             "转录不在时必须回落 meta.title")
            # 负对照：两源皆空 ⇒ 空串（「未命名会话」由调用方兜底，此处不编造）
            self.assertEqual(ss._cursor_title(sid, {"title": ""}, {}), "")
            # 本例管的是「优先哪一源」，不是「把英文翻成中文」：英文原文照原样透传
            tr.write_text(json.dumps({"role": "user", "message": {"content": [
                {"type": "text", "text": "hello in english"}]}}, ensure_ascii=False) + "\n",
                encoding="utf-8")
            self.assertEqual(ss._cursor_title(sid, en_meta, transcripts), "hello in english")

    def test_cursor_title_falls_back_when_transcripts_absent(self):
        """不传 transcripts 字典时走按 sid 通配那条路；仓库根不存在时不得抛异常。"""
        from unittest import mock
        with mock.patch.object(ss, "CURSOR_PROJECTS", Path("/nonexistent-cursor-projects")):
            self.assertEqual(
                ss._cursor_title("11111111-2222-4333-8444-555555555555",
                                 {"title": "Server Side Title"}),
                "Server Side Title")


@tiers.host_only              # 断言本机六家仓库的真实形态 ⇒ 换机不可判定（L1）
class TestRealStores(unittest.TestCase):
    """把 spec §2 取证矩阵的数字当断言：磁盘形态变了就 FAIL，这正是我们要的信号。"""

    def test_grok_history_has_cn_title(self):
        d = ss.list_history("grok", CWD, 3)
        self.assertTrue(d["items"], "grok 在 技术文档 实测 88 条，不应为空")
        it = d["items"][0]
        self.assertLessEqual(len(d["items"]), 3)
        self.assertTrue(re.search(r"[\u4e00-\u9fff]", it["title"]), f"标题应含中文：{it}")
        self.assertNotRegex(it["title"], r"\A[0-9a-f]{4}", "标题不得是字母编号")
        self.assertIsInstance(it["ts"], int)
        self.assertTrue(it["id"])

    def test_claude_jcode_hermes_nonempty(self):
        for agent, cwd in (("claude", CWD), ("jcode", CWD), ("hermes", "/home/gztxt")):
            with self.subTest(agent=agent):
                self.assertTrue(ss.list_history(agent, cwd, 3)["items"])

    def test_sorted_desc_and_capped(self):
        items = ss.list_history("grok", CWD, 3)["items"]
        ts = [i["ts"] for i in items]
        self.assertEqual(ts, sorted(ts, reverse=True))

    def test_codex_excludes_exec_noise(self):
        """v0.13.61：`codex exec` 探针不得进历史（D5 的原意），但**不能用 source 白名单实现**。

        09-30 事故：老实现 `where source='cli'`，而 09-29 起用户实际在 IDE 扩展里开会话，
        source 记的是 `vscode` ⇒ 最新会话被整体过滤，侧栏历史停在 09-28。
        故判据锁成「排除噪音」而非「只认 cli」。"""
        import sqlite3
        db = Path.home() / ".codex" / "state_5.sqlite"
        if not db.exists():
            self.skipTest("无 ~/.codex/state_5.sqlite（非本机形态）")
        # ⚠ 判别力说明：exec 探针的 title/first_user_message **就是真实用户提问**
        # （本仓探针统一发「只回复一个字：好」，09-30 实测 74 条同款）。
        # ⇒ 内容层无法区分探针与人开的会话，唯一可靠判据是 threads.source。
        #    所以这里直接对账「结果集里一条 exec 都没有」，而不是猜标题长相。
        d = ss.list_history("codex", CWD, 20)
        self.assertLessEqual(len(d["items"]), 20)
        if not d["items"]:
            self.assertTrue(d["note"])   # 0 条必须给 note，不许静默空白
            return
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
            noise = {r[0] for r in c.execute(
                "select id from threads where archived=0 and ("
                "source like 'exec%' or source like '{\"subagent\"%')")}
        leaked = [i["id"] for i in d["items"] if i["id"] in noise]
        self.assertEqual(leaked, [], f"exec 探针/子代理线程混进历史：{leaked}")
        for it in d["items"]:
            self.assertRegex(it["id"], r"\A[0-9a-fA-F-]{36}\Z", "非 UUID 会话不得进历史")

    def test_codex_shows_recent_sessions_not_only_cli(self):
        """回归锁：历史必须能取到**最近的**真实会话，不能停在某个旧日期。

        取本机 threads 库里 updated_at 最大的非 exec 线程（跳过子代理），
        断言它出现在 list_history 结果里 —— 白名单实现下此例会红。"""
        import sqlite3
        db = Path.home() / ".codex" / "state_5.sqlite"
        if not db.exists():
            self.skipTest("无 ~/.codex/state_5.sqlite（非本机形态）")
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
            c.row_factory = sqlite3.Row
            row = c.execute(
                "select id, cwd from threads where archived=0 "
                "and source not like 'exec%' and source not like '{\"subagent\"%' "
                "order by updated_at desc limit 1").fetchone()
        if not row:
            self.skipTest("本机无真实 codex 会话")
        d = ss.list_history("codex", row["cwd"] or CWD, 20)
        self.assertIn(row["id"], [i["id"] for i in d["items"]],
                      "最新真实会话必须出现在历史里（白名单 source 会漏）")

    def test_listed_codex_session_is_resumable(self):
        """v0.13.62 不变量：**列表能列出来的历史，必须点得进去**（同源闸门）。

        09-30 事故：v0.13.61 只把 _t_codex 的 source 白名单换成排除集，列表侧放行了
        IDE 扩展（source='vscode'）开的会话，但 _exists_on_disk 仍写死 `source='cli'`
        ⇒ 点「续聊」必 404 `session_id 不在实盘清单内`。列表与校验各写一套过滤口径，
        就是这个半边修复的由来。故本例拿列表自己的结果去问 resume_argv。"""
        d = ss.list_history("codex", CWD, 20)
        if not d["items"]:
            self.skipTest("本机无真实 codex 会话")
        for it in d["items"][:5]:
            with self.subTest(sid=it["id"]):
                argv = ss.resume_argv("codex", it["id"], it["cwd"] or CWD)
                # v0.13.82：期望值跟着 SESSION_STORES 的模板走（现含 --no-alt-screen），
                # 但**仍是逐字显式断言**——这条闸门护的是「真正会被 exec 的那串 argv」，
                # 不是「argv 等于模板」（后者是同义反复，等于没闸门）。
                self.assertEqual(argv, ["codex", "--no-alt-screen", "resume", it["id"]])

    def test_codex_noise_source_still_rejected(self):
        """反向闸：排除集不能被顺手放宽成「什么都收」—— exec 探针/子代理仍须 404。"""
        import sqlite3
        db = Path.home() / ".codex" / "state_5.sqlite"
        if not db.exists():
            self.skipTest("无 ~/.codex/state_5.sqlite（非本机形态）")
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
            row = c.execute("select id from threads where archived=0 and ("
                            "source like 'exec%' or source like '{\"subagent\"%') limit 1").fetchone()
        if not row:
            self.skipTest("本机无 exec 探针/子代理线程")
        with self.assertRaises(ValueError):
            ss.resume_argv("codex", row[0], CWD)

    def test_hermes_note_declares_scope(self):
        d = ss.list_history("hermes", "/home/gztxt", 3)
        self.assertTrue(d["note"], "hermes 不按 cwd 过滤，note 必须写明口径")

    def test_opencode_history_from_sqlite(self):
        d = ss.list_history("opencode", CWD, 3)
        self.assertTrue(d["items"], "opencode 实测有可续会话（1.18.32 opencode.db），不应为空")
        it = d["items"][0]
        self.assertRegex(it["id"], r"\Ases_")
        self.assertNotRegex(it["title"], r"\ANew session - ", "零消息占位会话不该进历史")
        argv = ss.resume_argv("opencode", it["id"], CWD)
        self.assertEqual(argv, ["opencode", "--session", it["id"]])
        self.assertTrue(ss.title_for("opencode", it["id"]), "title_for 必须能按 id 直查")

    def test_items_carry_their_own_cwd(self):
        """跳目录之后，条目若不带自己的 cwd，前端就无从标出「这条来自哪个工程」"""
        seen_other = False
        for a in ("grok", "claude", "jcode", "qoder", "hermes", "codex", "cursor"):
            for i in ss.list_history(a, CWD, 5)["items"]:
                with self.subTest(agent=a, sid=i["id"][:10]):
                    self.assertIsInstance(i["cwd"], str)
                if i["cwd"] and i["cwd"] != CWD:
                    seen_other = True
        self.assertTrue(seen_other, "跨目录必须真命中别的目录的条目，否则本次裁定没落地")

    @tiers.host_only
    def test_cursor_history_and_resume(self):
        """v0.13.83 cursor 全链：列表 → 标题 → 续聊 argv → 存在性校验。
           cursor 的会话分散在两处（chats 主表 + projects 转录供标题），
           且行形状用 role 键而非各家的 type 键 —— 这条用例把「两处都对上」钉死。"""
        items = ss.list_history("cursor", CWD, 5)["items"]
        if not items:
            self.skipTest("本机 cursor 无历史")
        it = items[0]
        self.assertRegex(it["id"], r"\A[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z",
                         "cursor 会话 id 实测是标准带连字符 UUID（无连字符那条路已被证伪）")
        self.assertGreater(it["ts"], 0, "updatedAtMs 是毫秒，转秒后不该为 0")
        self.assertNotEqual(it["title"], "未命名会话", "标题应由转录首句用户提问抽出")
        self.assertNotEqual(it["title"], it["id"][:8], "标题不许退化成 sid 前缀（D2）")
        self.assertTrue(ss.title_for("cursor", it["id"]), "title_for 必须能按 id 直查")
        self.assertEqual(ss.resume_argv("cursor", it["id"], CWD),
                         ["cursor-agent", "--resume", it["id"]])

    @tiers.host_only
    def test_cursor_listed_implies_resumable(self):
        """**列得出来就必须点得动**（v0.13.62 codex 那条教训的同构）。

        cursor 的 `--resume <chatId>` 是按 **md5(当前 cwd)** 定位会话的；记录的 cwd 已删
        （本机 4 条 /tmp/cursorfwd）或与画像目录不同桶时，cursor **不报错**，而是静默开一条
        新会话 —— 用户点了历史条目却落进别的会话，比"没有历史下拉"更糟。
        故 _t_cursor 与 _exists_on_disk 必须用**同一套**判据（hasConversation + 桶名一致）。

        这条闸门的价值：它把「列表」与「续聊白名单」的**一致性**变成可断言的量，
        而不是两处各写一遍、各自漂移（本仓反复吃亏的正是这种半边修复）。"""
        items = ss.list_history("cursor", CWD, 20)["items"]
        if not items:
            self.skipTest("本机 cursor 无历史")
        for i in items:
            with self.subTest(sid=i["id"][:8]):
                self.assertTrue(ss._exists_on_disk("cursor", i["id"], CWD),
                                "列出来了却过不了续聊白名单 ⇒ 点了会静默开新会话")
                # argv 真拼得出来（形状门 + 实盘门都过）
                argv = ss.resume_argv("cursor", i["id"], CWD)
                self.assertEqual(argv[:2], ["cursor-agent", "--resume"])

    @tiers.host_only
    def test_cursor_session_cwd_matches_bucket(self):
        """resume 时要落到「能解析到该会话桶」的目录：session_cwd 的值必须与桶名自洽。
           记录目录还在 ⇒ 用它；已删/为空 ⇒ 退回画像目录（只有桶名恰好相符时才允许列出）。"""
        items = ss.list_history("cursor", CWD, 5)["items"]
        if not items:
            self.skipTest("本机 cursor 无历史")
        for i in items:
            with self.subTest(sid=i["id"][:8]):
                got = ss.session_cwd("cursor", i["id"], CWD)
                self.assertTrue(Path(got).is_dir(), f"续聊目录必须是真实存在的目录：{got!r}")
                bucket = next(iter(ss.CURSOR_CHATS.glob(f"*/{i['id']}/meta.json"))).parent.parent.name
                self.assertEqual(hashlib.md5(got.encode()).hexdigest(), bucket,
                                 "session_cwd 与 cursor 的桶名不自洽 ⇒ --resume 找不到该会话")

    def test_codebuddy_history_and_resume(self):
        """v0.13.93 codebuddy 全链：列表 → 标题 → 续聊 argv → 存在性校验。
           它的行形状用 `role` 键（不是各家的 `type=='user'`），桶名是 compressPath(realpath(cwd))
           而不是 slug —— 两处都与 claude 不同，故不能靠 claude 的用例间接覆盖。"""
        items = ss.list_history("codebuddy", CWD, 5)["items"]
        if not items:
            self.skipTest("本机 codebuddy 无历史")
        it = items[0]
        self.assertRegex(it["id"], r"\A[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
        self.assertGreater(it["ts"], 0)
        self.assertNotEqual(it["title"], "未命名会话", "标题应由首句用户提问抽出")
        self.assertNotEqual(it["title"], it["id"][:8], "标题不许退化成 sid 前缀（D2）")
        self.assertTrue(ss.title_for("codebuddy", it["id"]), "title_for 必须能按 id 直查")
        argv = ss.resume_argv("codebuddy", it["id"], CWD)
        self.assertEqual(argv[1:], ["--resume", it["id"]])
        self.assertTrue(Path(argv[0]).is_file(), f"resume argv[0] 必须是真实存在的 CLI：{argv[0]!r}")

    @tiers.host_only
    def test_codebuddy_listed_implies_resumable(self):
        """**列得出来就必须点得动**（v0.13.62 codex / v0.13.83 cursor 两次教训的第三次同构）。

        codebuddy 的 resume 是**按起 pty 的工作目录定位会话**的：dist 里
        `findExistingSession()` 调 `sessionManager.get(id)` 不传第二参数 ⇒
        `getPreferredProjectDir(undefined)` 落空 ⇒ 只剩 `getSessionFilePath()` = 当前 cwd 那个桶。
        桶名对不上时它抛 `SessionNotFoundError`（"No conversation found with session ID"），
        比 cursor 的静默开新会话好一点，但一样是「点了就是坏体验」。

        这条把「列表」与「续聊白名单」的一致性变成可断言的量——两处各写一遍必然漂移。"""
        items = ss.list_history("codebuddy", CWD, 20)["items"]
        if not items:
            self.skipTest("本机 codebuddy 无历史")
        for i in items:
            with self.subTest(sid=i["id"][:8]):
                self.assertTrue(ss._exists_on_disk("codebuddy", i["id"], CWD),
                                "列出来了却过不了续聊白名单 ⇒ 点了必然 resume 不到")
                ss.resume_argv("codebuddy", i["id"], CWD)      # 形状门 + 实盘门都过

    @tiers.host_only
    def test_codebuddy_session_cwd_matches_bucket(self):
        """resume 要落到「能解析到该会话桶」的目录：session_cwd 的值与桶名必须自洽。
           记录目录还在 ⇒ 用它；已删/为空 ⇒ 退回画像目录（此时只有桶名恰好相符才允许列出）。"""
        items = ss.list_history("codebuddy", CWD, 20)["items"]
        if not items:
            self.skipTest("本机 codebuddy 无历史")
        for i in items:
            with self.subTest(sid=i["id"][:8]):
                got = ss.session_cwd("codebuddy", i["id"], CWD)
                self.assertTrue(Path(got).is_dir(), f"续聊目录必须真实存在：{got!r}")
                f = ss._store_path("codebuddy", i["id"])
                self.assertIsNotNone(f)
                self.assertEqual(ss._cb_bucket_of(got), f.parent.name,
                                 "session_cwd 与 codebuddy 的桶名不自洽 ⇒ --resume 找不到该会话")

    @tiers.host_only
    def test_codebuddy_empty_files_not_listed(self):
        """零字节 jsonl（建会话时 writeFile("") 占位、没发言就退出）不得进列表：
           resume 它得到的是一条**空会话**，与 opencode exists(message) / cursor
           hasConversation 同口径。实测本机 73 个 jsonl 里 11 个是空的。"""
        empties = [p for p in ss.CODEBUDDY_PROJECTS.glob("*/*.jsonl") if p.stat().st_size == 0]
        if not empties:
            self.skipTest("本机暂无零字节 codebuddy 会话文件")
        listed = {i["id"] for i in ss.list_history("codebuddy", CWD, 20)["items"]}
        for p in empties:
            self.assertNotIn(p.stem, listed, f"零字节会话不该被列出：{p.name}")
            self.assertFalse(ss._exists_on_disk("codebuddy", p.stem, CWD))

    def test_missing_dir_degrades_not_raises(self):
        # 跳目录口径（用户 09-22 裁定）之后，"画像目录不存在"不再等于"无历史"：
        # 全局最近条目照给，传入的 cwd 只用于画像目录标注。此例断言的是「不许抛」。
        d = ss.list_history("grok", "/no/such/dir", 3)
        self.assertIsInstance(d["items"], list)
        for i in d["items"]:
            self.assertEqual({"agent", "id", "title", "ts", "cwd"} - set(i), set(), "条目字段不齐")

    def test_unknown_agent_degrades(self):
        self.assertEqual(ss.list_history("shell", CWD, 3)["items"], [])

    def test_sqlite_readonly_mtime_unchanged(self):
        for agent, p in (("hermes", Path.home() / ".hermes/state.db"),
                         ("codex", Path.home() / ".codex/state_5.sqlite"),
                         ("opencode", Path.home() / ".local/share/opencode/opencode.db")):
            if not p.exists():
                self.skipTest(f"{p} 不存在")
            before = p.stat().st_mtime_ns
            ss.list_history(agent, CWD, 3)
            self.assertEqual(before, p.stat().st_mtime_ns)

    def test_known_ids_covers_history(self):
        ids = ss.known_ids("grok", CWD)
        for it in ss.list_history("grok", CWD, 3)["items"]:
            self.assertIn(it["id"], ids)

    def test_cache_returns_same_object(self):
        self.assertIs(ss.list_history("grok", CWD, 3), ss.list_history("grok", CWD, 3))


class TestLiveTitles(unittest.TestCase):
    def test_shape(self):
        for agent in ("grok", "claude", "hermes", "jcode", "codex", "qoder", "pi"):
            with self.subTest(agent=agent):
                m = ss.live_titles(agent)
                self.assertIsInstance(m, dict)
                for k, v in m.items():
                    self.assertIsInstance(k, int)
                    self.assertIsInstance(v, str)


@tiers.host_only              # 三个用例里两个要真盘样本 ⇒ 整类标 L1，宁可少跑不谎报
class TestTitleFor(unittest.TestCase):
    """续聊会话的顶栏标题兜底：live_titles() 靠 pid 反查，实测 jcode 只在退出时写 last_pid、
       codex/qoder 压根没有 pid→会话 映射 ⇒ 只靠它会回退成 sid 前缀（正是本次要消除的东西）。"""

    def test_all_six_resolve_by_id(self):
        for agent, cwd in (("grok", CWD), ("claude", CWD), ("jcode", CWD),
                           ("hermes", str(Path.home())), ("codex", CWD), ("qoder", QODER_CWD),
                           ("cursor", CWD), ("codebuddy", CWD)):
            with self.subTest(agent=agent):
                # 只取**有内容**的一条：2026-10-24 22:36 grok 的 build-plan 探针在本机
                # 留下一条骨架会话（num_messages=0 / session_summary=""），它合法地没有
                # 标题（title_for 返 ""是正确行为），旧的 items[0] 写法把它当解析失败
                # ⇒ 闸门 ⑥ 在 10-25 被这条数据卡住。判据用**独立于被测代码**的 msgs
                # 字段筛，不拿「title 是否为空」筛（那会把真解析坏静默跳过，同 _first_live 的教训）。
                # 注意只有 grok 侧会给出 msgs（其余 agent 为 None）⇒ 只排 ==0，不排 None。
                it = next((x for x in ss.list_history(agent, cwd, 20)["items"]
                           if x.get("msgs") != 0), None)
                if it is None:
                    self.skipTest(f"{agent} 该目录无有内容的历史")
                t = ss.title_for(agent, it["id"], cwd)
                self.assertTrue(t, f"{agent} title_for 返回空")
                self.assertTrue(re.search(r"[\u4e00-\u9fffA-Za-z]", t), f"{agent} 标题无实义：{t!r}")
                self.assertNotEqual(t, it["id"][:8], "标题退化成 sid 前缀")

    def test_bad_shape_id_rejected(self):
        for bad in ("../../etc/passwd", "a;rm -rf", "", "x" * 300):
            with self.subTest(bad=bad):
                self.assertEqual(ss.title_for("grok", bad), "")

    def test_unknown_agent_returns_empty(self):
        self.assertEqual(ss.title_for("pi", "01a0c914-8f95-78e2-8b0f-123456789abc"), "")


@tiers.host_only              # 依赖本机 jcode 平铺目录的真实条数（L1）
class TestJcodeWindow(unittest.TestCase):
    """09-22 实测缺陷回归：jcode 仓库是平铺目录、混着所有 cwd。早期实现只扫「最新 20 个
       文件」再按 cwd 过滤 —— 当日 10 条探针（cwd=/tmp、/home/gztxt/agent-hub）把窗口占满，
       技术文档目录下实有 89 条却只剩 1 条可见，前端看着像漏读。"""

    def test_limit_is_actually_filled(self):
        """产品默认 5 条（HIST_LIMIT）：不得再出现"只要 5 条却给 1 条"的静默缺量"""
        total = len(ss.list_history("jcode", CWD, 200)["items"])
        if total < 8:
            # 本机 jcode 在该 cwd 下只有几条时，limit=8 数学上填不满 ——
            # 那是数据不足，不是窗口缺陷。假红过一次（2026-11-24 实测 7 条）。
            self.skipTest(f"jcode 在 {CWD} 下只有 {total} 条，验不了 limit=8（数据不足）")
        d = ss.list_history("jcode", CWD, 5)
        self.assertEqual(len(d["items"]), 5, "limit=5 必须填满")
        d8 = ss.list_history("jcode", CWD, 8)
        self.assertGreaterEqual(len(d8["items"]), 8, "放宽 limit 应真拿到更多，而不是被窗口卡住")
        ids = [i["id"] for i in d8["items"]]
        self.assertEqual(len(ids), len(set(ids)), "不得出现重复条目")
        ts = [i["ts"] for i in d8["items"]]
        self.assertEqual(ts, sorted(ts, reverse=True), "必须按时间倒序（跨目录之后仍要单调）")

    def test_session_cwd_matches_record(self):
        """session_cwd() 是 pty 起目录与 qoder -w 的唯一来源，必须与条目自带 cwd 一致，
           且绝不返回一个不存在的目录（否则 pty 直接起不来）"""
        for a in ("grok", "claude", "jcode", "qoder"):
            items = ss.list_history(a, CWD, 5)["items"]
            if not items:
                continue
            i = _first_live(items) or items[0]
            with self.subTest(agent=a):
                c = ss.session_cwd(a, i["id"], "FALLBACK")
                if Path(i["cwd"]).is_dir():
                    self.assertEqual(c, i["cwd"], "反查与会话记录不一致")
                    self.assertTrue(Path(c).is_dir(), f"返回了不存在的目录：{c}")
                else:
                    self.assertEqual(c, "FALLBACK",
                                     f"记录目录 {i['cwd']} 已消失时必须回退，不得吐死路径")
                    # 回退分支的"绝不返回不存在目录"必须拿**真存在的 fallback** 验，
                    # 拿字面量 "FALLBACK" 去 is_dir() 是在断一个无意义的命题
                    real = ss.session_cwd(a, i["id"], CWD)
                    self.assertEqual(real, CWD, "回退时必须给调用方给的 fallback")
                    self.assertTrue(Path(real).is_dir(), f"回退结果不在盘上：{real}")


@tiers.host_only              # 依赖真盘；同一条「形状合法但盘上没有必须拒」在
                              # tests/test_term_launch_guard.py::TestResumeArgvHostile 已有 L0 版
class TestResumeExists(unittest.TestCase):
    """续聊存在性校验必须按仓库结构直查，不能走被 limit 截断的展示清单"""

    def test_old_session_beyond_top20_resumable(self):
        root = Path.home() / ".jcode" / "sessions"

        def wd(p):
            try:
                return json.load(open(p, errors="ignore")).get("working_dir")
            except Exception:  # noqa: BLE001
                return None
        cands = [p for p in sorted(root.glob("session_*.json"),
                                   key=lambda x: x.stat().st_mtime, reverse=True) if wd(p) == CWD]
        if len(cands) <= 25:
            self.skipTest(f"该目录仅 {len(cands)} 条，样本不足")
        old = cands[-5].stem
        self.assertNotIn(old, ss.known_ids("jcode", CWD), "前提：它确实不在 20 条展示清单里")
        self.assertEqual(ss.resume_argv("jcode", old, CWD), ["jcode", "--resume", old])

    def test_qoder_argv_uses_session_cwd(self):
        """qoder 是唯一把目录写进 argv 的（-w）：跳目录后必须给会话自己的目录，
           拿画像 cwd 硬套等于「在技术文档里打开 agent-hub 的工程」"""
        items = ss.list_history("qoder", CWD, 5)["items"]
        if not items:
            self.skipTest("qoder 无可续条目")
        it = _first_live(items) or items[0]
        argv = ss.resume_argv("qoder", it["id"], CWD)
        self.assertEqual(argv[0], "qodercli")
        self.assertEqual(argv[argv.index("-w") + 1],
                         it["cwd"] if Path(it["cwd"]).is_dir() else CWD,
                         "-w 必须是会话自己的目录（其目录已消失时给 fallback，即调用方 CWD）")
        self.assertEqual(argv[-2:], ["-r", it["id"]])

    def test_missing_recorded_dir_falls_back(self):
        """记录目录已被删时必须退回 fallback——否则 pty 起在不存在的目录里直接死，
           而这条分支在真仓库里没有自然样本（探针只能 SKIP），故用 mock 钉住。"""
        from unittest import mock
        items = ss.list_history("jcode", CWD, 5)["items"]
        if not items:
            self.skipTest("jcode 无可续条目")
        live = _first_live(items)
        it = live or items[0]
        sid, want = it["id"], it["cwd"]
        self.assertTrue(want, "样本需自带目录")
        with mock.patch.object(Path, "is_dir", return_value=False):
            self.assertEqual(ss.session_cwd("jcode", sid, "FALLBACK"), "FALLBACK")
        if live:
            self.assertEqual(ss.session_cwd("jcode", sid, "FALLBACK"), want, "未打桩时必须给真目录")
        else:
            # 盘上没有活目录样本时，本例仍钉住硬约束：绝不返回不存在的路径
            self.assertEqual(ss.session_cwd("jcode", sid, "FALLBACK"), "FALLBACK",
                             f"记录目录 {want} 已消失时必须回退")

    def test_absent_id_still_rejected(self):
        with self.assertRaises(ValueError):
            ss.resume_argv("jcode", "session_zzzz_1790000000000_0000000000000000", CWD)
        with self.assertRaises(ValueError):
            ss.resume_argv("grok", "00000000-0000-4000-8000-000000000000", CWD)
        with self.assertRaises(ValueError):
            ss.resume_argv("codex", "00000000-0000-4000-8000-000000000000", CWD)


class TestFreehandStore(unittest.TestCase):
    """freehand 会话仓库（L0 hermetic）：``tools/freehand/home/sessions/<id>/`` 目录平铺。

    2026-12-15 用户报障「agents 菜单的 freehand 会话记录没有显示」。
    根因与 prime-agent（2026-11-29）同型：签名表/UI 声明都齐（菜单出卡、终端能开），
    但后端 SESSION_STORES 无 freehand ⇒ supports()=False ⇒ 历史端点返 400；
    前端 TERM_HIST_AGENTS 也不含它 ⇒ 点 agent 行根本不发历史请求。
    本类钉住接入后的口径：标题三级（session.title → messages 首条 → task.md）、
    cwd 取 session.json、ts 取 created、骨架目录不列、续聊 argv 与形状门。
    """

    REC_PROJ = "/fs/1000/ftp/技术文档/agenthub"   # 非临时目录（同 TestPrimeStore 理由）
    SID = "20261215-171548-d9aab7"
    SID2 = "20261215-154843-1d514e"

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "sessions"
        self.root.mkdir(parents=True)
        self._orig = ss.FREEHAND_SESSIONS
        ss.FREEHAND_SESSIONS = self.root
        ss._CACHE.clear()

    def tearDown(self):
        ss.FREEHAND_SESSIONS = self._orig
        ss._CACHE.clear()
        self._tmp.cleanup()

    def _write(self, sid, *, title=None, msg=None, task=None, cwd=None,
               created="2026-12-15T17:15:48+0800", session=True):
        """按实测格式落一个会话目录：session.json 必有（除非测骨架），messages/task 按需。"""
        d = self.root / sid
        d.mkdir(parents=True, exist_ok=True)
        if session:
            sess = {"id": sid, "cwd": cwd or self.REC_PROJ,
                    "project": cwd or self.REC_PROJ, "created": created,
                    "interactive": True}
            if title:
                sess["title"] = title
            (d / "session.json").write_text(json.dumps(sess, ensure_ascii=False),
                                            encoding="utf-8")
        if msg is not None:
            (d / "messages.json").write_text(
                json.dumps([{"items": 0, "text": msg, "time": 0}], ensure_ascii=False),
                encoding="utf-8")
        if task is not None:
            (d / "task.md").write_text(task, encoding="utf-8")
        return d

    def test_title_from_session_title(self):
        self._write(self.SID, title="显式标题", msg="首条消息")
        d = ss.list_history("freehand", "/fallback/画像目录", 8)
        self.assertEqual(d["items"][0]["title"], "显式标题")

    def test_title_falls_back_to_messages(self):
        self._write(self.SID, msg="迁移NAS项目至技术文档")
        d = ss.list_history("freehand", "/fallback/画像目录", 8)
        self.assertEqual(d["items"][0]["title"], "迁移NAS项目至技术文档")

    def test_title_falls_back_to_task_md(self):
        self._write(self.SID, task="<context>\n<environment>\ncwd: /tmp/x\n</environment>\n</context>\n\n跑 exactly 这条命令\n")
        d = ss.list_history("freehand", "/fallback/画像目录", 8)
        self.assertEqual(d["items"][0]["title"], "跑 exactly 这条命令")

    def test_cwd_and_ts_from_session_json(self):
        self._write(self.SID, msg="x")
        it = ss.list_history("freehand", "/fallback/画像目录", 8)["items"][0]
        self.assertEqual(it["id"], self.SID)
        self.assertEqual(it["cwd"], self.REC_PROJ)
        self.assertEqual(it["ts"], ss._iso("2026-12-15T17:15:48+0800"))

    def test_skeleton_dir_not_listed(self):
        self._write(self.SID, session=False, msg="x")
        self._write(self.SID2, msg="真会话")
        d = ss.list_history("freehand", "/fallback/画像目录", 8)
        self.assertEqual([i["id"] for i in d["items"]], [self.SID2])

    def test_sorted_by_created_desc(self):
        self._write(self.SID2, msg="旧", created="2026-12-15T15:48:43+0800")
        self._write(self.SID, msg="新", created="2026-12-15T17:15:48+0800")
        d = ss.list_history("freehand", "/fallback/画像目录", 8)
        self.assertEqual([i["id"] for i in d["items"]], [self.SID, self.SID2])

    def test_resume_argv_and_title_for(self):
        self._write(self.SID, msg="续我")
        self.assertEqual(ss.resume_argv("freehand", self.SID, "/fallback/画像目录"),
                         ["freehand", "--resume", self.SID])
        self.assertEqual(ss.title_for("freehand", self.SID), "续我")
        # recorded 纯读盘值（不判目录存在性，与 session_cwd 的回退口径分层）
        self.assertEqual(ss._session_cwd_recorded("freehand", self.SID), self.REC_PROJ)

    def test_resume_rejects_bad_id(self):
        self._write(self.SID, msg="x")
        for bad in ("../etc/passwd", "20261215-171548-d9aab7; rm -rf /", "sheep"):
            with self.assertRaises(ValueError):
                ss.resume_argv("freehand", bad, "/fallback/画像目录")
