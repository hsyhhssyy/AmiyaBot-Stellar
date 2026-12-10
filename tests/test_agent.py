"""Agent 循环测试。

覆盖两条核心路径（要工具 / 零工具），以及降级矩阵：
超轮次、工具超时、工具不可用、未知工具、工具报错、LLM 异常、结果截断。
所有用例都断言「绝不把异常抛到 Agent 之外」。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import pytest

from stellar.agent import (
    TOOL_ERROR_PREFIX,
    TOOL_TIMEOUT_TEXT,
    TOOL_UNAVAILABLE_TEXT,
    Agent,
    AgentResult,
)
from stellar.config import AgentConfig
from stellar.core.contracts import ChatMessage, LLMResponse, ToolCall, ToolResult
from stellar.core.errors import LLMError, MCPUnavailable
from tests.conftest import (
    FakeLLMClient,
    FakeToolProvider,
    FakeToolSession,
    make_tool,
    text_response,
    tool_call_response,
)

SESSION_KEY = "group:12345:u1"
INSTRUCTIONS = "除公开招募外，任何查询都请先调用 search 获取候选实体的 id。"
TOOL_PAYLOAD = '{"data":{"items":[{"id":"char_172_svrash","name":"银灰"}]}}'


def _session(*, result: object = None, **kwargs: object) -> FakeToolSession:
    """构造带 ``search`` 工具的假会话。"""
    payload = result if result is not None else ToolResult(text=TOOL_PAYLOAD)
    return FakeToolSession(
        "fake",
        [make_tool("fake", "search")],
        {"search": payload},
        **kwargs,  # type: ignore[arg-type]
    )


async def _run(
    agent: Agent,
    text: str = "银灰精二需要什么材料",
    history: Sequence[ChatMessage] = (),
) -> AgentResult:
    return await agent.run(session_key=SESSION_KEY, user_text=text, history=list(history))


# ---------------------------------------------------------------------------
# ① 要工具 → 回填 → 回答
# ---------------------------------------------------------------------------


async def test_agent_calls_tool_then_answers(
    make_agent: Callable[..., Agent],
) -> None:
    """模型先要工具，Agent 回填结果，模型再给出最终文本。"""
    session = _session()
    llm = FakeLLMClient(
        [
            tool_call_response("search", {"query": "银灰"}),
            text_response("银灰精二需要近卫双芯片 ×4。"),
        ]
    )
    agent = make_agent(llm, [session], instructions=INSTRUCTIONS)

    result = await _run(agent)

    assert result.text == "银灰精二需要近卫双芯片 ×4。"
    assert result.rounds == 2
    assert result.degraded is False
    assert result.reason is None

    # 工具被以「服务端原始名 + 模型给的参数」调用
    assert len(session.calls) == 1
    assert session.calls[0]["name"] == "search"
    assert session.calls[0]["arguments"] == {"query": "银灰"}

    # 观测记录完整
    (record,) = result.tool_calls
    assert record.ok is True
    assert record.llm_name == "search"
    assert record.original_name == "search"
    assert record.server == "fake"
    assert record.chars == len(TOOL_PAYLOAD)

    # 回填消息：role=tool + tool_call_id + 内容为工具结果
    second_round_messages = llm.messages_seen[1]
    tool_messages = [message for message in second_round_messages if message.role == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "call_1"
    assert tool_messages[0].name == "search"
    assert "char_172_svrash" in tool_messages[0].content

    # 中间 assistant 消息保留了 tool_calls（否则 OpenAI 会拒绝后续请求）
    assistant_messages = [
        message for message in second_round_messages if message.role == "assistant" and message.tool_calls
    ]
    assert len(assistant_messages) == 1


async def test_system_prompt_contains_mcp_instructions_and_history(
    make_agent: Callable[..., Agent],
) -> None:
    """系统提示词含 instructions 原文与「禁止编造」，历史消息在 user 之前。"""
    llm = FakeLLMClient([text_response("好的")])
    agent = make_agent(llm, [_session()], instructions=INSTRUCTIONS)
    history = [
        ChatMessage(role="user", content="银灰是谁"),
        ChatMessage(role="assistant", content="是一位干员"),
    ]

    await _run(agent, history=history)

    messages: list[ChatMessage] = llm.messages_seen[0]
    system_text = llm.system_text()
    assert messages[0].role == "system"
    assert INSTRUCTIONS in system_text
    assert "禁止编造" in system_text
    assert "图片链接要原样保留" in system_text  # OUTPUT_OVERRIDE
    assert [message.content for message in messages[1:3]] == ["银灰是谁", "是一位干员"]
    assert messages[-1].role == "user"
    assert messages[-1].content == "银灰精二需要什么材料"


async def test_tool_specs_are_passed_to_llm(make_agent: Callable[..., Agent]) -> None:
    """工具定义来自运行时 ``list_tools()``，原样交给模型。"""
    llm = FakeLLMClient([text_response("好")])
    agent = make_agent(llm, [_session()])

    await _run(agent)

    assert llm.calls[0]["tool_names"] == ["search"]


async def test_join_mode_gets_no_tool_specs(make_agent: Callable[..., Agent]) -> None:
    """接话这轮不用工具：直接跳过 open_sessions 与工具探测，不给函数声明且不误报不可用。"""
    llm = FakeLLMClient([text_response("-")])
    agent = make_agent(llm, [_session()])
    opened = 0
    original_open = agent.provider.open_sessions

    def tracking_open():
        nonlocal opened
        opened += 1
        return original_open()

    agent.provider.open_sessions = tracking_open  # type: ignore[method-assign]

    result = await agent.run(session_key="ambient:1", user_text="群聊记录", history=[], mode="join")

    assert opened == 0
    assert llm.calls[0]["tool_names"] == []
    assert result.tools == 0
    assert result.kb_ok is False
    assert result.degraded is False
    assert result.text == "-"


# ---------------------------------------------------------------------------
# ② 零工具直答
# ---------------------------------------------------------------------------


async def test_agent_answers_without_any_tool_call(make_agent: Callable[..., Agent]) -> None:
    """模型直接回答（不调工具）→ 只有一轮，不产生工具记录。"""
    llm = FakeLLMClient([text_response("银灰是罗德岛的干员。")])
    agent = make_agent(llm, [_session()])

    result = await _run(agent)

    assert result.text == "银灰是罗德岛的干员。"
    assert result.rounds == 1
    assert result.tool_calls == []
    assert result.degraded is False
    assert llm.call_count == 1


async def test_empty_llm_text_stays_empty(make_agent: Callable[..., Agent]) -> None:
    """模型返回空文本 → 保持空，由上层静默；不补「我没查到」这类兜底句。"""
    llm = FakeLLMClient([text_response("")])
    agent = make_agent(llm, [_session()])

    result = await _run(agent)

    assert result.text == ""


# ---------------------------------------------------------------------------
# ③ 超轮次降级
# ---------------------------------------------------------------------------


async def test_rounds_exhausted_keeps_summary_text(
    make_agent: Callable[..., Agent],
) -> None:
    """总是要工具 → 轮数用尽后汇总一次纯文本；不再追加「信息可能不完整」。"""
    llm = FakeLLMClient(
        [
            tool_call_response("search", {"query": "银灰"}, call_id="c1"),
            tool_call_response("search", {"query": "银灰"}, call_id="c2"),
            text_response("根据已有信息：银灰精二需要近卫双芯片。"),
        ]
    )
    agent = make_agent(llm, [_session()], cfg=AgentConfig(max_tool_rounds=2, total_timeout_s=30))

    result = await _run(agent)

    assert result.degraded is True
    assert result.reason == "rounds_exhausted"
    assert result.text == "根据已有信息：银灰精二需要近卫双芯片。"
    assert result.rounds == 2
    assert len(result.tool_calls) == 2
    # 汇总那次调用不再给工具（避免模型继续要工具）
    assert llm.calls[-1]["tool_names"] == []


async def test_summary_failure_is_silent(make_agent: Callable[..., Agent]) -> None:
    """汇总也失败时保持空：没有内容就不回复，不补道歉句。"""
    llm = FakeLLMClient(
        [
            tool_call_response("search", {"query": "银灰"}),
            RuntimeError("汇总炸了"),
        ]
    )
    agent = make_agent(llm, [_session()], cfg=AgentConfig(max_tool_rounds=1, total_timeout_s=30))

    result = await _run(agent)

    assert result.degraded is True
    assert result.text == ""


# ---------------------------------------------------------------------------
# ③b 整轮预算耗尽（第三层超时）
# ---------------------------------------------------------------------------


async def test_agent_total_budget_exhausted_degrades(
    make_agent: Callable[..., Agent],
) -> None:
    """整轮预算不足 1 秒 → 首轮开始前就降级，且**一个 LLM 请求都不发**。"""
    llm = FakeLLMClient([text_response("预算耗尽时不该被调用")])
    agent = make_agent(
        llm,
        [_session()],
        cfg=AgentConfig(max_tool_rounds=3, total_timeout_s=0.001),
    )

    result = await _run(agent)

    assert result.degraded is True
    assert result.reason == "agent_timeout"
    assert result.rounds == 0, "预算在第一轮开始前就耗尽，不应计入任何轮次"
    assert result.tool_calls == []
    assert result.text == "", "超时不再回兜底文案，只记 degraded"
    assert llm.call_count == 0, "预算检查位于 LLM 调用之前，不得再发请求"


async def test_agent_budget_exhaustion_keeps_session_scope_clean(
    make_agent: Callable[..., Agent],
) -> None:
    """预算耗尽也要正常进出 run-scoped 会话（不泄漏 provider 上下文）。"""
    provider = FakeToolProvider([_session()])
    llm = FakeLLMClient()
    agent = make_agent(llm, provider=provider, cfg=AgentConfig(total_timeout_s=0.001))

    result = await _run(agent)

    assert result.reason == "agent_timeout"
    assert provider.open_count == 1, "会话应被打开一次并在退出时关闭"


# ---------------------------------------------------------------------------
# ④ 工具超时降级
# ---------------------------------------------------------------------------

async def test_tool_timeout_is_degraded_not_raised(make_agent: Callable[..., Agent]) -> None:
    """工具挂住 → 回填超时占位文本，模型据此给出回答，异常不外抛。"""
    session = FakeToolSession("fake", [make_tool("fake", "search")], hang=True)
    llm = FakeLLMClient(
        [
            tool_call_response("search", {"query": "银灰"}),
            text_response("知识库响应有点慢，先按已有信息回答。"),
        ]
    )
    agent = make_agent(llm, [session], server_timeouts={"fake": 0.05})

    result = await _run(agent)

    assert result.text == "知识库响应有点慢，先按已有信息回答。"
    (record,) = result.tool_calls
    assert record.ok is False
    assert record.error == "timeout"

    tool_messages = [message for message in llm.messages_seen[1] if message.role == "tool"]
    assert tool_messages[0].content == TOOL_TIMEOUT_TEXT


# ---------------------------------------------------------------------------
# ⑤ 工具（知识库）不可用
# ---------------------------------------------------------------------------


async def test_kb_unavailable_degrades_gracefully(make_agent: Callable[..., Agent]) -> None:
    """一个会话都建不起来 → 不给工具，回答照旧，不追加「信息可能不完整」。"""
    llm = FakeLLMClient([text_response("知识库暂时连不上，稍后再试。")])
    agent = make_agent(llm, [])

    result = await _run(agent)

    assert result.degraded is True
    assert result.reason == "kb_unavailable"
    assert result.text == "知识库暂时连不上，稍后再试。"
    assert llm.calls[0]["tool_names"] == [], "知识库不可用时不应把工具给模型"


async def test_kb_unavailable_prompt_mentions_status(make_agent: Callable[..., Agent]) -> None:
    """知识库不可用时的系统提示词要注入对应约束段。"""
    llm = FakeLLMClient([text_response("好")])
    agent = make_agent(llm, [])

    await _run(agent)

    system_prompt = llm.system_text()
    assert "知识库不可用" in system_prompt


# ---------------------------------------------------------------------------
# 其余兜底：未知工具 / 工具报错 / 连接中断 / 结果截断
# ---------------------------------------------------------------------------


async def test_unknown_tool_is_filled_back(make_agent: Callable[..., Agent]) -> None:
    """模型幻觉出未知工具名 → 回填 ``[未知工具: xxx]``，不抛异常。"""
    llm = FakeLLMClient(
        [
            tool_call_response("make_up_tool", {}),
            text_response("抱歉，我查不到这个。"),
        ]
    )
    agent = make_agent(llm, [_session()])

    result = await _run(agent)

    tool_messages = [message for message in llm.messages_seen[1] if message.role == "tool"]
    assert tool_messages[0].content == "[未知工具: make_up_tool]"
    assert result.tool_calls[0].error == "unknown_tool"


async def test_tool_error_result_is_prefixed(make_agent: Callable[..., Agent]) -> None:
    """工具返回 ``is_error=True`` → 回填带前缀的错误详情。"""
    session = _session(result=ToolResult(text="参数缺失", is_error=True))
    llm = FakeLLMClient(
        [
            tool_call_response("search", {"query": "银灰"}),
            text_response("查询失败了。"),
        ]
    )
    agent = make_agent(llm, [session])

    result = await _run(agent)

    tool_messages = [message for message in llm.messages_seen[1] if message.role == "tool"]
    assert tool_messages[0].content == f"{TOOL_ERROR_PREFIX}参数缺失"
    assert result.tool_calls[0].ok is False
    assert result.tool_calls[0].error == "tool_error"


async def test_tool_connection_broken_is_filled_back(make_agent: Callable[..., Agent]) -> None:
    """工具调用抛 ``MCPUnavailable`` → 回填「知识库连接中断」占位文本。"""
    session = FakeToolSession(
        "fake",
        [make_tool("fake", "search")],
        error=MCPUnavailable("连接被重置", is_broken=True),
    )
    llm = FakeLLMClient(
        [
            tool_call_response("search", {"query": "银灰"}),
            text_response("稍后再试。"),
        ]
    )
    agent = make_agent(llm, [session])

    result = await _run(agent)

    tool_messages = [message for message in llm.messages_seen[1] if message.role == "tool"]
    assert tool_messages[0].content == TOOL_UNAVAILABLE_TEXT
    assert result.tool_calls[0].error == "mcp_unavailable"


async def test_tool_exception_is_filled_back(make_agent: Callable[..., Agent]) -> None:
    """工具内部抛任意异常 → 回填 ``[工具执行失败: Xxx]``，Agent 不崩。"""
    session = FakeToolSession("fake", [make_tool("fake", "search")], error=ValueError("坏了"))
    llm = FakeLLMClient(
        [tool_call_response("search", {"query": "银灰"}), text_response("出错了。")]
    )
    agent = make_agent(llm, [session])

    result = await _run(agent)

    tool_messages = [message for message in llm.messages_seen[1] if message.role == "tool"]
    assert tool_messages[0].content == "[工具执行失败: ValueError]"
    assert result.tool_calls[0].ok is False


async def test_large_tool_result_is_truncated(make_agent: Callable[..., Agent]) -> None:
    """工具结果超过阈值 → 头 70% + 截断标记 + 尾 30%。"""
    big = "银" * 1000
    session = _session(result=ToolResult(text=big))
    llm = FakeLLMClient(
        [
            tool_call_response("search", {"query": "银灰"}),
            text_response("好了。"),
        ]
    )
    # 阈值下调到 200 字符，避免用例里造 4000 字以上的数据
    agent = make_agent(
        llm,
        [session],
        cfg=AgentConfig(max_tool_rounds=3, total_timeout_s=30, tool_result_max_chars=200),
    )

    result = await _run(agent)

    tool_messages = [message for message in llm.messages_seen[1] if message.role == "tool"]
    content = tool_messages[0].content
    assert "已截断" in content
    assert len(content) < len(big)
    assert content.startswith("银") and content.endswith("银")
    # 记录里保留原始字符数，便于调参
    assert result.tool_calls[0].chars == len(big)


# ---------------------------------------------------------------------------
# LLM 侧降级
# ---------------------------------------------------------------------------


async def test_llm_timeout_degrades(make_agent: Callable[..., Agent]) -> None:
    """单次 LLM 调用超时 → 用户可读文案 + degraded。"""
    llm = FakeLLMClient([TimeoutError()])
    agent = make_agent(llm, [_session()])

    result = await _run(agent)

    assert result.degraded is True
    assert result.reason == "llm_timeout"
    assert result.text == ""


async def test_llm_error_degrades(make_agent: Callable[..., Agent]) -> None:
    """LLM 接口错误（鉴权/网络）→ 用户可读文案 + degraded。"""
    llm = FakeLLMClient([LLMError("401 unauthorized")])
    agent = make_agent(llm, [_session()])

    result = await _run(agent)

    assert result.degraded is True
    assert result.reason == "llm_error"
    assert result.text == ""


async def test_unexpected_llm_exception_is_contained(make_agent: Callable[..., Agent]) -> None:
    """意料之外的异常也只降级，不逃出 Agent。"""
    llm = FakeLLMClient([RuntimeError("boom")])
    agent = make_agent(llm, [_session()])

    result = await _run(agent)

    assert result.degraded is True
    assert result.reason is not None and result.reason.startswith("llm_error:")


@pytest.mark.parametrize("degrade_text", ["", "  "])
async def test_llm_returns_whitespace_only(make_agent: Callable[..., Agent], degrade_text: str) -> None:
    """模型只回空白 → 保持空，上层不发消息。"""
    llm = FakeLLMClient([text_response(degrade_text)])
    agent = make_agent(llm, [_session()])

    result = await _run(agent)

    assert result.text == ""


async def test_provider_sessions_are_closed_after_run(
    make_agent: Callable[..., Agent],
) -> None:
    """run-scoped 会话：一次运行只开一次，运行结束即释放（由 ctxmanager 负责）。"""
    provider = FakeToolProvider([_session()])
    llm = FakeLLMClient([text_response("好")])
    agent = make_agent(llm, provider=provider)

    await _run(agent)

    assert provider.open_count == 1


# ---------------------------------------------------------------------------
# 图片预热（卡片图按需渲染，必须在工具结果回填时就发起）
# ---------------------------------------------------------------------------


class _SpyPrefetcher:
    """记录被预热过的工具结果原文。"""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def prefetch_text(self, text: str) -> None:
        self.seen.append(text)


class _BrokenPrefetcher:
    """永远抛异常的预热器（验证预热失败不影响回答）。"""

    def prefetch_text(self, text: str) -> None:
        raise RuntimeError("预热挂了")


async def test_tool_result_is_handed_to_prefetcher(make_agent: Callable[..., Agent]) -> None:
    """工具结果一回来就交给预热器：渲染与后面那次 LLM 生成重叠，而不是等发图才串行渲染。"""
    payload = ToolResult(text='{"card":"https://example.com/cards/a.png"}')
    spy = _SpyPrefetcher()
    agent = make_agent(
        FakeLLMClient([tool_call_response("search", {"query": "银灰"}), text_response("好了")]),
        [_session(result=payload)],
        prefetcher=spy,
    )

    await _run(agent)

    assert spy.seen == [payload.text]


async def test_prefetch_failure_does_not_break_answer(make_agent: Callable[..., Agent]) -> None:
    """预热是锦上添花：它炸了也要照常回话。"""
    agent = make_agent(
        FakeLLMClient([tool_call_response("search", {"query": "银灰"}), text_response("好了")]),
        [_session()],
        prefetcher=_BrokenPrefetcher(),
    )

    result = await _run(agent)

    assert result.text == "好了"
    assert result.degraded is False


async def test_reasoning_content_is_replayed_on_followup_call(
    make_agent: Callable[..., Agent],
) -> None:
    """思考模式下：带 tools 的请求必须把上一轮 ``reasoning_content`` 回传，否则服务端 400。"""
    llm = FakeLLMClient(
        [
            LLMResponse(
                text=None,
                tool_calls=[ToolCall(id="c1", name="search", arguments={"query": "银灰"})],
                finish_reason="tool_calls",
                reasoning="先查 id，再查材料",
            ),
            text_response("银灰精二需要近卫双芯片 ×4。"),
        ]
    )
    agent = make_agent(llm, [_session()])

    await _run(agent)

    second_round = llm.messages_seen[1]
    assistant = [message for message in second_round if message.role == "assistant"][-1]
    assert assistant.reasoning == "先查 id，再查材料"
    assert assistant.tool_calls and assistant.tool_calls[0].name == "search"
