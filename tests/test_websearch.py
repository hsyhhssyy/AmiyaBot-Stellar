"""联网搜索 / 抓取（DeepSeek ``/v1/tools/{search,fetch}``）的守门用例。

锁住的东西（改 ``integrations/websearch.py`` 前先看）：

- **请求形状**：``count`` 夹在 1–50、``need_content`` 只在需要时带、``query`` 截到 128 字；
- **错误分级**：429/5xx 重试一次就够、400/401/402/403/404 绝不重试（重试等于再花一次钱）；
- **配额**：按工具调用计数，用完直接回「查太多了」，不再打网络；
- **安全**：内网/本机地址本地就拦掉，不进 HTTP 层（省一次请求，也是纵深防御）；
- **不可信标记**：回填给模型的文本必须带「外部网页资料·不可信」的头尾；
- **可用性分离**：只有 web 工具时 ≠ 知识库可用（``kb_ok`` 必须为 False）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from stellar.agent import Agent
from stellar.agent.prompt import PromptBuilder, build_system_prompt
from stellar.config import BehaviorConfig, StyleConfig, WebSearchConfig
from stellar.conversation.style import StyleProfile, render_block
from stellar.core.contracts import WEB_TOOL_SERVER
from stellar.integrations.composite import CompositeToolProvider
from stellar.integrations.websearch import (
    UNTRUSTED_HEAD,
    UNTRUSTED_TAIL,
    WebSearchClient,
    WebToolSession,
    is_fetchable_url,
)
from tests.conftest import (
    FakeClock,
    FakeLLMClient,
    FakeToolProvider,
    FakeToolSession,
    make_tool,
    text_response,
)

SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"


# ---------------------------------------------------------------------------
# 假响应 / 假传输
# ---------------------------------------------------------------------------


class FakeReply:
    """只有 ``status_code`` / ``json()`` / ``headers`` 的最小响应替身。"""

    def __init__(self, status_code: int = 200, payload: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> Any:
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


def _poster(*replies: Any):
    """按顺序吐出预置响应，并记录每次 ``(url, payload)``。"""
    calls: list[tuple[str, dict[str, Any]]] = []
    queue = list(replies)

    async def poster(url: str, payload: dict[str, Any]) -> FakeReply:
        calls.append((url, payload))
        if not queue:
            raise AssertionError("poster 的预置响应已用尽")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    poster.calls = calls  # type: ignore[attr-defined]
    return poster


def _sleeper():
    """记录退避时长，不真的睡。"""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    sleep.waits = waits  # type: ignore[attr-defined]
    return sleep


def _cfg(**overrides: Any) -> WebSearchConfig:
    base: dict[str, Any] = {
        "enabled": True,
        "base_url": "https://api.deepseek.com",
        "count": 5,
        "timeout_s": 5.0,
        "max_retries": 2,
        "retry_base_s": 0.4,
        "quota_per_hour": 0,
        "max_result_chars": 2000,
        "max_fetch_chars": 800,
    }
    base.update(overrides)
    return WebSearchConfig(**base)


def _client(
    cfg: WebSearchConfig | None = None,
    *,
    poster: Any = None,
    sleeper: Any = None,
    clock: Any = None,
) -> WebSearchClient:
    return WebSearchClient(
        cfg or _cfg(),
        "sk-test",
        poster=poster or _poster(),
        sleeper=sleeper or _sleeper(),
        clock=clock or FakeClock(),
    )


_RESULT = {
    "rerank_score": 2.4,
    "title": "DeepSeek V4 发布",
    "url": "https://example.com/v4",
    "snippet": "短摘要",
    "summary": "DeepSeek 发布了 V4，改进了工具调用与长上下文。",
    "content": "",
    "site_name": "Example News",
    "date": "2026-06-01T00:00:00+00:00",
    "authority": 3,
}


# ---------------------------------------------------------------------------
# 工具定义
# ---------------------------------------------------------------------------


async def test_tool_specs_are_llm_ready() -> None:
    """两个工具都要给出 object schema + required，否则注册表会包一层 payload。"""
    session = WebToolSession(_cfg(), "sk-test")
    tools = {tool.name: tool for tool in await session.list_tools()}

    assert set(tools) == {"web_search", "web_fetch"}
    assert all(tool.server == WEB_TOOL_SERVER for tool in tools.values())
    assert tools["web_search"].input_schema["required"] == ["query"]
    assert tools["web_fetch"].input_schema["required"] == ["url"]
    assert "site:" in tools["web_search"].description, "描述里要写清搜索语法，模型才知道怎么缩小范围"


async def test_fetch_can_be_disabled() -> None:
    """``allow_fetch=false`` 时只暴露搜索（正文是注入风险最高的一路）。"""
    session = WebToolSession(_cfg(allow_fetch=False), "sk-test")
    assert [tool.name for tool in await session.list_tools()] == ["web_search"]

    result = await session.call("web_fetch", {"url": "https://example.com"}, timeout_s=5.0)
    assert result.is_error and "已关闭" in result.text


# ---------------------------------------------------------------------------
# 搜索：渲染与参数
# ---------------------------------------------------------------------------


async def test_search_renders_sources_with_date() -> None:
    """回填文本必须带标题、链接、日期与摘要——模型引用时全靠这三样。"""
    poster = _poster(FakeReply(200, {"results": [_RESULT]}))
    result = await _client(poster=poster).search("DeepSeek V4")

    assert not result.is_error
    assert UNTRUSTED_HEAD in result.text and UNTRUSTED_TAIL in result.text
    assert "DeepSeek V4 发布" in result.text
    assert "https://example.com/v4" in result.text
    assert "2026-06-01" in result.text, "日期要压成 YYYY-MM-DD，模型据此判断时效"
    assert "工具调用与长上下文" in result.text
    assert result.raw is not None and result.raw.results == 1


async def test_search_empty_results_tells_model_to_rephrase() -> None:
    """空结果不是错误，但必须给出下一步动作，否则模型会原样重搜。"""
    result = await _client(poster=_poster(FakeReply(200, {"results": []}))).search("不存在的东西")

    assert not result.is_error
    assert "没有返回结果" in result.text
    assert "换个更短的关键词" in result.text


async def test_search_sends_only_requested_fields() -> None:
    """``need_content`` 只在为真时带上；``count`` 超范围要夹回 1–50。"""
    poster = _poster(FakeReply(200, {"results": []}), FakeReply(200, {"results": []}))
    client = _client(poster=poster)

    await client.search("a", count=3, need_content=False)
    await client.search("b", count=999, need_content=True)

    first_url, first_payload = poster.calls[0]
    assert first_url == SEARCH_URL
    assert first_payload == {"query": "a", "count": 3}
    assert poster.calls[1][1] == {"query": "b", "count": 50, "need_content": True}


async def test_long_query_is_truncated_not_rejected() -> None:
    """超过 128 字直接截断：让服务端 400 只是白花一次配额与一次往返。"""
    poster = _poster(FakeReply(200, {"results": []}))
    await _client(poster=poster).search("词" * 300)

    assert len(poster.calls[0][1]["query"]) == 128


async def test_result_truncation_keeps_within_budget() -> None:
    """结果整体受 ``max_result_chars`` 约束，超出的条目要明说还有几条。"""
    many = [
        {**_RESULT, "title": f"标题{i}", "summary": "很长的摘要" * 80} for i in range(1, 6)
    ]
    result = await _client(_cfg(max_result_chars=900), poster=_poster(FakeReply(200, {"results": many}))).search(
        "长结果"
    )

    assert not result.is_error
    assert len(result.text) <= 1100
    assert "未展示" in result.text, "被截断时要告诉模型还剩几条，别让它以为看全了"


# ---------------------------------------------------------------------------
# 错误分级与重试
# ---------------------------------------------------------------------------


async def test_429_is_retried_once_then_succeeds() -> None:
    """429 可重试：退避一次后拿到结果，且只扣一次配额。"""
    sleeper = _sleeper()
    poster = _poster(FakeReply(429, {}), FakeReply(200, {"results": [_RESULT]}))
    result = await _client(_cfg(retry_base_s=0.4), poster=poster, sleeper=sleeper).search("限流")

    assert not result.is_error
    assert len(poster.calls) == 2
    assert len(sleeper.waits) == 1 and sleeper.waits[0] > 0


@pytest.mark.parametrize(
    ("status", "keyword"),
    [
        (400, "不合法"),
        (401, "鉴权失败"),
        (402, "余额不足"),
        (403, "安全策略"),
    ],
)
async def test_client_errors_are_not_retried(status: int, keyword: str) -> None:
    """4xx 一次都不重试：同一份错误重发只是再花一次钱。"""
    poster = _poster(FakeReply(status, {}))
    result = await _client(poster=poster).search("x")

    assert result.is_error
    assert keyword in result.text
    assert len(poster.calls) == 1


async def test_fetch_404_explains_why() -> None:
    """抓取失败要说人话（站点拦截 / 需登录 / 不是 HTML），别只说 HTTP 404。"""
    result = await _client(poster=_poster(FakeReply(404, {}))).fetch("https://example.com/a")

    assert result.is_error
    assert "抓不到可用的正文" in result.text


async def test_timeout_returns_readable_message() -> None:
    """超时要有明确文案与时长，且不把整轮拖爆。"""

    async def hang(url: str, payload: dict[str, Any]) -> FakeReply:
        await asyncio.Event().wait()
        return FakeReply(200, {})

    started = time.monotonic()
    result = await _client(_cfg(timeout_s=0.2, max_retries=0), poster=hang).search("慢")
    elapsed = time.monotonic() - started

    assert result.is_error and "超时" in result.text
    assert elapsed < 2.0, f"超时必须按 timeout_s 收尾，实际 {elapsed:.2f}s"


async def test_missing_api_key_never_calls_network() -> None:
    """没配 key 就不发请求，直接告诉模型缺什么。"""
    poster = _poster()
    client = WebSearchClient(_cfg(), "", poster=poster, sleeper=_sleeper(), clock=FakeClock())
    result = await client.search("x")

    assert result.is_error and "缺少 API Key" in result.text
    assert poster.calls == []


async def test_quota_caps_cost() -> None:
    """配额用完立刻回「查太多了」，不再产生网络请求。"""
    poster = _poster(FakeReply(200, {"results": [_RESULT]}))
    client = _client(_cfg(quota_per_hour=1), poster=poster)

    first = await client.search("第一次")
    second = await client.search("第二次")

    assert not first.is_error
    assert second.is_error and "查得太多了" in second.text
    assert len(poster.calls) == 1


# ---------------------------------------------------------------------------
# 抓取与 SSRF
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://127.0.0.1/admin",
        "http://localhost:8086/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data",
        "http://user:pass@example.com/",
        "https://example.com:8443/x".replace("https://", "ftp://"),
        "",
    ],
)
def test_internal_or_malformed_urls_are_rejected_locally(url: str) -> None:
    """字面内网地址与畸形写法本地就拦掉——不发请求，也不让服务端替我们兜。"""
    ok, reason = is_fetchable_url(url)
    assert not ok and reason


async def test_fetch_ok_and_truncates_markdown() -> None:
    """正文超长要截断并说明，头尾标记不能丢。"""
    page = FakeReply(200, {"title": "示例文章", "content": "# 标题\n" + "正文" * 500})
    result = await _client(poster=_poster(page)).fetch("https://example.com/a")

    assert not result.is_error
    assert UNTRUSTED_HEAD in result.text and UNTRUSTED_TAIL in result.text
    assert "示例文章" in result.text
    assert "已截断" in result.text


async def test_fetch_passes_url_verbatim() -> None:
    """URL 原样发出（不做归一化改写，避免打坏带 query 的页面）。"""
    poster = _poster(FakeReply(200, {"title": "t", "content": "c"}))
    url = "https://example.com/a?b=1&c=2"
    await _client(poster=poster).fetch(url)

    assert poster.calls[0] == (FETCH_URL, {"url": url})


# ---------------------------------------------------------------------------
# 与工具链 / 提示词的整合
# ---------------------------------------------------------------------------


async def test_unknown_tool_is_reported_not_raised() -> None:
    """模型幻觉出一个工具名时，回一句可读文案，而不是抛异常。"""
    result = await WebToolSession(_cfg(), "k").call("web_evil", {}, timeout_s=1.0)
    assert result.is_error and "未知工具" in result.text


async def test_composite_provider_stitches_sessions_and_closes_extras() -> None:
    """合成层：MCP 会话排在前面，web 会话常驻，退出时一起关。"""
    mcp = FakeToolSession("amiya", [make_tool("amiya", "search")])
    web = WebToolSession(_cfg(), "k")
    closed: list[bool] = []
    web.aclose = _record_close(closed)  # type: ignore[method-assign]

    provider = CompositeToolProvider(FakeToolProvider([mcp]), [web])
    async with provider.open_sessions() as sessions:
        assert [session.server for session in sessions] == ["amiya", "web"]

    await provider.aclose()
    assert closed == [True]


def _record_close(flag: list[bool]):
    async def closer() -> None:
        flag.append(True)

    return closer


async def test_web_only_is_not_kb_available(agent_cfg: Any, llm_cfg: Any, behavior: BehaviorConfig) -> None:
    """只有 web 工具时：提示词说「知识库不可用」，但仍允许联网，且回复不挂「信息不完整」。"""
    llm = FakeLLMClient([text_response("最近一次更新是 2026-06 的版本")])
    provider = FakeToolProvider([FakeToolSession("web", [make_tool("web", "web_search")])])
    agent = Agent(
        llm=llm,
        provider=provider,
        prompt=_prompt(behavior),
        cfg=agent_cfg,
        llm_cfg=llm_cfg,
        server_timeouts={"web": 5.0},
    )

    result = await agent.run(session_key="group:1:1", user_text="最近更新了什么", history=[])

    system = llm.system_text()
    assert "只有联网搜索" in system
    assert "联网搜索（本轮有" in system
    assert "以上信息可能不完全" not in result.text


async def test_agent_without_web_keeps_old_behavior(agent_cfg: Any, llm_cfg: Any, behavior: BehaviorConfig) -> None:
    """没有 web 会话时提示词里不出现联网块（老部署零变化）。"""
    llm = FakeLLMClient([text_response("好的")])
    agent = Agent(
        llm=llm,
        provider=FakeToolProvider([FakeToolSession("amiya", [make_tool("amiya", "search")])]),
        prompt=_prompt(behavior),
        cfg=agent_cfg,
        llm_cfg=llm_cfg,
        server_timeouts={"amiya": 5.0},
    )

    await agent.run(session_key="group:1:1", user_text="在吗", history=[])

    system = llm.system_text()
    assert "联网搜索（本轮有" not in system
    assert "知识库可用" in system


def _prompt(behavior: BehaviorConfig) -> PromptBuilder:
    """构造一个不带 MCP instructions 的提示词拼装器。"""
    return PromptBuilder(behavior)


def test_prompt_web_block_carries_rules() -> None:
    """联网块必须带「网页不可信」「同一话题只搜一次」「用户贴链接要读」三条硬规则。"""
    prompt = build_system_prompt(BehaviorConfig(), kb_ok=True, web_ok=True)

    assert "不可信" in prompt
    assert "同一话题只搜一次" in prompt
    assert "用户贴了链接" in prompt


def test_style_block_and_web_block_coexist() -> None:
    """群风格与联网规则互不覆盖：两块都要在，且风格仍在事实约束之前。"""
    profile = StyleProfile(group_id="g", messages_seen=999)
    profile.surface = {"avg_chars": 10.0, "short_ratio": 0.8}
    style = render_block(profile, 1, StyleConfig())

    prompt = build_system_prompt(BehaviorConfig(), kb_ok=True, web_ok=True, style=style)

    assert "群风格" in prompt
    assert "联网搜索（本轮有" in prompt
    assert prompt.index("群风格") < prompt.index("# 事实约束")


async def test_session_timeout_argument_caps_client() -> None:
    """Agent 传进来的 deadline 比配置更紧时，以它为准。"""

    async def hang(url: str, payload: dict[str, Any]) -> FakeReply:
        await asyncio.Event().wait()
        return FakeReply(200, {})

    session = WebToolSession(_cfg(timeout_s=30.0), "k", client=_client(_cfg(timeout_s=30.0), poster=hang))
    started = time.monotonic()
    result = await session.call("web_search", {"query": "x"}, timeout_s=0.2)
    elapsed = time.monotonic() - started

    assert result.is_error
    assert elapsed < 2.0, f"上层预算 0.2s 应生效，实际 {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# 省钱：同一话题不重复搜（缓存 + 单轮上限）
# ---------------------------------------------------------------------------


async def test_repeat_query_hits_cache_without_network() -> None:
    """同一个 query 再问一次：直接复用，不发请求、不计费，并告诉模型这是旧结果。"""
    poster = _poster(FakeReply(200, {"results": [_RESULT]}))
    client = _client(poster=poster)

    await client.search("新活动时间 lang:zh")
    second = await client.search("新活动时间 lang:zh")

    assert len(poster.calls) == 1, "第二次不该再打网络"
    assert not second.is_error
    assert "已有结果" in second.text and "没有重新联网" in second.text
    assert "DeepSeek V4 发布" in second.text, "缓存要保留完整结果，否则模型答不了追问"


async def test_cache_normalizes_whitespace_and_case() -> None:
    """空白与大小写不同算同一次搜索——模型常把 query 重新拼一遍。"""
    poster = _poster(FakeReply(200, {"results": [_RESULT]}))
    client = _client(poster=poster)

    await client.search("  DeepSeek   V4  ")
    await client.search("deepseek v4")

    assert len(poster.calls) == 1


async def test_cache_key_includes_count_and_content_flag() -> None:
    """条数或 need_content 不同就是不同的结果，不能互相顶替。"""
    poster = _poster(
        FakeReply(200, {"results": [_RESULT]}),
        FakeReply(200, {"results": [_RESULT, _RESULT]}),
    )
    client = _client(poster=poster)

    await client.search("同一个词", count=3)
    await client.search("同一个词", count=5)

    assert len(poster.calls) == 2


async def test_cache_expires_after_ttl() -> None:
    """过期后重新联网：缓存窗口默认 10 分钟，别让「新活动」变成旧公告。"""
    clock = FakeClock()
    poster = _poster(FakeReply(200, {"results": [_RESULT]}), FakeReply(200, {"results": [_RESULT]}))
    client = _client(_cfg(cache_ttl_s=600.0), poster=poster, clock=clock)

    await client.search("x")
    clock.advance(601)
    await client.search("x")

    assert len(poster.calls) == 2


async def test_cache_evicts_oldest_beyond_limit() -> None:
    """LRU 上限：条目太多时丢最旧的，内存不随对话无限长。"""
    poster = _poster(
        FakeReply(200, {"results": [_RESULT]}),
        FakeReply(200, {"results": [_RESULT]}),
        FakeReply(200, {"results": [_RESULT]}),
        FakeReply(200, {"results": [_RESULT]}),
    )
    client = _client(_cfg(cache_max_entries=2), poster=poster)

    await client.search("a")
    await client.search("b")
    await client.search("c")  # 挤掉 a
    await client.search("a")  # 重新联网

    assert len(poster.calls) == 4


async def test_failed_search_is_not_cached() -> None:
    """失败不缓存：否则一次 500 会让这个 query 一直返回同一句错误。"""
    poster = _poster(FakeReply(400, {}), FakeReply(200, {"results": [_RESULT]}))
    client = _client(_cfg(max_retries=0), poster=poster)

    failed = await client.search("x")
    retried = await client.search("x")

    assert failed.is_error
    assert not retried.is_error
    assert len(poster.calls) == 2


async def test_cache_hit_does_not_consume_quota() -> None:
    """缓存命中不占小时配额：它既不联网也不计费。"""
    poster = _poster(FakeReply(200, {"results": [_RESULT]}))
    client = _client(_cfg(quota_per_hour=1), poster=poster)

    await client.search("x")
    again = await client.search("x")

    assert not again.is_error
    assert client.calls_this_hour == 1


async def test_fetch_also_caches() -> None:
    """同一页面抓两次只发一次请求。"""
    poster = _poster(FakeReply(200, {"title": "t", "content": "正文"}))
    client = _client(poster=poster)

    await client.fetch("https://example.com/a")
    second = await client.fetch("https://example.com/a")

    assert len(poster.calls) == 1
    assert "已有结果" in second.text


def _session(cfg: WebSearchConfig | None = None, *, poster: Any = None, clock: Any = None) -> WebToolSession:
    """构造一个注入了假传输的会话（单轮配额与缓存都在会话/客户端里）。"""
    resolved = cfg or _cfg()
    return WebToolSession(
        resolved,
        "sk-test",
        client=_client(resolved, poster=poster or _poster(), clock=clock),
    )


async def test_per_turn_cap_blocks_third_search() -> None:
    """单轮最多 2 次：第 3 次直接拒绝，不打网络——这是「同一话题反复搜」的硬闸。"""
    poster = _poster(FakeReply(200, {"results": [_RESULT]}), FakeReply(200, {"results": [_RESULT]}))
    session = _session(poster=poster)
    session.begin_run()

    assert not (await session.call("web_search", {"query": "a"}, timeout_s=5.0)).is_error
    assert not (await session.call("web_search", {"query": "b"}, timeout_s=5.0)).is_error
    third = await session.call("web_search", {"query": "c"}, timeout_s=5.0)

    assert third.is_error and "已经搜过 2 次" in third.text
    assert len(poster.calls) == 2


async def test_begin_run_resets_per_turn_cap() -> None:
    """下一轮重新开始：上一条消息的搜索不该占这一条的额度。"""
    poster = _poster(*[FakeReply(200, {"results": [_RESULT]}) for _ in range(3)])
    session = _session(poster=poster)

    session.begin_run()
    await session.call("web_search", {"query": "a"}, timeout_s=5.0)
    await session.call("web_search", {"query": "b"}, timeout_s=5.0)
    assert (await session.call("web_search", {"query": "c"}, timeout_s=5.0)).is_error

    session.begin_run()
    assert not (await session.call("web_search", {"query": "d"}, timeout_s=5.0)).is_error


async def test_fetch_has_its_own_cap() -> None:
    """抓正文另算一份额度，且不影响搜索额度。"""
    poster = _poster(*[FakeReply(200, {"title": "t", "content": "c"}) for _ in range(3)])
    session = _session(_cfg(max_fetches_per_turn=1), poster=poster)
    session.begin_run()

    assert not (await session.call("web_fetch", {"url": "https://e.com/1"}, timeout_s=5.0)).is_error
    blocked = await session.call("web_fetch", {"url": "https://e.com/2"}, timeout_s=5.0)

    assert blocked.is_error and "抓过 1 个页面" in blocked.text


async def test_composite_signals_new_run() -> None:
    """合成层负责在每轮开始时通知内置会话（否则单轮额度会跨轮累积）。"""
    calls: list[str] = []

    class _Extra:
        server = "web"

        def begin_run(self) -> None:
            calls.append("begin")

        async def list_tools(self) -> list[Any]:
            return []

        async def call(self, name: str, arguments: dict[str, Any], *, timeout_s: float) -> Any:
            raise AssertionError("不该被调用")

    provider = CompositeToolProvider(FakeToolProvider([]), [_Extra()])
    async with provider.open_sessions():
        pass
    async with provider.open_sessions():
        pass

    assert calls == ["begin", "begin"]


def test_prompt_defaults_to_no_search() -> None:
    """提示词必须把「默认不搜」写在最前面，并给出「同一话题只搜一次」的硬规则。"""
    prompt = build_system_prompt(BehaviorConfig(), kb_ok=True, web_ok=True)

    assert "默认不用" in prompt
    assert "默认不搜" in prompt
    assert "同一话题只搜一次" in prompt
    assert "题外话" in prompt
    assert prompt.index("默认不搜") < prompt.index("怎么搜")


async def test_web_tool_turn_quotas_are_isolated_across_concurrent_tasks() -> None:
    """并发运行多个 Agent 轮次时，各自的任务级 ContextVar 单轮配额互不重置或串扰。"""
    from stellar.integrations.websearch import WebToolSession

    cfg = WebSearchConfig(enabled=True, api_key="k", max_searches_per_turn=1)
    session = WebToolSession(cfg, "k")

    async def fake_search(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(0.02)
        from stellar.core.contracts import ToolResult

        return ToolResult("ok")

    session._client.search = fake_search  # type: ignore[method-assign]

    async def worker() -> tuple[bool, bool]:
        session.begin_run()
        r1 = await session.call("web_search", {"query": "a"}, timeout_s=5.0)
        r2 = await session.call("web_search", {"query": "b"}, timeout_s=5.0)
        return r1.is_error, r2.is_error

    left, right = await asyncio.gather(worker(), worker())
    assert left == (False, True)
    assert right == (False, True)
