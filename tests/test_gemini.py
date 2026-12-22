"""Gemini 原生协议（``gemini``）：请求体组装、响应解析与重试语义。

被锁住的性质：

1. ``messages`` 要变成 ``contents``：system 单独拎出来、工具结果回填成 ``functionResponse``、
   ``thoughtSignature`` 原样回传（丢了 Gemini 3 直接 400）；
2. MCP 工具的 JSON Schema 里有 Gemini 不认的键（``additionalProperties`` / ``$schema``），
   必须在组请求时裁掉，否则整个请求被拒；
3. 重试与 OpenAI 那条链路同语义：429 / 5xx / 连接失败可重试，4xx 立刻失败。
"""

from __future__ import annotations

from typing import Any

import httpx2
import pytest

from stellar.config import LLMConfig
from stellar.core.contracts import ChatMessage, EffortProfile, ToolCall, ToolSpec
from stellar.core.errors import LLMError
from stellar.integrations.gemini import (
    GeminiClient,
    build_generate_request,
    parse_generate_response,
    to_gemini_contents,
    to_gemini_tools,
)

_TOOL = ToolSpec(
    name="amiya_search",
    description="查干员资料",
    parameters={
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "关键词", "examples": ["银灰"]},
            "limit": {"type": "integer", "minimum": 1, "default": 5},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------


def test_system_message_becomes_system_instruction() -> None:
    system, contents = to_gemini_contents(
        [ChatMessage(role="system", content="你是阿米娅"), ChatMessage(role="user", content="在吗")]
    )

    assert system == "你是阿米娅"
    assert contents == [{"role": "user", "parts": [{"text": "在吗"}]}]


def test_tool_schema_drops_keys_gemini_rejects() -> None:
    """``additionalProperties`` / ``$schema`` / ``examples`` 会让请求 400，必须裁掉。"""
    declarations = to_gemini_tools([_TOOL])

    parameters = declarations[0]["functionDeclarations"][0]["parameters"]
    assert "$schema" not in parameters
    assert "additionalProperties" not in parameters
    assert "examples" not in parameters["properties"]["query"]
    assert parameters["properties"]["limit"]["default"] == 5
    assert parameters["required"] == ["query"]


def test_tools_and_tool_config_are_attached() -> None:
    request = build_generate_request(
        LLMConfig(provider="gemini"), [ChatMessage(role="user", content="hi")], [_TOOL]
    )

    assert request["tools"][0]["functionDeclarations"][0]["name"] == "amiya_search"
    assert request["toolConfig"] == {"functionCallingConfig": {"mode": "AUTO"}}


def test_assistant_tool_calls_keep_thought_signature() -> None:
    """Gemini 3 的 thoughtSignature 不回传就 400；这里锁住「原样带回」。"""
    history = [
        ChatMessage(role="user", content="银灰精二要什么"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name="amiya_search",
                    arguments={"query": "银灰 精二"},
                    extra_content={"thoughtSignature": "sig-abc"},
                )
            ],
        ),
        ChatMessage(role="tool", name="amiya_search", tool_call_id="call_1", content='{"ok": true}'),
    ]

    _, contents = to_gemini_contents(history)

    assert contents[1] == {
        "role": "model",
        "parts": [
            {
                "functionCall": {"name": "amiya_search", "args": {"query": "银灰 精二"}},
                "thoughtSignature": "sig-abc",
            }
        ],
    }
    # 工具结果走 user 回合，靠函数名配对（Gemini 不认 call id）
    assert contents[2] == {
        "role": "user",
        "parts": [{"functionResponse": {"name": "amiya_search", "response": {"result": '{"ok": true}'}}}],
    }


def test_consecutive_tool_results_share_one_turn() -> None:
    """并行工具调用的多条结果要合成一个 user 回合，否则与 functionCall 对不上。"""
    history = [
        ChatMessage(role="user", content="查两样"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="a", arguments={}), ToolCall(id="c2", name="b", arguments={})],
        ),
        ChatMessage(role="tool", name="a", tool_call_id="c1", content="一"),
        ChatMessage(role="tool", name="b", tool_call_id="c2", content="二"),
    ]

    _, contents = to_gemini_contents(history)

    assert len(contents) == 3
    assert [part["functionResponse"]["name"] for part in contents[2]["parts"]] == ["a", "b"]
    assert "_tool_turn" not in contents[2], "合并标记不能进请求体"


def test_images_split_between_inline_and_file_data() -> None:
    request = build_generate_request(
        LLMConfig(provider="gemini"),
        [
            ChatMessage(
                role="user",
                content="看图",
                images=["data:image/png;base64,QUJD", "https://example.com/a.webp"],
            )
        ],
        [],
    )

    parts = request["contents"][0]["parts"]
    assert parts[1] == {"inlineData": {"mimeType": "image/png", "data": "QUJD"}}
    assert parts[2] == {"fileData": {"fileUri": "https://example.com/a.webp", "mimeType": "image/webp"}}


def test_generation_config_follows_config_and_effort() -> None:
    """max_tokens=0 不传；stop 截到 5 条；思考档位落到 thinkingBudget。"""
    cfg = LLMConfig(provider="gemini", temperature=0.6, max_tokens=0)
    request = build_generate_request(cfg, [ChatMessage(role="user", content="hi")], [])
    generation = request["generationConfig"]
    assert generation["temperature"] == 0.6
    assert "maxOutputTokens" not in generation, "0 = 不传，跟随服务端默认"
    assert generation["stopSequences"] == LLMConfig().stop_sequences

    cfg = LLMConfig(
        provider="gemini",
        max_tokens=512,
        stop_sequences=["a", "b", "c", "d", "e", "f"],
        thinking="enabled",
        reasoning_effort="high",
    )
    generation = build_generate_request(cfg, [ChatMessage(role="user", content="hi")], [])["generationConfig"]
    assert generation["maxOutputTokens"] == 512
    assert generation["stopSequences"] == ["a", "b", "c", "d", "e"]
    assert generation["thinkingConfig"] == {"thinkingBudget": 8192}

    # 调用级覆盖优先：接话关掉思考 → budget 0
    override = build_generate_request(
        cfg, [ChatMessage(role="user", content="hi")], [], effort=EffortProfile(thinking="disabled")
    )["generationConfig"]
    assert override["thinkingConfig"] == {"thinkingBudget": 0}


# ---------------------------------------------------------------------------
# 响应
# ---------------------------------------------------------------------------


def test_parse_text_and_thoughts() -> None:
    response = parse_generate_response(
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "先想一下", "thought": True},
                            {"text": "银灰精二要 4 个近卫双芯片"},
                        ],
                    },
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 8, "totalTokenCount": 20},
        }
    )

    assert response.text == "银灰精二要 4 个近卫双芯片"
    assert response.reasoning == "先想一下"
    assert response.finish_reason == "stop"
    assert response.usage == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}


def test_parse_function_call_keeps_signature() -> None:
    response = parse_generate_response(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {"name": "amiya_search", "args": {"query": "银灰"}},
                                "thoughtSignature": "sig-1",
                            }
                        ]
                    },
                    "finishReason": "STOP",
                }
            ]
        }
    )

    assert response.text is None
    assert response.tool_calls[0].name == "amiya_search"
    assert response.tool_calls[0].arguments == {"query": "银灰"}
    assert response.tool_calls[0].extra_content == {"thoughtSignature": "sig-1"}
    assert response.usage == {}


def test_blocked_prompt_raises_llm_error() -> None:
    with pytest.raises(LLMError) as excinfo:
        parse_generate_response({"promptFeedback": {"blockReason": "SAFETY"}})

    assert "SAFETY" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 客户端：URL、视觉模型、重试
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(
        self, status_code: int = 200, payload: Any = None, text: str = "", headers: dict | None = None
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


def _client(steps: list[Any], **overrides: Any) -> tuple[GeminiClient, _FakeHttp]:
    cfg = LLMConfig(provider="gemini", max_retries=overrides.pop("max_retries", 1), **overrides)
    client = GeminiClient(api_key="sk-test", model="gemini-2.5-pro", base_url="https://gw.test/v1beta", cfg=cfg)
    fake = _FakeHttp(steps)
    client._client = fake  # 测试注入：不建真连接
    return client, fake


async def test_complete_posts_generate_content_with_bearer() -> None:
    client, fake = _client([_FakeResponse(payload={"candidates": [{"content": {"parts": [{"text": "hi"}]}}]})])

    response = await client.complete([ChatMessage(role="user", content="ping")], [], timeout_s=5)

    assert response.text == "hi"
    call = fake.calls[0]
    assert call["url"] == "https://gw.test/v1beta/models/gemini-2.5-pro:generateContent"
    assert call["json"]["contents"][0]["parts"][0]["text"] == "ping"


async def test_complete_switches_to_vision_model() -> None:
    client, fake = _client([_FakeResponse(payload={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})])
    client._vision_model = "gemini-2.5-flash"

    await client.complete(
        [ChatMessage(role="user", content="看图", images=["data:image/png;base64,QUJD"])], [], timeout_s=5
    )

    assert fake.calls[0]["url"].endswith("/models/gemini-2.5-flash:generateContent")


async def test_complete_retries_rate_limit_then_succeeds() -> None:
    client, fake = _client(
        [
            _FakeResponse(status_code=429, payload={"error": {"message": "quota"}}, headers={"retry-after": "0.01"}),
            _FakeResponse(payload={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
        ],
        retry_base_s=0.01,
    )

    response = await client.complete([ChatMessage(role="user", content="ping")], [], timeout_s=5)

    assert response.text == "ok"
    assert len(fake.calls) == 2


async def test_complete_does_not_retry_client_errors() -> None:
    """401 / 400 重试只会把同一个错误再花一次钱。"""
    client, fake = _client(
        [_FakeResponse(status_code=401, payload={"error": {"message": "invalid key"}})], max_retries=2
    )

    with pytest.raises(LLMError) as excinfo:
        await client.complete([ChatMessage(role="user", content="ping")], [], timeout_s=5)

    assert "invalid key" in str(excinfo.value)
    assert len(fake.calls) == 1


async def test_complete_retries_transport_error() -> None:
    client, fake = _client(
        [
            httpx2.ConnectError("boom"),
            _FakeResponse(payload={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
        ],
        retry_base_s=0.01,
    )

    response = await client.complete([ChatMessage(role="user", content="ping")], [], timeout_s=5)

    assert response.text == "ok"
    assert len(fake.calls) == 2


async def test_aclose_closes_pool() -> None:
    client, fake = _client([])
    await client.aclose()
    assert fake.closed is True


async def test_gemini_auth_headers_depend_on_host() -> None:
    """官方 Gemini 收到 Authorization: Bearer 会 401；自定义网关则双头都带。"""
    official = GeminiClient(
        api_key="k-official",
        model="gemini-2.5-pro",
        base_url="https://generativelanguage.googleapis.com/v1beta",
    )
    gateway = GeminiClient(
        api_key="k-gw",
        model="gemini-2.5-pro",
        base_url="https://api.modelverse.cn/v1beta",
    )
    try:
        assert "authorization" not in {k.lower() for k in official._client.headers}
        assert official._client.headers["x-goog-api-key"] == "k-official"
        assert gateway._client.headers["authorization"] == "Bearer k-gw"
        assert gateway._client.headers["x-goog-api-key"] == "k-gw"
    finally:
        await official.aclose()
        await gateway.aclose()


def test_assemble_picks_client_for_each_protocol() -> None:
    """装配层按四协议选客户端：OpenAI / Anthropic / Responses / Gemini。"""
    pytest.importorskip("amiyabot", reason="装配层会连带导入 QQ 适配器")

    from stellar.app import _build_llm
    from stellar.integrations.anthropic import AnthropicClient
    from stellar.integrations.llm import OpenAICompatibleClient
    from stellar.integrations.responses import ResponsesClient

    gemini = _build_llm(LLMConfig(provider="gemini", api_key="k", model="gemini-2.5-pro"))
    openai = _build_llm(LLMConfig(provider="openai", api_key="k", model="gpt-4o-mini"))
    anthropic = _build_llm(LLMConfig(provider="anthropic", api_key="k", model="claude-sonnet"))
    responses = _build_llm(LLMConfig(provider="responses", api_key="k", model="gpt-5"))

    assert isinstance(gemini, GeminiClient)
    assert gemini.base_url_label == "generativelanguage.googleapis.com"
    assert isinstance(openai, OpenAICompatibleClient)
    assert isinstance(anthropic, AnthropicClient)
    assert isinstance(responses, ResponsesClient)
