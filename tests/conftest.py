"""测试公共设施：假 LLM / 假工具提供方 / 假会话，以及上下文与配置工厂。

所有假实现只依赖 ``stellar.contracts`` 里的 Protocol，**不 import amiyabot**，
因此离线（无网络、无 ``config.yaml`` 凭据、未连 QQ）也能跑完整链路。
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from stellar.config import (
    AgentConfig,
    BehaviorConfig,
    BotConfig,
    LLMConfig,
    MemoryConfig,
    ReplyConfig,
)
from stellar.conversation.reply import ListReplyChannel
from stellar.core.contracts import (
    ChatMessage,
    LLMResponse,
    MCPToolInfo,
    ProbeReport,
    RequestContext,
    ServerProbe,
    ToolCall,
    ToolResult,
)

# ---------------------------------------------------------------------------
# 假 LLM：脚本化响应队列
# ---------------------------------------------------------------------------

# 一步响应可以是 LLMResponse / 异常 / 异步可调用对象（便于构造挂起与并发场景）
FakeStep = Any


class FakeLLMClient:
    """按顺序吐出预置响应的 LLM 客户端，并记录每次调用的入参（供断言）。"""

    def __init__(self, responses: Iterable[FakeStep] = ()) -> None:
        self._responses: list[FakeStep] = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    # ---------- 断言辅助 ----------

    @property
    def call_count(self) -> int:
        """已发生的 LLM 调用次数。"""
        return len(self.calls)

    @property
    def messages_seen(self) -> list[list[ChatMessage]]:
        """每次调用收到的消息列表快照。"""
        return [call["messages"] for call in self.calls]

    @property
    def efforts_seen(self) -> list[Any]:
        """每次调用收到的思考档位（断言「接话走低档」用）。"""
        return [call["effort"] for call in self.calls]

    def system_text(self, index: int = 0) -> str:
        """第 ``index`` 次调用里全部 system 文本：稳定段 + 本轮段，按发出的顺序拼。"""
        return "\n\n".join(item.content for item in self.calls[index]["messages"] if item.role == "system")

    def push(self, *steps: FakeStep) -> None:
        """追加后续响应（并发用例里先跑起来再补）。"""
        self._responses.extend(steps)

    # ---------- LLMClient 契约 ----------

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[Any],
        *,
        timeout_s: float,
        effort: Any = None,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": list(messages),
                "tool_names": [spec.name for spec in tools],
                "timeout_s": timeout_s,
                "effort": effort,
            }
        )
        if not self._responses:
            raise AssertionError(f"FakeLLMClient 的脚本响应已用尽（第 {len(self.calls)} 次调用）")

        step = self._responses.pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            produced = step(messages, tools, timeout_s)
            if asyncio.iscoroutine(produced):
                produced = await produced
            step = produced
        return step

    async def aclose(self) -> None:
        self.closed = True


def text_response(text: str) -> LLMResponse:
    """构造「直接给出答案」的响应。"""
    return LLMResponse(text=text, tool_calls=[], finish_reason="stop")


def tool_call_response(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    call_id: str = "call_1",
    text: str | None = None,
) -> LLMResponse:
    """构造「要求调用某个工具」的响应。"""
    return LLMResponse(
        text=text,
        tool_calls=[ToolCall(id=call_id, name=name, arguments=dict(arguments or {}))],
        finish_reason="tool_calls",
    )


# ---------------------------------------------------------------------------
# 假 MCP 会话 / 提供方
# ---------------------------------------------------------------------------


def make_tool(
    server: str,
    name: str,
    description: str = "",
    schema: dict[str, Any] | None = None,
) -> MCPToolInfo:
    """构造一条 MCP 工具信息（默认 schema 带 ``query`` 必填项）。"""
    if schema is None:
        schema = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
    return MCPToolInfo(server=server, name=name, description=description, input_schema=schema)


class FakeToolSession:
    """内存版 ``ToolSession``：工具清单与调用结果都可脚本化。"""

    def __init__(
        self,
        server: str,
        tools: Sequence[MCPToolInfo] | None = None,
        results: dict[str, Any] | None = None,
        *,
        error: BaseException | None = None,
        hang: bool = False,
        list_tools_error: BaseException | None = None,
    ) -> None:
        self.server = server
        self._tools: list[MCPToolInfo] = list(tools or [])
        self._results: dict[str, Any] = dict(results or {})
        self._error = error
        self._hang = hang
        self._list_tools_error = list_tools_error

        self.calls: list[dict[str, Any]] = []
        self.list_tools_count = 0

    async def list_tools(self) -> list[MCPToolInfo]:
        self.list_tools_count += 1
        if self._list_tools_error is not None:
            raise self._list_tools_error
        return list(self._tools)

    async def call(self, name: str, arguments: dict[str, Any], *, timeout_s: float) -> ToolResult:
        self.calls.append({"name": name, "arguments": arguments, "timeout_s": timeout_s})
        if self._hang:
            # 永不 set 的事件：靠 Agent 外层 wait_for 取消，模拟真实超时
            await asyncio.Event().wait()
        if self._error is not None:
            raise self._error

        result = self._results.get(name, ToolResult(text=f"result:{name}"))
        if isinstance(result, BaseException):
            raise result
        return result


class FakeToolProvider:
    """``ToolProvider`` 的假实现：固定返回一组会话（可为空 = 知识库不可用）。"""

    def __init__(
        self,
        sessions: Iterable[FakeToolSession] = (),
        probe_report: ProbeReport | None = None,
    ) -> None:
        self._sessions: list[FakeToolSession] = list(sessions)
        self._probe_report = probe_report or ProbeReport(ok=False)
        self.open_count = 0
        self.closed = False

    @asynccontextmanager
    async def open_sessions(self) -> AsyncIterator[list[FakeToolSession]]:
        self.open_count += 1
        yield list(self._sessions)

    async def probe(self) -> ProbeReport:
        return self._probe_report

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 上下文与配置
# ---------------------------------------------------------------------------


def make_ctx(
    text: str = "银灰精二需要什么材料",
    user_id: str = "u1",
    **overrides: Any,
) -> RequestContext:
    """构造一条群消息上下文（可覆盖任意字段）。"""
    payload: dict[str, Any] = {
        "text": text,
        "user_id": user_id,
        "nickname": "甲",
        "channel": "group",
        "channel_id": "12345",
        "guild_id": "",
    }
    payload.update(overrides)
    return RequestContext(**payload)


class FakeClock:
    """可控单调时钟（避免 ``sleep`` 即可测 TTL）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += seconds
        return self._now


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _forbid_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """离线用例一律禁止发起 TCP 连接。

    ``@pytest.mark.integration`` 的用例不受影响（它们本来就要求真实服务端）。
    """
    if request.node.get_closest_marker("integration") is not None:
        yield
        return

    import socket

    def _blocked(self: Any, address: Any = None, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"离线测试不允许发起网络连接（目标 {address!r}）")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    yield


@pytest.fixture
def work_dir() -> Iterator[Path]:
    """独立的临时目录（不用 pytest 的 ``tmp_path``，兼容受限沙箱）。"""
    path = Path(tempfile.mkdtemp(prefix="stellar-test-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def fake_llm() -> FakeLLMClient:
    """空脚本的 LLM 客户端；用例自己 ``push`` 响应。"""
    return FakeLLMClient()


@pytest.fixture
def channel() -> ListReplyChannel:
    """把回复追加进 list 的通道（测试用 ReplyChannel）。"""
    return ListReplyChannel()


@pytest.fixture
def memory() -> Any:
    """默认配置的会话记忆（max_turns=10）。"""
    from stellar.conversation.memory import SessionMemory

    return SessionMemory(MemoryConfig())


@pytest.fixture
def memory_factory() -> Callable[..., Any]:
    """按需构造会话记忆（可指定配置与时钟）。"""
    from stellar.conversation.memory import SessionMemory

    def _factory(cfg: MemoryConfig | None = None, clock: Callable[[], float] | None = None) -> Any:
        return SessionMemory(cfg or MemoryConfig(), clock or FakeClock())

    return _factory


@pytest.fixture
def gate() -> Any:
    from stellar.conversation.pipeline import SessionGate

    return SessionGate()


@pytest.fixture
def behavior() -> BehaviorConfig:
    return BehaviorConfig()


@pytest.fixture
def llm_cfg() -> LLMConfig:
    return LLMConfig(timeout_s=5.0, temperature=0.0, max_tokens=256)


@pytest.fixture
def agent_cfg() -> AgentConfig:
    return AgentConfig(max_tool_rounds=3, total_timeout_s=30.0, tool_result_max_chars=4000)


@pytest.fixture
def reply_cfg() -> ReplyConfig:
    return ReplyConfig(max_chars=1500, chunk_interval_s=0.0)


@pytest.fixture
def bot_cfg() -> BotConfig:
    return BotConfig(prefix="")


@pytest.fixture
def make_agent(llm_cfg: LLMConfig, agent_cfg: AgentConfig, behavior: BehaviorConfig) -> Callable[..., Any]:
    """构造 Agent 的工厂（可换 provider / 超时 / 提示词 / 配置）。"""
    from stellar.agent import Agent
    from stellar.agent.prompt import PromptBuilder

    def _factory(
        llm: FakeLLMClient,
        sessions: Iterable[FakeToolSession] = (),
        *,
        server_timeouts: dict[str, float] | None = None,
        instructions: str | None = None,
        cfg: AgentConfig | None = None,
        provider: FakeToolProvider | None = None,
        prefetcher: Any = None,
    ) -> Any:
        tool_provider = provider if provider is not None else FakeToolProvider(sessions)
        return Agent(
            llm=llm,
            provider=tool_provider,
            prompt=PromptBuilder(behavior, instructions),
            cfg=cfg or agent_cfg,
            llm_cfg=llm_cfg,
            server_timeouts=server_timeouts if server_timeouts is not None else {"fake": 5.0},
            prefetcher=prefetcher,
        )

    return _factory


@pytest.fixture
def make_pipeline(
    memory: Any,
    gate: Any,
    channel: ListReplyChannel,
    reply_cfg: ReplyConfig,
    bot_cfg: BotConfig,
) -> Callable[..., Any]:
    """构造 Pipeline 的工厂。"""
    from stellar.conversation.pipeline import Pipeline

    def _factory(agent: Any, queue_wait_s: float = 30.0, **kwargs: Any) -> Any:
        return Pipeline(
            agent=agent,
            memory=kwargs.get("memory", memory),
            gate=kwargs.get("gate", gate),
            channel=kwargs.get("channel", channel),
            reply_cfg=kwargs.get("reply_cfg", reply_cfg),
            bot_cfg=kwargs.get("bot_cfg", bot_cfg),
            queue_wait_s=queue_wait_s,
            image_fetcher=kwargs.get("image_fetcher"),
            image_cfg=kwargs.get("image_cfg"),
            # 默认 None 时 Pipeline 自建（max_concurrent=8），单条消息的用例不受影响
            limiter=kwargs.get("limiter"),
            ambient_buffer=kwargs.get("ambient_buffer"),
            # 群风格：默认不注入，只有显式传了才走（避免旧用例的人设断言被风格块影响）
            style=kwargs.get("style"),
            # 群知识库：同样默认不注入
            groupkb=kwargs.get("groupkb"),
            # 回复记录：默认不记；显式传入才写（大多数用例不关心它）
            journal=kwargs.get("journal"),
            # 屏蔽名单：默认没有；只有显式传入才判
            blocklist=kwargs.get("blocklist"),
        )

    return _factory


__all__ = [
    "FakeClock",
    "FakeLLMClient",
    "FakeToolProvider",
    "FakeToolSession",
    "ServerProbe",
    "make_ctx",
    "make_tool",
    "text_response",
    "tool_call_response",
]
