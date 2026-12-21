"""适配器抽象基类"""
import asyncio
import uuid
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional, AsyncIterator

import events

# 统一 Adapter 契约（T3-01）版本与能力名。方法名与能力名一一对应；
# 子类未声明支持的能力一律显式返回 unsupported，不伪造结果。
PROTOCOL_VERSION = 1
SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
CONTRACT_CAPABILITIES = (
    "discover",
    "health",
    "capabilities",
    "list_models",
    "create_session",
    "resume_session",
    "execute",
    "stream",
    "cancel",
    "get_usage",
)


class BaseAdapter(ABC):
    """Agent 适配器基类"""

    # 子类按真实能力覆写；discover/health/capabilities 是任何适配器都该有的元能力
    _CONTRACT_SUPPORTED = frozenset({"discover", "health", "capabilities"})

    def __init__(self, config):
        self.config = config
        self.agent_id = self.__class__.__name__.lower()

    @abstractmethod
    async def chat(self, message: str, session_id: Optional[str] = None,
                   model: Optional[str] = None, history: Optional[list] = None,
                   cwd: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        """发送消息并获取响应。

        model: 透传 model id（网关/上游路由键）
        history: 最近 N 轮 [{role,content}]
        cwd: 当前工作目录（语义：上下文元数据，由具体适配器决定是否注入 prompt）
        """
        pass

    @abstractmethod
    async def chat_stream(self, message: str, session_id: Optional[str] = None,
                          model: Optional[str] = None, history: Optional[list] = None,
                          cwd: Optional[str] = None, **kwargs) -> AsyncIterator[str]:
        pass

    async def chat_events(self, message: str, session_id: Optional[str] = None,
                          model: Optional[str] = None, history: Optional[list] = None,
                          cwd: Optional[str] = None, **kwargs) -> AsyncIterator[dict]:
        """归一化事件流（P3 v1，可选能力）。**默认实现 = 批式 chat() 的包装**。

        所有适配器零改造成即可产出 begin/正文/结束三类事件；真正逐 token 的
        实现由具体适配器覆盖（codex / openai_compat）。不改 chat()/chat_stream()
        的签名与返回契约 —— 派发链路与对话页仍是它们的既有消费者。
        """
        sid = session_id or ""
        run_id = kwargs.pop("run_id", None) or uuid.uuid4().hex[:12]
        turn_id = kwargs.pop("turn_id", None)
        em = events.EventEmitter(sid, self.agent_id, turn_id)
        events.register_run(run_id, self.agent_id, sid, interrupt=None,
                            turn_id=em.turn_id)
        try:
            yield em.emit("turn_started", model=model)
            try:
                result = await self.chat(message, session_id=session_id, model=model,
                                         history=history, cwd=cwd, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 —— 事件层不许把适配器异常漏成断流
                reason = events.reason_for_error(repr(e))
                yield em.error(reason, "%s: %s" % (type(e).__name__, str(e)[:300]))
                yield em.emit("turn_completed", success=False, reason=reason)
                return
            if result.get("success"):
                text = result.get("response") or ""
                yield em.emit("message_delta", text=text)
                u = em.usage(result.get("usage"))
                if u:
                    yield u
                yield em.emit("turn_completed", success=True,
                              model=result.get("model"))
            else:
                reason = events.reason_for_error(result.get("error"))
                yield em.error(reason, result.get("error"))
                yield em.emit("turn_completed", success=False, reason=reason)
        finally:
            events.unregister_run(run_id)

    @abstractmethod
    async def get_sessions(self, limit: int = 10) -> list:
        """获取会话历史"""
        pass

    @abstractmethod
    async def get_models(self) -> list:
        """获取可用模型列表"""
        pass

    async def health_check(self) -> Dict[str, Any]:
        """健康检查"""
        return {"status": "unknown", "agent": self.agent_id}

    def build_headers(self) -> Dict[str, str]:
        """构建认证头（子类重写）"""
        return {}

    # ------------------------------------------------------------------
    # 统一 Adapter 契约（T3-01）
    # 下面 10 个方法为增量契约，不改动 chat()/chat_stream()/chat_events()/
    # get_sessions()/get_models()/health_check() 的既有签名与返回形状。
    # 未声明支持的默认实现一律显式返回 unsupported，绝不伪造成功。
    # ------------------------------------------------------------------

    def _contract_result(self, capability: str, ok: bool = True,
                         status: str = "ok", supported: bool = True,
                         **extra: Any) -> Dict[str, Any]:
        out = {
            "ok": bool(ok),
            "status": status,
            "supported": bool(supported),
            "agent_id": self.agent_id,
            "capability": capability,
        }
        out.update(extra)
        return out

    def _unsupported(self, capability: str, detail: str = "") -> Dict[str, Any]:
        return self._contract_result(
            capability, ok=False, status=UNSUPPORTED, supported=False,
            error=detail or "%s is not supported by %s" % (capability, self.agent_id),
        )

    def _execute_result(self, result: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(result or {})
        ok = bool(out.get("success"))
        out.update({
            "ok": ok,
            "status": "ok" if ok else "error",
            "supported": True,
            "capability": "execute",
        })
        out.setdefault("agent_id", self.agent_id)
        return out

    def _capability_map(self) -> Dict[str, str]:
        return {
            name: (SUPPORTED if name in self._CONTRACT_SUPPORTED else UNSUPPORTED)
            for name in CONTRACT_CAPABILITIES
        }

    async def discover(self) -> Dict[str, Any]:
        """发现适配器身份与协议版本（子类可追加非敏感元数据，绝不返回密钥）。"""
        return self._contract_result(
            "discover",
            adapter=type(self).__name__,
            protocol_version=PROTOCOL_VERSION,
            capabilities=self._capability_map(),
        )

    async def health(self) -> Dict[str, Any]:
        """统一健康检查：包装现有 health_check() 并补契约字段。"""
        try:
            raw = await self.health_check()
        except Exception as e:  # noqa: BLE001 —— 健康检查不得向上抛异常
            raw = {"status": "error", "agent": self.agent_id,
                   "error": "%s: %s" % (type(e).__name__, str(e)[:160])}
        out = dict(raw or {})
        status = out.get("status") or "unknown"
        out.update({
            "status": status,
            "ok": status == "ok",
            "supported": True,
            "capability": "health",
            "agent_id": self.agent_id,
        })
        out.setdefault("agent", self.agent_id)
        return out

    async def capabilities(self) -> Dict[str, Any]:
        """能力声明：10 项逐一给出 supported / unsupported。"""
        return self._contract_result(
            "capabilities",
            protocol_version=PROTOCOL_VERSION,
            capabilities=self._capability_map(),
        )

    async def list_models(self, **kwargs: Any) -> Dict[str, Any]:
        """列出可用模型（真实失败须返回 error，不得伪装成空列表成功）。"""
        return self._unsupported("list_models")

    async def create_session(self, **kwargs: Any) -> Dict[str, Any]:
        return self._unsupported("create_session")

    async def resume_session(self, session_id: str, **kwargs: Any) -> Dict[str, Any]:
        return self._unsupported("resume_session")

    async def execute(self, message: str, session_id: Optional[str] = None,
                      model: Optional[str] = None, history: Optional[list] = None,
                      cwd: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        """单轮执行（非流式）。"""
        return self._unsupported("execute")

    async def stream(self, message: str, session_id: Optional[str] = None,
                     model: Optional[str] = None, history: Optional[list] = None,
                     cwd: Optional[str] = None, **kwargs: Any) -> AsyncIterator[dict]:
        """事件流。不支持的适配器只产出一个 unsupported 事件。"""
        yield self._unsupported("stream")

    async def cancel(self, run_id: Optional[str] = None,
                     session_id: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        return self._unsupported("cancel")

    async def get_usage(self, run_id: Optional[str] = None,
                        session_id: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        return self._unsupported("get_usage")
