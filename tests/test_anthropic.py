"""Anthropic Messages 协议（``/v1/messages``）：请求体组装、响应解析与重试语义。"""

from __future__ import annotations

from typing import Any

import pytest

from stellar.config import LLMConfig
from stellar.core.billing import BillingStore
from stellar.core.contracts import ChatMessage, EffortProfile, ToolCall, ToolSpec
from stellar.core.errors import LLMError
from stellar.integrations.anthropic import (
    AnthropicClient,
    build_anthropic_request,
    parse_anthropic_response,
    resolve_anthropic_url,
    to_anthropic_messages,
    to_anthropic_tools,
)

_TOOL = ToolSpec(
    name="amiya_search",
    description="查干员资料",
    parameters={
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
)


def test_resolve_anthropic_url() -> None:
    assert resolve_anthropic_url("") == "https://api.anthropic.com/v1/messages"
    assert resolve_anthropic_url("https://api.anthropic.com/v1") == "https://api.anthropic.com/v1/messages"
    assert resolve_anthropic_url("https://gw.test") == "https://gw.test/v1/messages"
    assert resolve_anthropic_url("https://gw.test/custom/messages") == "https://gw.test/custom/messages"


def test_to_anthropic_tools() -> None:
    tools = to_anthropic_tools([_TOOL])
    assert tools == [
        {
            "name": "amiya_search",
            "description": "查干员资料",
            "input_schema": _TOOL.parameters,
        }
    ]


def test_messages_system_images_tools_and_merging() -> None:
    messages = [
        ChatMessage(role="system", content="你是阿米娅"),
        ChatMessage(role="system", content="群聊氛围轻松"),
        ChatMessage(
            role="user",
            content="看图\r\n查一下",
            images=["data:image/png;base64,QUJD", "https://example.com/a.png"],
        ),
        ChatMessage(
            role="assistant",
            content="先查",
            tool_calls=[
                ToolCall(
                    id="tu_1",
                    name="amiya_search",
                    arguments={"query": "银灰"},
                    extra_content={"anthropic_thinking": [{"type": "thinking", "thinking": "思考", "signature": "s1"}]},
                )
            ],
        ),
        ChatMessage(role="tool", tool_call_id="tu_1", name="amiya_search", content='{"ok": true}'),
        ChatMessage(role="user", content="继续"),
    ]

    system, body = to_anthropic_messages(messages)

    assert system == "你是阿米娅"
    assert body[0]["role"] == "user"
    assert body[0]["content"][0] == {"type": "text", "text": "# 本轮系统注入（不是用户说的话）\n群聊氛围轻松"}
    assert body[0]["content"][1] == {"type": "text", "text": "看图\n查一下"}
    assert body[0]["content"][2] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
    }
    assert body[0]["content"][3] == {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}

    assert body[1]["role"] == "assistant"
    assert body[1]["content"] == [
        {"type": "thinking", "thinking": "思考", "signature": "s1"},
        {"type": "text", "text": "先查"},
        {"type": "tool_use", "id": "tu_1", "name": "amiya_search", "input": {"query": "银灰"}},
    ]

    # tool_result 与紧接着的 user 消息合并成同一条 user 消息
    assert body[2]["role"] == "user"
    assert body[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "tu_1", "content": '{"ok": true}'},
        {"type": "text", "text": "继续"},
    ]


def test_build_request_thinking_and_defaults() -> None:
    cfg = LLMConfig(provider="anthropic", temperature=0.3, max_tokens=0)
    plain = build_anthropic_request("claude-sonnet", [ChatMessage(role="user", content="hi")], [_TOOL], cfg)
    assert plain["max_tokens"] == 4096
    assert plain["temperature"] == 0.3
    assert "thinking" not in plain
    assert plain["tool_choice"] == {"type": "auto"}

    thinking_cfg = LLMConfig(
        provider="anthropic",
        temperature=0.3,
        max_tokens=1000,
        thinking="enabled",
        reasoning_effort="high",
        extra_body={"metadata": {"user": "u1"}, "model": "bad"},
    )
    req = build_anthropic_request("claude-sonnet", [ChatMessage(role="user", content="hi")], [], thinking_cfg)
    assert req["thinking"] == {"type": "enabled", "budget_tokens": 8192}
    assert req["max_tokens"] == 8192 + 4096
    assert "temperature" not in req
    assert req["metadata"] == {"user": "u1"}
    assert req["model"] == "claude-sonnet"

    disabled = build_anthropic_request(
        "claude-sonnet",
        [ChatMessage(role="user", content="hi")],
        [],
        thinking_cfg,
        effort=EffortProfile(thinking="disabled"),
    )
    assert "thinking" not in disabled
    assert disabled["max_tokens"] == 1000
    assert disabled["temperature"] == 0.3


def test_parse_anthropic_response_text_thinking_tools_usage() -> None:
    parsed = parse_anthropic_response(
        {
            "content": [
                {"type": "thinking", "thinking": "先推理", "signature": "sig-t"},
                {"type": "text", "text": "答案"},
                {"type": "tool_use", "id": "tu_1", "name": "amiya_search", "input": {"q": "银灰"}},
            ],
            "stop_reason": "tool_use",
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 50,
                "cache_creation_input_tokens": 20,
                "output_tokens": 30,
            },
        }
    )

    assert parsed.text == "答案"
    assert parsed.reasoning == "先推理"
    assert parsed.finish_reason == "tool_calls"
    assert parsed.tool_calls[0].id == "tu_1"
    assert parsed.tool_calls[0].arguments == {"q": "银灰"}
    assert parsed.tool_calls[0].extra_content["anthropic_thinking"] == [
        {"type": "thinking", "thinking": "先推理", "signature": "sig-t"}
    ]
    assert parsed.usage == {
        "prompt_tokens": 80,
        "cache_hit_tokens": 50,
        "cache_miss_tokens": 30,
        "completion_tokens": 30,
        "total_tokens": 110,
    }


def test_parse_anthropic_errors() -> None:
    with pytest.raises(LLMError):
        parse_anthropic_response("bad")
    with pytest.raises(LLMError):
        parse_anthropic_response({"content": None})


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        text: str = "",
        headers: dict | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeHttp:
    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    async def post(self, url: str, json: Any = None, timeout: Any = None) -> _FakeResponse:
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    async def aclose(self) -> None:
        self.closed = True


def _client(
    steps: list[Any], tmp_path: Any = None, **overrides: Any
) -> tuple[AnthropicClient, _FakeHttp, BillingStore | None]:
    cfg = LLMConfig(provider="anthropic", max_retries=overrides.pop("max_retries", 1), **overrides)
    store = BillingStore(tmp_path) if tmp_path is not None else None
    client = AnthropicClient(
        api_key="sk-ant", model="claude-sonnet", base_url="https://gw.test/v1", cfg=cfg, billing=store
    )
    fake = _FakeHttp(steps)
    client._client = fake
    return client, fake, store


async def test_anthropic_client_headers_retry_and_billing(tmp_path: Any) -> None:
    cfg = LLMConfig(provider="anthropic")
    real_client = AnthropicClient(api_key="sk-ant", model="claude-sonnet", base_url="https://gw.test/v1", cfg=cfg)
    try:
        assert real_client._client.headers["x-api-key"] == "sk-ant"
        assert real_client._client.headers["anthropic-version"] == "2023-06-01"
        assert real_client.request_target == "https://gw.test/v1/messages"
    finally:
        await real_client.aclose()

    client, fake, store = _client(
        [
            _FakeResponse(status_code=429, payload={"error": {"message": "rate"}}, headers={"retry-after": "0.01"}),
            _FakeResponse(
                status_code=200,
                payload={
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
            ),
        ],
        tmp_path=tmp_path,
        retry_base_s=0.01,
    )
    res = await client.complete([ChatMessage(role="user", content="hi")], [], timeout_s=5)
    assert res.text == "ok"
    assert res.attempts == 2
    assert res.wire["target"] == "https://gw.test/v1/messages"
    assert len(fake.calls) == 2
    assert store is not None
    rows = list(store.rows())
    assert len(rows) == 2
    store.close()


async def test_anthropic_client_does_not_retry_4xx() -> None:
    client, fake, _ = _client(
        [_FakeResponse(status_code=400, payload={"error": {"message": "bad req"}})], max_retries=2
    )
    with pytest.raises(LLMError) as excinfo:
        await client.complete([ChatMessage(role="user", content="hi")], [], timeout_s=5)
    assert "bad req" in str(excinfo.value)
    assert len(fake.calls) == 1
    await client.aclose()
    assert fake.closed is True
