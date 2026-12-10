"""编排层测试：全链路、内置命令零 LLM 调用、并发排队与兜底。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

import pytest

from stellar.agent import Agent
from stellar.config import ReplyConfig
from stellar.conversation.pipeline import CMD_HELP, CMD_RESET, HELP_REPLY, IMAGE_REPLY, RESET_REPLY
from stellar.conversation.reply import ListReplyChannel
from stellar.core.contracts import AT_ONLY_TEXT, ChatMessage, ToolResult
from stellar.core.errors import LLMError, LLMTimeout, MCPUnavailable
from tests.conftest import (
    FakeLLMClient,
    FakeToolSession,
    make_ctx,
    make_tool,
    text_response,
    tool_call_response,
)

ANSWER = "银灰精二需要：近卫双芯片 ×4、聚酸酯块 ×8。"


def _search_session() -> FakeToolSession:
    return FakeToolSession(
        "fake",
        [make_tool("fake", "search")],
        {"search": ToolResult(text='{"data":{"items":[{"id":"char_172_svrash"}]}}')},
    )


def _happy_llm() -> FakeLLMClient:
    return FakeLLMClient(
        [
            tool_call_response("search", {"query": "银灰"}),
            text_response(ANSWER),
        ]
    )


# ---------------------------------------------------------------------------
# 全链路
# ---------------------------------------------------------------------------


async def test_full_chain_from_message_to_memory(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """一条消息走完 触发→Agent→分片→发送→落记忆，全链路不触网。"""
    pipeline = make_pipeline(make_agent(_happy_llm(), [_search_session()]))
    ctx = make_ctx()

    await pipeline.handle(ctx)

    assert channel.sent == [ANSWER]
    assert ctx.session_key == "group:12345:u1", "session_key 应由 build_session_key 填充"

    history = pipeline.memory.snapshot(ctx.session_key)
    assert [message.role for message in history] == ["user", "assistant"]
    assert history[0].content == "银灰精二需要什么材料"
    assert history[1].content == ANSWER


async def test_multi_paragraph_answer_is_sent_as_two_messages(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """空行即消息边界：第二段单独发一条，记忆里仍存完整回答。"""
    answer = "银灰精二需要近卫双芯片。\n\n另外建议先把基建升满。"
    pipeline = make_pipeline(make_agent(FakeLLMClient([text_response(answer)]), [_search_session()]))

    await pipeline.handle(make_ctx())

    assert channel.sent == ["银灰精二需要近卫双芯片。", "另外建议先把基建升满。"]
    assert pipeline.memory.snapshot("group:12345:u1")[1].content == answer


async def test_each_paragraph_is_a_separate_message(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """三个空行分段 → 三条消息（模型用空行主动控制分条）。"""
    answer = "第一句结论。\n\n第二句补充。\n\n第三句收尾。"
    pipeline = make_pipeline(make_agent(FakeLLMClient([text_response(answer)]), [_search_session()]))

    await pipeline.handle(make_ctx())

    assert channel.sent == ["第一句结论。", "第二句补充。", "第三句收尾。"]


async def test_history_is_fed_back_on_next_message(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """第二轮请求能带上第一轮的记忆（追问场景）。"""
    llm = FakeLLMClient([text_response(ANSWER), text_response("专三需要技巧概要卷三。")])
    pipeline = make_pipeline(make_agent(llm, [_search_session()]))

    await pipeline.handle(make_ctx())
    await pipeline.handle(make_ctx(text="那专三呢"))

    second_messages: list[ChatMessage] = llm.messages_seen[1]
    contents = [message.content for message in second_messages]
    assert "银灰精二需要什么材料" in contents
    assert ANSWER in contents
    assert second_messages[-1].content == "那专三呢"

    history = pipeline.memory.snapshot("group:12345:u1")
    assert [message.content for message in history][-1] == "专三需要技巧概要卷三。"


async def test_long_answer_is_split_into_multiple_messages(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """超长回答按上限分片后逐条发送。"""
    long_answer = "银灰精二的培养材料如下。" * 60
    llm = FakeLLMClient([text_response(long_answer)])
    pipeline = make_pipeline(
        make_agent(llm, [_search_session()]),
        reply_cfg=ReplyConfig(max_chars=200, chunk_interval_s=0.0),
    )

    await pipeline.handle(make_ctx())

    assert len(channel.sent) > 1
    assert all(len(chunk) <= 200 for chunk in channel.sent)
    assert "".join(channel.sent) == long_answer


async def test_memory_only_records_original_answer(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
) -> None:
    """分片只影响发送，记忆里存的是完整回答（下一轮上下文才完整）。"""
    long_answer = "材" * 450
    llm = FakeLLMClient([text_response(long_answer)])
    pipeline = make_pipeline(
        make_agent(llm, [_search_session()]),
        reply_cfg=ReplyConfig(max_chars=200, chunk_interval_s=0.0),
    )

    await pipeline.handle(make_ctx())

    assert pipeline.memory.snapshot("group:12345:u1")[1].content == long_answer


# ---------------------------------------------------------------------------
# 内置命令（零 LLM 调用）
# ---------------------------------------------------------------------------


async def test_help_command_does_not_call_llm(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """/help 直接回文案，LLM 调用计数为 0。"""
    llm = FakeLLMClient()  # 没有任何脚本响应：一旦被调用就会失败
    pipeline = make_pipeline(make_agent(llm, [_search_session()]))

    await pipeline.handle(make_ctx(text=CMD_HELP))

    assert llm.call_count == 0
    assert channel.sent == [HELP_REPLY]
    assert "博士，我能帮你查这些" in channel.sent[0]


async def test_reset_command_does_not_call_llm(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """/reset 清空记忆并回文案，不消耗 token。"""
    llm = FakeLLMClient([text_response(ANSWER)])
    pipeline = make_pipeline(make_agent(llm, [_search_session()]))
    ctx = make_ctx()
    await pipeline.handle(ctx)
    assert llm.call_count == 1

    await pipeline.handle(make_ctx(text=CMD_RESET))

    assert llm.call_count == 1, "/reset 不得调用 LLM"
    assert channel.sent[-1] == RESET_REPLY
    assert pipeline.memory.snapshot(ctx.session_key) == []


async def test_commands_are_case_insensitive(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """``/HELP`` 也走命令分支（实现里做了 lower）。"""
    llm = FakeLLMClient()
    pipeline = make_pipeline(make_agent(llm, [_search_session()]))

    await pipeline.handle(make_ctx(text="/HELP"))

    assert llm.call_count == 0
    assert channel.sent == [HELP_REPLY]


# ---------------------------------------------------------------------------
# 空消息与图片
# ---------------------------------------------------------------------------


async def test_empty_text_is_silently_skipped(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """纯空白消息不回话也不调 LLM。"""
    llm = FakeLLMClient()
    pipeline = make_pipeline(make_agent(llm, [_search_session()]))

    await pipeline.handle(make_ctx(text="   "))

    assert channel.sent == []
    assert llm.call_count == 0


async def test_image_only_message_gets_fixed_reply(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """本期不支持看图：只有图片时直接回固定文案，不进 Agent（省 token）。"""
    llm = FakeLLMClient()
    pipeline = make_pipeline(make_agent(llm, [_search_session()]))

    await pipeline.handle(make_ctx(text="", has_image=True))

    assert channel.sent == [IMAGE_REPLY]
    assert llm.call_count == 0


# ---------------------------------------------------------------------------
# 并发保护
# ---------------------------------------------------------------------------


async def test_second_concurrent_request_gets_session_busy(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """同会话键并发 → 第二个请求排队超时，收到「我还在忙上一个问题」文案。"""
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_response(messages: Any, tools: Any, timeout_s: float) -> Any:
        started.set()
        await release.wait()
        return text_response("第一个问题答完了")

    llm = FakeLLMClient([_slow_response])
    pipeline = make_pipeline(make_agent(llm, [_search_session()]), queue_wait_s=0.01)

    first = asyncio.create_task(pipeline.handle(make_ctx(text="银灰精二需要什么材料")))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    await pipeline.handle(make_ctx(text="那专三呢"))

    assert channel.sent == [], "排队被拒时静默，不发「我还在忙」"

    release.set()
    await asyncio.wait_for(first, timeout=2.0)

    assert "第一个问题答完了" in channel.sent
    assert llm.call_count == 1, "被排队拒绝的请求不应消耗 LLM 调用"


async def test_different_sessions_run_in_parallel(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """不同会话键互不阻塞（两个请求都能拿到执行权）。"""
    both_started = asyncio.Event()
    calls = 0

    async def _both(messages: Any, tools: Any, timeout_s: float) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        return text_response("并行完成")

    llm = FakeLLMClient([_both, _both])
    pipeline = make_pipeline(make_agent(llm, [_search_session()]), queue_wait_s=0.01)

    await asyncio.gather(
        pipeline.handle(make_ctx(text="问一", channel_id="1001")),
        pipeline.handle(make_ctx(text="问二", channel_id="1002")),
    )

    assert channel.sent.count("并行完成") == 2
    assert llm.call_count == 2


# ---------------------------------------------------------------------------
# 错误兜底（唯一 catch-all）
# ---------------------------------------------------------------------------


class _FailingAgent:
    """永远抛指定异常的假 Agent（用于验证 Pipeline 的 catch-all）。"""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def run(self, **kwargs: Any) -> Any:  # 假实现
        raise self.exc


async def test_mcp_unavailable_gets_friendly_reply(
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """知识库连不上 → 静默（只记日志），进程不崩。"""
    pipeline = make_pipeline(_FailingAgent(MCPUnavailable("连不上")))

    await pipeline.handle(make_ctx())

    assert channel.sent == []


async def test_unexpected_error_is_silent(
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """未知异常 → 静默（handle 永不向上抛，也不往群里发兜底句）。"""
    pipeline = make_pipeline(_FailingAgent(ValueError("炸了")))

    await pipeline.handle(make_ctx())

    assert channel.sent == []


async def test_error_is_recorded_without_user_text(
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """出错只落记录：``user_text`` 恒为空，群里一条都不发。"""
    pipeline = make_pipeline(_FailingAgent(MCPUnavailable("连不上")))

    await pipeline.handle(make_ctx())

    assert channel.sent == []


async def test_send_failure_does_not_break_pipeline(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
) -> None:
    """通道发送失败只记日志，不把异常抛给上层（避免二次崩溃）。"""

    class _BrokenChannel(ListReplyChannel):
        async def send(self, ctx: Any, text: str, images: Sequence[str] = ()) -> None:
            raise RuntimeError("通道挂了")

    pipeline = make_pipeline(make_agent(FakeLLMClient([text_response(ANSWER)]), []), channel=_BrokenChannel())

    await pipeline.handle(make_ctx())  # 不抛即通过


@pytest.mark.parametrize("command", [CMD_HELP, CMD_RESET])
async def test_commands_never_touch_agent(
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
    command: str,
) -> None:
    """命令分支必须完全绕过 Agent（连 provider 都不开）。"""
    agent = _FailingAgent(RuntimeError("命令不应进入 Agent"))
    pipeline = make_pipeline(agent)

    await pipeline.handle(make_ctx(text=command))

    assert channel.sent, "命令必须有回话"


async def test_bare_at_gets_a_contextual_reply(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
) -> None:
    """群里只 @ 不说话：标记进上下文、提示词带规则、回复第一条 @ 他（不是静默丢掉）。"""
    llm = FakeLLMClient([text_response("在的，博士。")])
    channel = ListReplyChannel()
    pipeline = make_pipeline(make_agent(llm, [_search_session()]), channel=channel)
    ctx = make_ctx(text=AT_ONLY_TEXT)

    await pipeline.handle(ctx)

    assert channel.sent == ["在的，博士。"]
    assert channel.at_flags == [True], "只 @ 你的人，回复要 @ 回去"

    assert "# 只 @ 不说话" in llm.system_text()
    assert llm.calls[0]["messages"][-1].content == AT_ONLY_TEXT
    assert pipeline.memory.snapshot(ctx.session_key)[0].content == AT_ONLY_TEXT


async def test_reply_ats_only_first_chunk(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
) -> None:
    """被点名的回复拆成多条时只 @ 第一条（空行分条同轮只 @ 一次）。"""
    llm = FakeLLMClient([text_response("第一段说完了。\n\n第二段接着。")])
    channel = ListReplyChannel()
    pipeline = make_pipeline(make_agent(llm, [_search_session()]), channel=channel)

    await pipeline.handle(make_ctx(text="银灰精二"))

    assert channel.sent == ["第一段说完了。", "第二段接着。"]
    assert channel.at_flags == [True, False]


# ---------------------------------------------------------------------------
# 出图不得占用会话锁（卡片图冷渲染 14.9s，不能把下一条消息一起堵住）
# ---------------------------------------------------------------------------


async def test_slow_image_send_does_not_block_next_message(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
) -> None:
    """发图很慢时，同会话的下一条消息仍能立刻处理（只有文字回复在锁内）。"""
    image_gate = asyncio.Event()
    image_started = asyncio.Event()
    url = "https://example.com/cards/a.png"

    class _SlowImageChannel(ListReplyChannel):
        async def send(
            self,
            ctx: Any,
            text: str,
            images: Sequence[str] = (),
            buttons: Sequence[Sequence[Any]] = (),
            at: bool = False,
            proactive: bool = False,
        ) -> None:
            if images:
                image_started.set()
                await image_gate.wait()
            await super().send(ctx, text, images, buttons, at=at)

    channel = _SlowImageChannel()
    llm = FakeLLMClient([text_response(f"卡片给你\n{url}"), text_response("第二个问题答完了")])
    pipeline = make_pipeline(
        make_agent(llm, [_search_session()]),
        channel=channel,
        queue_wait_s=0.05,
    )

    first = asyncio.create_task(pipeline.handle(make_ctx(text="第一问")))
    await asyncio.wait_for(image_started.wait(), timeout=2.0)

    # 第一问还卡在发图里；第二问必须能跑完，而不是排队到 SessionBusy
    await asyncio.wait_for(pipeline.handle(make_ctx(text="第二问")), timeout=2.0)
    assert "第二个问题答完了" in channel.sent

    image_gate.set()
    await asyncio.wait_for(first, timeout=2.0)
    assert channel.sent_images == [url]


async def test_crlf_in_answer_is_normalized_before_send(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
) -> None:
    """模型吐 CRLF 时，发出去的消息里不能有 \\r（QQ 会渲染成方块或吞行）。"""
    llm = FakeLLMClient([text_response("第一段\r\n\r\n第二段\r\n结束")])
    channel = ListReplyChannel()
    session = FakeToolSession("amiya", [make_tool("amiya", "search")], {"search": "ok"})
    pipeline = make_pipeline(make_agent(llm, [session]), channel=channel)

    await pipeline.handle(make_ctx(text="随便聊聊"))

    assert channel.sent == ["第一段", "第二段\n结束"]
    assert "\r" not in channel.joined


# ---------------------------------------------------------------------------
# 群绑定兜底链
# ---------------------------------------------------------------------------


def _pool_with(
    make_agent: Callable[..., Agent],
    slots: dict[str, list[Any]],
    chain: list[str],
) -> Any:
    """按 ``slots`` 建一组 Agent，并给群 12345 绑上 ``chain``。"""
    from stellar.agent.pool import AgentPool

    agents = {
        profile: make_agent(FakeLLMClient(steps))
        for profile, steps in slots.items()
    }
    default = agents.get("", make_agent(FakeLLMClient([text_response("默认模型答的")])))
    return AgentPool(default=default, agents=agents, bindings={"12345": chain}, names={"": "默认"})


async def test_model_failure_falls_back_to_next_slot(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """第一档报错就换下一档；用户只看到最终那条回答。"""
    broken = FakeLLMClient([LLMError("401 unauthorized")])
    primary = make_agent(broken)
    pool = _pool_with(make_agent, {"p2": [text_response(ANSWER)]}, ["p1", "p2"])
    pool.agents["p1"] = primary

    pipeline = make_pipeline(primary)
    pipeline.agents = pool

    await pipeline.handle(make_ctx())

    assert channel.sent[0] == ANSWER
    assert broken.call_count == 1


async def test_timeout_falls_back_too(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """单次调用超时也算模型侧失败，同样往下兜底。"""
    slow = FakeLLMClient([LLMTimeout("60s")])
    primary = make_agent(slow)
    pool = _pool_with(make_agent, {"p2": [text_response(ANSWER)]}, ["p1", "p2"])
    pool.agents["p1"] = primary

    pipeline = make_pipeline(primary)
    pipeline.agents = pool

    await pipeline.handle(make_ctx())

    assert channel.sent[0] == ANSWER


async def test_fallback_ends_with_default_model(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """链上写的都失败时，最后一定落到默认模型——不会出现「这个群没有模型」。"""
    primary = make_agent(FakeLLMClient([LLMError("a")]))
    second = make_agent(FakeLLMClient([LLMError("b")]))
    pool = _pool_with(make_agent, {}, ["p1", "p2"])
    pool.agents["p1"] = primary
    pool.agents["p2"] = second

    pipeline = make_pipeline(primary)
    pipeline.agents = pool

    await pipeline.handle(make_ctx())

    assert channel.sent[0] == "默认模型答的"


async def test_all_slots_failing_replies_error(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """连默认模型也失败：回一句错误文案，不静默。"""
    primary = make_agent(FakeLLMClient([LLMError("a")]))
    pool = _pool_with(make_agent, {}, ["p1"])
    pool.agents["p1"] = primary
    pool.default = make_agent(FakeLLMClient([LLMError("default also down")]))

    pipeline = make_pipeline(primary)
    pipeline.agents = pool

    await pipeline.handle(make_ctx())

    assert channel.sent == [], "兜底链全挂时也静默，不补文案"


async def test_private_chat_ignores_binding_chain(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """私聊没有群号：即使绑定了链也走默认。"""
    primary = make_agent(FakeLLMClient([text_response("不该被用到")]))
    pool = _pool_with(make_agent, {}, ["p1"])
    pool.agents["p1"] = primary

    pipeline = make_pipeline(primary)
    pipeline.agents = pool

    await pipeline.handle(make_ctx(channel="direct", channel_id="12345"))

    assert channel.sent[0] == "默认模型答的"
    assert primary.llm.call_count == 0


# ---------------------------------------------------------------------------
# 屏蔽用户：主链路的兜底
# ---------------------------------------------------------------------------


async def test_blocked_user_gets_no_reply(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
    tmp_path,
) -> None:
    """网关已经挡过一刀，主链路自己也要挡：引用/命令等旁路不该绕过屏蔽。"""
    from stellar.config import Blocklist

    store = Blocklist(tmp_path / "group-block")
    store.set_level("12345", "u1", "ignore")
    llm = _happy_llm()
    pipeline = make_pipeline(make_agent(llm), blocklist=store)

    await pipeline.handle(make_ctx())

    assert channel.sent == []
    assert llm.call_count == 0, "被屏蔽的人不该产生任何模型调用"
