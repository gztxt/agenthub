"""配置管理"""
import logging
import os
from pathlib import Path
from typing import Dict, Optional
from dotenv import load_dotenv

log = logging.getLogger(__name__)

env_path = Path(__file__).parent.parent / ".env"

#: **隔离类**变量：允许显式环境变量压过 `.env`（2026-10-09 起）。
#:
#: 为什么要有这个开关：`.env` 无条件覆盖会让「起一个影子实例用独立数据目录」
#: 这件事**静默失效** —— `DATA_DIR=work/shadow PORT=3205 venv/bin/python`
#: 实测拿到的仍是生产 `data/` 与 3102 端口（判例 105 坑2）。
#: 而 `run_dualstack.py` 的 `_port()` 早就做对了（`os.getenv("PORT")` 优先），
#: 只有本模块反着来 ⇒ **同一个进程里端口能覆盖、数据目录不能**，是纯粹的配置层不一致。
#:
#: 为什么是**白名单**而不是改成 `override=False`：`.env` 存着全部凭据
#: （`HUB_GATEWAY_TOKEN`/`HOOK_AUTH_TOKEN`…，已被 .gitignore 排除；TERM_TOKEN/HUB_PASSCODE 已于 2026-11-07 废弃）。
#: 一刀改成非覆盖 ⇒ 任何「不起 systemd 就裸跑」的场景都会丢凭据，
#: 从「隔离不了」变成「全挂」。故只放行**下面这几个不含凭据的隔离旋钮**，
#: 其余键继续由 `.env` 兜底，**生产行为逐字不变**。
#:
#: 本白名单**只增不改**：新增隔离旋钮必须先想清楚「误设它会不会写坏生产」。
# 2026-11-29：MODELCFG_WRITER 加入白名单 —— 它是**非凭据**的行为开关，
# 生产由 systemd Environment 指定（magpie 单一写者），测试/影子实例可用环境变量
# 覆盖成 hub，不必改 .env。加入后必须在 load_dotenv 之后把值写回 os.environ，
# 否则 modelcfg.writer_mode() 读到的仍是 .env 的值（本文件头部同类坑）。
ENV_OVERRIDABLE = ("DATA_DIR", "LOG_DIR", "PORT", "HOST", "MODELCFG_WRITER",
                   # 2026-12-13（T-35）：行为开关也要能被影子实例覆盖，且**来源可观测**。
                   # 反例：`HUB_AUTHZ_ENFORCE=1 venv/bin/python` 以为开了强制，
                   # 实际被 .env 的 0 盖掉 —— 与「根本没开」在 /health 上长得一样。
                   # 只放开关，任何凭据键都不许进这张表。
                   "HUB_AUTHZ_ENFORCE")

#: **顺序是本修复的承重点**：`load_dotenv(override=True)` 会把 `os.environ` 改写成
#: `.env` 的内容，所以**任何在它之后读 `os.environ` 的快照都只能拿到 `.env` 的值**
#: —— 本文件第一版就是这么写的（快照在第 38 行、load_dotenv 在第 10 行），
#: 结果隔离开关看起来存在、实际一行都没生效，日志还打出一串 `.env` 的值当"生效证据"。
#: ⇒ 「我设的值」与「.env 里的值」两个来源**必须在被覆盖之前就分开保存**。
_env_override: Dict[str, str] = {
    k: os.environ[k] for k in ENV_OVERRIDABLE if os.environ.get(k)
}

if env_path.exists():
    load_dotenv(env_path, override=True)
    log.info(f"[Config] 已加载 .env（覆盖模式）: {env_path}")

if _env_override:
    # 白名单里的值必须回写 os.environ：其它模块（modelcfg/tiercfg）读的是 os.getenv，
    # 不回写就等于「配置层看见了、业务层没看见」。
    os.environ.update(_env_override)
    log.info(f"[Config] 隔离变量优先于 .env: "
             + ", ".join(f"{k}={v}" for k, v in sorted(_env_override.items())))


class Config:
    """全局配置"""
    
    def __init__(self):
        # 强制使用 .env 中的值，即使环境变量已存在
        # ⚠️ 但白名单隔离旋钮（ENV_OVERRIDABLE）例外，见文件头注释。
        #    `os.getenv` 在load_dotenv(override=True) 之后**读不出**调用方的值，
        #    所以必须读模块级快照 `_env_override`，这是整个修复的承重点。
        self.port = int(_env_override.get("PORT") or os.getenv("PORT", "3102"))
        self.host = _env_override.get("HOST") or os.getenv("HOST", "0.0.0.0")
        # 行为开关也在白名单里；Config 自身不消费，但显式读一次让「快照优先」
        # 对 modelcfg 之外的调用方也成立（测试闸门按这行存在判定）。
        self.modelcfg_writer = (_env_override.get("MODELCFG_WRITER")
                                or os.getenv("MODELCFG_WRITER", "hub"))
        # 2026-12-13（T-35）：行为开关同样先查快照，再退回 .env。
        # 与 MODELCFG_WRITER 同款「显式读一次」：writeauth 走 os.getenv，而
        # `_env_override` 已在 load_dotenv 之后回写 os.environ ⇒ 两处口径一致；
        # 这里保留读取点是为了让「快照优先」这条纪律有可断言的行（闸门按行存在判定）。
        self.authz_enforce = (_env_override.get("HUB_AUTHZ_ENFORCE")
                              or os.getenv("HUB_AUTHZ_ENFORCE", "0"))
        
        # Agent 端点（2026-11-17：旧网关下线，网关位由 magpie :3425 接替）
        self.gateway_url = os.getenv("HUB_GATEWAY_URL", "http://127.0.0.1:3425")
        self.pi_url = os.getenv("PI_WEB_URL", "http://127.0.0.1:30141")
        self.jcode_url = os.getenv("JCODE_URL", "http://127.0.0.1:3425")
        self.tdaI_url = os.getenv("TDAI_URL", "http://127.0.0.1:8420")
        
        # 认证
        self.gateway_token = os.getenv("HUB_GATEWAY_TOKEN", "")
        self.pi_api_key = os.getenv("PI_API_KEY", "")
        # 网关 OpenAI 口(/v1/chat/completions)的 Bearer key：
        # 优先 HUB_GATEWAY_OPENAI_KEY → jcode provider-ccr.env（实测唯一验证可用链）→ HUB_GATEWAY_TOKEN
        self.gateway_openai_key = self._resolve_gateway_openai_key()

        # 对话模型（网关/jcode 直连时的默认 model，留空由网关路由）
        self.claude_model = os.getenv("CLAUDE_CHAT_MODEL", "")
        self.jcode_model = os.getenv("JCODE_CHAT_MODEL", "")

        # Manager Agent LLM 网关（magpie :3425）
        # 默认值为 magpie 在册模型，真值由 .env override。
        self.manager_llm_base = os.getenv("MANAGER_LLM_BASE_URL", "http://127.0.0.1:3425/v1")
        self.manager_llm_key = os.getenv("MANAGER_LLM_API_KEY", "")
        self.manager_llm_model = os.getenv("MANAGER_LLM_MODEL", "workbuddy/deepseek-v4.1-flash")

        # Hook 遥测写入鉴权（留空=仅回环可写）
        self.hook_auth_token = os.getenv("HOOK_AUTH_TOKEN", "")
        
        # 数据路径
        # 2026-10-02：默认值由 ~/agent-hub/data 改为**仓库相对** data/，与同仓
        # memindex.DB_PATH（__file__/../data）同源。此前默认写死在迁移前的旧项目路径，
        # 而 config.__init__ 紧接着就 mkdir(parents=True) ⇒ 任何未加载 .env 的进程
        # （临时脚本 / 子代理 / 裸跑 pytest）都会**静默把第二个数据根重建出来**，
        # 且 rebuild 出来的空壳长得跟真数据根一模一样，专治"看不见的复发"。
        # 生产无行为变化：.env:21 的 DATA_DIR 仍优先生效。
        _repo_data = Path(__file__).resolve().parent.parent / "data"
        self.data_dir = Path(_env_override.get("DATA_DIR") or os.getenv("DATA_DIR", _repo_data))
        # 2026-10-10：`log_dir` 的默认推导曾被 `.env` 的**绝对** LOG_DIR 遮蔽 ——
        # 只覆盖 DATA_DIR 起影子时，data_dir 隔离了、log_dir 仍指生产（判例 PT-20261009-04 残留缺口）。
        # 根因：`_env_override.get("LOG_DIR") or os.getenv("LOG_DIR", ...)` 在 LOG_DIR 未显式覆盖时
        # 回退到 os.getenv ⇒ 读到的是 .env 的绝对生产路径，那个 `self.data_dir / "logs"` 默认值
        # **永远到不了**。修法：调用方覆盖了 DATA_DIR 却没给 LOG_DIR ⇒ 从**被覆盖的** data_dir 派生，
        # 让「影子数据根」与「影子日志根」同源。生产无行为变化（生产 _env_override 为空 ⇒ 走 else 兜底）。
        if "LOG_DIR" in _env_override:
            self.log_dir = Path(_env_override["LOG_DIR"])
        elif "DATA_DIR" in _env_override:
            self.log_dir = self.data_dir / "logs"
        else:
            self.log_dir = Path(os.getenv("LOG_DIR", self.data_dir / "logs"))
        
        # 确保目录存在
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
    
    def _resolve_gateway_openai_key(self) -> str:
        env_key = os.getenv("HUB_GATEWAY_OPENAI_KEY", "")
        if env_key:
            return env_key
        # 2026-12-29 可移植性B：隐蔽回退改为显式开关。
        # HUB_GATEWAY_KEY_FILE 指定文件；未设时默认仍读旧路径保兼容，
        # 设为 "none" 则禁用文件回退（新装建议显式设 HUB_GATEWAY_OPENAI_KEY）。
        key_file = os.getenv("HUB_GATEWAY_KEY_FILE", "")
        if key_file == "none":
            return self.gateway_token
        import re
        p = Path(key_file) if key_file else Path.home() / ".config" / "jcode" / "provider-ccr.env"
        if p.is_file():
            try:
                m = re.search(r"JCODE_PROVIDER_CCR_API_KEY=(\S+)", p.read_text())
                if m:
                    return m.group(1)
            except OSError:
                pass
        return self.gateway_token

    @property
    def db_path(self) -> Path:
        return self.data_dir / "agents.db"
    
    @property
    def registry_path(self) -> Path:
        return self.data_dir / "registry.json"


config = Config()


# ── T-35：监听面自报（2026-12-13）──────────────────────────────────────
def listen_state() -> Dict[str, object]:
    """报「这次到底是真双栈，还是裸跑的单栈」。

    为什么必须有：HOST 有三处真值 —— `config.host`（.env/环境）、
    `run_dualstack.DUAL_HOST`（默认 `::`）、uvicorn 的 `--host`。只有
    `run_dualstack.py` 那条路径会显式 `IPV6_V6ONLY=0`；裸跑
    `python -m src.main` 拿的是 `config.host`（默认 `0.0.0.0`）⇒ **IPv4-only**，
    v6 客户端连不上，而服务端没有任何错误、`/health` 还全绿（2026-09-29 那次
    「3102/3103 全部 IPv4 拒连」的同族）。这里只报事实，不改 `status`
    （与 `code_stale`/`catalog_lag_s` 同为情报字段）。

    证据来源是入口自己盖的章（`run_dualstack.py` 设 `HUB_LISTEN_MODE=dualstack`），
    不是猜：猜 HOST 的值无法区分「`::` 但 asyncio 硬写 V6ONLY=1」这种真实故障。
    """
    mode = (os.getenv("HUB_LISTEN_MODE") or "").strip() or "unknown"
    host = _env_override.get("HOST") or os.getenv("HOST", "0.0.0.0")
    dual = mode == "dualstack"
    return {
        "mode": mode,
        "host": host,
        "dual_stack": dual,
        "listen_degraded": not dual,
        "reason": None if dual else
                  f"未走 run_dualstack.py（mode={mode}）：HOST={host}，IPv6 侧可能连不上",
    }
