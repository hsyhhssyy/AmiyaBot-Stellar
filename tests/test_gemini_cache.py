"""Gemini 显式缓存：记账、续期、失败降级。

锁住四条性质：

1. 内容不够长就不发请求（平台 4096 token 门槛，发了也是 400）；
2. 同一份内容只建一次，创建失败的内容本进程里不再重试；
3. 请求走缓存时**不能**再带 ``systemInstruction`` / ``tools``，否则平台 400；
4. 缓存被服务端拒掉时退回普通请求，不让回答失败。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from stellar.config import LLMConfig
from stellar.core.contracts import ChatMessage
from stellar.integrations.gemini import GeminiClient, build_generate_request, to_gemini_contents
from stellar.integrations.gemini_cache import (
    MIN_CACHE_CHARS,
    CacheEntry,
    CacheStore,
    GeminiCache,
    cache_key,
)

LONG_SYSTEM = "阿米娅是罗德岛的公开领袖，也是很多感染者的容身之处。" * 200
assert len(LONG_SYSTEM) > MIN_CACHE_CHARS


def _expire_in(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class _Transport:
    """记录调用、按脚本返回状态的缓存传输层。"""

    def __init__(self, creates: list[tuple[int, dict[str, Any]]] | None = None,
                 renews: list[tuple[int, dict[str, Any]]] | None = None) -> None:
        self.creates = list(creates or [])
        self.renews = list(renews or [])
        self.create_calls: list[dict[str, Any]] = []
        self.renew_calls: list[tuple[str, dict[str, Any]]] = []

    async def create_cache(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.create_calls.append(payload)
        return self.creates.pop(0) if self.creates else (500, {})

    async def renew_cache(self, cache_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.renew_calls.append((cache_id, payload))
        return self.renews.pop(0) if self.renews else (500, {})


def _created(cache_id: str = "cache_1", seconds: float = 3600) -> tuple[int, dict[str, Any]]:
    return 200, {
        "cache_id": cache_id,
        "total_token_count": 4607,
        "expire_time": _expire_in(seconds),
    }


async def test_short_system_never_hits_the_api() -> None:
    """稳定段不到门槛时直接放弃：这一步挡掉的是每分钟一次的必然 400。"""
    transport = _Transport([_created()])
    cache = GeminiCache(transport, "gemini-3.8-flash")

    assert await cache.ensure("太短了") is None
    assert transport.create_calls == []


async def test_create_once_then_reuse() -> None:
    transport = _Transport([_created()])
    cache = GeminiCache(transport, "gemini-3.8-flash")

    first = await cache.ensure(LONG_SYSTEM)
    second = await cache.ensure(LONG_SYSTEM)

    assert first == second == "cache_1"
    assert len(transport.create_calls) == 1


async def test_create_failure_blocks_that_content() -> None:
    """创建失败后不再重试同一份内容：内容不足/模型不支持都是稳定失败。"""
    transport = _Transport([(400, {"error": {"message": "too short"}})])
    cache = GeminiCache(transport, "gemini-3.8-flash")

    assert await cache.ensure(LONG_SYSTEM) is None
    assert await cache.ensure(LONG_SYSTEM) is None
    assert len(transport.create_calls) == 1


async def test_renew_before_expiry() -> None:
    """快到期时续期而不是重建：重建要按全部 token 再付一次输入费。"""
    transport = _Transport([_created(seconds=120)], renews=[(200, {})])
    cache = GeminiCache(transport, "gemini-3.8-flash")

    assert await cache.ensure(LONG_SYSTEM) == "cache_1"  # 首次创建
    assert await cache.ensure(LONG_SYSTEM) == "cache_1"  # 剩余 120s，低于续期阈值
    assert len(transport.renew_calls) == 1
    assert transport.renew_calls[0][0] == "cache_1"
    # 续期后本地记账的过期时间必须跟着往后推，否则下一秒又来一次续期
    entry = cache._store.get(cache_key("gemini-3.8-flash", LONG_SYSTEM))
    assert entry is not None and entry.expire_at > datetime.now(UTC).timestamp() + 1000


async def test_forget_triggers_rebuild() -> None:
    transport = _Transport([_created("cache_1"), _created("cache_2")])
    cache = GeminiCache(transport, "gemini-3.8-flash")

    assert await cache.ensure(LONG_SYSTEM) == "cache_1"
    cache.forget("cache_1")
    assert await cache.ensure(LONG_SYSTEM) == "cache_2"


def test_store_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "gemini-cache.json"
    store = CacheStore(path)
    store.put(CacheEntry(key="k", cache_id="cache_x", tokens=10, expire_at=123.0))

    reloaded = CacheStore(path)
    entry = reloaded.get("k")

    assert entry is not None
    assert (entry.cache_id, entry.tokens) == ("cache_x", 10)


def test_broken_store_starts_empty(tmp_path: Path) -> None:
    """缓存文件坏了不该挡住启动——它只是加速手段。"""
    path = tmp_path / "gemini-cache.json"
    path.write_text("{not json", encoding="utf-8")

    assert CacheStore(path).entries() == []


def test_cached_request_drops_system_instruction_and_tools() -> None:
    """平台硬约束：带 cachedContent 时再传 systemInstruction / tools 会 400。"""
    messages = [
        ChatMessage(role="system", content="稳定段"),
        ChatMessage(role="system", content="本轮段"),
        ChatMessage(role="user", content="在吗"),
    ]

    plain = build_generate_request(LLMConfig(), messages, [])
    cached = build_generate_request(LLMConfig(), messages, [], cache_id="cache_1")

    assert "systemInstruction" in plain
    assert "cachedContent" not in plain
    assert cached["cachedContent"] == "cache_1"
    assert "systemInstruction" not in cached
    assert "tools" not in cached


def test_second_system_message_stays_after_history() -> None:
    """本轮段必须留在 contents 里（历史之后）：拼进 systemInstruction 会让前缀每轮断裂。"""
    system, contents = to_gemini_contents(
        [
            ChatMessage(role="system", content="稳定段"),
            ChatMessage(role="user", content="上一句"),
            ChatMessage(role="assistant", content="上一答"),
            ChatMessage(role="system", content="本轮段"),
            ChatMessage(role="user", content="这一句"),
        ]
    )

    assert system == "稳定段"
    assert [item["role"] for item in contents] == ["user", "model", "user"]
    assert "本轮段" in contents[-1]["parts"][0]["text"]
    assert contents[-1]["parts"][-1]["text"] == "这一句"


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers: dict[str, str] = {}
        self.text = "" if payload is None else str(payload)

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeHttp:
    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    def _take(self, method: str, url: str, json: Any, timeout: Any) -> _FakeResponse:
        self.calls.append({"method": method, "url": url, "json": json})
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    async def post(self, url: str, json: Any = None, timeout: Any = None) -> _FakeResponse:
        return self._take("POST", url, json, timeout)

    async def request(self, method: str, url: str, json: Any = None, timeout: Any = None) -> _FakeResponse:
        return self._take(method, url, json, timeout)

    async def aclose(self) -> None:
        return None


async def test_client_downgrades_when_cache_is_rejected() -> None:
    """服务端说缓存没了：清账、退回带 systemInstruction 的普通请求，而不是报错。"""
    cfg = LLMConfig(provider="astraflow_gemini", cache=True, max_retries=0)
    client = GeminiClient(api_key="sk-test", model="gemini-3.8-flash", base_url="https://gw.test/v1beta", cfg=cfg)
    fake = _FakeHttp(
        [
            _FakeResponse(200, {"cache_id": "cache_1", "total_token_count": 4607, "expire_time": _expire_in(3600)}),
            _FakeResponse(400, {"error": {"message": "cached content not found"}}),
            _FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "在的"}]}}]}),
        ]
    )
    client._client = fake

    response = await client.complete(
        [ChatMessage(role="system", content=LONG_SYSTEM), ChatMessage(role="user", content="在吗")],
        [],
        timeout_s=5,
    )

    assert response.text == "在的"
    assert fake.calls[0]["url"].endswith("/cachedContents")
    assert fake.calls[1]["json"]["cachedContent"] == "cache_1"
    assert "systemInstruction" in fake.calls[2]["json"]
    assert client.cache is not None
    assert client.cache._store.entries() == []


async def test_client_skips_cache_when_tools_present() -> None:
    """带工具的调用根本不进缓存分支：平台不允许，建了也用不上。"""
    cfg = LLMConfig(provider="astraflow_gemini", cache=True, max_retries=0)
    client = GeminiClient(api_key="sk-test", model="gemini-3.8-flash", base_url="https://gw.test/v1beta", cfg=cfg)
    fake = _FakeHttp([_FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})])
    client._client = fake

    from stellar.core.contracts import ToolSpec

    await client.complete(
        [ChatMessage(role="system", content=LONG_SYSTEM), ChatMessage(role="user", content="查一下")],
        [ToolSpec(name="search", description="查", parameters={"type": "object", "properties": {}})],
        timeout_s=5,
    )

    assert len(fake.calls) == 1
    assert fake.calls[0]["url"].endswith(":generateContent")
    assert "tools" in fake.calls[0]["json"]


__all__ = []
