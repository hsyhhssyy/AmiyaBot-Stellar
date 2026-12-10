"""报文采集：URL、请求/响应头与体、截断与凭据打码。

排障时「模型说了什么」解析后的字段就能答，但「发给谁、返回 401 还是 200、
体里写了什么」只有原始报文答得了。这里锁住三件事：

1. 凭据不进记录（Authorization / x-goog-api-key / Cookie 打码，URL 去掉查询串）；
2. 体积有上限（body 截断并注明原长）；
3. 采集按调用隔离（ContextVar），并发会话不会串数据。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from stellar.config import ServerConfig
from stellar.core import wire
from stellar.core.contracts import ToolResult
from stellar.integrations.mcp.client import _McpToolSession


def test_safe_url_strips_query_and_fragment() -> None:
    """key 常挂在查询串上：记录里只留 scheme/host/path。"""
    assert (
        wire.safe_url("https://api.test/v1/chat/completions?key=secret#frag")
        == "https://api.test/v1/chat/completions"
    )
    assert wire.safe_url("not a url") == "not a url"


def test_redact_headers_masks_credentials() -> None:
    headers = {
        "Authorization": "Bearer sk-123",
        "x-goog-api-key": "abc",
        "Content-Type": "application/json",
        "Cookie": "sid=1",
    }

    masked = wire.redact_headers(headers)

    assert masked["Authorization"] == "***"
    assert masked["x-goog-api-key"] == "***"
    assert masked["Cookie"] == "***"
    assert masked["Content-Type"] == "application/json"


def test_clip_text_marks_removed_chars() -> None:
    size, text = wire.clip_text("x" * (wire.WIRE_BODY_LIMIT + 50))

    assert size == wire.WIRE_BODY_LIMIT + 50
    assert len(text) < size
    assert "截断 50 字" in text


def test_attach_and_wire_of() -> None:
    exc = RuntimeError("boom")
    payload = {"request": {"url": "https://api.test/x"}}

    wire.attach(exc, payload)

    assert wire.wire_of(exc) is payload
    assert wire.wire_of(RuntimeError("other")) is None


@pytest.mark.asyncio
async def test_hooks_capture_request_and_response() -> None:
    """hooks 里读到的是真实发出/收回的报文，不是 SDK 解析后的字段。"""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"Content-Type": "application/json"}, json={"ok": True})

    data, token = wire.start("https://api.test/v1/chat/completions")
    try:
        wire.begin_attempt()
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            event_hooks={"request": [wire.on_request], "response": [wire.on_response]},
        ) as client:
            await client.post(
                "https://api.test/v1/chat/completions?key=secret",
                headers={"Authorization": "Bearer sk-1"},
                json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            )
        wire.close_attempt(1, ms=12)
    finally:
        wire.finish(token)

    request = data["request"]
    assert request["method"] == "POST"
    assert request["url"] == "https://api.test/v1/chat/completions"
    assert request["headers"]["authorization"] == "***"
    assert json.loads(request["body"])["model"] == "m"
    assert data["response"]["status"] == 200
    assert json.loads(data["response"]["body"]) == {"ok": True}
    assert data["attempts"] == [
        {
            "attempt": 1,
            "ms": 12,
            "status": 200,
            "url": "https://api.test/v1/chat/completions",
            "method": "POST",
            "error": "",
        }
    ]


@pytest.mark.asyncio
async def test_attempts_keep_summary_only() -> None:
    """重试三次就存三份 body，一条记录会被同一个请求撑爆：只有最后一次留全文。"""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="err")

    data, token = wire.start("https://api.test/x")
    try:
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            event_hooks={"request": [wire.on_request], "response": [wire.on_response]},
        ) as client:
            for attempt in (1, 2):
                wire.begin_attempt()
                await client.post("https://api.test/x", content="body-" + str(attempt))
                wire.close_attempt(attempt, ms=attempt, error="server_error")
    finally:
        wire.finish(token)

    assert len(data["attempts"]) == 2
    assert "body" not in data["attempts"][0]
    assert data["request"]["body"] == "body-2", "顶层只保留最后一次请求"
    assert data["response"]["status"] == 500


@pytest.mark.asyncio
async def test_hooks_ignore_outside_collection() -> None:
    """没有 start() 的请求不该被记录（否则进程里所有 HTTP 都会串进某条记录）。"""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="ok")

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler),
        event_hooks={"request": [wire.on_request], "response": [wire.on_response]},
    ) as client:
        response = await client.get("https://api.test/x")

    assert response.status_code == 200
    assert wire.current() is None


@pytest.mark.asyncio
async def test_mcp_result_carries_wire() -> None:
    """MCP 走 SDK：能记的是 JSON-RPC 级（地址/方法/参数/结果），不编造 HTTP 头。"""

    async def call_tool(name: str, arguments: dict[str, Any], read_timeout_seconds: float | None = None):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="材料：近卫双芯片 4 个")],
            is_error=False,
        )

    server = ServerConfig(name="amiya", url="https://mcp.test/call?token=secret")
    session = _McpToolSession(server, SimpleNamespace(call_tool=call_tool), None)

    result = await session.call("search", {"query": "银灰"}, timeout_s=2.0)

    assert isinstance(result, ToolResult)
    assert result.wire["protocol"] == "mcp"
    assert result.wire["method"] == "tools/call"
    assert result.wire["url"] == "https://mcp.test/call"
    assert result.wire["params"]["name"] == "search"
    assert result.wire["status"] == "ok"
    assert "近卫双芯片" in result.wire["result"]


@pytest.mark.asyncio
async def test_mcp_failure_attaches_wire_to_exception() -> None:
    """工具失败时异常上也要带地址与方法：否则只看到「超时」两个字。"""

    async def call_tool(name: str, arguments: dict[str, Any], read_timeout_seconds: float | None = None):
        raise RuntimeError("boom")

    server = ServerConfig(name="amiya", url="https://mcp.test/call")
    session = _McpToolSession(server, SimpleNamespace(call_tool=call_tool), None)

    with pytest.raises(RuntimeError) as caught:
        await session.call("search", {"query": "银灰"}, timeout_s=2.0)

    payload = wire.wire_of(caught.value)
    assert payload is not None
    assert payload["status"] == "failed"
    assert payload["url"] == "https://mcp.test/call"
