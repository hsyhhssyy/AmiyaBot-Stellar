"""群聊旁听与参与决策（感知层 + 决策层）的离线用例。

覆盖三件事：

1. **四态判定**：direct / mention / ambient / ignore——尤其是「没 @ 也能听见」；
2. **闸门**：冷却、配额、概率、冷场衰减——反骚扰靠结构性抑制，不靠模型自觉；
3. **主动路径**：``observe_only`` 只记不发、失败静默、不污染个人记忆。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from stellar.agent.agent import AgentResult
from stellar.agent.prompt import build_group_context, build_join_prompt, build_system_prompt
from stellar.config import AmbientConfig, BehaviorConfig, BotConfig, MemoryConfig, ReplyConfig
from stellar.conversation.ambient import (
    _QUESTION_BONUS,
    AmbientBuffer,
    AmbientEntry,
    AmbientWatcher,
    ParticipationDecision,
    ParticipationGate,
    format_transcript,
)
from stellar.conversation.control import GroupControl, detect_silence_command
from stellar.conversation.judge import LLMJudge, build_judge_prompt, parse_verdict
from stellar.conversation.memory import SessionMemory
from stellar.conversation.pipeline import SessionGate
from stellar.conversation.reply import ListReplyChannel
from stellar.conversation.trigger import (
    TRIGGER_AMBIENT,
    TRIGGER_DIRECT,
    TRIGGER_IGNORE,
    TRIGGER_MENTION,
    build_context,
    classify,
)
from stellar.core.contracts import AT_ONLY_TEXT, LLMResponse
from tests.conftest import FakeClock, make_ctx


class FakeMessage:
    """伪造框架 ``Message``：只需具备 ``getattr`` 能取到的那些字段。"""

    def __init__(self, text: str = "银灰精二需要什么材料", **overrides: Any) -> None:
        self.text = text
        self.user_id = "u1"
        self.nickname = "甲"
        self.channel_id = "g1"
        self.guild_id = ""
        self.message_id = "m1"
        self.is_direct = False
        self.is_at = False
        self.is_admin = False
        self.image: list[Any] = []
        self.at_target: list[str] = []
        self.reference_message_id = ""
        for key, value in overrides.items():
            setattr(self, key, value)


def entry(
    text: str,
    *,
    ts: float = 1000.0,
    user: str = "u2",
    nickname: str = "乙",
    at_target: Sequence[str] = (),
    origin: str = "ambient",
    image_urls: Sequence[str] = (),
    blocked: bool = False,
) -> AmbientEntry:
    """构造一条旁听条目（默认时间对齐 ``FakeClock`` 的 1000.0）。"""
    ctx = make_ctx(
        text=text,
        user_id=user,
        nickname=nickname,
        origin=origin,  # type: ignore[arg-type]
        at_target=list(at_target),
        has_image=bool(image_urls) or "〔图片〕" in text,
        image_urls=list(image_urls),
    )
    return AmbientEntry(ts=ts, ctx=ctx, blocked=blocked)


# ---------------------------------------------------------------------------
# 触发判定：四态
# ---------------------------------------------------------------------------


def test_classify_direct_message() -> None:
    assert classify(FakeMessage(is_direct=True), BotConfig()) == TRIGGER_DIRECT


def test_classify_group_at_bot_is_mention() -> None:
    assert classify(FakeMessage(is_at=True), BotConfig()) == TRIGGER_MENTION


def test_classify_plain_group_message_is_ambient() -> None:
    """没 @ 也要收得到——这是整个活人感的前提。"""
    trigger = classify(FakeMessage(is_at=False), BotConfig(), AmbientConfig(enabled=True))
    assert trigger == TRIGGER_AMBIENT


def test_classify_ambient_disabled_falls_back_to_ignore() -> None:
    assert classify(FakeMessage(is_at=False), BotConfig(), AmbientConfig(enabled=False)) == TRIGGER_IGNORE


def test_classify_skips_empty_and_channel_messages() -> None:
    assert classify(FakeMessage(text=""), BotConfig(), AmbientConfig()) == TRIGGER_IGNORE
    assert classify(
        FakeMessage(text="随便说说", guild_id="ch1"), BotConfig(), AmbientConfig()
    ) == TRIGGER_IGNORE


def test_prefix_does_not_block_ambient_but_does_block_mention() -> None:
    """前缀是「怎么跟我说话」的约定，不该决定「能不能听见别人聊天」。"""
    bot_cfg = BotConfig(prefix="#")
    assert classify(FakeMessage(text="今天的饼好大"), bot_cfg, AmbientConfig()) == TRIGGER_AMBIENT
    assert classify(FakeMessage(text="@我 但没前缀", is_at=True), bot_cfg, AmbientConfig()) == TRIGGER_IGNORE
    assert classify(FakeMessage(text="# 帮我查银灰", is_at=True), bot_cfg, AmbientConfig()) == TRIGGER_MENTION


def test_bare_at_builds_context_with_marker() -> None:
    """群里只 @ 不说话：不能丢，正文换成 AT_ONLY_TEXT 交给 Agent 结合上文回一句。"""
    assert classify(FakeMessage(text="", is_at=True), BotConfig()) == TRIGGER_MENTION

    context = build_context(FakeMessage(text="", is_at=True), BotConfig(), TRIGGER_MENTION)

    assert context is not None
    assert context.text == AT_ONLY_TEXT
    assert context.origin == "mention"
    assert context.has_image is False


def test_empty_context_stays_dropped_outside_mention() -> None:
    """只有「群里 @ 我」享受空正文兜底；私聊空消息、旁听空消息仍然丢弃。"""
    assert build_context(FakeMessage(text="", is_direct=True), BotConfig(), TRIGGER_DIRECT) is None
    assert build_context(FakeMessage(text=""), BotConfig(), TRIGGER_AMBIENT) is None


def test_build_context_carries_at_target_and_reference() -> None:
    data = FakeMessage(text="问一下 H12-4 掉什么", at_target=["u9"], reference_message_id="m0")
    context = build_context(data, BotConfig(), TRIGGER_AMBIENT)
    assert context is not None
    assert context.origin == "ambient"
    assert context.at_target == ["u9"]
    assert context.reference_message_id == "m0"
    assert context.session_key == "group:g1:u1"


def test_build_context_strips_prefix_for_mention_only() -> None:
    data = FakeMessage(text="# 银灰精二")
    context = build_context(data, BotConfig(prefix="#"), TRIGGER_MENTION)
    assert context is not None and context.text == "银灰精二"

    ambient = build_context(FakeMessage(text="# 这什么梗"), BotConfig(prefix="#"), TRIGGER_AMBIENT)
    assert ambient is not None and ambient.text == "# 这什么梗"


# ---------------------------------------------------------------------------
# 旁听缓冲
# ---------------------------------------------------------------------------


def test_buffer_keeps_only_window() -> None:
    cfg = AmbientConfig(window_size=3)
    buffer = AmbientBuffer(cfg, clock=FakeClock())
    for index in range(6):
        buffer.push("g1", make_ctx(text=f"第{index}条"))

    texts = [item.ctx.text for item in buffer.recent("g1")]
    assert texts == ["第3条", "第4条", "第5条"]
    assert buffer.total_pushed == 6


def test_buffer_evicts_least_recent_group() -> None:
    cfg = AmbientConfig(max_groups=2)
    buffer = AmbientBuffer(cfg, clock=FakeClock())
    buffer.push("g1", make_ctx(text="a"))
    buffer.push("g2", make_ctx(text="b"))
    buffer.push("g1", make_ctx(text="c"))  # g1 变成最近活跃
    buffer.push("g3", make_ctx(text="d"))  # 触发淘汰

    assert buffer.groups() == ["g1", "g3"]
    assert "g2" not in buffer.groups()


def test_format_transcript_drops_oldest_first() -> None:
    entries = [entry(f"第{index}条消息内容，说了一堆没什么用的话来占位置", ts=1000 + index) for index in range(10)]
    transcript = format_transcript(entries, max_chars=200)
    assert "第9条消息内容" in transcript
    assert "第0条消息内容" not in transcript
    lines = transcript.splitlines()
    assert "第8条消息内容" not in lines[0], "保留的应是最新的若干条（从旧到新排列）"
    assert "第9条消息内容" in lines[-1]


def test_format_transcript_marks_images() -> None:
    ctx = make_ctx(text="", has_image=True)
    transcript = format_transcript([AmbientEntry(ts=1.0, ctx=ctx)])
    assert transcript == "甲：〔图片〕"


def test_format_transcript_marks_own_lines() -> None:
    """自己说过的话要带「（你）」。

    群里还挂着同名实例，不标出来模型会把自己的上一句当成别人说的，
    然后把同一个观点、同一个自嘲再说一遍。
    """
    ctx = make_ctx(text="几千轮，我这边聊到几十轮就记不清前面了", user_id="__self__", nickname="阿米娅")
    transcript = format_transcript([AmbientEntry(ts=1.0, ctx=ctx, is_self=True)])

    assert transcript == "阿米娅（你）：几千轮，我这边聊到几十轮就记不清前面了"


def test_format_transcript_marks_age_only_when_asked() -> None:
    """给了 ``now`` 才标「（N分钟前）」，且只标超过一分钟的行。

    不标的默认路径要给群聊背景块与判官用：那里加前缀只是白花窗口预算。
    """
    entries = [entry("老早那句", ts=1000.0), entry("刚说的这句", ts=1590.0)]

    plain = format_transcript(entries)
    assert "分钟前" not in plain and "小时前" not in plain

    aged = format_transcript(entries, now=1600.0)
    assert "（10分钟前）" in aged
    assert "刚说的这句" in aged.splitlines()[-1]
    assert "分钟前" not in aged.splitlines()[-1]


def test_format_transcript_age_rolls_over_to_hours() -> None:
    transcript = format_transcript([entry("很早的话", ts=1000.0)], now=1000.0 + 7200)
    assert "（2小时前）" in transcript


async def test_join_skips_repeating_itself() -> None:
    """同一句话换个开头再说一遍 → 不发。"""
    buffer = AmbientBuffer(AmbientConfig())
    buffer.push_self("12345", "几千轮，我这边聊到几十轮就开始记不清前面了")
    channel = ListReplyChannel()
    pipeline = build_pipeline(
        _StubAgent("几百个窗口几千轮，我这边聊到几十轮就开始记不清前面了"),
        channel=channel,
        ambient_buffer=buffer,
    )

    await pipeline.handle_ambient(
        make_ctx(text="但重点是几百个窗口和几千轮会话"),
        ParticipationDecision(action="join", confidence=0.6, reason="image"),
        [entry("但重点是几百个窗口和几千轮会话")],
    )

    assert channel.sent == [], "复读自己说过的话不该再发进群"


async def test_join_blocks_same_opening_with_a_different_tail() -> None:
    """同一句开场白 + 同一个观点也算复读：整句相似度只有 0.55，得靠开头判定。"""
    buffer = AmbientBuffer(AmbientConfig())
    buffer.push_self("12345", "几百个窗口几千轮，我这边聊到几十轮就开始记不清前面了")
    channel = ListReplyChannel()
    pipeline = build_pipeline(
        _StubAgent("几百个窗口几千轮，光想想我脑子就转不动了"),
        channel=channel,
        ambient_buffer=buffer,
    )

    await pipeline.handle_ambient(
        make_ctx(text="但重点是几百个窗口和几千轮会话"),
        ParticipationDecision(action="join", confidence=0.6, reason="question"),
        [entry("但重点是几百个窗口和几千轮会话")],
    )

    assert channel.sent == [], "换个尾巴再说一遍同一个观点，仍是复读"


async def test_join_allows_a_new_point_on_the_same_topic() -> None:
    """同一个话题、不同观点要放行：闸门只挡复读，不挡参与。"""
    buffer = AmbientBuffer(AmbientConfig())
    buffer.push_self("12345", "几千轮，我这边聊到几十轮就开始记不清前面了")
    channel = ListReplyChannel()
    pipeline = build_pipeline(
        _StubAgent("几十个窗口一起开，串不到一块儿才是真要命"),
        channel=channel,
        ambient_buffer=buffer,
    )

    await pipeline.handle_ambient(
        make_ctx(text="但重点是几百个窗口和几千轮会话"),
        ParticipationDecision(action="join", confidence=0.6, reason="image"),
        [entry("但重点是几百个窗口和几千轮会话")],
    )

    assert channel.sent == ["几十个窗口一起开，串不到一块儿才是真要命"]


# ---------------------------------------------------------------------------
# 参与闸门
# ---------------------------------------------------------------------------


def build_gate(**overrides: Any) -> tuple[ParticipationGate, FakeClock]:
    """构造闸门；默认把冷场窗口调得很大，让单个用例只测一条规则。"""
    wall_clock = overrides.pop("wall_clock", None)
    cfg = AmbientConfig(
        **{"join_confidence": 0.7, "quiet_gap_s": 0.0, "cold_window_s": 100_000.0, **overrides}
    )
    clock = FakeClock()
    gate = ParticipationGate(cfg, clock=clock, rng=lambda: 0.0, wall_clock=wall_clock or datetime.now)
    return gate, clock


def test_gate_answers_when_name_called() -> None:
    gate, _ = build_gate()
    decision = gate.evaluate("g1", [entry("阿米娅，H12-4 掉什么")])
    assert decision.action == "answer"
    assert decision.reason == "addressed"


def test_gate_does_not_answer_when_merely_chatting_about_character() -> None:
    """「阿米娅」在明日方舟群里首先是角色名，提到它不等于在叫你。"""
    gate, _ = build_gate()
    decision = gate.evaluate("g1", [entry("昨天阿米娅那段剧情我又看了一遍")])
    assert decision.action != "answer"


def test_gate_stays_silent_on_short_noise() -> None:
    """「哈哈哈」这种没有可接内容的短噪音：找不到候选，直接不评。"""
    gate, _ = build_gate()
    decision = gate.evaluate("g1", [entry("哈哈哈")])
    assert decision.action == "silent"
    assert decision.reason == "no_candidate"


# ---------------------------------------------------------------------------
# 上下文加分：指代式追问要结合前文才看得出在问什么
# ---------------------------------------------------------------------------


def test_followup_without_context_scores_low() -> None:
    """「还差多少个」单看毫无线索：只有问句特征，不该接。"""
    gate, _ = build_gate(join_confidence=0.55)
    entry_point = entry("还差多少个")

    score, reason = gate.score_join(entry_point, ())

    assert score < 0.55
    assert reason == "question", "没有前文时不该出现 context 标签"


def test_followup_with_domain_context_gets_boosted() -> None:
    """前文在聊「银灰精二要 4 个近卫双芯片」，这句就是明确追问。"""
    gate, _ = build_gate(join_confidence=0.55)
    history = [
        entry("银灰精二要什么材料", user="u1"),
        entry("近卫双芯片 4 个，聚酸酯块 8 个", user="u1"),
    ]
    followup = entry("还差多少个")

    score, reason = gate.score_join(followup, history)

    assert score >= 0.55, f"有上下文时应当够阈值，实际 {score}"
    assert reason.endswith("+context_followup")


def test_followup_bonus_does_not_require_domain_history() -> None:
    """承接式追问在任何话题下都加分，不要求前文在聊游戏。"""
    gate, _ = build_gate()
    history = [entry("今天好热啊", user="u1"), entry("是啊，空调都开了一天", user="u1")]
    followup = entry("还差多少个")

    score, reason = gate.score_join(followup, history)

    assert reason == "question+context_followup"
    assert score >= 0.55, "追问在任何话题下都该进候选"


def test_plain_chat_without_domain_can_join() -> None:
    """没有领域词也能进候选——这是「什么话题都能接」的核心。

    判的是「这一刻有没有可接的东西」，不是「话题是不是游戏」。
    """
    gate, _ = build_gate()

    score, reason = gate.score_join(entry("这个bug我查了一下午还是没头绪"))

    assert reason == "chime_in"
    # 0.20 = 基础分 0.10 + 「有信息量的一整句」0.10：正好是默认阈值，
    # 也就是说它会以 20% 的概率被抽中去接，而不是永远进不来。
    assert score >= 0.2, "有信息量的普通陈述应该进候选"


def test_image_only_message_can_join() -> None:
    """只有图没有字也算有话可说：群里大半消息都是图。"""
    gate, _ = build_gate()

    score, reason = gate.score_join(entry("", image_urls=["http://x/1.png"]))

    assert reason == "image"
    assert score >= 0.3, "带图的消息不该因为「字太少」被扣出去"


def test_short_filler_still_stays_silent() -> None:
    """「嗯」「草」这类仍然不接：放开话题不等于什么都说。"""
    gate, _ = build_gate()

    score, _ = gate.score_join(entry("草"))

    assert score == 0.0


def test_domain_context_gives_small_boost_to_normal_message() -> None:
    """前文在聊游戏内容时，普通消息也沾一点光（不是只有追问才加分）。"""
    gate, _ = build_gate()
    history = [entry("银灰精二要什么材料", user="u1")]
    plain = entry("我记得好像要芯片")

    score, reason = gate.score_join(plain, history)

    assert reason.endswith("+context_topic")


def test_context_boost_does_not_override_negative_signals() -> None:
    """@ 了别人仍然要扣分：上下文加分不能把「在找别人」抬成「该接话」。"""
    gate, _ = build_gate(join_confidence=0.55)
    history = [entry("银灰精二要什么材料", user="u1")]
    to_other = entry("还差多少个", at_target=["someone_else"])

    score, _ = gate.score_join(to_other, history)

    assert score < 0.55, f"@ 了别人不该被上下文抬过线，实际 {score}"


# ---------------------------------------------------------------------------
# 「回我」：机器人说完话后，第一个接话的人就是在回它
# ---------------------------------------------------------------------------


def self_entry(text: str, *, ts: float = 1001.0) -> AmbientEntry:
    """构造一条「机器人自己说的」缓冲记录。"""
    ctx = make_ctx(text=text, user_id="__self__", nickname="阿米娅")
    return AmbientEntry(ts=ts, ctx=ctx, is_self=True)


def test_reply_to_bot_is_answered() -> None:
    """机器人刚问过一句话，用户接着回答：没有问号、没有游戏术语，但它是最该接的一句。"""
    gate, _ = build_gate()
    messages = [
        entry("银灰精二要什么材料", user="u1", ts=1000.0),
        self_entry("……顺便说一句，刚才那副牌我还在想你打不打得过呢", ts=1001.0),
        entry("打过了，对面输了", user="u1", ts=1005.0),
    ]

    decision = gate.evaluate("g1", messages, now=1005.0)

    assert decision.action == "answer"
    assert decision.reason == "reply_to_me"


def test_reply_to_bot_ignores_cooldown_and_score() -> None:
    """「回我」不吃阈值：内容再普通也要接，这是对话在继续，不是插话。"""
    gate, _ = build_gate(join_confidence=0.99)
    messages = [self_entry("在吗", ts=1001.0), entry("在", user="u1", ts=1002.0)]

    decision = gate.evaluate("g1", messages, now=1002.0)

    assert decision.action == "answer"


def test_reply_window_expires() -> None:
    """过了窗口就不算「回我」——十分钟后有人说话跟刚才那句无关。"""
    gate, _ = build_gate(reply_window_s=10.0)
    messages = [self_entry("刚才那副牌打得过吗", ts=1000.0), entry("打过了", user="u1", ts=1100.0)]

    decision = gate.evaluate("g1", messages, now=1100.0)

    assert decision.reason != "reply_to_me"


def test_second_speaker_is_not_reply_to_bot() -> None:
    """机器人说完后 A 先接，B 再说就不是在回机器人了。"""
    gate, _ = build_gate()
    messages = [
        self_entry("刚才那副牌打得过吗", ts=1000.0),
        entry("打过了", user="u1", ts=1001.0),
        entry("那我也去开一把", user="u3", ts=1002.0),
    ]

    decision = gate.evaluate("g1", messages, now=1002.0)

    assert decision.reason != "reply_to_me"


def test_self_tail_is_silent() -> None:
    """缓冲最后一条是机器人自己说的话 → 没有可回应的人，别自问自答。"""
    gate, _ = build_gate()
    messages = [entry("银灰精二要什么材料", user="u1"), self_entry("我刚说完这句")]

    decision = gate.evaluate("g1", messages, now=1002.0)

    assert decision.action == "silent"
    assert decision.reason == "self_tail"


async def test_watcher_records_own_speech() -> None:
    """发出去的话要写回缓冲，否则下一句判不出「在回我」，模型也看不到自己问了什么。"""
    cfg = AmbientConfig(
        quiet_gap_s=0.0,
        min_window_messages=1,
        join_confidence=0.5,
        observe_only=False,  # 不开启就只会记 would_join，不会调 on_join
    )
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg, rng=lambda: 0.0)
    spoken: list[str] = []

    async def on_join(ctx: Any, decision: Any, transcript: Any) -> str:
        spoken.append(decision.reason)
        return "我刚才说的话"

    watcher = AmbientWatcher(buffer=buffer, gate=gate, cfg=cfg, on_join=on_join)
    watcher.observe("g1", make_ctx(text="银灰精二要什么材料", user_id="u1"))
    await watcher.drain()

    recent = buffer.recent("g1")
    assert spoken, "应当已经接过话"
    assert recent[-1].is_self is True
    assert recent[-1].ctx.text == "我刚才说的话"
    assert recent[-1].name == "阿米娅"


async def test_mention_reply_is_recorded_in_ambient_buffer(
    make_agent: Any,
    make_pipeline: Any,
    channel: Any,
) -> None:
    """主链路（@ / 叫名字）的回复也要进旁听缓冲。

    机器人问话走主链路，随后用户的回答走旁听。主链路不写缓冲，旁听侧就不知道它说过那句话，
    「回我」判定不成立。
    """
    from stellar.core.contracts import ToolResult
    from tests.conftest import FakeLLMClient, FakeToolSession, make_tool, text_response

    buffer = AmbientBuffer(AmbientConfig())
    session = FakeToolSession("fake", [make_tool("fake", "search")], {"search": ToolResult(text="{}")})
    agent = make_agent(FakeLLMClient([text_response("刚才那副牌我还在想你打不打得过呢")]), [session])
    pipeline = make_pipeline(agent, ambient_buffer=buffer)

    await pipeline.handle(make_ctx())

    recent = buffer.recent("12345")
    assert recent, "主链路的回复应当写进该群的旁听缓冲"
    assert recent[-1].is_self is True
    assert "打不打得过" in recent[-1].ctx.text


def test_gate_joins_on_factual_question() -> None:
    gate, _ = build_gate()
    decision = gate.evaluate("g1", [entry("H12-4 掉什么材料啊")])
    assert decision.action == "join"
    assert decision.reason == "factual_question"
    assert decision.confidence >= 0.7


def test_gate_lowers_score_when_asking_someone_else() -> None:
    gate, _ = build_gate()
    alone = gate.score_join(entry("这个材料在哪个关卡掉落"))
    to_other = gate.score_join(entry("这个材料在哪个关卡掉落", at_target=["u9"]))
    assert to_other[0] < alone[0]


def test_gate_cooldown_blocks_second_join() -> None:
    gate, clock = build_gate(cooldown_s=120)

    assert gate.evaluate("g1", [entry("H12-4 掉什么材料啊", ts=clock())]).action == "join"
    gate.note_spoken("g1")

    clock.advance(10)
    blocked = gate.evaluate("g1", [entry("H12-4 掉什么材料啊", ts=clock())])
    assert blocked.action == "silent" and blocked.reason == "cooldown"

    clock.advance(200)
    # 时间戳要跟着时钟走：否则这句会被当成「30 秒前的老话」直接丢掉，
    # 测的就不是冷却了
    assert gate.evaluate("g1", [entry("H12-4 掉什么材料啊", ts=clock())]).action == "join"


def test_gate_quota_blocks_after_limit() -> None:
    gate, clock = build_gate(cooldown_s=0, quota_per_hour=2)

    def turn() -> list[AmbientEntry]:
        return [entry("H12-4 掉什么材料啊", ts=clock())]

    for _ in range(2):
        assert gate.evaluate("g1", turn()).action == "join"
        gate.note_spoken("g1")
        clock.advance(1)

    assert gate.evaluate("g1", turn()).reason == "quota"

    clock.advance(3601.0)
    assert gate.evaluate("g1", turn()).action == "join"


def test_gate_dice_can_suppress_low_score_only() -> None:
    """骰子只给「刚过线」的候选留随机，高分不再被随机拒。"""
    cfg = AmbientConfig(join_confidence=0.05)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 0.9)

    low = gate.evaluate("g1", [entry("这个好难")])  # 0.10 分 → p = 0.70
    assert low.action == "silent"
    assert low.reason == "dice"

    high = gate.evaluate("g2", [entry("H12-4 掉什么材料啊")])  # 高分 → p = 1.0
    assert high.action == "join", "分数够高就该接，不该被骰子挡掉"


def test_cold_silence_decays_willingness() -> None:
    """主动说完没人接，下次更沉默——这是「识趣」，也是活人感的一部分。"""
    gate, clock = build_gate(cooldown_s=0, cold_window_s=180, cold_decay_ratio=0.7)
    quiet = [entry("嗯", ts=990.0), entry("睡了", ts=995.0)]

    gate.note_spoken("g1")
    clock.advance(200)
    gate.evaluate("g1", quiet)

    assert gate.willingness("g1") == pytest.approx(0.7)


def test_reply_resets_willingness() -> None:
    gate, clock = build_gate(cooldown_s=0, cold_window_s=180, cold_decay_ratio=0.4)

    gate.note_spoken("g1")
    clock.advance(200)
    gate.evaluate("g1", [entry("……", ts=995.0)])
    assert gate.willingness("g1") == pytest.approx(0.4), "没人接话 → 衰减"

    gate.note_spoken("g1")
    clock.advance(200)
    gate.evaluate("g1", [entry("我问了别人", ts=clock() - 1)])
    assert gate.willingness("g1") == pytest.approx(1.0), "有人接话 → 回满"


def test_willingness_floor_is_respected() -> None:
    gate, clock = build_gate(cooldown_s=0, cold_window_s=10, cold_decay_ratio=0.5, willingness_floor=0.35)
    for _ in range(5):
        gate.note_spoken("g1")
        clock.advance(20)
        gate.evaluate("g1", [entry("……", ts=clock() - 100)])
    assert gate.willingness("g1") >= 0.35


# ---------------------------------------------------------------------------
# 调度器
# ---------------------------------------------------------------------------


class _StubAgent:
    """只回一句话的假 Agent（Pipeline.handle_ambient 用）。"""

    def __init__(self, text: str = "接一句", *, degraded: bool = False, reason: str = None) -> None:
        self.text = text
        self.degraded = degraded
        self.reason = reason
        self.calls: list[dict] = []

    async def run(self, **kwargs: Any) -> AgentResult:
        self.calls.append(kwargs)
        return AgentResult(text=self.text, degraded=self.degraded, reason=self.reason)


def build_pipeline(agent: Any, **overrides: Any) -> Any:
    from stellar.conversation.pipeline import Pipeline

    return Pipeline(
        agent=agent,
        memory=overrides.get("memory"),
        gate=SessionGate(),
        channel=overrides.get("channel", ListReplyChannel()),
        reply_cfg=ReplyConfig(chunk_interval_s=0.0),
        bot_cfg=BotConfig(),
        ambient_cfg=overrides.get("ambient_cfg", AmbientConfig(reply_max_chars=30, budget_s=2.0)),
        image_fetcher=overrides.get("image_fetcher"),
        ambient_buffer=overrides.get("ambient_buffer"),
        control=overrides.get("control"),
        group_busy=overrides.get("group_busy"),
        tts=overrides.get("tts"),
        voice_prob=overrides.get("voice_prob", 0.0),
    )


async def test_watcher_observe_only_never_joins() -> None:
    cfg = AmbientConfig(quiet_gap_s=0.0, observe_only=True, min_window_messages=1, join_confidence=0.5)
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 0.0)
    joined: list[ParticipationDecision] = []

    async def on_join(ctx: Any, decision: ParticipationDecision, entries: Any) -> None:
        joined.append(decision)

    watcher = AmbientWatcher(buffer, gate, cfg, on_join=on_join)
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料", origin="ambient"))
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))  # 重置计时器
    watcher.observe("g1", make_ctx(text="H12-4 到底掉什么材料啊", origin="ambient"))  # 再重置
    await watcher.drain()

    assert watcher.would_join_count == 1, "debounce 应把三条消息压成一次评估"
    assert joined == []
    assert watcher.join_count == 0
    await watcher.aclose()


async def test_watcher_live_mode_joins_and_records_own_speech() -> None:
    """真发言之后：计数 +1，自己说的话进缓冲，紧接着那句判成「在回我」。

    冷却本身由 ``test_gate_cooldown_blocks_second_join`` 在闸门层覆盖；
    这里测的是只有 watcher 才知道的事——说过的话必须回写进旁听缓冲。
    """
    cfg = AmbientConfig(quiet_gap_s=0.0, observe_only=False, min_window_messages=1, join_confidence=0.5)
    buffer = AmbientBuffer(cfg)
    clock = FakeClock()
    gate = ParticipationGate(cfg, clock=clock, rng=lambda: 0.0)
    joined: list[ParticipationDecision] = []

    async def on_join(ctx: Any, decision: ParticipationDecision, entries: Any) -> str:
        joined.append(decision)
        return "H12-4 掉固源岩组"

    watcher = AmbientWatcher(buffer, gate, cfg, on_join=on_join)
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert len(joined) == 1
    assert watcher.join_count == 1
    assert buffer.recent("g1")[-1].is_self is True, "自己说过的话要回写进缓冲"

    # reply_min_gap_s（默认 180s）：紧接着的那句不再算「回我」，
    # 否则活跃群里会形成乒乓。这里推进到间隔之外，仍然验证「回我」通路本身。
    clock.advance(185)
    watcher.observe("g1", make_ctx(text="那材料在哪刷啊", origin="ambient"))
    await watcher.drain()
    assert joined[-1].reason == "reply_to_me", "隔开之后，下一句仍然是在接它"
    await watcher.aclose()


async def test_watcher_does_not_burn_cooldown_when_model_stays_silent() -> None:
    """模型回「-」不算发言：不能占冷却与配额。

    阈值放开之后「判定通过但模型觉得没什么可说」会变多，如果这种轮次也吃
    120s 冷却和一小时 6 次的配额，额度会被空转烧光，真想说话时反而被锁死。
    """
    cfg = AmbientConfig(quiet_gap_s=0.0, observe_only=False, min_window_messages=1, join_confidence=0.0)
    buffer = AmbientBuffer(cfg)
    clock = FakeClock()
    gate = ParticipationGate(cfg, clock=clock, rng=lambda: 0.0)
    tried: list[ParticipationDecision] = []

    async def on_join(ctx: Any, decision: ParticipationDecision, entries: Any) -> None:
        tried.append(decision)
        return None  # 模型选择不说话

    watcher = AmbientWatcher(buffer, gate, cfg, on_join=on_join)
    watcher.observe("g1", make_ctx(text="有人在吗", origin="ambient"))
    await watcher.drain()

    assert len(tried) == 1, "应当尝试过一次"
    assert watcher.join_count == 0, "没发出去就不算发言"
    assert buffer.recent("g1")[-1].is_self is False, "没说话就不该写自己的发言"

    watcher.observe("g1", make_ctx(text="真的没人吗", origin="ambient"))
    await watcher.drain()
    assert len(tried) == 2, "上一次没说话，不该把这一次挡在冷却之外"
    await watcher.aclose()


async def test_handle_ambient_trims_and_skips_memory() -> None:
    from stellar.conversation.memory import SessionMemory

    memory = SessionMemory(MemoryConfig())
    channel = ListReplyChannel()
    agent = _StubAgent("这个我查过，H12-4 掉的是固源岩组，还有龙门币。后面那句会被截掉。")
    pipeline = build_pipeline(agent, memory=memory, channel=channel)

    ctx = make_ctx(text="H12-4 掉什么材料啊")
    decision = ParticipationDecision(action="join", confidence=0.9, reason="factual_question")
    await pipeline.handle_ambient(ctx, decision, [entry("H12-4 掉什么材料啊")])

    assert len(channel.sent) == 1
    assert len(channel.sent[0]) <= 30 + 1
    assert channel.sent[0].endswith("。")
    assert channel.at_flags == [False], "主动插话不 @ 任何人（插话还 @ 最出戏）"
    assert memory.keys() == [], "主动接话不写个人记忆（否则私聊会知道太多）"
    assert agent.calls[0]["mode"] == "join"
    assert "H12-4" in agent.calls[0]["user_text"]


async def test_handle_ambient_is_silent_when_degraded() -> None:
    channel = ListReplyChannel()
    agent = _StubAgent("知识库暂时连不上，稍后再试。", degraded=True, reason="kb_unavailable")
    pipeline = build_pipeline(agent, channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="H12-4 掉什么材料啊"),
        ParticipationDecision(action="join", confidence=0.9, reason="factual_question"),
        [entry("H12-4 掉什么材料啊")],
    )

    assert channel.sent == [], "主动路径失败必须静默，群里没人期待这句"


async def test_handle_ambient_respects_silent_token() -> None:
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent("-"), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="今天吃什么"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("今天吃什么")],
    )

    assert channel.sent == [], "模型自己判断不该插话时回「-」，通道不应发出去"


@pytest.mark.parametrize(
    "text",
    [
        "这轮不用我开口",
        "-（这轮不用我开口）",
        "（这轮不需要我开口，保持安静）",
        "【不发言】",
        "我不说话了",
        "我先不回复了",
    ],
)
async def test_handle_ambient_suppresses_natural_language_silence(text: str) -> None:
    """模型把「不发言」写成一句人话时也不能发出去。"""
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent(text), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="今天吃什么"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("今天吃什么")],
    )

    assert channel.sent == [], f"{text!r} 是在说明不发言，不该发出去"


@pytest.mark.parametrize(
    "text",
    [
        "这个你不用回复他",
        "这类邮件不用回复",
        "我该不该开口？",
        "银灰精二要 4 个近卫双芯片",
        # 以括号开头结尾，但第一对括号中途就闭合了 → 正常发言，不能当旁白吞掉
        "（我觉得）银灰精二要四个（大概）",
    ],
)
async def test_natural_language_silence_does_not_swallow_real_answers(text: str) -> None:
    """判据要窄：对「你」说话、问句、正常内容都不能被当成「不发言」吞掉。"""
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent(text), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="今天吃什么"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("今天吃什么")],
    )

    assert channel.sent == [text], "正常接话必须发出去"


async def test_handle_ambient_treats_punctuation_only_as_silent() -> None:
    """纯标点（—— / …… / 。）也不算回复：发进群里比沉默更像故障。"""
    for text in ("——", "……", "。", " "):
        channel = ListReplyChannel()
        pipeline = build_pipeline(_StubAgent(text), channel=channel)
        await pipeline.handle_ambient(
            make_ctx(text="今天吃什么"),
            ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
            [entry("今天吃什么")],
        )
        assert channel.sent == [], f"{text!r} 不应被当成有效接话"


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------


async def test_join_prompt_anchor_comes_from_the_evaluated_segment() -> None:
    """判定层评的是哪一段，提示词里的锚点就得是哪一段（两处共用 ``focus_index``）。

    提示词是模型唯一能看到的输入；锚点没传下去，判定再准也只能靠模型自己在
    三十行流水账里猜「这次该接哪句」。
    """
    agent = _StubAgent("接一句")
    pipeline = build_pipeline(agent)
    transcript = [
        entry("银灰精二难刷", ts=1000.0),
        entry("是新人酱", ts=1001.0),
        entry("订阅的28是开完就在余额里还是", ts=1002.0),
    ]
    decision = ParticipationDecision(
        action="join", confidence=0.8, reason="chime_in", detail={"focus_index": [2, 2]}
    )

    await pipeline.handle_ambient(make_ctx(text="订阅的28是开完就在余额里还是"), decision, transcript)

    prompt = agent.calls[0]["user_text"]
    assert "# 这次开口是为了这里" in prompt
    assert "「乙：订阅的28是开完就在余额里还是」" in prompt


async def test_join_prompt_anchor_falls_back_to_tail() -> None:
    """没有 ``focus_index``（手工构造的判定、旧调用方）时退回尾条，不能留空锚点。"""
    agent = _StubAgent("接一句")
    pipeline = build_pipeline(agent)
    transcript = [entry("银灰精二难刷", ts=1000.0), entry("那还挺快的", ts=1001.0, user="u3", nickname="丙")]

    await pipeline.handle_ambient(
        make_ctx(text="那还挺快的"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        transcript,
    )

    assert "「丙：那还挺快的」" in agent.calls[0]["user_text"]



def test_join_prompt_forbids_explaining_silence() -> None:
    """join 提示词只写「形式」，不写任何示范句。

    提示词里出现过的状态句都会被模型当成可以输出的话，所以锁两件事：
    形式约束必须在，示范句必须不在。
    """
    join_mode = build_system_prompt(BehaviorConfig(), mode="join")

    assert "只允许有一个「-」" in join_mode
    assert "不要加任何字" in join_mode
    # 提示词里不能再有可被复述的「我不发言」句子
    assert "这轮不用我开口" not in join_mode
    assert "没有你能接的点" not in join_mode


@pytest.mark.parametrize(
    "text",
    [
        "（这轮没有我能接的点）",
        "(no reply needed)",
        "（笑）",
        "【不发言】",
        "（这轮我没什么可接的）",
        # 没有括号的变体：靠词表兜底（自我指代 + 否定 + 接的/能接的）
        "这轮没有我能接的点",
        # 说长了的旁白：66 字，超过旧的 60 字上限就漏发过
        "（不接：最后几条是 Chino酱 追问梅耶·马斯克的事，我上次已经答过了，这次不重复。）",
        # 没闭合的旁白：模型说到一半断了，留下半句括号
        "（不接：最后几条是 Chino酱 追问梅耶·马斯克的事，我上",
    ],
)
async def test_parenthetical_narration_is_never_sent(text: str) -> None:
    """整条被括号包住的旁白一律不发。

    词表永远追不上改写（「不用我开口」→「没有我能接的点」→ …），
    但「整条就是一段括号」这个形状是稳定的。这条用例锁的是形状，不是措辞。
    """
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent(text), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="今天吃什么"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("今天吃什么")],
    )

    assert channel.sent == [], f"{text!r} 是旁白，不该发进群"


async def test_leading_narration_is_stripped_before_sending() -> None:
    """「旁白 + 正文」只发正文：括号里那段是模型的自言自语，不能连着正文一起发。
    """
    channel = ListReplyChannel()
    pipeline = build_pipeline(
        _StubAgent("（不接：最后几条在聊梅耶·马斯克，我上条已经答过）那部片子我记得"),
        channel=channel,
        ambient_cfg=AmbientConfig(reply_max_chars=120, budget_s=2.0),
    )

    await pipeline.handle_ambient(
        make_ctx(text="梅耶·马斯克来站台了"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("梅耶·马斯克来站台了")],
    )

    assert channel.sent == ["那部片子我记得"]


async def test_parenthetical_tone_marker_is_not_stripped() -> None:
    """「（我觉得）」这类语气括号不是旁白，剥掉会改变语气，不能动。"""
    channel = ListReplyChannel()
    pipeline = build_pipeline(
        _StubAgent("（我觉得）银灰精二要四个"),
        channel=channel,
        ambient_cfg=AmbientConfig(reply_max_chars=120, budget_s=2.0),
    )

    await pipeline.handle_ambient(
        make_ctx(text="银灰精二要几个"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("银灰精二要几个")],
    )

    assert channel.sent == ["（我觉得）银灰精二要四个"]


def test_join_prompt_offers_moves_not_just_bans() -> None:
    """接话提示词必须先给「五种接法」，不能只列禁止项。

    只写「不要做什么」时，模型会挑另一种同样安全的废话；给它一份动作菜单，输出才是接梗/补刀。
    这里锁的是**正面菜单**，不是某句话的字面。
    """
    join_mode = build_system_prompt(BehaviorConfig(), mode="join")

    for move in ("接梗", "补刀", "站队", "反问", "起新话头"):
        assert move in join_mode, f"接话菜单里缺了「{move}」"
    # 黑名单里必须有这三类：总结、附和、给建议
    assert "总结他们在聊什么" in join_mode
    assert "附和确认" in join_mode
    assert "给建议" in join_mode
    # 没有工具就不许声称查过数据
    assert "这轮你没有工具" in join_mode


def test_join_prompt_requires_an_anchor() -> None:
    """接话必须先锚定具体一句，再加可替换性自检。

    只有动作菜单（接梗/补刀/…）时，模型会产出「评论体」：形式上合规、句子也短，
    但搬到任何别的群聊里都成立——线上 66 条接话里没有一条指名道姓回到某人某句话，
    所以读起来就是「强行接话、没有承上启下」。
    """
    join_mode = build_system_prompt(BehaviorConfig(), mode="join")

    assert "先有锚点" in join_mode
    assert "可替换性自检" in join_mode
    assert "抽象成类比或金句" in join_mode
    # 自问自答（机器人接自己上一句往下补）也要在黑名单里
    assert "自问自答" in join_mode


def test_join_prompt_points_at_the_focus_line() -> None:
    """提示词必须把判定层评的那一句单独指出来。

    线上失败形态：锚点明明是最新的那一句，模型却接了三四条之前的旧话题——
    三十行「昵称：内容」长得一样，它按「哪件事最显眼」挑。所以锚点要排在
    整段记录之后、收尾那句之前，且写明「之前的都是旧话题」。
    """
    transcript = "甲：银灰精二难刷\n乙：是新人酱\n乙：订阅的28是开完就在余额里还是"
    prompt = build_join_prompt(transcript, focus="乙：订阅的28是开完就在余额里还是")

    assert "# 这次开口是为了这里" in prompt
    assert prompt.index("订阅的28是开完就在余额里还是", prompt.index("# 这次开口")) > prompt.index(
        transcript
    ), "锚点必须排在整段记录之后"
    assert prompt.index("不要回去接") > prompt.index(transcript)
    assert prompt.index("接不上就回") > prompt.index("# 这次开口")


def test_join_prompt_without_focus_stays_plain() -> None:
    """没有锚点（比如旧调用方）时退回纯流水账，不能留下空标题或悬空的格式位。"""
    prompt = build_join_prompt("甲：随便说说")

    assert "# 这次开口是为了这里" not in prompt
    assert "{" not in prompt


def test_join_prompt_explains_trailing_fillers() -> None:
    """锚点后面还跟着表情/图时要说明白，否则模型会回去找「没被点到的」话题。"""
    prompt = build_join_prompt("甲：说完了\n乙：〔图片〕", focus="甲：说完了", trailing=True)
    assert "后面那几条只是表情或图" in prompt

    quiet = build_join_prompt("甲：说完了", focus="甲：说完了")
    assert "后面那几条只是表情或图" not in quiet


def test_join_prompt_adds_constraints() -> None:
    answer_mode = build_system_prompt(BehaviorConfig())
    join_mode = build_system_prompt(BehaviorConfig(), mode="join")

    assert "群聊接话" not in answer_mode
    assert "群聊接话" in join_mode
    assert "[[选项:" in answer_mode, "被点名时要能用按钮"
    assert "[[选项:" not in join_mode, "接话路径不发按钮（解析链路上没有键盘）"
    # 接话只追加、不替换：通用规则逐块保留，接话块排在最后（越靠后越容易被遵守）。
    for header in ("# 回复风格", "# 事实约束", "# 工具调用流程", "# 输出格式覆盖规则", "# 当前知识库状态"):
        assert header in join_mode, f"接话路径丢了通用规则块：{header}"
    assert join_mode.rindex("# 本次是群聊接话") > join_mode.rindex("# 当前知识库状态")
    # 「只 @ 不说话」是回答路径的场景块：接话这轮的用户消息是旁听记录，
    # 留着它会让模型按「有人只 @ 了我」作答，还会引导它「问他要不要继续」。
    assert "只 @ 不说话" not in join_mode


# ---------------------------------------------------------------------------
# 可观测性
# ---------------------------------------------------------------------------


async def test_watcher_logs_rejection_at_info(caplog) -> None:
    """判定被拒必须留痕（INFO）：线上默认级别就是 INFO，DEBUG 等于不记。

    「群聊参与度为 0」时，唯一能回答「为什么」的就是这条日志——真出问题时
    没人会把级别调成 DEBUG 再回现场重放一遍。
    """
    import logging

    cfg = AmbientConfig(quiet_gap_s=0.0, min_window_messages=1, join_confidence=0.99)
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 1.0)

    watcher = AmbientWatcher(buffer, gate, cfg)
    watcher.observe("g1", make_ctx(text="今天好累", origin="ambient"))
    with caplog.at_level(logging.INFO, logger="stellar.ambient"):
        await watcher.drain()

    silent = [record for record in caplog.records if "silent" in record.getMessage()]
    assert silent, "被拒的判定没有写进 INFO 日志，线上等于瞎"

    message = silent[-1].getMessage()
    assert "reason=" in message
    assert "score=" in message
    assert "effective=" in message, "要能看出是话题不相关还是意愿衰减"
    await watcher.aclose()


# ---------------------------------------------------------------------------
# 图片进上下文
# ---------------------------------------------------------------------------


class _StubFetcher:
    """按 URL 返回预置 data URL 的假抓取器；没配的 URL 视为抓取失败。"""

    def __init__(self, payload: dict[str, str]) -> None:
        self.payload = payload
        self.urls: list[str] = []

    async def fetch(self, url: str) -> str | None:
        self.urls.append(url)
        return self.payload.get(url)

    async def aclose(self) -> None:
        return None


def test_buffer_recent_images_respects_window_and_limit() -> None:
    """只取最近 window 条里的图，最多 limit 张，机器人自己的条目不算。"""
    cfg = AmbientConfig()
    buffer = AmbientBuffer(cfg)
    buffer.push("g1", make_ctx(text="很早的图", origin="ambient", image_urls=["http://cdn/old.png"]))
    for index in range(3):
        buffer.push("g1", make_ctx(text=f"中间第 {index} 条", origin="ambient"))
    buffer.push("g1", make_ctx(text="图一", origin="ambient", image_urls=["http://cdn/a.png"]))
    buffer.push("g1", make_ctx(text="图二", origin="ambient", image_urls=["http://cdn/b.png"]))
    buffer.push_self("g1", "我先说一句", name="阿米娅")

    urls = buffer.recent_images("g1", limit=2, window=4)

    assert urls == ["http://cdn/a.png", "http://cdn/b.png"], "要旧→新，且被 window 截掉的不算"


async def test_handle_ambient_attaches_window_images() -> None:
    """接话必须看得见图：窗口里的图要作为多模态输入传给 Agent。"""
    fetcher = _StubFetcher({"http://cdn/a.png": "data:image/png;base64,AAA"})
    agent = _StubAgent("这张我看着像结算界面")
    buffer = AmbientBuffer(AmbientConfig())
    buffer.push("12345", make_ctx(text="看看这个", origin="ambient", image_urls=["http://cdn/a.png"]))
    pipeline = build_pipeline(agent, image_fetcher=fetcher, ambient_buffer=buffer)

    decision = ParticipationDecision(action="join", confidence=1.0, score=1.0, reason="image")
    await pipeline.handle_ambient(make_ctx(text="这个是啥", origin="ambient"), decision, buffer.recent("12345"))

    call = agent.calls[0]
    assert call["images"] == ["data:image/png;base64,AAA"]
    assert "另附 1 张图" in call["user_text"], "必须告诉模型这些图是群友发的"


async def test_handle_ambient_survives_image_fetch_failure() -> None:
    """图抓不到就退化成纯文字接话：图是锦上添花，不能拖垮整句。"""
    fetcher = _StubFetcher({})  # 全部失败
    agent = _StubAgent("没看到图，但我知道你在说啥")
    buffer = AmbientBuffer(AmbientConfig())
    buffer.push("12345", make_ctx(text="[图]", origin="ambient", image_urls=["http://cdn/broken.png"]))
    pipeline = build_pipeline(agent, image_fetcher=fetcher, ambient_buffer=buffer)

    decision = ParticipationDecision(action="join", confidence=1.0, score=1.0, reason="image")
    answer = await pipeline.handle_ambient(
        make_ctx(text="这个是啥", origin="ambient"), decision, buffer.recent("12345")
    )

    call = agent.calls[0]
    assert call["images"] == []
    assert "另附" not in call["user_text"]
    assert answer, "没有图也要正常接话"


# ---------------------------------------------------------------------------
# 尾句是表情：不能把前一句一起埋掉
# ---------------------------------------------------------------------------


def test_trailing_emoji_does_not_hide_previous_question() -> None:
    """尾句是表情时，前一句问话不能被一起埋掉。

    只给窗口最后一条打分的话，尾句成了表情 → 得分 0 → 整轮丢掉，
    最该接的那句连候选都没进。
    """
    gate, _ = build_gate(join_confidence=0.2)
    messages = [
        entry("怎么群里这么热闹", user="u1", ts=1000.0),
        entry("你吃饭了吗", user="u2", ts=1005.0),
        entry("😧", user="u3", ts=1006.0),
    ]

    decision = gate.evaluate("g1", messages, now=1010.0)

    assert decision.action == "join", "尾句的表情把前一句埋掉了"
    assert decision.focus_text == "你吃饭了吗"


def test_reply_to_bot_survives_trailing_emoji() -> None:
    """机器人说完话，用户回一句，只跟了一个表情 —— 仍然是「在回我」。"""
    gate, _ = build_gate()
    messages = [
        self_entry("那我倒想看看，是不是都和我一样在操心物资清单", ts=1000.0),
        entry("你吃饭了吗", user="u2", ts=1009.0),
        entry("😧", user="u3", ts=1010.0),
    ]

    decision = gate.evaluate("g1", messages, now=1012.0)

    assert decision.action == "answer"
    assert decision.reason == "reply_to_me"


def test_all_emoji_tail_has_no_candidate() -> None:
    """整屏都是表情：没有可接的句子，别硬接。"""
    gate, _ = build_gate()
    messages = [entry("😧", user=f"u{i}", ts=1000.0 + i) for i in range(4)]

    decision = gate.evaluate("g1", messages, now=1010.0)

    assert decision.action == "silent"
    assert decision.reason == "no_candidate"


def test_same_message_is_not_answered_twice() -> None:
    """已经答过的那句不再答：机器人自己的回复会进缓冲，成为新的「尾句」。"""
    gate, _ = build_gate(join_confidence=0.2)
    messages = [
        self_entry("刚才那副牌打得过吗", ts=1000.0),
        entry("打过了", user="u1", ts=1002.0),
    ]
    assert gate.evaluate("g1", messages, now=1003.0).reason == "reply_to_me"

    # 机器人回完之后又有人跟了表情
    messages = messages + [
        self_entry("那就好，我还在想那张牌怎么出", ts=1004.0),
        entry("😧", user="u3", ts=1006.0),
    ]
    decision = gate.evaluate("g1", messages, now=1010.0)

    assert decision.action == "silent", "同一句不该被答第二遍"
    assert decision.reason == "self_tail"


async def test_watcher_abandons_hung_join(monkeypatch) -> None:
    """下层不响应取消时，也不能把整个话轮卡死。这里把余量压到 0.05s。"""
    import asyncio

    from stellar.conversation import ambient as ambient_mod

    monkeypatch.setattr(ambient_mod, "_JOIN_HARD_GRACE_S", 0.05)
    cfg = AmbientConfig(
        quiet_gap_s=0.0,
        observe_only=False,
        min_window_messages=1,
        join_confidence=0.0,
        budget_s=0.01,
    )
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 0.0)

    async def on_join(ctx: Any, decision: ParticipationDecision, entries: Any) -> str:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            return "取消之后才回来的结果，不该被采用"
        return "永远到不了"

    watcher = AmbientWatcher(buffer, gate, cfg, on_join=on_join)
    watcher.observe("g1", make_ctx(text="有人在吗", origin="ambient"))
    await asyncio.wait_for(watcher.drain(), timeout=2.0)

    assert watcher.join_count == 0, "被放弃的话轮不该算发言"
    await watcher.aclose()


# ---------------------------------------------------------------------------
# 一段话被拆成好几条：先合并再评
# ---------------------------------------------------------------------------


def test_fragmented_burst_is_scored_as_one() -> None:
    """「那个」/「银灰精二」/「需要什么」/「材料啊」是**一句**话，不是四句。

    逐条打分的话每一片都短得没有信息量（≤3 字直接归零），
    合起来才是完整的诉求。不合并就会一直漏这种。
    """
    gate, _ = build_gate(join_confidence=0.2)
    messages = [
        entry("那个", user="u1", ts=1000.0),
        entry("银灰精二", user="u1", ts=1002.0),
        entry("需要什么", user="u1", ts=1003.0),
        entry("材料啊", user="u1", ts=1004.0),
    ]

    decision = gate.evaluate("g1", messages, now=1010.0)

    assert decision.action == "join"
    assert "银灰精二" in decision.focus_text
    assert "材料啊" in decision.focus_text, "整段要合起来评，不能只剩最后一条"


def test_burst_with_image_in_the_middle() -> None:
    """「你看这个」+ 图 + 「是不是很强」是同一个人发的一段，图是这段话的一部分。"""
    gate, _ = build_gate(join_confidence=0.2)
    messages = [
        entry("你看这个", user="u1", ts=1000.0),
        entry("", user="u1", ts=1001.0, image_urls=["http://cdn/a.png"]),
        entry("是不是很强", user="u1", ts=1002.0),
    ]

    decision = gate.evaluate("g1", messages, now=1008.0)

    assert decision.action == "join"
    assert "image" in decision.reason
    assert "你看这个" in decision.focus_text


def test_burst_does_not_swallow_another_speaker() -> None:
    """A 说完一段、B 又接一句 → 评的是 B 那段，不能把 A 的话并进来。"""
    gate, _ = build_gate(join_confidence=0.2)
    messages = [
        entry("这个干员好难练", user="u1", ts=1000.0),
        entry("我练了三天", user="u1", ts=1001.0),
        entry("我觉得还行吧", user="u2", ts=1003.0),
    ]

    decision = gate.evaluate("g1", messages, now=1010.0)

    assert decision.focus_text == "我觉得还行吧"


def test_long_pause_splits_the_burst() -> None:
    """同一个人但隔了很久，那是两段话，只评最新的一段。"""
    gate, _ = build_gate(join_confidence=0.2)
    messages = [
        entry("我先问个事", user="u1", ts=1000.0),
        entry("这个材料在哪刷", user="u1", ts=1060.0),
    ]

    decision = gate.evaluate("g1", messages, now=1065.0)

    assert decision.action == "join"
    assert decision.focus_text == "这个材料在哪刷"


# ---------------------------------------------------------------------------
# 发言频率：回复链、最小间隔、参与率
#
# 活跃群里「机器人说完 → 下一个人说话」几乎恒成立，不封顶就会形成乒乓；
# 这一组锁住回复链、最小间隔与参与率三道闸。
# ---------------------------------------------------------------------------


def test_reply_chain_caps_ping_pong() -> None:
    """连续接两句之后必须退回普通闸门：否则「谁在我后面说话」会被无限当成回我。"""
    gate, clock = build_gate(max_reply_chain=2, cooldown_s=90.0)
    for _ in range(2):
        gate.note_spoken("g1", reason="reply_to_me")
        clock.advance(30)
    assert gate.reply_chain("g1") == 2

    now = clock()
    messages = [self_entry("刚才那副牌打得过吗", ts=now - 5), entry("打过了", user="u1", ts=now)]
    decision = gate.evaluate("g1", messages, now=now)

    assert decision.action == "silent"
    assert decision.reason != "reply_to_me", "链满之后不许再走「回我」直通车"
    assert decision.reason.startswith(("cooldown", "low_confidence")), (
        "退回普通闸门后由阈值/冷却决定，不再有无条件直通"
    )


def test_reply_chain_resets_on_join_and_addressed() -> None:
    """主动接话与被点名都是「新的一段」，把链归零；只有 reply_to_me 才累加。"""
    gate, clock = build_gate()
    gate.note_spoken("g1", reason="reply_to_me")
    gate.note_spoken("g1", reason="reply_to_me")
    assert gate.reply_chain("g1") == 2

    gate.note_spoken("g1", reason="join")
    assert gate.reply_chain("g1") == 0, "主动接话是新话题"

    gate.note_spoken("g1", reason="reply_to_me")
    gate.note_spoken("g1", reason="addressed")
    assert gate.reply_chain("g1") == 0, "被点名提问属于新对话，不继承乒乓计数"


def test_reply_gap_blocks_five_second_followup() -> None:
    """说完 5 秒内那句不算「回我」：对话在继续不代表要立刻再答一句。"""
    gate, clock = build_gate(reply_min_gap_s=20.0, cooldown_s=90.0)
    gate.note_spoken("g1", reason="join")
    clock.advance(5)

    now = clock()
    messages = [self_entry("刚才那副牌打得过吗", ts=now - 4), entry("打过了", user="u1", ts=now)]
    decision = gate.evaluate("g1", messages, now=now)

    assert decision.action == "silent"
    assert decision.reason == "reply_gap"


def test_share_ratio_silences_active_group() -> None:
    """活跃群：100 条消息里它已说 6 句（6% > 5%）→ 不再主动开口。"""
    gate, clock = build_gate(join_confidence=0.05, cooldown_s=0.0, quota_per_hour=0, max_speak_ratio=0.05)
    now = clock()
    for index in range(100):
        gate.note_observed("g1", now=now - (100 - index))
    for index in range(6):
        gate.note_spoken("g1", reason="join", now=now - (10 - index))

    decision = gate.evaluate("g1", [entry("今天天气不错", ts=now - 1)], now=now)

    assert decision.reason == "share"


def test_share_ratio_ignores_small_samples() -> None:
    """样本太少时不判比例：20 条消息里说 3 句不说明它话多。"""
    gate, clock = build_gate(join_confidence=0.05, cooldown_s=0.0, quota_per_hour=0, max_speak_ratio=0.05)
    now = clock()
    for index in range(20):
        gate.note_observed("g1", now=now - (20 - index))
    for index in range(3):
        gate.note_spoken("g1", reason="join", now=now - (5 - index))

    decision = gate.evaluate("g1", [entry("今天天气不错", ts=now - 1)], now=now)

    assert decision.reason != "share"


def test_addressed_ignores_share_ratio() -> None:
    """被点名不受参与率影响：群里再热闹，叫到名字也得答。"""
    gate, clock = build_gate(cooldown_s=0.0, quota_per_hour=0, max_speak_ratio=0.01)
    now = clock()
    for index in range(100):
        gate.note_observed("g1", now=now - (100 - index))
    for index in range(5):
        gate.note_spoken("g1", reason="join", now=now - (10 - index))

    decision = gate.evaluate("g1", [entry("阿米娅，H12-4 掉什么", ts=now - 1)], now=now)

    assert decision.action == "answer"
    assert decision.reason == "addressed"


def test_share_window_forgets_old_messages() -> None:
    """窗口外的消息不再算分母：一小时前的冷清不该影响现在。"""
    gate, clock = build_gate(join_confidence=0.05, cooldown_s=0.0, quota_per_hour=0, max_speak_ratio=0.05)
    now = clock()
    # 100 条都发生在 700s 以前（窗口 600s），会被 note_observed 顺手剪掉
    for index in range(100):
        gate.note_observed("g1", now=now - 700 - index)
    for index in range(6):
        gate.note_spoken("g1", reason="join", now=now - (10 - index))

    decision = gate.evaluate("g1", [entry("今天天气不错", ts=now - 1)], now=now)

    assert decision.reason != "share", "分母被剪空后不该再拦"


# ---------------------------------------------------------------------------
# 「回我」也必须过公共闸
#
# 配额与参与率必须排在「回我」分支之前：那个分支会直接 return，排在它后面等于失效。
# ---------------------------------------------------------------------------


def test_reply_to_me_is_subject_to_hourly_quota() -> None:
    """「回我」也算主动开口：一小时说满配额之后，再像在回你也不许接。"""
    gate, clock = build_gate(quota_per_hour=3, cooldown_s=0.0, reply_min_gap_s=0.0)
    now = clock()
    for index in range(3):
        gate.note_spoken("g1", reason="reply_to_me", now=now - (30 - index * 5))

    decision = gate.evaluate(
        "g1", [self_entry("刚才那副牌打得过吗", ts=now - 5), entry("打过了", ts=now)], now=now
    )

    assert decision.action == "silent"
    assert decision.reason == "quota", "配额必须排在「回我」之前，否则对最频繁的通路失效"


def test_reply_to_me_is_subject_to_share_ratio() -> None:
    """「回我」也计入参与率：它在群里已经占太多话时，连「接你的话」都要让位。"""
    gate, clock = build_gate(
        cooldown_s=0.0, quota_per_hour=0, reply_min_gap_s=0.0, max_speak_ratio=0.05
    )
    now = clock()
    for index in range(100):
        gate.note_observed("g1", now=now - (100 - index))
    for index in range(6):
        gate.note_spoken("g1", reason="reply_to_me", now=now - (10 - index))

    decision = gate.evaluate(
        "g1", [self_entry("刚才那副牌打得过吗", ts=now - 5), entry("打过了", ts=now)], now=now
    )

    assert decision.reason == "share"


def test_default_reply_gap_is_three_minutes() -> None:
    """默认 180s：说完 26 秒后再被当成「回我」必须被拦。"""
    gate, clock = build_gate()
    assert gate._cfg.reply_min_gap_s == 180.0

    gate.note_spoken("g1", reason="join")
    clock.advance(26)

    now = clock()
    decision = gate.evaluate(
        "g1", [self_entry("刚才那副牌打得过吗", ts=now - 5), entry("打过了", ts=now)], now=now
    )

    assert decision.action == "silent"
    assert decision.reason == "reply_gap"


def test_addressed_still_bypasses_quota_and_ratio() -> None:
    """被点名是唯一豁免：配额用尽、参与率超标，叫到名字也必须答。"""
    gate, clock = build_gate(cooldown_s=0.0, quota_per_hour=1, max_speak_ratio=0.01)
    now = clock()
    for index in range(100):
        gate.note_observed("g1", now=now - (100 - index))
    for index in range(5):
        gate.note_spoken("g1", reason="join", now=now - (10 - index))

    decision = gate.evaluate("g1", [entry("阿米娅，H12-4 掉什么", ts=now - 1)], now=now)

    assert decision.action == "answer"
    assert decision.reason == "addressed"


def test_same_image_is_only_commented_once() -> None:
    """同一张图不重复评论：它在缓冲里会连着待好几条，每个话轮都评一次就是刷屏。"""
    gate, clock = build_gate(cooldown_s=0.0, quota_per_hour=0)
    gate.note_spoken("g1", reason="join", images=["https://cdn/a.gif"])

    decision = gate.evaluate("g1", [entry("〔图片〕", image_urls=["https://cdn/a.gif"])])

    assert decision.action == "silent"
    assert decision.reason == "image_seen"


def test_different_image_still_triggers() -> None:
    """只拦同一张：群里换一张新图仍然可以评。"""
    gate, clock = build_gate(cooldown_s=0.0, quota_per_hour=0, join_confidence=0.2)
    gate.note_spoken("g1", reason="join", images=["https://cdn/a.gif"])

    decision = gate.evaluate("g1", [entry("〔图片〕", image_urls=["https://cdn/b.png"])])

    assert decision.action == "join", "换一张新图仍然值得评一句"


def test_addressed_image_still_answered() -> None:
    """被点名问同一张图照常答：「阿米娅这图里是谁」不能被 image_seen 拦掉。"""
    gate, _ = build_gate()
    gate.note_spoken("g1", reason="join", images=["https://cdn/a.gif"])

    # 名字后面要跟标点或空格才算叫人（避免「阿米娅这个干员强吗」这种角色讨论误判）
    decision = gate.evaluate("g1", [entry("阿米娅，这图里是谁", image_urls=["https://cdn/a.gif"])])

    assert decision.action == "answer"
    assert decision.reason == "addressed"


# ---------------------------------------------------------------------------
# chat 格式泄漏：`-\n\nAssistant: -`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "-\n\nAssistant: -",
        "Assistant: -",
        "- \n\nAssistant: -",
        "Assistant：-",
    ],
)
async def test_handle_ambient_suppresses_role_marker_silence(text: str) -> None:
    """带 chat 角色标记的沉默也不能发出去。"""
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent(text), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="今天吃什么"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("今天吃什么")],
    )

    assert channel.sent == [], f"{text!r} 是「-」套了个角色前缀，不是发言"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Assistant: 银灰精二需要 4 个近卫双芯片", "银灰精二需要 4 个近卫双芯片"),
        ("-\n\nAssistant: 银灰精二需要 4 个近卫双芯片", "银灰精二需要 4 个近卫双芯片"),
        ("User: 这话说得对", "这话说得对"),
    ],
)
async def test_role_prefix_stripped_from_real_reply(text: str, expected: str) -> None:
    """真有内容时要发，但不能把 `Assistant:` 和孤立的 `-` 一起发进群。"""
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent(text), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="今天吃什么"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("今天吃什么")],
    )

    assert channel.sent == [expected]


async def test_multi_line_reply_is_not_swallowed() -> None:
    """多行是正常组织语言，不能被「按行判空」误吞。"""
    text = "银灰精二需要：\n- 4 个近卫双芯片\n- 8 万龙门币"
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent(text), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="银灰精二要什么"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("银灰精二要什么")],
    )

    assert channel.sent == [text]


def test_default_config_spreads_quota_over_the_hour() -> None:
    """额度必须被冷却摊平，而不是在开头连说光。

    默认冷却 600s、配额 4/h：跑满一小时正好 4 条，任意相邻两条间隔不小于冷却。
    """
    gate, clock = build_gate(join_confidence=0.05, max_speak_ratio=0.0)
    assert gate._cfg.cooldown_s == 600.0
    assert gate._cfg.quota_per_hour == 4

    spoke_at: list[float] = []
    messages: list[AmbientEntry] = []
    for turn in range(60):  # 每分钟一个话轮，共一小时
        ts = clock()
        messages.append(entry(f"H12-4 掉什么材料啊（第 {turn} 轮）", ts=ts))
        decision = gate.evaluate("g1", messages[-6:], now=ts)
        if decision.should_speak:
            spoke_at.append(ts)
            gate.note_spoken("g1", reason=decision.reason, now=ts)
        clock.advance(60)

    assert len(spoke_at) == 4, f"一小时应正好用满 4 条额度，实际 {len(spoke_at)} 条"
    gaps = [b - a for a, b in zip(spoke_at, spoke_at[1:], strict=False)]
    assert min(gaps) >= 600.0, f"相邻发言必须隔够冷却，实际最小间隔 {min(gaps)}s"


# ---------------------------------------------------------------------------
# @ 了别人：三分支（不再一刀切）
# ---------------------------------------------------------------------------


def test_at_other_with_bot_name_is_barely_penalised() -> None:
    """「@A 阿米娅刚才说的对吗」是在说机器人，不能按「@ 了别人」全压。"""
    gate, _ = build_gate()
    named, _ = gate.score_join(entry("@A 阿米娅刚才说的对吗", at_target=["A"]))
    unrelated, _ = gate.score_join(entry("@A 今晚那个本怎么打", at_target=["A"]))
    assert named > unrelated, "点了名的句子必须比无关的那句更容易被接"


def test_at_other_penalty_halved_when_bot_just_spoke() -> None:
    gate, _ = build_gate()
    focus = entry("@A 银灰精二要什么", ts=1100.0, at_target=["A"])
    with_self, _ = gate.score_join(focus, [self_entry("刚才那副牌", ts=1000.0)])
    without, _ = gate.score_join(focus, [])
    assert with_self - without == pytest.approx(0.20)


def test_at_other_without_any_signal_stays_buried() -> None:
    """既没点名、机器人也没开过口：那是真的在找别人，全额压到阈值以下。"""
    gate, _ = build_gate(join_confidence=0.15)
    score, _ = gate.score_join(entry("@A 今晚打什么本", at_target=["A"]))
    assert score < 0.15


# ---------------------------------------------------------------------------
# 日配额与免打扰时段
# ---------------------------------------------------------------------------


def test_day_quota_blocks_after_daily_cap() -> None:
    gate, clock = build_gate(quota_per_hour=0, quota_per_day=2, cooldown_s=0, join_confidence=0.0)
    for _ in range(2):
        gate.note_spoken("g1", now=clock())
        clock.advance(3700)
    decision = gate.evaluate("g1", [entry("H12-4 掉什么材料", ts=clock())], now=clock())
    assert decision.action == "silent"
    assert decision.reason == "quota_day"


def test_day_quota_zero_means_unlimited() -> None:
    gate, clock = build_gate(quota_per_hour=0, quota_per_day=0, cooldown_s=0, join_confidence=0.0)
    for _ in range(40):
        gate.note_spoken("g1", now=clock())
        clock.advance(60)
    decision = gate.evaluate("g1", [entry("H12-4 掉什么材料", ts=clock())], now=clock())
    assert decision.reason != "quota_day"


class FakeWallClock:
    """可控墙上时钟（免打扰时段要的是「现在几点」）。"""

    def __init__(self, hour: int = 12, minute: int = 0) -> None:
        self._now = datetime(2026, 11, 13, hour, minute)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> datetime:
        self._now += timedelta(seconds=seconds)
        return self._now


def test_quiet_hours_block_active_join() -> None:
    gate, clock = build_gate(
        quiet_hours=["23:00-07:00"], join_confidence=0.0, wall_clock=FakeWallClock(hour=2)
    )
    decision = gate.evaluate("g1", [entry("H12-4 掉什么材料", ts=clock())], now=clock())
    assert decision.reason == "quiet_hours"


def test_quiet_hours_cover_both_sides_of_midnight() -> None:
    late, clock = build_gate(
        quiet_hours=["23:00-07:00"], join_confidence=0.0, wall_clock=FakeWallClock(hour=23, minute=30)
    )
    assert late.evaluate("g1", [entry("H12-4 掉什么材料", ts=clock())], now=clock()).reason == "quiet_hours"

    noon, clock2 = build_gate(
        quiet_hours=["23:00-07:00"], join_confidence=0.0, wall_clock=FakeWallClock(hour=12)
    )
    assert noon.evaluate("g1", [entry("H12-4 掉什么材料", ts=clock2())], now=clock2()).reason != "quiet_hours"


def test_quiet_hours_never_block_addressed() -> None:
    """被点名不走时段限制：半夜有人问正事，装死比出声更糟。"""
    gate, clock = build_gate(quiet_hours=["00:00-23:59"], wall_clock=FakeWallClock(hour=3))
    decision = gate.evaluate("g1", [entry("阿米娅，H12-4 掉什么", ts=clock())], now=clock())
    assert decision.action == "answer"
    assert decision.reason == "addressed"


# ---------------------------------------------------------------------------
# 多人接力抑制
# ---------------------------------------------------------------------------


def test_multi_party_suppresses_when_enabled() -> None:
    gate, _ = build_gate(suppress_multi_party=True, join_confidence=0.0)
    messages = [
        entry("我先说一句", user="a", ts=1000.0),
        entry("我接一句", user="b", ts=1005.0),
        entry("我再接一句", user="c", ts=1010.0),
    ]
    decision = gate.evaluate("g1", messages, now=1010.0)
    assert decision.action == "silent"
    assert decision.reason == "multi_party"


def test_multi_party_off_by_default() -> None:
    gate, _ = build_gate(join_confidence=0.0)
    messages = [
        entry("我先说一句", user="a", ts=1000.0),
        entry("我接一句", user="b", ts=1005.0),
        entry("我再接一句", user="c", ts=1010.0),
    ]
    assert gate.evaluate("g1", messages, now=1010.0).reason != "multi_party"


def test_multi_party_ignores_slow_exchange() -> None:
    """隔几分钟的多人发言是各说各的，不是接力。"""
    gate, _ = build_gate(suppress_multi_party=True, join_confidence=0.0, multi_party_gap_s=20)
    messages = [
        entry("我先说一句", user="a", ts=1000.0),
        entry("我接一句", user="b", ts=1200.0),
        entry("我再接一句", user="c", ts=1400.0),
    ]
    assert gate.evaluate("g1", messages, now=1400.0).reason != "multi_party"


def test_multi_party_ignores_one_person_chaining() -> None:
    """同一个人连发几句不算「多人在聊」。"""
    gate, _ = build_gate(suppress_multi_party=True, join_confidence=0.0)
    messages = [entry(f"同一人第 {i} 句", user="a", ts=1000.0 + i) for i in range(4)]
    assert gate.evaluate("g1", messages, now=1004.0).reason != "multi_party"


# ---------------------------------------------------------------------------
# 灰区判官
# ---------------------------------------------------------------------------


class _StubJudge:
    """假判官：只返回预设结论，可选延迟或抛错。"""

    def __init__(self, verdict: bool | None = True, *, delay: float = 0.0, error: Exception | None = None) -> None:
        self.verdict = verdict
        self.delay = delay
        self.error = error
        self.calls = 0

    async def confirm(
        self, group_id: str, messages: Any, decision: Any, *, trace: Any = None
    ) -> bool | None:
        self.calls += 1
        if trace is not None:
            # 真实判官会写这两条：桩也要写，否则「判定包带判官事件」这条覆盖不到
            trace("judge", "request", summary="桩判官请求", data={"prompt": "桩提示词"})
            trace("judge", "response", summary="桩判官返回", data={"verdict": self.verdict})
        if self.error is not None:
            raise self.error
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.verdict


def build_judge_watcher(
    judge: Any, *, on_decision: Any = None, **overrides: Any
) -> tuple[AmbientWatcher, list[Any]]:
    cfg = AmbientConfig(
        **{
            "quiet_gap_s": 0.0,
            "observe_only": False,
            "min_window_messages": 1,
            "judge_enabled": True,
            "judge_min_score": 0.0,
            "judge_max_score": 1.0,
            "join_confidence": 0.0,
            "cooldown_s": 0.0,
            **overrides,
        }
    )
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 0.0)
    joined: list[Any] = []

    async def on_join(ctx: Any, decision: Any, entries: Any) -> str:
        joined.append(decision)
        return "接一句"

    return (
        AmbientWatcher(
            buffer, gate, cfg, on_join=on_join, judge=judge, on_decision=on_decision
        ),
        joined,
    )


async def test_judge_reject_keeps_silent() -> None:
    judge = _StubJudge(False)
    watcher, joined = build_judge_watcher(judge)
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert judge.calls == 1
    assert joined == [], "判官明确说不接时不能发言"
    await watcher.aclose()


async def test_judge_reject_publishes_decision_package() -> None:
    """被判官否决也要把判定包交出去：这条链路不记录，等于「为什么没接」查不到。"""
    seen: list[Any] = []
    watcher, joined = build_judge_watcher(
        _StubJudge(False), on_decision=lambda ctx, decision, messages: seen.append(decision)
    )
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert joined == []
    assert len(seen) == 1
    decision = seen[0]
    assert decision.action == "join", "本地分已过线，是被判官改判的"
    assert decision.detail["judge"]["verdict"] is False
    assert [item["name"] for item in decision.detail["judge_events"]] == ["request", "response"]
    assert decision.detail["evaluate_ms"] >= 0
    await watcher.aclose()


async def test_watcher_publishes_silent_decision_with_detail() -> None:
    """闸门拦下的回合也要交出判定包，并且带上打分明细与阈值。"""
    seen: list[Any] = []
    watcher, joined = build_judge_watcher(
        None,
        on_decision=lambda ctx, decision, messages: seen.append(decision),
        join_confidence=3.0,
    )
    watcher.observe("g1", make_ctx(text="今天天气不错", origin="ambient"))
    await watcher.drain()

    assert joined == []
    assert len(seen) == 1
    decision = seen[0]
    assert decision.action == "silent"
    assert "low_confidence" in decision.reason
    assert decision.detail["threshold"] == pytest.approx(3.0)
    assert decision.detail["breakdown"]["total"] == pytest.approx(decision.score)
    await watcher.aclose()


async def test_observe_only_publishes_decision() -> None:
    """observe_only 只判定不发言，但判定本身仍要可见。"""
    seen: list[Any] = []
    watcher, joined = build_judge_watcher(
        _StubJudge(True),
        on_decision=lambda ctx, decision, messages: seen.append(decision),
        observe_only=True,
    )
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert joined == []
    assert seen and seen[0].detail["observe_only"] is True
    await watcher.aclose()


async def test_judge_pass_lets_it_speak() -> None:
    watcher, joined = build_judge_watcher(_StubJudge(True))
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert len(joined) == 1
    await watcher.aclose()


async def test_judge_error_falls_back_to_pass() -> None:
    """判官挂了不能把机器人变成哑巴：异常按放行处理。"""
    watcher, joined = build_judge_watcher(_StubJudge(error=RuntimeError("boom")))
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert len(joined) == 1
    await watcher.aclose()


async def test_judge_timeout_falls_back_to_pass() -> None:
    watcher, joined = build_judge_watcher(_StubJudge(True, delay=5.0), judge_timeout_s=0.01)
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert len(joined) == 1
    await watcher.aclose()


async def test_judge_unknown_verdict_falls_back_to_pass() -> None:
    watcher, joined = build_judge_watcher(_StubJudge(None))
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert len(joined) == 1
    await watcher.aclose()


def test_needs_judge_only_inside_band() -> None:
    inside, clock = build_gate(
        judge_enabled=True,
        judge_min_score=0.15,
        judge_max_score=0.25,
        join_confidence=0.0,
        max_speak_ratio=0.0,
    )
    low = inside.evaluate("g1", [entry("今晚这个本我们打了三次才过", ts=clock())], now=clock())
    assert low.needs_judge is True, "0.20 分的长句应落在灰区"

    outside, clock2 = build_gate(
        judge_enabled=True,
        judge_min_score=0.15,
        judge_max_score=0.25,
        join_confidence=0.0,
        max_speak_ratio=0.0,
    )
    high = outside.evaluate("g1", [entry("H12-4 掉什么材料啊", ts=clock2())], now=clock2())
    assert high.needs_judge is False, "0.50 分的问句已经足够明确，不该再花一次调用"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("接", True),
        ("不接", False),
        ("不接，他们在互相聊", False),
        ("不该接", False),
        ("yes", True),
        ("no", False),
        ("", None),
        ("我看看", None),
    ],
)
def test_parse_verdict(text: str, expected: bool | None) -> None:
    assert parse_verdict(text) is expected


def test_judge_prompt_carries_names_and_own_speech() -> None:
    messages = [self_entry("刚才那副牌我还在想", ts=1000.0), entry("那你说呢", ts=1005.0)]
    decision = ParticipationDecision(action="join", focus_text="那你说呢")
    prompt = build_judge_prompt(messages, decision, names=["阿米娅", "兔兔"])

    assert "阿米娅" in prompt and "兔兔" in prompt
    assert "刚才那副牌我还在想" in prompt, "判官必须知道机器人刚才说过什么"
    assert "那你说呢" in prompt


class _StubLLM:
    """假 LLM 客户端：只回固定文本，记录调用参数。"""

    def __init__(self, text: str = "接", *, error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def complete(self, messages: Any, tools: Any, *, timeout_s: float, effort: Any = None) -> LLMResponse:
        self.calls.append({"messages": messages, "tools": tools, "timeout_s": timeout_s})
        if self.error is not None:
            raise self.error
        return LLMResponse(text=self.text)

    async def aclose(self) -> None:
        return None


async def test_llm_judge_reuses_llm_client_without_tools() -> None:
    """判官走的是同一条 LLM 客户端，但**不给工具、不带历史**：只做二分类。"""
    llm = _StubLLM("不接")
    judge = LLMJudge(llm, AmbientConfig(judge_timeout_s=2.0), names=["阿米娅"])
    decision = ParticipationDecision(action="join", focus_text="他们在聊别的")

    verdict = await judge.confirm("g1", [entry("他们在聊别的")], decision)

    assert verdict is False
    assert len(llm.calls) == 1
    assert llm.calls[0]["tools"] == []
    assert llm.calls[0]["timeout_s"] == pytest.approx(2.0)


async def test_llm_judge_returns_none_on_error() -> None:
    llm = _StubLLM(error=RuntimeError("boom"))
    judge = LLMJudge(llm, AmbientConfig(), names=["阿米娅"])
    decision = ParticipationDecision(action="join", focus_text="随便")

    assert await judge.confirm("g1", [entry("随便")], decision) is None


async def test_llm_judge_records_prompt_and_verdict() -> None:
    """判官是接话链上唯一一次额外模型调用：提示词与返回必须能回看。"""
    events: list[dict[str, Any]] = []

    def trace(stage: str, name: str, **kwargs: Any) -> None:
        events.append({"stage": stage, "name": name, **kwargs})

    judge = LLMJudge(_StubLLM("不接"), AmbientConfig(judge_timeout_s=2.0), names=["阿米娅"])
    decision = ParticipationDecision(action="join", focus_text="他们在聊别的", score=0.5, confidence=0.5)

    verdict = await judge.confirm("g1", [entry("他们在聊别的")], decision, trace=trace)

    assert verdict is False
    assert [item["name"] for item in events] == ["request", "response"]
    assert "他们在聊别的" in events[0]["data"]["prompt"]
    assert events[1]["data"]["verdict"] is False
    assert events[1]["data"]["label"] == "不接"


async def test_llm_judge_records_error_as_fallback() -> None:
    """判官失败要留「按放行处理」的证据，否则它会像「什么都没发生」。"""
    events: list[dict[str, Any]] = []

    def trace(stage: str, name: str, **kwargs: Any) -> None:
        events.append({"stage": stage, "name": name, **kwargs})

    judge = LLMJudge(_StubLLM(error=RuntimeError("boom")), AmbientConfig(), names=["阿米娅"])
    decision = ParticipationDecision(action="join", focus_text="随便")

    assert await judge.confirm("g1", [entry("随便")], decision, trace=trace) is None

    assert [item["name"] for item in events] == ["request", "error"]
    assert events[1]["data"]["fallback"] == "pass"
    assert events[1]["level"] == "warn"


def test_decision_detail_carries_score_breakdown() -> None:
    """调阈值时要能看出「哪一项把它推过线」，只给总分等于让人猜。"""
    cfg = AmbientConfig(join_confidence=0.15, cooldown_s=0.0)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 0.0)

    decision = gate.evaluate("g1", [entry("H12-4 掉什么材料啊")])

    assert decision.action == "join"
    detail = decision.detail
    assert detail["breakdown"]["total"] == pytest.approx(decision.score)
    assert detail["breakdown"]["question"] == pytest.approx(_QUESTION_BONUS)
    assert detail["threshold"] == pytest.approx(0.15)
    assert detail["threshold_kind"] == "join"
    assert detail["effective"] == pytest.approx(decision.score * decision.willingness)
    assert detail["window"] == 1


def test_quiet_hours_rejects_bad_format() -> None:
    """写错的时段要在启动时报，而不是等到半夜静默失效。"""
    with pytest.raises(ValidationError):
        AmbientConfig(quiet_hours=["25:00-07:00"])
    with pytest.raises(ValidationError):
        AmbientConfig(quiet_hours=["23:00"])
    assert AmbientConfig(quiet_hours=[" 23:00 - 07:00 "]).quiet_hours == ["23:00-07:00"]


# ---------------------------------------------------------------------------
# 静默指令
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["闭嘴", "闭嘴吧你", "别说话了", "安静点", "shut up"])
def test_detect_silence_command_hits(text: str) -> None:
    assert detect_silence_command(text) is True


@pytest.mark.parametrize("text", ["他一开口我就想让他闭嘴", "今天好安静", "这个设计挺安静的"])
def test_detect_silence_command_ignores_long_or_contextual(text: str) -> None:
    assert detect_silence_command(text) is False


def test_group_control_expires_and_extends() -> None:
    control = GroupControl()
    clock = FakeClock()
    control._clock = clock  # 测试内替换时钟，避免 sleep

    control.silence("g1", 900)
    assert control.silenced("g1") is True
    clock.advance(800)
    # 第二次闭嘴取「较晚」的解禁时刻：短指令不能把长静默截短
    control.silence("g1", 300)
    assert control.remaining("g1") == pytest.approx(300.0)

    clock.advance(301)
    assert control.silenced("g1") is False


async def test_ambient_join_never_sends_image_links() -> None:
    """接话只发一句话：工具返回的图片链接不能当文本发进群。"""
    url = "http://10.0.0.8:9000/cards/operator_module/m%3Achar_1012/artifact.png"
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent(f"这模组是给海嗣加护盾的\n{url}"), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="这模组什么效果"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("这模组什么效果")],
    )

    assert channel.sent == ["这模组是给海嗣加护盾的"], "URL 必须被剥掉，且不额外发图"


async def test_ambient_join_treats_pure_image_url_as_silent() -> None:
    """只回了一个图片链接 = 没说话，不能发一条空消息进群。"""
    url = "http://10.0.0.8:9000/cards/operator_module/m%3Achar_1012/artifact.png"
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent(url), channel=channel)

    await pipeline.handle_ambient(
        make_ctx(text="这模组什么效果"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("这模组什么效果")],
    )

    assert channel.sent == []


async def test_pipeline_silence_command_sends_nothing() -> None:
    control = GroupControl()
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent("不该出现"), channel=channel, control=control)

    await pipeline.handle(make_ctx(text="闭嘴", origin="mention"))

    assert channel.sent == [], "「好的我闭嘴」本身就是又一次开口"
    assert control.silenced("12345") is True


async def test_watcher_stays_muted_while_silenced() -> None:
    cfg = AmbientConfig(quiet_gap_s=0.0, observe_only=False, min_window_messages=1, join_confidence=0.0)
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 0.0)
    joined: list[Any] = []

    async def on_join(ctx: Any, decision: Any, entries: Any) -> str:
        joined.append(decision)
        return "不该出现"

    control = GroupControl()
    control.silence("12345", 900)
    watcher = AmbientWatcher(buffer, gate, cfg, on_join=on_join, control=control)
    watcher.observe("12345", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()

    assert joined == []
    await watcher.aclose()


# ---------------------------------------------------------------------------
# 被点名时的群聊上下文
# ---------------------------------------------------------------------------


def test_recent_within_drops_old_messages() -> None:
    """几小时前的话题是噪声，不是上下文：窗口只留最近几分钟。"""
    clock = FakeClock()
    buffer = AmbientBuffer(AmbientConfig(window_size=10), clock=clock)
    buffer.push("g1", make_ctx(text="那是十分钟前的事了", origin="ambient"))
    clock.advance(700)
    buffer.push("g1", make_ctx(text="刚说的这句", origin="ambient"))

    recent = buffer.recent_within("g1", window_s=600, now=clock())

    assert [item.ctx.text for item in recent] == ["刚说的这句"]


def test_group_context_block_forbids_repeating() -> None:
    block = build_group_context("甲：转发了一张截图\n乙：省流一下")

    assert "群里刚才在聊什么" in block
    assert "省流一下" in block
    assert "不要逐条回应" in block, "不写这条，模型会把记录当成待回答的问题逐条回"
    assert "用工具查" in block, "群友的说法可能不准，不能当事实"


async def test_pipeline_injects_recent_group_chat_for_mention() -> None:
    """被点名时要补最近的群聊记录：群里刚聊完的内容，它必须知道。"""
    buffer = AmbientBuffer(AmbientConfig(window_size=10))
    buffer.push("12345", make_ctx(text="那个活动的奖励怎么领", origin="ambient"))

    agent = _StubAgent("好")
    pipeline = build_pipeline(
        agent,
        ambient_buffer=buffer,
        memory=SessionMemory(MemoryConfig()),
    )
    await pipeline.handle(make_ctx(text="省流一下", origin="mention"))

    context = agent.calls[0]["group_context"]
    assert context is not None
    assert "那个活动的奖励怎么领" in context


async def test_pipeline_drops_current_message_from_group_context() -> None:
    """网关在 handle 之前就把这条 @ 写进缓冲了：它不能在自己的上下文里再出现一次。"""
    buffer = AmbientBuffer(AmbientConfig(window_size=10))
    buffer.push("12345", make_ctx(text="群里刚才在聊活动奖励那件事", origin="ambient"))

    ctx = make_ctx(text="省流一下", origin="mention")
    buffer.push("12345", ctx)  # 网关的顺序：先入缓冲，再 handle

    agent = _StubAgent("好")
    pipeline = build_pipeline(
        agent,
        ambient_buffer=buffer,
        memory=SessionMemory(MemoryConfig()),
    )
    await pipeline.handle(ctx)

    context = agent.calls[0]["group_context"]
    assert "群里刚才在聊活动奖励那件事" in context
    # 块头的禁令里本来就有「省流一下」这个示例，所以按渲染后的整行判
    assert "甲：省流一下" not in context, "当前这条不该在自己的上下文块里重复一遍"


async def test_pipeline_skips_group_context_in_direct_chat() -> None:
    """私聊不注入群聊记录：那是群里的内容，不该出现在一对一对话里。"""
    buffer = AmbientBuffer(AmbientConfig(window_size=10))
    buffer.push("12345", make_ctx(text="群里的悄悄话", origin="ambient"))

    agent = _StubAgent("好")
    pipeline = build_pipeline(
        agent,
        ambient_buffer=buffer,
        memory=SessionMemory(MemoryConfig()),
    )
    await pipeline.handle(make_ctx(text="在吗", channel="direct", channel_id=""))

    assert agent.calls[0]["group_context"] is None


async def test_pipeline_skips_group_context_when_window_is_empty() -> None:
    agent = _StubAgent("好")
    pipeline = build_pipeline(
        agent,
        ambient_buffer=AmbientBuffer(AmbientConfig()),
        memory=SessionMemory(MemoryConfig()),
    )
    await pipeline.handle(make_ctx(text="省流一下", origin="mention"))

    assert agent.calls[0]["group_context"] is None


def test_watcher_remember_only_buffers_without_scheduling() -> None:
    """被点名的消息进缓冲但不触发评估：它已经由主链路回答过了。"""
    cfg = AmbientConfig(quiet_gap_s=0.0)
    buffer = AmbientBuffer(cfg)
    watcher = AmbientWatcher(buffer, ParticipationGate(cfg), cfg)

    watcher.remember("g1", make_ctx(text="阿米娅，省流一下", origin="mention"))

    assert len(buffer.recent("g1")) == 1
    assert watcher._tasks == {}, "remember 不得重置 debounce 或安排新评估"


class _FakeTTS:
    """可控的合成桩：返回 wav 字节或 None（失败）。"""

    def __init__(self, audio: bytes | None = b"RIFF....WAVE") -> None:
        self.audio = audio
        self.calls = 0

    async def synthesize(self, text: str) -> bytes | None:
        self.calls += 1
        return self.audio


def _join_inputs() -> tuple[Any, ParticipationDecision, list[Any]]:
    ctx = make_ctx(text="这个 bug 我查了一下午还是没头绪")
    decision = ParticipationDecision(action="join", confidence=0.6, reason="question")
    return ctx, decision, [entry("这个 bug 我查了一下午还是没头绪")]


async def test_join_voice_replaces_text(monkeypatch: Any) -> None:
    """命中概率：只发语音，同一句话不再发文字。"""
    monkeypatch.setattr("stellar.conversation.pipeline.random.random", lambda: 0.0)
    channel = ListReplyChannel()
    tts = _FakeTTS()
    pipeline = build_pipeline(_StubAgent("这问题我也踩过"), channel=channel, tts=tts, voice_prob=0.3)

    ctx, decision, entries = _join_inputs()
    await pipeline.handle_ambient(ctx, decision, entries)

    assert tts.calls == 1
    assert len(channel.voices) == 1
    assert [t for t in channel.sent if t.strip()] == []


async def test_join_voice_falls_back_to_text(monkeypatch: Any) -> None:
    """合成失败：退回文字，接话不能凭空消失。"""
    monkeypatch.setattr("stellar.conversation.pipeline.random.random", lambda: 0.0)
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent("这问题我也踩过"), channel=channel, tts=_FakeTTS(None), voice_prob=0.3)

    ctx, decision, entries = _join_inputs()
    await pipeline.handle_ambient(ctx, decision, entries)

    assert channel.voices == []
    assert any(t.strip() for t in channel.sent)


async def test_join_stays_text_when_prob_misses(monkeypatch: Any) -> None:
    monkeypatch.setattr("stellar.conversation.pipeline.random.random", lambda: 0.99)
    channel = ListReplyChannel()
    pipeline = build_pipeline(_StubAgent("这问题我也踩过"), channel=channel, tts=_FakeTTS(), voice_prob=0.3)

    ctx, decision, entries = _join_inputs()
    await pipeline.handle_ambient(ctx, decision, entries)

    assert channel.voices == []
    assert any(t.strip() for t in channel.sent)


async def test_join_never_voices_when_prob_zero(monkeypatch: Any) -> None:
    monkeypatch.setattr("stellar.conversation.pipeline.random.random", lambda: 0.0)
    channel = ListReplyChannel()
    tts = _FakeTTS()
    pipeline = build_pipeline(_StubAgent("这问题我也踩过"), channel=channel, tts=tts, voice_prob=0.0)

    ctx, decision, entries = _join_inputs()
    await pipeline.handle_ambient(ctx, decision, entries)

    assert tts.calls == 0
    assert channel.voices == []


# ---------------------------------------------------------------------------
# 复读：同一个梗换个说法，也不能连着说两遍
# ---------------------------------------------------------------------------


def test_repeat_gate_catches_same_joke_reworded() -> None:
    """整句相似度只有 0.3 的同话题接话也要拦：共享的是「八百多轮」这件事本身。"""
    from stellar.conversation.pipeline import _repeat_of_self

    first = "八百多轮全在摔碗，这厨房地板还能下脚吗"
    second = "八百多轮每轮碎一个，他家厨房到底囤了多少碗？"

    assert _repeat_of_self(second, [first]) == first
    assert _repeat_of_self("这雨下得我鞋全湿了", [first]) == "", "不同话题不该误伤"


async def test_watcher_skips_new_turn_while_join_in_flight() -> None:
    """上一轮还在生成时不再开新一轮：两句话会同时落地，各自都看不到对方说了什么。

    真实现场：第一次接话花了 26s，期间群友又发了两条，debounce 到点后直接
    起了第二次评估，于是同一个梗在 12 秒内被说了两遍。
    """
    cfg = AmbientConfig(quiet_gap_s=0.0, observe_only=False, min_window_messages=1, join_confidence=0.0)
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 0.0)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def on_join(ctx: Any, decision: Any, entries: Any) -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "第一次接话"

    watcher = AmbientWatcher(buffer, gate, cfg, on_join=on_join)
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await started.wait()

    watcher.observe("g1", make_ctx(text="H12-4 到底掉什么材料啊", origin="ambient"))
    await asyncio.sleep(0.05)  # 让新的 debounce 跑到评估，此时上一轮仍未结束
    release.set()
    await watcher.drain()

    assert calls == 1, "上一轮还在生成时不该再开一轮"
    assert watcher.join_count == 1
    assert buffer.recent("g1")[-1].is_self is True, "结束后仍要把自己说的话写回缓冲"


# ---------------------------------------------------------------------------
# 分群覆盖：同一个闸门 / 观察者，按群解析不同参数
# ---------------------------------------------------------------------------


def test_gate_applies_per_group_cooldown_override() -> None:
    """A 群把冷却覆盖成 0，B 群继续用全局 120s——覆盖只影响自己那个群。"""
    cfg = AmbientConfig(join_confidence=0.7, quiet_gap_s=0.0, cold_window_s=100_000.0, cooldown_s=120.0)
    overrides = {"g-a": {"cooldown_s": 0.0}}
    clock = FakeClock()
    gate = ParticipationGate(
        cfg,
        clock=clock,
        rng=lambda: 0.0,
        cfg_of=lambda group: cfg.model_copy(update=overrides.get(group, {})),
    )

    assert gate.evaluate("g-a", [entry("H12-4 掉什么材料啊", ts=clock())]).action == "join"
    gate.note_spoken("g-a")
    assert gate.evaluate("g-b", [entry("H12-4 掉什么材料啊", ts=clock())]).action == "join"
    gate.note_spoken("g-b")

    clock.advance(10)
    assert gate.evaluate("g-a", [entry("H12-4 掉什么材料啊", ts=clock())]).action == "join"
    blocked = gate.evaluate("g-b", [entry("H12-4 掉什么材料啊", ts=clock())])
    assert blocked.reason == "cooldown"


def test_gate_uses_per_group_names() -> None:
    """有的群叫它兔兔：覆盖 names 后，这个群的「兔兔在吗」算被点名。"""
    cfg = AmbientConfig(names=["阿米娅"], cold_window_s=100_000.0)
    gate = ParticipationGate(
        cfg,
        clock=FakeClock(),
        rng=lambda: 0.0,
        cfg_of=lambda group: cfg.model_copy(update={"names": ["兔兔"]}) if group == "g-rabbit" else cfg,
    )

    assert gate.evaluate("g-rabbit", [entry("兔兔在吗", ts=1000.0)]).reason == "addressed"
    assert gate.evaluate("g-amiya", [entry("兔兔在吗", ts=1000.0)]).reason != "addressed"


def test_watcher_respects_per_group_enabled() -> None:
    """关掉某个群的旁听：消息不进缓冲，也不排评估。"""
    cfg = AmbientConfig(quiet_gap_s=0.0)
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg)
    watcher = AmbientWatcher(
        buffer,
        gate,
        cfg,
        cfg_of=lambda group: cfg.model_copy(update={"enabled": group != "g-off"}),
    )

    watcher.observe("g-off", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    watcher.observe("g-on", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))

    assert buffer.recent("g-off") == []
    assert len(buffer.recent("g-on")) == 1


# ---------------------------------------------------------------------------
# 屏蔽用户：进上下文但不接；整条丢弃的路径在网关
# ---------------------------------------------------------------------------


def test_gate_silences_blocked_focus() -> None:
    gate, _clock = build_gate(join_confidence=0.1)
    messages = [entry("H12-4 掉什么材料啊", blocked=True, ts=1000.0)]

    decision = gate.evaluate("g1", messages)

    assert decision.action == "silent"
    assert decision.reason == "blocked_user"


def test_gate_still_answers_later_speaker_after_blocked() -> None:
    """屏蔽的人说完、别人接话：焦点换成别人，照常评估。"""
    gate, _clock = build_gate(join_confidence=0.1)
    messages = [
        entry("H12-4 掉什么材料啊", blocked=True, ts=1000.0),
        entry("这关我也想知道，掉什么材料", user="u3", nickname="丙", ts=1001.0),
    ]

    assert gate.evaluate("g1", messages).action == "join"


@pytest.mark.asyncio
async def test_watcher_records_blocked_message_without_joining() -> None:
    """ignore 档：消息进上下文，但不评估、不接话。"""
    cfg = AmbientConfig(quiet_gap_s=0.0, join_confidence=0.1)
    buffer = AmbientBuffer(cfg)
    gate = ParticipationGate(cfg)
    calls: list[str] = []

    async def on_join(ctx, decision, transcript):
        calls.append("joined")
        return "不该出现"

    watcher = AmbientWatcher(buffer, gate, cfg, on_join=on_join)
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"), blocked=True)
    await watcher.drain()

    assert calls == []
    assert buffer.recent("g1")[-1].blocked is True
    assert buffer.recent("g1")[-1].ctx.text == "H12-4 掉什么材料啊"


# ---------------------------------------------------------------------------
# #4 分群观察期暂停主动发言 与 #6 分群接话信号动态分值
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watcher_observation_period_pauses_ambient_and_auto_resumes(work_dir: Any) -> None:
    """观察期内暂停 join / reply_to_me，满阈值后自动放行；observe_only=True 仍最高优先。"""
    import time

    from stellar.conversation.ambient import AmbientStore

    clock = FakeClock(time.monotonic())
    cfg = AmbientConfig(
        observe_only=False,
        observe_min_messages=3,
        quiet_gap_s=0.0,
        join_confidence=0.1,
        cold_window_s=100_000.0,
        dir=str(work_dir / "ambient"),
        persist=True,
    )
    store = AmbientStore(cfg.dir)
    buffer = AmbientBuffer(cfg, clock=clock, store=store)
    gate = ParticipationGate(cfg, clock=clock, rng=lambda: 0.0)
    joined: list[str] = []

    async def on_join(ctx, decision, transcript):
        joined.append(ctx.text)
        return "收到"

    watcher = AmbientWatcher(buffer, gate, cfg, on_join=on_join)
    for i in range(2):
        clock.advance(5.0)
        watcher.observe("g-obs", make_ctx(text=f"H12-4 掉什么材料 {i}", origin="ambient"))
        await watcher.drain()
    assert joined == []
    status_mid = watcher.observe_status("g-obs")
    assert status_mid == {"active": True, "seen": 2, "target": 3, "observe_only": False}

    # 重建 watcher 模拟重启，已观测计数从磁盘恢复
    buffer2 = AmbientBuffer(cfg, clock=clock, store=store)
    watcher2 = AmbientWatcher(buffer2, gate, cfg, on_join=on_join)
    clock.advance(5.0)
    watcher2.observe("g-obs", make_ctx(text="H12-4 掉什么材料 2", origin="ambient"))
    await watcher2.drain()
    assert len(joined) == 1
    assert watcher2.observe_status("g-obs") == {"active": False, "seen": 3, "target": 3, "observe_only": False}

    # 手动 observe_only=True 优先级高于观察期
    cfg_manual = AmbientConfig(
        observe_only=True,
        observe_min_messages=1,
        quiet_gap_s=0.0,
        join_confidence=0.1,
    )
    watcher_manual = AmbientWatcher(
        AmbientBuffer(cfg_manual),
        ParticipationGate(cfg_manual, clock=FakeClock(), rng=lambda: 0.0),
        cfg_manual,
        on_join=on_join,
    )
    watcher_manual.observe("g-m", make_ctx(text="H12-4 掉什么材料？", origin="ambient"))
    await watcher_manual.drain()
    assert len(joined) == 1
    assert watcher_manual.observe_status("g-m")["observe_only"] is True


def test_watcher_observation_follows_style_messages_seen() -> None:
    """observe_follow_style=True 时复用风格已见消息数作为观察门槛。"""
    seen_map = {"g1": 2}
    cfg = AmbientConfig(observe_only=False, observe_follow_style=True, quiet_gap_s=0.0)
    watcher = AmbientWatcher(
        AmbientBuffer(cfg),
        ParticipationGate(cfg),
        cfg,
        seen_of=lambda gid: seen_map.get(gid, 0),
        style_min_of=lambda _gid: 5,
    )
    assert watcher.observe_status("g1") == {"active": True, "seen": 2, "target": 5, "observe_only": False}

    seen_map["g1"] = 5
    assert watcher.observe_status("g1") == {"active": False, "seen": 5, "target": 5, "observe_only": False}


def test_gate_applies_learned_signal_scale_and_manual_override() -> None:
    """#6: 普通 join 吃 why_question 学习分值、question_bonus_scale 与人工覆盖；不影响 addressed。"""
    base_cfg = AmbientConfig(cold_window_s=100_000.0)
    learned = {"g1": {"why_question": 0.1}}
    gate = ParticipationGate(
        base_cfg,
        clock=FakeClock(),
        rng=lambda: 0.0,
        join_scores_of=lambda gid: learned.get(gid, {}),
    )
    details: dict[str, float] = {}
    score, _reason = gate.score_join(
        entry("为啥今天掉率这么低", ts=1000.0),
        (),
        details=details,
        learned_scores=learned["g1"],
    )
    assert details["question"] == pytest.approx(0.1)
    assert score > 0

    # 多问句词同时存在时，强疑问标点不按弱学习分拉低，保留默认问句加分
    d_multi: dict[str, float] = {}
    gate.score_join(
        entry("为什么这关过不去？", ts=1000.0),
        (),
        details=d_multi,
        learned_scores=learned["g1"],
    )
    assert d_multi["question"] == pytest.approx(_QUESTION_BONUS)

    # 完整 evaluate 自动通过 join_scores_of 读取学习分值并应用人工覆盖与缩放倍率
    cfg_override = base_cfg.model_copy(
        update={
            "question_bonus_scale": 0.5,
            "join_score_overrides": {"why_question": 0.24},
            "join_confidence": 0.1,
        }
    )
    d_ov: dict[str, float] = {}
    gate.score_join(
        entry("为啥没人打这关", ts=1000.0),
        (),
        details=d_ov,
        cfg=cfg_override,
        learned_scores=learned["g1"],
    )
    assert d_ov["question"] == pytest.approx(0.12)

    # addressed 点名不受 why_question 负分或零分影响
    cfg_zero = base_cfg.model_copy(update={"question_bonus_scale": 0.0, "names": ["阿米娅"]})
    gate_zero = ParticipationGate(cfg_zero, clock=FakeClock(), rng=lambda: 0.0)
    decision = gate_zero.evaluate("g1", [entry("阿米娅 为什么", ts=1000.0)])
    assert decision.action == "answer" and decision.reason == "addressed"


async def test_exclusive_group_skips_queued_judge_and_suppresses_inflight_join() -> None:
    cfg = AmbientConfig(
        quiet_gap_s=0, observe_only=False, min_window_messages=1, judge_enabled=True,
        judge_min_score=0, judge_max_score=1, join_confidence=0,
    )
    judge = _StubJudge(True)
    gate = ParticipationGate(cfg, clock=FakeClock(), rng=lambda: 0.0)
    watcher = AmbientWatcher(
        AmbientBuffer(cfg), gate, cfg, judge=judge, group_busy=lambda ctx: True,
        on_join=lambda *args: pytest.fail("group busy"),
    )
    watcher.observe("g1", make_ctx(text="H12-4 掉什么材料啊", origin="ambient"))
    await watcher.drain()
    assert judge.calls == 0
    await watcher.aclose()

    agent = _StubAgent("正在生成的插话")
    channel = ListReplyChannel()
    pipeline = build_pipeline(agent, channel=channel, group_busy=lambda ctx: bool(agent.calls))
    await pipeline.handle_ambient(
        make_ctx(text="这模组什么效果"),
        ParticipationDecision(action="join", confidence=0.8, reason="chime_in"),
        [entry("这模组什么效果")],
    )
    assert len(agent.calls) == 1 and not channel.sent
