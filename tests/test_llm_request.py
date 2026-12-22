"""LLM 请求体组装（思考模式开关）与响应解析的离线用例。

为什么要单独测：思考相关的三个入口分散在两层——

- ``extra_body.thinking``（DeepSeek 在 OpenAI SDK 里只能这样传）；
- 顶层 ``reasoning_effort``；
- ``assistant.reasoning_content`` 必须回传（带 tools 时缺了直接 400）。

这些字段写错不会报错，只会「悄悄不生效」，所以要锁住请求体的形状。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from stellar.config import LLMConfig
from stellar.core.contracts import ChatMessage, ToolCall, ToolSpec
from stellar.integrations.llm import (
    OpenAICompatibleClient,
    build_chat_request,
    parse_chat_response,
    request_meta,
    to_openai_messages,
)

TOOL = ToolSpec(name="search", description="搜索", parameters={"type": "object", "properties": {}})


def test_request_without_thinking_keeps_payload_minimal() -> None:
    """留空 = 不传：不能凭空塞 thinking / reasoning_effort，否则部分网关会 400。"""
    request = build_chat_request("deepseek-flash", [ChatMessage(role="user", content="hi")], [], LLMConfig())

    assert "reasoning_effort" not in request
    assert "extra_body" not in request
    assert request["model"] == "deepseek-flash"
    assert request["messages"] == [{"role": "user", "content": "hi"}]


def test_reasoning_effort_is_top_level() -> None:
    """OpenAI 协议把 reasoning_effort 放顶层，不擅自注入厂商私有的 extra_body.thinking。"""
    cfg = LLMConfig(thinking="enabled", reasoning_effort="high")

    request = build_chat_request("deepseek-flash", [ChatMessage(role="user", content="hi")], [TOOL], cfg)

    assert "extra_body" not in request
    assert request["reasoning_effort"] == "high"
    assert request["tools"] and request["tool_choice"] == "auto"


def test_extra_body_is_forwarded_verbatim() -> None:
    """厂商私有字段（如 DeepSeek thinking）通过 extra_body 原样透传。"""
    cfg = LLMConfig(
        extra_body={"enable_thinking": False, "thinking": {"type": "enabled"}},
    )

    request = build_chat_request("m", [ChatMessage(role="user", content="x")], [], cfg)

    assert request["extra_body"]["enable_thinking"] is False
    assert request["extra_body"]["thinking"] == {"type": "enabled"}


def test_thinking_values_are_normalised() -> None:
    """大小写与空白都归一化，避免把 " High " 原样发给服务端。"""
    assert LLMConfig(thinking=" ENABLED ", reasoning_effort=" HIGH ").thinking == "enabled"
    assert LLMConfig(thinking=" ENABLED ", reasoning_effort=" HIGH ").reasoning_effort == "high"
    assert LLMConfig(thinking="", reasoning_effort="").thinking is None


def test_assistant_reasoning_is_sent_back() -> None:
    """带 tool_calls 的 assistant 消息必须带 reasoning_content（DeepSeek 思考模式要求）。"""
    messages = [
        ChatMessage(role="user", content="银灰精二"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="search", arguments={"query": "银灰"})],
            reasoning="先查 id",
        ),
        ChatMessage(role="tool", content="{}", tool_call_id="c1", name="search"),
    ]

    payload = to_openai_messages(messages)

    assert payload[1]["reasoning_content"] == "先查 id"
    assert "reasoning_content" not in payload[0], "user 消息不该带思考内容"
    assert "reasoning_content" not in payload[2]


def test_tool_call_extra_content_is_sent_back() -> None:
    """Gemini 3 的 thought_signature 必须原样回传，丢了多轮工具调用直接 400。"""
    signature = {"google": {"thought_signature": "sig-abc"}}
    messages = [
        ChatMessage(role="user", content="查一下"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="search", arguments={"q": "x"}, extra_content=signature)],
        ),
        ChatMessage(role="tool", content="{}", tool_call_id="c1"),
    ]

    payload = to_openai_messages(messages)

    assert payload[1]["tool_calls"][0]["extra_content"] == signature


def test_tool_call_without_extra_content_stays_clean() -> None:
    """不返回该字段的厂商（DeepSeek / OpenAI）请求体里不该多出 extra_content。"""
    messages = [
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="search", arguments={})],
        )
    ]

    assert "extra_content" not in to_openai_messages(messages)[0]["tool_calls"][0]


def test_parse_tool_call_extra_content_from_model_extra() -> None:
    """SDK 未声明的字段落在 model_extra，解析时要捞出来。"""
    raw_call = SimpleNamespace(
        id="c1",
        function=SimpleNamespace(name="search", arguments="{}"),
        model_extra={"extra_content": {"google": {"thought_signature": "sig"}}},
    )
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="", tool_calls=[raw_call]),
                finish_reason="tool_calls",
            )
        ]
    )

    parsed = parse_chat_response(response)

    assert parsed.tool_calls[0].extra_content == {"google": {"thought_signature": "sig"}}


def test_plain_assistant_reasoning_is_sent_back() -> None:
    messages = [ChatMessage(role="assistant", content="答完了", reasoning="想过")]

    payload = to_openai_messages(messages)

    assert payload[0]["reasoning_content"] == "想过"


def _response(**message_fields: Any) -> Any:
    message = SimpleNamespace(content="答案", tool_calls=None, **message_fields)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])


def test_parse_reasoning_from_attribute() -> None:
    parsed = parse_chat_response(_response(reasoning_content="思考内容"))

    assert parsed.text == "答案"
    assert parsed.reasoning == "思考内容"


def test_parse_reasoning_from_model_extra() -> None:
    """SDK 把未知字段放在 model_extra 里时也要能取到。"""
    parsed = parse_chat_response(_response(model_extra={"reasoning_content": "思考内容"}))

    assert parsed.reasoning == "思考内容"


def test_parse_without_reasoning_is_none() -> None:
    assert parse_chat_response(_response()).reasoning is None


def test_missing_choices_raises() -> None:
    from stellar.core.errors import LLMError

    with pytest.raises(LLMError):
        parse_chat_response(SimpleNamespace(choices=[]))


def test_request_content_has_no_carriage_returns() -> None:
    """用户输入/旁听记录可能带 CRLF：发给模型的内容也要先归一。"""
    messages = [
        ChatMessage(role="user", content="第一行\r\n第二行\r第三行"),
        ChatMessage(role="assistant", content="答\r\n案", reasoning="想\r\n过"),
        ChatMessage(role="tool", content="{\r\n}", tool_call_id="c1"),
    ]

    payload = to_openai_messages(messages)

    assert payload[0]["content"] == "第一行\n第二行\n第三行"
    assert payload[1]["content"] == "答\n案"
    assert payload[2]["content"] == "{\n}"
    assert all("\r" not in str(item.get("content")) for item in payload)


def test_request_carries_stop_sequences_for_role_markers() -> None:
    """默认带 stop：模型偶尔在短回复之后续写下一轮对话（`-` 后面又跟一个 `Assistant: -`）。

    截断在协议噪声的源头，比事后清洗可靠。
    """
    request = build_chat_request("deepseek-flash", [ChatMessage(role="user", content="hi")], [], LLMConfig())

    assert request["stop"] == ["\n\nAssistant:", "\n\nUser:", "\nAssistant:", "\nUser:"]


def test_stop_sequences_can_be_disabled() -> None:
    """空列表 = 不传 stop（自建网关不接受这个字段时用）。"""
    request = build_chat_request("m", [], [], LLMConfig(stop_sequences=[]))

    assert "stop" not in request


def test_stop_sequences_capped_at_four() -> None:
    """超过 4 个只取前 4：OpenAI 兼容实现的上限不同，多传会 400。"""
    request = build_chat_request("m", [], [], LLMConfig(stop_sequences=["a", "b", "c", "d", "e"]))

    assert request["stop"] == ["a", "b", "c", "d"]


def test_client_proxy_ignores_process_env() -> None:
    """配了显式代理就自建 http_client 并关掉 trust_env，不让进程环境变量叠加。"""
    client = OpenAICompatibleClient(
        "sk-x", "m", "https://example.com/v1", LLMConfig(), proxy="http://127.0.0.1:7890"
    )
    try:
        assert client._client._client.trust_env is False
    finally:
        asyncio.run(client.aclose())


def test_request_meta_keeps_scale_and_drops_empty_params() -> None:
    """记录只留真正约束了这次调用的字段：空值不占位，图片只计数。"""
    messages = [
        ChatMessage(role="system", content="你是阿米娅"),
        ChatMessage(role="user", content="看图", images=["data:image/png;base64,AAAA"]),
    ]

    meta = request_meta(
        "vision-model",
        messages,
        temperature=1.0,
        max_tokens=None,
        thinking=None,
        tools=3,
        stop=None,
    )

    assert meta["model"] == "vision-model"
    assert meta["messages"] == 2
    assert meta["chars"] == len("你是阿米娅") + len("看图")
    assert meta["images"] == 1
    assert meta["tools"] == 3
    assert meta["temperature"] == 1.0
    assert "max_tokens" not in meta
    assert "thinking" not in meta
    assert "stop" not in meta
