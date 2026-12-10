"""表情发送经过真实的 Pipeline、Agent 和候选服务，所有通道均离线。"""

from __future__ import annotations

import asyncio
from base64 import b64decode
from pathlib import Path
from threading import Event

import pytest

from stellar.agent.prompt import PromptBuilder
from stellar.config import AmbientConfig, BehaviorConfig, BotConfig, ReplyConfig
from stellar.config.models import StickerConfig
from stellar.conversation.ambient import AmbientBuffer, ParticipationDecision
from stellar.conversation.pipeline import HELP_REPLY, Pipeline, SessionGate
from stellar.conversation.reply import ListReplyChannel
from stellar.core.contracts import STICKER_ONLY_TEXT, ToolResult
from stellar.core.errors import MCPUnavailable
from stellar.core.journal import ReplyJournal
from stellar.stickers import StickerService
from tests.conftest import FakeLLMClient, FakeToolSession, make_ctx, make_tool, text_response, tool_call_response

_GIF = b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
_URL = "https://example.com/card.png"
_ANSWER = "给博士一点鼓励"
_STICKER = "[[表情: 鼓励]]"
_JOIN = ParticipationDecision(action="join", confidence=0.9)


async def _no_fetch(url):
    raise AssertionError(url)


def _tools(outcome=None):
    return [FakeToolSession("fake", [make_tool("fake", "search")], {"search": outcome or ToolResult(text="材料")})]


def _ready_service(tmp_path, **options):
    cfg = StickerConfig(dir=str(tmp_path), enabled=True, learn_enabled=False, **options)
    service = StickerService.build(cfg, llm=None, renderer=None, fetch=_no_fetch)
    assert service.add(_GIF, source="import") == "added"
    sid = service.page()["items"][0]["id"]
    assert service.update_tags(sid, {"meaning": "打气", "emotions": ["鼓励"]})
    return service, sid


def _pipeline(make_agent, memory, service, llm, *, sessions=None, channel=None, tts=None):
    agent = make_agent(llm, _tools() if sessions is None else sessions)
    agent.prompt = PromptBuilder(BehaviorConfig(stickers=service.cfg), voice_ok=tts is not None)
    return Pipeline(
        agent,
        memory,
        SessionGate(),
        channel if channel is not None else ListReplyChannel(),
        ReplyConfig(chunk_interval_s=0),
        BotConfig(),
        stickers=service,
        ambient_buffer=AmbientBuffer(AmbientConfig()),
        journal=ReplyJournal(capacity=20),
        tts=tts,
    )


def _outbound(pipeline):
    rows, _ = pipeline.journal.summaries()
    return pipeline.journal.get(rows[0]["id"])["outbound"]


class _TTS:
    async def synthesize(self, text):
        return b"tts"


@pytest.mark.parametrize("only", [False, True])
async def test_group_sticker_prompt_send_and_history(tmp_path, make_agent, memory, only):
    service, sid = _ready_service(tmp_path)
    text = "" if only else f"{_ANSWER}\n[[选项: 好 | 谢谢]]\n"
    llm = FakeLLMClient([text_response(f"{text}[[表情: {sid}]]")])
    pipeline = _pipeline(make_agent, memory, service, llm, tts=_TTS())
    ctx = make_ctx(text="今天好累")

    await pipeline.handle(ctx)

    system = llm.system_text()
    assert system.index("# 按钮") < system.index("# 语音回复") < system.index("# 表情包")
    assert sid in system
    assert pipeline.channel.sent == ([""] if only else [_ANSWER, ""])
    assert len(pipeline.channel.stickers) == 1
    assert Path(pipeline.channel.stickers[0]).read_bytes() == _GIF
    assert pipeline.channel.at_flags == ([False] if only else [True, False])
    if not only:
        assert [item.label for item in pipeline.channel.sent_buttons] == ["好", "谢谢"]
    remembered = STICKER_ONLY_TEXT if only else _ANSWER
    assert memory.snapshot(ctx.session_key)[-1].content == remembered
    assert pipeline.ambient_buffer.recent_self(ctx.channel_id) == [remembered]
    assert _outbound(pipeline)["sticker"] == {"id": sid, "meaning": "打气", "only": only}
    row = service.page()["items"][0]
    assert (row["offered"], row["sent"]) == (1, 1)


@pytest.mark.parametrize("gate", ["only", "tool", "kb", "tool_unavailable", "disabled", "voice", "image", "private"])
async def test_reply_sticker_gates(tmp_path, make_agent, memory, gate):
    service, _ = _ready_service(
        tmp_path, send_allow_sticker_only=gate != "only", send_enabled=gate != "disabled"
    )
    ctx = make_ctx(channel="private" if gate == "private" else "group")
    sessions = [] if gate == "kb" else _tools(MCPUnavailable("已断开") if gate == "tool_unavailable" else None)
    text = {
        "tool_unavailable": f"{_ANSWER}\n{_STICKER}",
        "image": f"{_ANSWER}\n[[选项: 查 | 不查]]\n[[语音]]\n{_STICKER}\n{_URL}",
        "voice": f"{_ANSWER}\n[[语音]]\n{_STICKER}",
    }.get(gate, _STICKER)
    responses = [tool_call_response("search", {"query": "材料"})] if gate in {"tool", "tool_unavailable"} else []
    llm = FakeLLMClient(responses + [text_response(text)])
    pipeline = _pipeline(make_agent, memory, service, llm, sessions=sessions, tts=_TTS())

    await pipeline.handle(ctx)

    assert pipeline.channel.stickers == []
    assert not _outbound(pipeline).get("sticker")
    assert "[[表情" not in pipeline.channel.joined
    assert "[[语音]]" not in pipeline.channel.joined
    assert "[[选项" not in pipeline.channel.joined
    if gate in {"only", "tool", "disabled", "private"}:
        # 只剩一个表情标记、又发不出去：没有任何文字内容可发，直接静默
        assert pipeline.channel.sent == [], "没有可发的内容就静默，不补兜底句"
    elif gate == "voice":
        assert len(pipeline.channel.voices) == 1
        assert pipeline.channel.sent == [""]
    elif gate == "image":
        assert pipeline.channel.sent_images == [_URL]
        assert len(pipeline.channel.voices) == 1
        assert [item.label for item in pipeline.channel.sent_buttons] == ["查", "不查"]
    if gate in {"disabled", "private"}:
        assert "# 表情包" not in llm.system_text()
        assert service.page()["items"][0]["offered"] == 0


async def test_speak_and_local_command_do_not_offer_stickers(tmp_path, make_agent, memory):
    service, _ = _ready_service(tmp_path)
    llm = FakeLLMClient([text_response(f"{_ANSWER}\n{_STICKER}")])
    pipeline = _pipeline(make_agent, memory, service, llm, tts=_TTS())

    await pipeline.handle(make_ctx(text="/help"))
    await pipeline.handle(make_ctx(has_voice=True))

    assert llm.call_count == 1
    assert "# 表情包" not in llm.system_text()
    assert len(pipeline.channel.voices) == 1
    assert not pipeline.channel.stickers
    assert service.page()["items"][0]["offered"] == 0


@pytest.mark.parametrize(
    ("enabled", "raw", "expected"),
    [
        (False, _STICKER, None),
        (True, _STICKER, STICKER_ONLY_TEXT),
        (True, f"{_ANSWER}\n{_STICKER}", _ANSWER),
        (True, f"{_URL}\n{_STICKER}", None),
        (True, f"-\n{_STICKER}", None),
    ],
)
async def test_ambient_sends_at_most_one_message(tmp_path, make_agent, memory, enabled, raw, expected):
    service, _ = _ready_service(tmp_path, send_allow_in_ambient=enabled)
    llm = FakeLLMClient([text_response(raw)])
    pipeline = _pipeline(make_agent, memory, service, llm)
    ctx = make_ctx()

    assert await pipeline.handle_ambient(ctx, _JOIN, []) == expected

    system = llm.system_text()
    assert ("# 表情包" in system) is enabled
    if enabled:
        assert system.index("# 表情包") < system.index("# 本次是群聊接话")
        assert "接话可以只发表情" in system
    sent_sticker = expected == STICKER_ONLY_TEXT
    assert pipeline.channel.sent == ([""] if sent_sticker else [expected] if expected else [])
    assert not any(pipeline.channel.at_flags)
    assert bool(_outbound(pipeline).get("sticker")) is sent_sticker
    assert memory.snapshot(ctx.session_key) == []


async def test_only_gate_hides_sticker_hint_in_ambient(tmp_path, make_agent, memory):
    service, _ = _ready_service(tmp_path, send_allow_sticker_only=False)
    llm = FakeLLMClient([text_response(_STICKER)])
    pipeline = _pipeline(make_agent, memory, service, llm)

    assert await pipeline.handle_ambient(make_ctx(), _JOIN, []) is None
    system = llm.system_text()
    assert "# 表情包" in system
    assert "整条回复只写这一行" not in system
    assert "接话可以只发表情" not in system
    assert pipeline.channel.sent == []


class _FailedStickerChannel(ListReplyChannel):
    async def send(self, *args, sticker="", **kwargs):
        if sticker:
            raise OSError("图片上传失败")
        await super().send(*args, **kwargs)


async def test_failed_sticker_is_not_counted_or_remembered(tmp_path, make_agent, memory):
    service, _ = _ready_service(tmp_path)
    llm = FakeLLMClient([text_response(_STICKER), text_response(_STICKER)])
    pipeline = _pipeline(make_agent, memory, service, llm, channel=_FailedStickerChannel())
    ctx = make_ctx()

    await pipeline.handle(ctx)
    assert pipeline.channel.sent == [], "表情发送失败后没有兜底文案可发"
    assert not _outbound(pipeline).get("sticker")
    assert await pipeline.handle_ambient(ctx, _JOIN, []) is None
    assert service.page()["items"][0]["sent"] == 0
    assert not _outbound(pipeline).get("sticker")
    assert service.allow(ctx.channel_id)


async def test_turn_does_not_send_if_stickers_are_disabled_during_generation(tmp_path, make_agent, memory):
    service, _ = _ready_service(tmp_path)

    def turn_off(*args, **kwargs):
        service.set_config(service.cfg.model_copy(update={"send_enabled": False}))
        return text_response(f"{_ANSWER}\n{_STICKER}")

    llm = FakeLLMClient([turn_off])
    pipeline = _pipeline(make_agent, memory, service, llm)
    await pipeline.handle(make_ctx())

    assert "# 表情包" in llm.system_text()
    assert pipeline.channel.sent == [_ANSWER]
    assert not _outbound(pipeline).get("sticker")


async def test_turn_does_not_send_sticker_blocked_at_final_quota_check(tmp_path, make_agent, memory, monkeypatch):
    service, sid = _ready_service(tmp_path)
    generated_path = Event()
    original_path = service.send_path
    original_allow = service.allow

    def observed_path(sticker, **kwargs):
        path = original_path(sticker, **kwargs)
        assert path
        generated_path.set()
        return path

    def allow_while_blocking(group):
        if generated_path.is_set():
            assert service.set_blocked(sid, "控制台拉黑")
        return original_allow(group)

    monkeypatch.setattr(service, "send_path", observed_path)
    monkeypatch.setattr(service, "allow", allow_while_blocking)
    llm = FakeLLMClient([text_response(f"{_ANSWER}\n[[表情: {sid}]]")])
    pipeline = _pipeline(make_agent, memory, service, llm)
    await pipeline.handle(make_ctx())

    assert generated_path.is_set()
    assert pipeline.channel.sent == [_ANSWER]
    assert not _outbound(pipeline).get("sticker")
    assert service.page()["items"][0]["sent"] == 0


class _HeldStickerChannel(ListReplyChannel):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send(self, *args, sticker="", **kwargs):
        if sticker:
            self.started.set()
            await self.release.wait()
        await super().send(*args, sticker=sticker, **kwargs)


async def test_same_group_concurrent_answer_and_ambient_share_quota(tmp_path, make_agent, memory, monkeypatch):
    service, _ = _ready_service(tmp_path, send_max_per_group_hour=1, send_min_gap_s=0, send_same_cooldown_s=0)
    channel = _HeldStickerChannel()
    llm = FakeLLMClient([text_response(_STICKER), text_response(_STICKER)])
    pipeline = _pipeline(make_agent, memory, service, llm, channel=channel)
    second_ready = asyncio.Event()
    original = pipeline._send_sticker

    async def observed(*args, **kwargs):
        if kwargs.get("ambient"):
            second_ready.set()
        return await original(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_send_sticker", observed)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(pipeline.handle(make_ctx(user_id="u1")))
        await channel.started.wait()
        ambient = tasks.create_task(pipeline.handle_ambient(make_ctx(user_id="u2"), _JOIN, []))
        await second_ready.wait()
        channel.release.set()

    assert ambient.result() is None
    assert channel.sent == [""]
    row = service.page()["items"][0]
    assert (row["offered"], row["sent"]) == (2, 1)
    assert not pipeline._sticker_locks


@pytest.mark.parametrize(("gap", "cooldown"), [(0, 0), (90, 0), (0, 86400)])
async def test_text_breaks_sticker_streak_but_not_timed_cooldown(tmp_path, make_agent, memory, gap, cooldown):
    service, _ = _ready_service(tmp_path, send_min_gap_s=gap, send_same_cooldown_s=cooldown)
    llm = FakeLLMClient([text_response(text) for text in (_STICKER, _STICKER, _ANSWER, _STICKER)])
    pipeline = _pipeline(make_agent, memory, service, llm)

    for _ in range(4):
        await pipeline.handle(make_ctx())

    timed_gate = gap or cooldown
    # 时序闸门挡住第 3 次的表情，第 4 次自然也没有内容可发
    assert pipeline.channel.sent == (["", _ANSWER] if timed_gate else ["", _ANSWER, ""])
    assert service.page()["items"][0]["sent"] == (1 if timed_gate else 2)
    # 同一张图冷却期间不出现在菜单里，最小间隔则只拦发送。
    assert service.page()["items"][0]["offered"] == (1 if cooldown else 4)


async def test_consecutive_text_and_different_stickers_are_blocked(tmp_path, make_agent, memory):
    service, first = _ready_service(tmp_path, send_min_gap_s=0)
    assert service.add(_GIF[:-1] + b"\x00;", source="import") == "added"
    second = next(item["id"] for item in service.page()["items"] if item["id"] != first)
    assert service.update_tags(second, {"meaning": "点头"})
    llm = FakeLLMClient([text_response(f"{_ANSWER}\n[[表情: {sid}]]") for sid in (first, second, second)])
    pipeline = _pipeline(make_agent, memory, service, llm)

    await pipeline.handle(make_ctx())
    assert _outbound(pipeline)["sticker"]["id"] == first
    await pipeline.handle(make_ctx())
    assert "sticker" not in _outbound(pipeline)
    await pipeline.handle(make_ctx())
    assert _outbound(pipeline)["sticker"]["id"] == second
    assert pipeline.channel.sent == [_ANSWER, "", _ANSWER, _ANSWER, ""]


@pytest.mark.parametrize("reply_kind", ["command", "error"])
@pytest.mark.parametrize("send_fails", [False, True])
async def test_complete_standalone_text_reply_breaks_streak(tmp_path, make_agent, memory, reply_kind, send_fails):
    service, _ = _ready_service(tmp_path, send_min_gap_s=0, send_same_cooldown_s=0)
    error = MCPUnavailable("连接中断")
    reply_text = HELP_REPLY if reply_kind == "command" else ""

    class Channel(ListReplyChannel):
        async def send(self, ctx, text, *args, **kwargs):
            if send_fails and reply_kind == "command" and text == reply_text:
                raise OSError("发送失败")
            await super().send(ctx, text, *args, **kwargs)

    llm = FakeLLMClient([text_response(_STICKER)])
    pipeline = _pipeline(make_agent, memory, service, llm, channel=Channel())
    ctx = make_ctx()
    await pipeline.handle(ctx)
    assert pipeline.channel.sent == [""]
    assert not service.allow(ctx.channel_id)

    if reply_kind == "command":
        await pipeline.handle(make_ctx(text="/help"))
    else:
        async def fail_agent(**kwargs):
            raise error

        pipeline.agent.run = fail_agent
        await pipeline.handle(make_ctx())

    if reply_kind == "command":
        assert pipeline.channel.sent == ([""] if send_fails else ["", HELP_REPLY])
        assert service.allow(ctx.channel_id) is not send_fails
    else:
        # 出错不再回兜底文案：只有那条表情消息本身，也就是没说过话
        assert pipeline.channel.sent == [""]
        assert not service.allow(ctx.channel_id), "没说话就不该解除连发表情锁定"


async def test_sticker_menu_does_not_block_loop_while_store_is_locked(tmp_path, make_agent, memory):
    service, _ = _ready_service(tmp_path)
    llm = FakeLLMClient([text_response(_STICKER)])
    pipeline = _pipeline(make_agent, memory, service, llm)
    acquired = Event()
    release = Event()
    observed = asyncio.Event()

    def hold_store():
        with service._store.lock:
            acquired.set()
            release.wait(0.1)
            heartbeat_while_locked = observed.is_set()
        return heartbeat_while_locked

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        holder = tasks.create_task(asyncio.to_thread(hold_store))
        assert await asyncio.to_thread(acquired.wait, 2)
        tasks.create_task(pipeline.handle(make_ctx()))
        await asyncio.sleep(0.01)
        observed.set()
        release.set()

    assert holder.result()
    assert pipeline.channel.sent == [""]


@pytest.mark.parametrize("voice_ok", [False, True])
@pytest.mark.parametrize("ambient", [False, True])
async def test_successful_voice_only_reply_breaks_sticker_streak(tmp_path, make_agent, memory, voice_ok, ambient):
    service, _ = _ready_service(tmp_path, send_min_gap_s=0, send_same_cooldown_s=0)

    class Channel(ListReplyChannel):
        async def send(self, ctx, text, *args, voice="", **kwargs):
            if text or (voice and not voice_ok):
                raise OSError("发送失败")
            await super().send(ctx, text, *args, voice=voice, **kwargs)

    llm = FakeLLMClient([text_response(_STICKER), text_response(_ANSWER)])
    pipeline = _pipeline(make_agent, memory, service, llm, channel=Channel(), tts=_TTS())
    ctx = make_ctx()
    await pipeline.handle(ctx)
    assert not service.allow(ctx.channel_id)

    if ambient:
        pipeline.voice_prob = 1
        await pipeline.handle_ambient(make_ctx(), _JOIN, [])
    else:
        await pipeline.handle(make_ctx(has_voice=True))

    assert len(pipeline.channel.voices) == int(voice_ok)
    assert service.allow(ctx.channel_id) is voice_ok


@pytest.mark.parametrize("image_ok", [False, True])
async def test_tool_image_with_successful_text_breaks_sticker_streak(tmp_path, make_agent, memory, image_ok):
    service, _ = _ready_service(tmp_path, send_min_gap_s=0, send_same_cooldown_s=0)

    class Channel(ListReplyChannel):
        async def send(self, ctx, text, images=(), **kwargs):
            if images and not image_ok:
                raise OSError("附图发送失败")
            await super().send(ctx, text, images, **kwargs)

    llm = FakeLLMClient([
        text_response(_STICKER),
        tool_call_response("search", {"query": "材料"}),
        text_response(f"{_ANSWER}\n{_URL}"),
        text_response(_STICKER),
    ])
    pipeline = _pipeline(make_agent, memory, service, llm, channel=Channel())
    ctx = make_ctx()

    await pipeline.handle(ctx)
    assert not service.allow(ctx.channel_id)
    await pipeline.handle(make_ctx())
    assert service.allow(ctx.channel_id)
    assert pipeline.channel.sent == ["", _ANSWER] + ([""] if image_ok else [])
    await pipeline.handle(make_ctx())

    assert len(pipeline.channel.stickers) == 2
    assert pipeline.channel.sent_images == ([_URL] if image_ok else [])
    assert service.page()["items"][0]["sent"] == 2


async def test_fallback_route_counts_offered_once(tmp_path, make_agent, memory):
    """换下一档模型时菜单没变，offered 只能记一次。"""
    from stellar.agent.pool import AgentPool
    from stellar.core.errors import LLMError

    service, sid = _ready_service(tmp_path)
    first = make_agent(FakeLLMClient([LLMError("boom")]), _tools())
    good = FakeLLMClient([text_response(f"[[表情: {sid}]]")])
    second = make_agent(good, _tools())
    pipeline = _pipeline(make_agent, memory, service, good)
    pipeline.agents = AgentPool(default=second, agents={"p1": first}, bindings={"12345": ("p1",)})

    await pipeline.handle(make_ctx(text="今天好累"))

    rows = service.page()["items"]
    assert rows[0]["offered"] == 1
    assert len(pipeline.channel.stickers) == 1
