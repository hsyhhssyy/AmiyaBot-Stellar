"""多模态（图片输入）测试：抓取、序列化、模型切换、链路行为。"""

from __future__ import annotations

import base64
from typing import Any

import pytest

from stellar.agent.agent import AgentResult
from stellar.config import ImageConfig
from stellar.core.contracts import ChatMessage, RequestContext
from stellar.integrations.llm import OpenAICompatibleClient, to_openai_messages

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()


# --------------------------------------------------------------------------- #
# 1. 消息序列化
# --------------------------------------------------------------------------- #
def test_text_message_keeps_plain_string() -> None:
    """纯文本消息仍然是字符串 content（不改变既有行为）。"""
    payload = to_openai_messages([ChatMessage(role="user", content="你好")])

    assert payload == [{"role": "user", "content": "你好"}]


def test_image_message_becomes_content_parts() -> None:
    """带图消息转成 text + image_url 片段数组。"""
    payload = to_openai_messages(
        [ChatMessage(role="user", content="这是什么干员？", images=[PNG_DATA_URL])]
    )

    content = payload[0]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "这是什么干员？"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_image_only_message_omits_empty_text_part() -> None:
    """只有图片时不要塞空的 text 片段（部分端点会因此 400）。"""
    payload = to_openai_messages([ChatMessage(role="user", content="", images=[PNG_DATA_URL])])

    content = payload[0]["content"]
    assert isinstance(content, list)
    assert [part["type"] for part in content] == ["image_url"]


# --------------------------------------------------------------------------- #
# 2. 模型切换
# --------------------------------------------------------------------------- #
class _RecordingCompletions:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)

        class _Msg:
            content = "收到"
            tool_calls = None

        class _Choice:
            message = _Msg()
            finish_reason = "stop"

        class _Resp:
            choices = [_Choice()]

        return _Resp()


@pytest.mark.asyncio
async def test_vision_model_is_used_only_when_images_present() -> None:
    """有图走视觉模型，无图仍走主模型。"""
    client = OpenAICompatibleClient(
        api_key="k", model="text-model", base_url="http://127.0.0.1:1/v1", vision_model="vision-model"
    )
    recorder = _RecordingCompletions()
    client._client.chat.completions.create = recorder.create  # type: ignore[attr-defined]

    await client.complete([ChatMessage(role="user", content="hi")], [], timeout_s=5)
    await client.complete(
        [ChatMessage(role="user", content="看图", images=[PNG_DATA_URL])], [], timeout_s=5
    )

    assert [r["model"] for r in recorder.requests] == ["text-model", "vision-model"]
    await client.aclose()


@pytest.mark.asyncio
async def test_without_vision_model_images_fall_back_to_main_model() -> None:
    """未配置视觉模型时沿用主模型，不报错。"""
    client = OpenAICompatibleClient(api_key="k", model="text-model", base_url="http://127.0.0.1:1/v1")
    recorder = _RecordingCompletions()
    client._client.chat.completions.create = recorder.create  # type: ignore[attr-defined]

    await client.complete(
        [ChatMessage(role="user", content="看图", images=[PNG_DATA_URL])], [], timeout_s=5
    )

    assert recorder.requests[0]["model"] == "text-model"
    await client.aclose()


# --------------------------------------------------------------------------- #
# 3. 图片抓取
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, status_code: int = 200, content: bytes = PNG_BYTES, content_type: str = "image/png"):
        self.status_code = status_code
        self.content = content
        self.headers = {"content-type": content_type}


class _FakeHttp:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def get(self, url: str) -> _FakeResponse:
        return self._response

    async def aclose(self) -> None:
        return None


def _fetcher_with(response: _FakeResponse, cfg: ImageConfig | None = None):
    from stellar.integrations.media import HttpImageFetcher

    fetcher = HttpImageFetcher(cfg or ImageConfig())
    fetcher._client = _FakeHttp(response)  # type: ignore[assignment]
    return fetcher


@pytest.mark.asyncio
async def test_fetch_returns_data_url() -> None:
    data_url = await _fetcher_with(_FakeResponse()).fetch("https://example.com/a.png")

    assert data_url is not None
    assert data_url.startswith("data:image/png;base64,")
    assert base64.b64decode(data_url.split(",", 1)[1]) == PNG_BYTES


@pytest.mark.asyncio
async def test_fetch_rejects_non_image_content_type() -> None:
    """CDN 返回错误页（text/html）时不能被当成图片喂给模型。"""
    fetcher = _fetcher_with(_FakeResponse(content_type="text/html"))

    assert await fetcher.fetch("https://example.com/a") is None


@pytest.mark.asyncio
async def test_fetch_rejects_oversize_image() -> None:
    fetcher = _fetcher_with(_FakeResponse(), ImageConfig(max_bytes=10))

    assert await fetcher.fetch("https://example.com/a.png") is None


@pytest.mark.asyncio
async def test_fetch_rejects_non_200_and_bad_scheme() -> None:
    fetcher = _fetcher_with(_FakeResponse(status_code=404))

    assert await fetcher.fetch("https://example.com/a.png") is None
    assert await fetcher.fetch("file:///etc/passwd") is None


@pytest.mark.asyncio
async def test_fetch_many_respects_max_images() -> None:
    fetcher = _fetcher_with(_FakeResponse(), ImageConfig(max_images=2))

    images = await fetcher.fetch_many([f"https://example.com/{i}.png" for i in range(5)])

    assert len(images) == 2


# --------------------------------------------------------------------------- #
# 4. Pipeline 链路
# --------------------------------------------------------------------------- #
class _StubFetcher:
    def __init__(self, urls: list[str]) -> None:
        self._urls = urls

    async def fetch(self, url: str) -> str | None:
        return self._urls[0] if self._urls else None

    async def fetch_many(self, urls: list[str]) -> list[str]:
        return list(self._urls)

    async def aclose(self) -> None:
        return None


class _RecordingAgent:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(
        self,
        *,
        session_key: str,
        user_text: str,
        history,
        images=(),
        style: str | None = None,
        group_memory: str | None = None,
        group_context: str | None = None,
        speak: bool = False,
        **_extra: Any,
    ) -> AgentResult:
        self.calls.append(
            {
                "key": session_key,
                "text": user_text,
                "images": list(images),
                "style": style,
                "group_memory": group_memory,
                "group_context": group_context,
            }
        )
        return AgentResult(text="我看到了，博士。", rounds=1)


def _ctx_with_image(text: str = "") -> RequestContext:
    ctx = RequestContext(
        text=text,
        user_id="u1",
        channel="group",
        channel_id="g1",
        has_image=True,
        image_urls=["https://example.com/a.png"],
    )
    return ctx


@pytest.mark.asyncio
async def test_pipeline_passes_images_to_agent(make_pipeline) -> None:
    """图片能取到 → 进入 Agent，且只带本轮图片。"""
    from stellar.conversation.pipeline import IMAGE_MEMORY_MARK

    agent = _RecordingAgent()
    pipeline = make_pipeline(agent, image_fetcher=_StubFetcher([PNG_DATA_URL]))
    ctx = _ctx_with_image("这是什么")

    await pipeline.handle(ctx)

    assert agent.calls[0]["images"] == [PNG_DATA_URL]
    assert agent.calls[0]["text"] == "这是什么"
    # 记忆里只留标记，不留 base64
    assert IMAGE_MEMORY_MARK in str(pipeline.memory.snapshot(ctx.session_key))


@pytest.mark.asyncio
async def test_pipeline_image_only_message_reaches_agent(make_pipeline) -> None:
    """只发图不写字，也应该进入 Agent（旧行为是直接回固定文案）。"""
    agent = _RecordingAgent()
    pipeline = make_pipeline(agent, image_fetcher=_StubFetcher([PNG_DATA_URL]))

    await pipeline.handle(_ctx_with_image(""))

    assert len(agent.calls) == 1
    assert agent.calls[0]["images"] == [PNG_DATA_URL]


@pytest.mark.asyncio
async def test_pipeline_falls_back_when_fetch_fails(make_pipeline) -> None:
    """取图失败 → 回固定文案，不调用 Agent。"""
    from stellar.conversation.pipeline import IMAGE_REPLY

    agent = _RecordingAgent()
    pipeline = make_pipeline(agent, image_fetcher=_StubFetcher([]))

    await pipeline.handle(_ctx_with_image(""))

    assert agent.calls == []
    assert pipeline.channel.sent == [IMAGE_REPLY]


@pytest.mark.asyncio
async def test_pipeline_respects_disabled_images(make_pipeline) -> None:
    """配置关闭图片后，即使有图也不进 Agent。"""
    from stellar.conversation.pipeline import IMAGE_REPLY

    agent = _RecordingAgent()
    pipeline = make_pipeline(
        agent, image_fetcher=_StubFetcher([PNG_DATA_URL]), image_cfg=ImageConfig(enabled=False)
    )

    await pipeline.handle(_ctx_with_image(""))

    assert agent.calls == []
    assert pipeline.channel.sent == [IMAGE_REPLY]


@pytest.mark.asyncio
async def test_agent_empty_reply_with_image_stays_silent(make_agent, behavior) -> None:
    """模型对图片返回空文本 → 保持空，由上层静默，不再补「我看不清这张图」。"""
    from tests.conftest import FakeLLMClient, text_response

    agent = make_agent(FakeLLMClient([text_response("")]))
    result = await agent.run(
        session_key="group:g1:u1", user_text="", history=[], images=[PNG_DATA_URL]
    )

    assert result.text == ""
