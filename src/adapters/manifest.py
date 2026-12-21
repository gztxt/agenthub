"""Capability Manifest（T3-02）：把现有 agent 配置统一投影成 15 字段清单。

数据源只有现成的三处，**不另建第二套 agent 注册表**：
  - `profiles.all_profiles()` 中 `kind == "agent"` 的画像（主 agent 列表）；
  - `registry.build_adapters(config)` 返回的适配器实例（契约能力、模型、超时）；
  - `custom_agents` 表里 `kind='agent'` 的自注册 agent。

字段缺失或代码中无证据来源时**显式写 `"unknown"`**，不猜、不编。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from .base import PROTOCOL_VERSION

UNKNOWN = "unknown"

MANIFEST_FIELDS = (
    "agent_id",
    "provider",
    "adapter_type",
    "protocol_version",
    "supported_modes",
    "tools",
    "filesystem_access",
    "shell_access",
    "supported_models",
    "context_limit",
    "streaming",
    "resumable",
    "concurrency_limit",
    "execution_timeout",
    "permission_profile",
)

# 执行超时取自各适配器实现里的实际默认值（不另设一份可漂移的配置）：
#   CliAgentAdapter.execute   -> timeout_s or 600（cli_agent.py）
#   OpenAICompatAdapter.chat  -> timeout_s or 120（openai_compat.py）
#   TDAIAdapter               -> 只做记忆检索，无执行超时 -> unknown
_DEFAULT_EXECUTION_TIMEOUTS = {
    "CliAgentAdapter": 600,
    "OpenAICompatAdapter": 120,
}

_MODE_ORDER = ("chat", "terminal", "execute", "stream", "cancel")


def _contract_supported(adapter: Any) -> Optional[set]:
    """适配器声明的统一契约能力集合；无适配器返回 None（= 未知）。"""
    if adapter is None:
        return None
    caps = getattr(adapter, "_CONTRACT_SUPPORTED", None)
    if caps is None:
        return set()
    return set(caps)


def _provider(adapter: Any) -> str:
    if adapter is None:
        return UNKNOWN
    cls = type(adapter).__name__
    if cls == "TDAIAdapter":
        return "tdai"
    if cls == "OpenAICompatAdapter":
        display = str(getattr(adapter, "display_name", "") or "").lower()
        if "magpie" in display:
            return "magpie"
    return UNKNOWN


def _supported_modes(profile: Mapping[str, Any], adapter: Any,
                     caps: Optional[set]) -> Any:
    modes: List[str] = []
    chat_caps = {"execute", "stream", "create_session", "resume_session"}
    if profile.get("chat") or (caps is not None and caps & chat_caps):
        modes.append("chat")
    if profile.get("terminal"):
        modes.append("terminal")
    if caps is not None:
        if "execute" in caps:
            modes.append("execute")
        if "stream" in caps:
            modes.append("stream")
        if "cancel" in caps:
            modes.append("cancel")
    ordered = [m for m in _MODE_ORDER if m in modes]
    return ordered if ordered else UNKNOWN


def _supported_models(adapter: Any, hub_model: str) -> Any:
    models: List[str] = []
    for value in (hub_model,
                  getattr(adapter, "default_model", "") if adapter is not None else ""):
        value = str(value or "").strip()
        if value and value not in models:
            models.append(value)
    return models if models else UNKNOWN


def _execution_timeout(adapter: Any) -> Any:
    if adapter is None:
        return UNKNOWN
    return _DEFAULT_EXECUTION_TIMEOUTS.get(type(adapter).__name__, UNKNOWN)


def _permission_profile(adapter: Any) -> Any:
    """CLI 适配器把放行标志放在 SPECS['approve']；没写就明确 unknown（dsh/pi）。"""
    if adapter is None or type(adapter).__name__ != "CliAgentAdapter":
        return UNKNOWN
    spec = getattr(adapter, "spec", None)
    if not isinstance(spec, Mapping):
        return UNKNOWN
    approve = spec.get("approve")
    if not approve:
        return UNKNOWN
    return list(approve)


def build_manifest(agent_id: Optional[str] = None, *,
                   profile: Optional[Mapping[str, Any]] = None,
                   adapter: Any = None,
                   custom_agent: Optional[Mapping[str, Any]] = None,
                   hub_model: str = "") -> Dict[str, Any]:
    """生成单个 agent 的 15 字段 manifest。缺省值一律为 `"unknown"`。"""
    profile = profile or {}
    row = custom_agent or {}
    aid = (agent_id or profile.get("id") or row.get("id")
           or getattr(adapter, "agent_id", ""))
    if not aid:
        raise ValueError("agent_id is required to build a manifest")

    caps = _contract_supported(adapter)
    manifest = {
        "agent_id": str(aid),
        "provider": _provider(adapter),
        "adapter_type": type(adapter).__name__ if adapter is not None else UNKNOWN,
        "protocol_version": PROTOCOL_VERSION if adapter is not None else UNKNOWN,
        "supported_modes": _supported_modes(profile, adapter, caps),
        "tools": UNKNOWN,
        "filesystem_access": UNKNOWN,
        "shell_access": UNKNOWN,
        "supported_models": _supported_models(adapter, hub_model),
        "context_limit": UNKNOWN,
        "streaming": (("stream" in caps) if caps is not None else UNKNOWN),
        "resumable": (("resume_session" in caps) if caps is not None else UNKNOWN),
        "concurrency_limit": UNKNOWN,
        "execution_timeout": _execution_timeout(adapter),
        "permission_profile": _permission_profile(adapter),
    }
    # 保证字段集合与顺序稳定，未来新增字段漏填时不会静默消失
    return {key: manifest.get(key, UNKNOWN) for key in MANIFEST_FIELDS}


def _default_profiles() -> List[Mapping[str, Any]]:
    try:
        import profiles as profiles_mod
        return list(profiles_mod.all_profiles() or [])
    except Exception:  # noqa: BLE001
        return []


def _default_adapters() -> Dict[str, Any]:
    try:
        import registry
        from config import Config
        return dict(registry.build_adapters(Config()) or {})
    except Exception:  # noqa: BLE001
        return {}


def _default_custom_agents() -> List[Mapping[str, Any]]:
    try:
        import db
        rows = db.query(
            "SELECT * FROM custom_agents "
            "WHERE COALESCE(kind,'service')='agent' ORDER BY created_at")
        return list(rows or [])
    except Exception:  # noqa: BLE001
        return []


def _default_hub_model(agent_id: str) -> str:
    try:
        import modelcfg
        return str(modelcfg.hub_model(agent_id) or "")
    except Exception:  # noqa: BLE001
        return ""


def all_manifests(profiles: Optional[Iterable[Mapping[str, Any]]] = None,
                  adapters: Optional[Mapping[str, Any]] = None,
                  custom_agents: Optional[Iterable[Mapping[str, Any]]] = None,
                  hub_model_fn: Optional[Callable[[str], str]] = None
                  ) -> Dict[str, Dict[str, Any]]:
    """汇总所有现有 agent 的 manifest，按 agent_id 返回字典。

    显式传入的参数用于测试/调用方注入；否则惰性读取现有配置源，任一源失败
    只丢该源，不影响其余 agent 出 manifest。
    """
    prof_list = list(profiles) if profiles is not None else _default_profiles()
    adapter_map = dict(adapters) if adapters is not None else _default_adapters()
    row_list = (list(custom_agents) if custom_agents is not None
                else _default_custom_agents())
    hub_fn = hub_model_fn if hub_model_fn is not None else _default_hub_model

    profile_by_id: Dict[str, Mapping[str, Any]] = {}
    order: List[str] = []
    for p in prof_list:
        if not isinstance(p, Mapping) or p.get("kind") != "agent":
            continue
        pid = str(p.get("id") or "")
        if pid and pid not in profile_by_id:
            profile_by_id[pid] = p
            order.append(pid)

    row_by_id: Dict[str, Mapping[str, Any]] = {}
    for r in row_list:
        if not isinstance(r, Mapping):
            continue
        rid = str(r.get("id") or "")
        if rid and rid not in row_by_id:
            row_by_id[rid] = r
            if rid not in order:
                order.append(rid)

    for aid in adapter_map:
        aid = str(aid)
        if aid and aid not in order:
            order.append(aid)

    out: Dict[str, Dict[str, Any]] = {}
    for aid in order:
        try:
            hub_model = str(hub_fn(aid) or "")
        except Exception:  # noqa: BLE001
            hub_model = ""
        out[aid] = build_manifest(
            aid,
            profile=profile_by_id.get(aid),
            adapter=adapter_map.get(aid),
            custom_agent=row_by_id.get(aid),
            hub_model=hub_model,
        )
    return out
