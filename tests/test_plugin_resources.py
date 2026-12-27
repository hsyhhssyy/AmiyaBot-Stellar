"""具名 MCP 数据 / 图片读取，不访问真实服务器。"""

from __future__ import annotations

import asyncio

import httpx2
import pytest

import stellar.integrations.mcp.resources as resources
from stellar.config import ServerConfig
from stellar.integrations.mcp.resources import MCPResourceClient


def _client(monkeypatch, handler, *, timeout_ms=1000):
    def make(config, auth_token):
        assert config.name == "local" and auth_token == "fake"
        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            headers={"Authorization": f"Bearer {auth_token}"},
        )

    monkeypatch.setattr(resources, "make_http_client", make)
    return MCPResourceClient(
        [
            ServerConfig(name="local", url="https://kb.test/base/mcp/?secret=unused", timeout_ms=timeout_ms),
            ServerConfig(name="off", url="https://other.test/mcp", enabled=False),
        ],
        "fake",
    )


async def test_merge_concurrent_json_gets_and_revalidate_etag(monkeypatch):
    calls = []

    async def handle(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer fake"
        assert request.url.raw_path == b"/base/api/v1/test?a=1"
        if len(calls) == 1:
            assert "if-none-match" not in request.headers
            return httpx2.Response(200, json={"items": [1]}, headers={"ETag": '"abc"', "Cache-Control": "no-cache"})
        assert request.headers["if-none-match"] == '"abc"'
        if len(calls) == 2:
            return httpx2.Response(304)
        return httpx2.Response(200, json={"items": [2]})

    client = _client(monkeypatch, handle)
    a, b = await asyncio.gather(
        client.get_json("local", "/api/v1/test?a=1"),
        client.get_json("local", "/base/api/v1/test?a=1"),
    )
    a["items"].append(3)
    assert len(calls) == 1 and b == {"items": [1]}
    assert await client.get_json("local", "https://kb.test/base/api/v1/test?a=1") == b
    assert await client.get_json("local", "/api/v1/test?a=1") == {"items": [2]}
    await client.aclose()


async def test_no_store_and_bounded_image_cache(monkeypatch):
    monkeypatch.setattr(resources, "_MAX_CACHE", 3)
    history = []

    def handle(request):
        history.append((request.url.raw_path, request.headers.get("if-modified-since")))
        policy = "no-store" if "private" in request.url.path else "no-cache"
        return httpx2.Response(200, content=b"ok", headers={"Cache-Control": policy, "Last-Modified": "time"})

    client = _client(monkeypatch, handle)
    for path in ["/private", "/private", "/a%23.png", "/a%23.png", "/b", "/a%23.png"]:
        assert await client.get_bytes("local", path) == b"ok"
    assert history[3] == (b"/base/a%23.png", "time")
    assert [modified for _, modified in history] == [None, None, None, "time", None, None]
    await client.aclose()


async def test_never_follows_redirect_or_sends_token_outside_named_server(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request.url)
        return httpx2.Response(302, headers={"location": "https://elsewhere.test"})

    client = _client(monkeypatch, handle)
    for path in (
        "//elsewhere.test/hi",
        "https://kb.test.evil/base/hi",
        "http://kb.test/base/hi",
        "https://kb.test/admin",
        "https://user@kb.test/base/file",
        "https://kb.test:999/base/file",
        "/%2e%2e/admin",
        "/x%5cy",
        "relative",
    ):
        with pytest.raises(ValueError):
            await client.get_bytes("local", path)
    with pytest.raises(KeyError):
        await client.get_json("off", "/x")
    with pytest.raises(httpx2.HTTPStatusError):
        await client.get_bytes("local", "/redirect")
    assert calls == [httpx2.URL("https://kb.test/base/redirect")]
    await client.aclose()


async def test_cancelled_consumer_does_not_break_other_readers(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def handle(request):
        requests.append(request)
        started.set()
        await release.wait()
        return httpx2.Response(200, content=b"ok")

    client = _client(monkeypatch, handle)
    first = asyncio.create_task(client.get_bytes("local", "/file"))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(client.get_bytes("local", "/file"))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second == b"ok" and len(requests) == 1
    await client.aclose()
    with pytest.raises(RuntimeError):
        await client.get_bytes("local", "/file")


async def test_timeout_and_size_failure_are_retryable(monkeypatch):
    monkeypatch.setattr(resources, "_MAX_BODY", 3)
    actions = iter(["wait", "large", "ok"])

    async def handle(request):
        mode = next(actions)
        if mode == "wait":
            await asyncio.Event().wait()
        return httpx2.Response(200, content=mode.encode())

    client = _client(monkeypatch, handle, timeout_ms=30)
    with pytest.raises(TimeoutError):
        await client.get_bytes("local", "/file")
    with pytest.raises(ValueError):
        await client.get_bytes("local", "/file")
    assert await client.get_bytes("local", "/file") == b"ok"
    await client.aclose()


async def test_public_asset_link_uses_only_configured_private_host(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx2.Response(200, content=b"asset", headers={"ETag": "a"})
        assert request.headers.get("if-none-match") == "a"
        return httpx2.Response(304)

    client = _client(monkeypatch, handle)
    source = "https://public.example/sprites/a%23b.png?variant=1"
    assert await client.get_asset("local", source) == b"asset"
    assert await client.get_asset("local", "/base/sprites/a%23b.png?variant=1") == b"asset"
    assert [str(request.url) for request in calls] == ["https://kb.test/base/sprites/a%23b.png?variant=1"] * 2
    for link in ("ftp://external.test/file", "https://user:pass@external.test/file", "//external.test/file"):
        with pytest.raises(ValueError):
            await client.get_asset("local", link)
    assert len(calls) == 2
    await client.aclose()
