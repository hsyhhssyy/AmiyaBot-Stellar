"""OpenAI Responses 协议（``/v1/responses``）：请求体组装、响应解析与重试语义。"""

from __future__ import annotations

from typing import Any

import pytest

from stellar.config import LLMConfig
from stellar.core.billing import BillingStore
from stellar.core.contracts import ChatMessage, EffortProfile, ToolCall, ToolSpec
from stellar.core.errors import LLMError
from stellar.integrations.responses import (
    ResponsesClient,
    build_responses_request,
    parse_responses_response,
    resolve_responses_url,
    to_responses_input,
    to_responses_tools,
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


def test_resolve_responses_url() -> None:
    assert resolve_responses_url("") == "https://api.openai.com/v1/responses"
    assert resolve_responses_url("https://gw.test/v1") == "https://gw.test/v1/responses"
    assert resolve_responses_url("https://gw.test/v1/responses") == "https://gw.test/v1/responses"


def test_to_responses_tools_are_flattened() -> None:
    assert to_responses_tools([_TOOL]) == [
        {
            "type": "function",
            "name": "amiya_search",
            "description": "查干员资料",
            "parameters": _TOOL.parameters,
        }
    ]


def test_to_responses_input_instructions_images_and_tools() -> None:
    messages = [
        ChatMessage(role="system", content="你是阿米娅"),
        ChatMessage(role="system", content="本轮补充"),
        ChatMessage(role="user", content="看图\r\n", images=["data:image/png;base64,QUJD"]),
        ChatMessage(
            role="assistant",
            content="查一下",
            tool_calls=[
                ToolCall(
                    id="fc_1",
                    name="amiya_search",
                    arguments={"query": "银灰"},
                    extra_content={"responses_reasoning": [{"type": "reasoning", "id": "rs_1", "summary": []}]},
                )
            ],
        ),
        ChatMessage(role="tool", tool_call_id="fc_1", name="amiya_search", content='{"ok": true}'),
    ]

    instructions, items = to_responses_input(messages)

    assert instructions == "你是阿米娅"
    assert items[0] == {"role": "system", "content": "本轮补充"}
    assert items[1] == {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "看图\n"},
            {"type": "input_image", "image_url": "data:image/png;base64,QUJD"},
        ],
    }
    assert items[2] == {"type": "reasoning", "id": "rs_1", "summary": []}
    assert items[3] == {"role": "assistant", "content": "查一下"}
    assert items[4] == {
        "type": "function_call",
        "call_id": "fc_1",
        "name": "amiya_search",
        "arguments": '{"query": "银灰"}',
    }
    assert items[5] == {"type": "function_call_output", "call_id": "fc_1", "output": '{"ok": true}'}


def test_build_responses_request_options() -> None:
    cfg = LLMConfig(provider="responses", temperature=0.4, max_tokens=0, stop_sequences=["STOP"])
    plain = build_responses_request("gpt-5", [ChatMessage(role="user", content="hi")], [_TOOL], cfg)
    assert "stop" not in plain
    assert "max_output_tokens" not in plain
    assert plain["temperature"] == 0.4
    assert plain["tool_choice"] == "auto"

    reasoning_cfg = LLMConfig(
        provider="responses",
        max_tokens=2048,
        thinking="enabled",
        reasoning_effort="max",
        extra_body={"store": False, "input": "ignored"},
    )
    req = build_responses_request("gpt-5", [ChatMessage(role="user", content="hi")], [], reasoning_cfg)
    assert req["max_output_tokens"] == 2048
    assert req["reasoning"] == {"effort": "high"}
    assert "temperature" not in req
    assert req["store"] is False
    assert isinstance(req["input"], list)

    off = build_responses_request(
        "gpt-5",
        [ChatMessage(role="user", content="hi")],
        [],
        reasoning_cfg,
        effort=EffortProfile(thinking="disabled"),
    )
    assert "reasoning" not in off
    assert off["temperature"] == 0.3


def test_parse_responses_response_output_reasoning_tools_and_usage() -> None:
    parsed = parse_responses_response(
        {
            "status": "completed",
            "output": [
                {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "思考"}]},
                {"type": "message", "content": [{"type": "output_text", "text": "结果"}]},
                {"type": "function_call", "call_id": "fc_1", "name": "amiya_search", "arguments": '{"q": "x"}'},
            ],
            "usage": {
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "input_tokens_details": {"cached_tokens": 40},
                "output_tokens_details": {"reasoning_tokens": 20},
            },
        }
    )

    assert parsed.text == "结果"
    assert parsed.reasoning == "思考"
    assert parsed.finish_reason == "tool_calls"
    assert parsed.tool_calls[0].id == "fc_1"
    assert parsed.tool_calls[0].arguments == {"q": "x"}
    assert parsed.tool_calls[0].extra_content["responses_reasoning"] == [
        {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "思考"}]}
    ]
    assert parsed.usage == {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "cache_hit_tokens": 40,
        "cache_miss_tokens": 60,
        "reasoning_tokens": 20,
    }


def test_parse_responses_incomplete_and_errors() -> None:
    incomplete = parse_responses_response(
        {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "半截"}]}],
        }
    )
    assert incomplete.finish_reason == "length"

    with pytest.raises(LLMError):
        parse_responses_response({"status": "failed", "error": {"message": "boom"}, "output": []})
    with pytest.raises(LLMError):
        parse_responses_response("bad")
    with pytest.raises(LLMError):
        parse_responses_response({"status": "completed"})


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
) -> tuple[ResponsesClient, _FakeHttp, BillingStore | None]:
    cfg = LLMConfig(provider="responses", max_retries=overrides.pop("max_retries", 1), **overrides)
    store = BillingStore(tmp_path) if tmp_path is not None else None
    client = ResponsesClient(api_key="sk-resp", model="gpt-5", base_url="https://gw.test/v1", cfg=cfg, billing=store)
    fake = _FakeHttp(steps)
    client._client = fake
    return client, fake, store


async def test_responses_client_headers_retry_and_billing(tmp_path: Any) -> None:
    real_client = ResponsesClient(api_key="sk-resp", model="gpt-5", base_url="https://gw.test/v1")
    try:
        assert real_client._client.headers["authorization"] == "Bearer sk-resp"
        assert real_client.request_target == "https://gw.test/v1/responses"
    finally:
        await real_client.aclose()

    client, fake, store = _client(
        [
            _FakeResponse(status_code=502, payload={"error": {"message": "bad gateway"}}),
            _FakeResponse(
                status_code=200,
                payload={
                    "status": "completed",
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
                    "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                },
            ),
        ],
        tmp_path=tmp_path,
        retry_base_s=0.01,
    )
    res = await client.complete([ChatMessage(role="user", content="hi")], [], timeout_s=5)
    assert res.text == "ok"
    assert res.attempts == 2
    assert res.wire["target"] == "https://gw.test/v1/responses"
    assert len(fake.calls) == 2
    assert store is not None
    assert len(list(store.rows())) == 2
    store.close()


async def test_responses_client_does_not_retry_4xx() -> None:
    client, fake, _ = _client(
        [_FakeResponse(status_code=401, payload={"error": {"message": "bad key"}})], max_retries=2
    )
    with pytest.raises(LLMError) as excinfo:
        await client.complete([ChatMessage(role="user", content="hi")], [], timeout_s=5)
    assert "bad key" in str(excinfo.value)
    assert len(fake.calls) == 1
    await client.aclose()
    assert fake.closed is True
