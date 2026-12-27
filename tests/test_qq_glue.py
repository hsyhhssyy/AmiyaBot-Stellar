"""框架胶水层（``integrations/qq/`` + ``gateway.py``）的离线校验。

这是测试里唯一 import ``amiyabot`` 的文件，代价是较慢的导入，换来的是：
框架升级把 ``on_event`` / ``api.put_interaction_response`` / ``markdown_content``
改掉时这里立刻失败，而不是上线后「按钮点了没反应」。

全程不触网：只构造 Bot 对象、注册 handler，然后手工调用 handler。
"""

from __future__ import annotations

import asyncio
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("amiyabot", reason="胶水层用例需要 amiyabot（分层红线允许本文件 import）")

from amiyabot.adapters.tencent.qqGroup.builder import SeqService, build_message_send
from amiyabot.builtin.message import Event
from amiyabot.builtin.messageChain import Chain

from stellar.app import assemble
from stellar.config import BehaviorConfig, LLMConfig, PluginConfig, PluginsSection, ReplyConfig, Secrets, Settings
from stellar.conversation.interaction import BUTTON_EXPIRED_REPLY
from stellar.conversation.tickets import ButtonTicketStore
from stellar.core.chatlog import ROLE_USER, ChatLog
from stellar.core.contracts import Button, ProbeReport, RequestContext
from stellar.core.journal import ReplyJournal
from stellar.gateway import QQBotGateway
from stellar.integrations.qq.chain import (
    KEYBOARD_SUPPORTED,
    PERMISSION_ALL,
    PERMISSION_SPECIFIED,
    build_inline_keyboard,
)
from stellar.integrations.qq.channel import (
    AmiyaBotReplyChannel,
    InteractionReplyResponder,
)
from stellar.plugins.runtime import PluginRuntime
from tests.conftest import FakeClock

BUTTON_EVENT: dict[str, Any] = {
    "application_id": "102000001",
    "chat_type": 1,
    "data": {"resolved": {"button_data": "看野地秘行"}, "type": 11},
    "group_member_openid": "MEMBER",
    "group_openid": "GROUP",
    "group_id": "GID",
    "id": "EVT-1",
    "scene": "group",
    "type": 11,
    "version": 1,
}


C2C_EVENT: dict[str, Any] = {
    "chat_type": 2,
    "data": {"resolved": {"button_data": "confirm:once"}, "type": 11},
    "id": "EVT-2",
    "scene": "c2c",
    "type": 11,
    "user_openid": "USER",
}


def _settings(**reply_overrides: Any) -> Settings:
    return Settings(
        secrets=Secrets(
            qq_appid="102000001",
            qq_client_secret="secret",
        ),
        behavior=BehaviorConfig(
            llm=LLMConfig(api_key="sk-test", model="deepseek-flash"),
            reply=ReplyConfig(**reply_overrides),
        ),
    )


class _StubPipeline:
    """只记录收到的上下文，不跑 Agent（胶水层用例不测推理）。"""

    def __init__(self) -> None:
        self.seen: list[Any] = []

    async def handle(self, ctx: Any) -> None:
        self.seen.append(ctx)

    async def handle_ambient(self, *args: Any, **kwargs: Any) -> None:
        return None


class _StubResponse:
    """冒充框架 ``put_interaction_response`` 的返回值（``.response.status`` / ``.error``）。"""

    def __init__(self, status: int = 200, text: str = "") -> None:
        self.status = status
        self.text = text
        self.response = SimpleNamespace(status=status)
        self.error = None

    def __str__(self) -> str:
        return self.text


class _StubAPI:
    """记录互动回应；``fail_with`` / ``status`` 用来模拟两种失败形态。"""

    def __init__(self) -> None:
        self.acks: list[tuple[str, int]] = []
        self.fail_with: Exception | None = None
        self.status = 200

    async def put_interaction_response(self, interaction_id: str, code: int = 0) -> _StubResponse:
        if self.fail_with is not None:
            raise self.fail_with
        self.acks.append((interaction_id, code))
        return _StubResponse(self.status)


class _StubInstance:
    """只实现框架 ``Event.reply`` 依赖的两个入口。"""

    def __init__(self) -> None:
        self.api = _StubAPI()
        self.appid = "102000001"
        self.sent: list[tuple[str, Chain]] = []

    async def send_event_message(self, chain: Chain, event_id: str = "", is_sync: bool = True):
        self.sent.append((event_id, chain))
        return []


async def _fire(handler: Any, data: dict, instance: _StubInstance) -> None:
    """模拟框架分派：handler 收到的是真实 ``Event`` 对象（带 instance）。"""
    await handler(Event(instance, "INTERACTION_CREATE", data), instance)


def _build_gateway(pipeline: Any, tickets: Any = None, **reply_overrides: Any) -> QQBotGateway:
    return QQBotGateway.build(_settings(**reply_overrides), pipeline, tickets=tickets)


# ---------------------------------------------------------------------------
# 注册与分派
# ---------------------------------------------------------------------------


def test_gateway_registers_message_and_interaction_handlers() -> None:
    """消息处理器与按钮回调处理器都要挂上——少一个就是「完全没反应」。"""
    gateway = _build_gateway(_StubPipeline())

    assert len(gateway.bot.message_handlers) == 1
    assert "INTERACTION_CREATE" in gateway.bot.event_handlers


async def test_button_click_is_acked_then_dispatched_as_user_message() -> None:
    """点击 → 先回应（否则客户端转圈）→ 当作「用户说了按钮那句话」进 Pipeline。"""
    pipeline = _StubPipeline()
    gateway = _build_gateway(pipeline)
    handler = gateway.bot.event_handlers["INTERACTION_CREATE"][0]
    instance = _StubInstance()

    await _fire(handler, BUTTON_EVENT, instance)

    assert instance.api.acks == [("EVT-1", 0)], "必须先回应互动，否则客户端一直 loading"
    assert len(pipeline.seen) == 1

    ctx = pipeline.seen[0]
    assert ctx.text == "看野地秘行"
    assert ctx.session_key == "group:GID:MEMBER", "会话键要与普通群消息一致，才能接上刚才那段对话"
    assert ctx.origin == "mention"
    assert isinstance(ctx.raw, InteractionReplyResponder)


async def test_non_button_interaction_is_ignored() -> None:
    """消息反馈 / 授权等其它互动：不回应、不回话（各自走另一套语义）。"""
    pipeline = _StubPipeline()
    gateway = _build_gateway(pipeline)
    handler = gateway.bot.event_handlers["INTERACTION_CREATE"][0]
    instance = _StubInstance()

    await _fire(handler, {**BUTTON_EVENT, "type": 13, "data": {"type": 13}}, instance)

    assert instance.api.acks == []
    assert pipeline.seen == []


async def test_click_from_another_user_is_rejected_without_agent() -> None:
    """按钮是「问某一个人」的：别人点了只回「没有权限」，不进 Agent、不发消息。"""
    store = ButtonTicketStore(ReplyConfig())
    store.issue("group:GID:MEMBER", "OWNER")  # 这条按钮是发给 OWNER 的
    pipeline = _StubPipeline()
    gateway = _build_gateway(pipeline, tickets=store)
    handler = gateway.bot.event_handlers["INTERACTION_CREATE"][0]
    instance = _StubInstance()

    await _fire(handler, BUTTON_EVENT, instance)  # 点击者是 MEMBER

    assert instance.api.acks == [("EVT-1", 4)], "4 = 没有权限，客户端会直接提示"
    assert pipeline.seen == [], "不该替他跑一遍 Agent"
    assert instance.sent == [], "群里不额外多说一句"


async def test_expired_click_is_answered_without_agent() -> None:
    """过期的按钮：不跑 Agent（脱离上下文的选项只会答非所问），但要回一句「过期了」。"""
    clock = FakeClock()
    store = ButtonTicketStore(ReplyConfig(button_ttl_s=300), clock=clock)
    store.issue("group:GID:MEMBER", "MEMBER")
    clock.advance(301)

    pipeline = _StubPipeline()
    gateway = _build_gateway(pipeline, tickets=store)
    handler = gateway.bot.event_handlers["INTERACTION_CREATE"][0]
    instance = _StubInstance()

    await _fire(handler, BUTTON_EVENT, instance)

    assert instance.api.acks == [("EVT-1", 0)], "过期也要回应，否则客户端一直转圈"
    assert pipeline.seen == []
    assert instance.sent, "点了不能没反应"
    markdown = instance.sent[0][1].chain[0].get()["markdown"]["content"]
    assert markdown.startswith('<qqbot-at-user id="MEMBER" />'), "过期提示也要 @ 点按钮的人"
    assert BUTTON_EXPIRED_REPLY in markdown


async def test_click_without_ticket_still_works() -> None:
    """进程重启后票据表是空的：放行（宁可多答一次，也不要部署完按钮全失效）。"""
    pipeline = _StubPipeline()
    gateway = _build_gateway(pipeline, tickets=ButtonTicketStore(ReplyConfig()))
    handler = gateway.bot.event_handlers["INTERACTION_CREATE"][0]
    instance = _StubInstance()

    await _fire(handler, BUTTON_EVENT, instance)

    assert instance.api.acks == [("EVT-1", 0)]
    assert len(pipeline.seen) == 1


async def test_ack_is_delegated_to_framework(caplog: pytest.LogCaptureFixture) -> None:
    """回应走框架的 ``Event.ack_interaction``（协议细节在 amiyabot>=2.1.8，本项目不重复实现）。"""
    pipeline = _StubPipeline()
    gateway = _build_gateway(pipeline, tickets=ButtonTicketStore(ReplyConfig()))
    handler = gateway.bot.event_handlers["INTERACTION_CREATE"][0]
    instance = _StubInstance()

    await _fire(handler, BUTTON_EVENT, instance)

    assert instance.api.acks == [("EVT-1", 0)], "互动 id 用事件体的 id，code=0 表示成功"
    assert not [r for r in caplog.records if r.levelname == "WARNING"], "正常路径不该有告警"


async def test_ack_failure_does_not_block_the_click() -> None:
    """回应失败（超时/异常）不能让点击白点：消息照发，只记一条告警。"""
    pipeline = _StubPipeline()
    gateway = _build_gateway(pipeline, tickets=ButtonTicketStore(ReplyConfig()))
    handler = gateway.bot.event_handlers["INTERACTION_CREATE"][0]
    instance = _StubInstance()
    instance.api.fail_with = TimeoutError("ack timeout")

    await _fire(handler, BUTTON_EVENT, instance)

    assert len(pipeline.seen) == 1, "回应失败也要继续处理这次点击"


async def test_ack_rejected_by_platform_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """平台拒收（非 2xx）时不抛异常，但要留一条 WARNING——框架自己只记 debug。"""
    pipeline = _StubPipeline()
    gateway = _build_gateway(pipeline, tickets=ButtonTicketStore(ReplyConfig()))
    handler = gateway.bot.event_handlers["INTERACTION_CREATE"][0]
    instance = _StubInstance()
    instance.api.status = 400

    with caplog.at_level("WARNING", logger="stellar"):
        await _fire(handler, BUTTON_EVENT, instance)

    assert len(pipeline.seen) == 1
    assert any("interaction ack rejected" in record.getMessage() for record in caplog.records)
    assert any("400" in record.getMessage() for record in caplog.records), "日志里要能看出 HTTP 码"


# ---------------------------------------------------------------------------
# 键盘序列化
# ---------------------------------------------------------------------------


def test_keyboard_payload_shape() -> None:
    """按官方结构序列化：rows[].buttons[] + render_data.label + action.type=1(回调)。"""
    if not KEYBOARD_SUPPORTED:  # pragma: no cover - 取决于安装的框架版本
        pytest.skip("当前 amiyabot 不带键盘支持")

    keyboard = build_inline_keyboard(
        "102000001",
        [
            [Button(label="看野地秘行", data="看野地秘行"), Button(label="看城市骑兵", data="看城市骑兵")],
            [Button(label="换" * 20, data="换一批")],
        ],
    )

    payload = keyboard.dict()

    assert payload["bot_appid"] == 102000001
    assert len(payload["rows"]) == 2

    first = payload["rows"][0]["buttons"][0]
    assert first["render_data"]["label"] == "看野地秘行"
    assert first["render_data"]["style"] == 1
    assert first["action"]["type"] == 1, "1 = 回调按钮（点击推 INTERACTION_CREATE）"
    assert first["action"]["data"] == "看野地秘行"
    assert first["action"]["permission"]["type"] == 2, "2 = 所有人可操作"

    too_long = payload["rows"][1]["buttons"][0]["render_data"]["label"]
    assert len(too_long) == 10, "平台 label 上限 10 字，必须夹回"
    assert payload["rows"][1]["buttons"][0]["action"]["data"] == "换一批", "data 保留完整句子"


def test_keyboard_is_empty_for_no_buttons() -> None:
    assert build_inline_keyboard("102000001", []) is None


def test_keyboard_binds_click_to_addressed_user() -> None:
    """``owner_id`` 非空 → ``permission.type=0``（指定用户）+ ``specify_user_ids``。

    ⚠️ 平台取值是「0 指定用户 / 2 所有人」：把 0 写成 2 就是「谁都能点」，
    而写反了更糟——按钮会变成没人点得动，所以这条用例把两个值都钉住。
    """
    if not KEYBOARD_SUPPORTED:  # pragma: no cover - 取决于安装的框架版本
        pytest.skip("当前 amiyabot 不带键盘支持")

    keyboard = build_inline_keyboard(
        "102000001",
        [[Button(label="看野地秘行", data="看野地秘行")]],
        owner_id="MEMBER_OPENID",
    )

    permission = keyboard.dict()["rows"][0]["buttons"][0]["action"]["permission"]

    assert PERMISSION_SPECIFIED == 0
    assert permission["type"] == 0
    assert permission["specify_user_ids"] == ["MEMBER_OPENID"]
    assert permission["specify_role_ids"] == []


class _StubMessage:
    """只实现 ``Message.send``：通道把它当 ``ctx.raw`` 发 ``Chain``。"""

    def __init__(self) -> None:
        self.sent: list[Chain] = []

    async def send(self, chain: Chain) -> None:
        self.sent.append(chain)


def _keyboard_permission(chain: Chain) -> dict:
    payload = chain.chain[0].get()
    return payload["keyboard"]["content"]["rows"][0]["buttons"][0]["action"]["permission"]


async def test_channel_locks_buttons_to_context_user() -> None:
    """通道把 ``ctx.user_id`` 写进键盘权限：出向这一步就决定了谁点得动。"""
    if not KEYBOARD_SUPPORTED:  # pragma: no cover
        pytest.skip("当前 amiyabot 不带键盘支持")

    message = _StubMessage()
    ctx = RequestContext(text="hi", user_id="MEMBER", channel="group", channel_id="GID", raw=message)
    channel = AmiyaBotReplyChannel(ReplyConfig(), "102000001")

    await channel.send(ctx, "选一个", buttons=[[Button(label="看A", data="看A")]])

    permission = _keyboard_permission(message.sent[0])
    assert permission["type"] == PERMISSION_SPECIFIED
    assert permission["specify_user_ids"] == ["MEMBER"]


async def test_channel_can_open_buttons_to_everyone() -> None:
    """``button_owner_only=false`` 时才退回「所有人可点」（type=2）。"""
    if not KEYBOARD_SUPPORTED:  # pragma: no cover
        pytest.skip("当前 amiyabot 不带键盘支持")

    message = _StubMessage()
    ctx = RequestContext(text="hi", user_id="MEMBER", channel="group", channel_id="GID", raw=message)
    channel = AmiyaBotReplyChannel(ReplyConfig(button_owner_only=False), "102000001")

    await channel.send(ctx, "选一个", buttons=[[Button(label="看A", data="看A")]])

    permission = _keyboard_permission(message.sent[0])
    assert PERMISSION_ALL == 2
    assert permission["type"] == PERMISSION_ALL
    assert permission["specify_user_ids"] == []


# ---------------------------------------------------------------------------
# @ 提问者（群聊走 markdown 的 <qqbot-at-user>）
# ---------------------------------------------------------------------------


async def test_channel_ats_addressed_user_only_when_asked() -> None:
    """``at=True`` 的那条带 @ 且走 markdown；下一条（``at=False``）回到纯文本、不再 @。"""
    message = _StubMessage()
    ctx = RequestContext(text="hi", user_id="MEMBER", channel="group", channel_id="GID", raw=message)
    channel = AmiyaBotReplyChannel(ReplyConfig(), "102000001")

    await channel.send(ctx, "第一句", at=True)
    await channel.send(ctx, "第二句", at=False)

    first = message.sent[0].chain[0].get()
    assert first["markdown"]["content"] == '<qqbot-at-user id="MEMBER" /> 第一句'
    assert first.get("keyboard") is None, "只有 @ 时不该顺手带上空键盘"

    second = message.sent[1].chain[0]
    assert second.content == "第二句", "同轮后续消息不 @，也不用退化成 markdown"


async def test_channel_never_ats_in_direct_chat() -> None:
    """私聊没有 @ 的概念：``at=True`` 也要忽略。"""
    message = _StubMessage()
    ctx = RequestContext(text="hi", user_id="USER", channel="direct", raw=message)
    channel = AmiyaBotReplyChannel(ReplyConfig(), "102000001")

    await channel.send(ctx, "在的", at=True)

    assert message.sent[0].chain[0].content == "在的"


async def test_interaction_reply_ats_clicker_on_first_message() -> None:
    """点完按钮的第一条回复要 @ 点击者（他刚做了动作，不 @ 会像自言自语）。"""
    instance = _StubInstance()
    event = Event(instance, "INTERACTION_CREATE", BUTTON_EVENT)
    responder = InteractionReplyResponder(event, "102000001", owner_id="MEMBER", at_id="MEMBER")

    await responder.send_interaction("野地秘行是能天使的第一套皮肤。", at=True)
    await responder.send_interaction("还想看别的吗？", at=False)

    first = instance.sent[0][1].chain[0].get()["markdown"]["content"]
    assert first == '<qqbot-at-user id="MEMBER" /> 野地秘行是能天使的第一套皮肤。'
    assert instance.sent[1][1].chain[0].content == "还想看别的吗？"


# ---------------------------------------------------------------------------
# 交互回复（2.1.7 起走框架的事件锚点）
# ---------------------------------------------------------------------------


async def test_interaction_reply_goes_through_event_reply() -> None:
    """回复交给框架的 ``Event.reply``：锚点、场景字段、markdown+键盘都由框架组装。"""
    instance = _StubInstance()
    event = Event(instance, "INTERACTION_CREATE", BUTTON_EVENT)
    responder = InteractionReplyResponder(event, "102000001")

    await responder.send_interaction("野地秘行是能天使的第一套皮肤。")
    await responder.send_interaction("还想看别的吗？", buttons=[[Button(label="看城市骑兵", data="看城市骑兵")]])

    assert [event_id for event_id, _ in instance.sent] == ["EVT-1", "EVT-1"]
    first_chain = instance.sent[0][1]
    assert first_chain.data.event_id == "EVT-1"
    assert first_chain.data.channel_openid == "GROUP", "群消息的发送目标是 group_openid"
    assert first_chain.data.is_direct is False

    plain = first_chain.chain[0]
    assert plain.content == "野地秘行是能天使的第一套皮肤。", "没有按钮时仍是普通文本消息"

    with_keyboard = instance.sent[1][1].chain[0].get()
    assert with_keyboard["markdown"]["content"] == "还想看别的吗？"
    assert with_keyboard["keyboard"]["content"]["rows"][0]["buttons"][0]["action"]["data"] == "看城市骑兵"


async def test_interaction_followup_buttons_keep_the_same_owner() -> None:
    """点完按钮后的下一组按钮仍只给点击者本人：身份要一路带下去，否则第二层就放开了。"""
    if not KEYBOARD_SUPPORTED:  # pragma: no cover
        pytest.skip("当前 amiyabot 不带键盘支持")

    instance = _StubInstance()
    event = Event(instance, "INTERACTION_CREATE", BUTTON_EVENT)
    responder = InteractionReplyResponder(event, "102000001", owner_id="MEMBER")

    await responder.send_interaction(
        "还想看别的吗？",
        buttons=[[Button(label="看城市骑兵", data="看城市骑兵")]],
    )

    permission = _keyboard_permission(instance.sent[0][1])
    assert permission["type"] == PERMISSION_SPECIFIED
    assert permission["specify_user_ids"] == ["MEMBER"]


async def test_interaction_reply_can_carry_images() -> None:
    """2.1.6 之后交互回复也能发图（更早直连 API 时只能丢日志）。"""
    instance = _StubInstance()
    event = Event(instance, "INTERACTION_CREATE", BUTTON_EVENT)
    responder = InteractionReplyResponder(event, "102000001")

    await responder.send_interaction("", images=["https://example.com/cards/a.png"])

    chain = instance.sent[0][1]
    assert chain.chain, "图片必须进 chain，否则等于没发"
    assert chain.data.event_id == "EVT-1"


async def test_interaction_reply_uses_direct_scene_for_c2c() -> None:
    instance = _StubInstance()
    event = Event(instance, "INTERACTION_CREATE", C2C_EVENT)
    responder = InteractionReplyResponder(event, "102000001")

    await responder.send_interaction("好")

    chain = instance.sent[0][1]
    assert chain.data.is_direct is True
    assert chain.data.user_openid == "USER"


async def test_interaction_reply_uses_envelope_event_id() -> None:
    """2.1.7：信封事件 id 是锚点，``d.id`` 只用于 PUT 回应。

    这条锁的是「框架把 ``Event.event_id`` 一路传到 payload」——
    用错 id 的表现是平台返回 ``40034025``，日志里只有一个 WARNING。
    """
    instance = _StubInstance()
    event = Event(instance, "INTERACTION_CREATE", BUTTON_EVENT, "ENVELOPE-ID")
    responder = InteractionReplyResponder(event, "102000001")

    await responder.send_interaction("文本")

    assert [event_id for event_id, _ in instance.sent] == ["ENVELOPE-ID"]
    assert instance.sent[0][1].data.event_id == "ENVELOPE-ID"
    assert event.data["id"] == "EVT-1", "事件体里的互动 id 不能被改动（ack 还要用）"


async def test_framework_builds_event_anchored_payload() -> None:
    """锁住我们依赖的框架行为：event_id 锚点 + msg_seq 递增 + 不填 msg_id。"""
    instance = _StubInstance()
    chain = Chain(at=False).markdown_content("文本")

    from amiyabot.builtin.message import MessageStructure

    message = MessageStructure(instance)
    message.event_id = BUTTON_EVENT["id"]
    message.channel_openid = BUTTON_EVENT["group_openid"]
    message.channel_id = BUTTON_EVENT["group_id"]
    chain.data = message

    seq = SeqService()
    first = (await build_message_send(instance.api, chain, seq))[0]
    second = (await build_message_send(instance.api, chain, seq))[0]

    assert first["event_id"] == "EVT-1"
    assert first["msg_seq"] == 1 and second["msg_seq"] == 2
    assert not first.get("msg_id"), "事件锚点场景不能同时带 msg_id"
    assert first["markdown"]["content"] == "文本"


# ---------------------------------------------------------------------------
# 群风格采样：网关是唯一的采样入口
# ---------------------------------------------------------------------------


class _StubStyle:
    """记录被采样的上下文；``fail=True`` 时模拟采样异常。"""

    def __init__(self, fail: bool = False) -> None:
        self.seen: list[Any] = []
        self.fail = fail

    def observe(self, ctx: Any, **kwargs: Any) -> None:
        if self.fail:
            raise RuntimeError("sampler boom")
        self.seen.append(ctx)


def _fake_message(**overrides: Any) -> SimpleNamespace:
    """构造一条够网关解析的「群消息」（字段全部走 getattr 默认值）。"""
    payload: dict[str, Any] = {
        "text": "草",
        "user_id": "MEMBER",
        "nickname": "甲",
        "channel_id": "GROUP",
        "is_at": False,
        "guild_id": "",
        "message_id": "M1",
        "is_self": False,
        "message": None,
        "at_target": [],
        "reference_message_id": "",
        "is_admin": False,
        "attachments": [],
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


async def _dispatch(gateway: QQBotGateway, data: Any) -> None:
    """模拟框架分派一条消息：先 verify，再调 handler。"""
    item = gateway.bot.message_handlers[0]
    assert await item.custom_verify(data) is True
    await item.function(data)


async def test_group_message_is_fed_to_style_sampler() -> None:
    """旁听消息（没 @）也要进风格采样——群风格学的是「大家平时怎么说话」。"""
    pipeline = _StubPipeline()
    style = _StubStyle()
    gateway = QQBotGateway.build(_settings(), pipeline, style=style)

    await _dispatch(gateway, _fake_message(text="草"))

    assert [ctx.text for ctx in style.seen] == ["草"]
    assert style.seen[0].channel == "group"


async def test_mention_message_feeds_style_then_pipeline() -> None:
    """被点名的消息同样是「这个群在说话」：先采样，再进 Pipeline。"""
    pipeline = _StubPipeline()
    style = _StubStyle()
    gateway = QQBotGateway.build(_settings(), pipeline, style=style)

    await _dispatch(gateway, _fake_message(text="银灰精二", is_at=True))

    assert len(style.seen) == 1
    assert len(pipeline.seen) == 1


async def test_style_failure_never_blocks_the_reply() -> None:
    """采样抛异常必须被吞掉：学风格是顺带的，回消息才是正事。"""
    pipeline = _StubPipeline()
    gateway = QQBotGateway.build(_settings(), pipeline, style=_StubStyle(fail=True))

    await _dispatch(gateway, _fake_message(text="银灰精二", is_at=True))

    assert len(pipeline.seen) == 1, "采样失败不该挡住回复"


# ---------------------------------------------------------------------------
# 群知识库采样：与风格共用接收通路，但任何异常同样不能挡住回复
# ---------------------------------------------------------------------------


class _StubKB:
    """记录被采样的上下文；``fail=True`` 时模拟采样异常。"""

    def __init__(self, fail: bool = False) -> None:
        self.seen: list[Any] = []
        self.fail = fail

    def observe(self, ctx: Any, **kwargs: Any) -> None:
        if self.fail:
            raise RuntimeError("kb boom")
        self.seen.append(ctx)


async def test_group_message_is_fed_to_group_memory() -> None:
    """群消息进群记忆采样：记的是「大家说过什么」。"""
    pipeline = _StubPipeline()
    groupkb = _StubKB()
    gateway = QQBotGateway.build(_settings(), pipeline, groupkb=groupkb)

    await _dispatch(gateway, _fake_message(text="明天打合约"))

    assert [ctx.text for ctx in groupkb.seen] == ["明天打合约"]


async def test_group_memory_failure_never_blocks_the_reply() -> None:
    """采样抛异常必须被吞掉：记不记得住是次要的，回消息才是正事。"""
    pipeline = _StubPipeline()
    gateway = QQBotGateway.build(_settings(), pipeline, groupkb=_StubKB(fail=True))

    await _dispatch(gateway, _fake_message(text="银灰精二", is_at=True))

    assert len(pipeline.seen) == 1, "采样失败不该挡住回复"


@pytest.mark.parametrize("mention", [False, True])
async def test_received_message_feeds_sticker_observer_before_dispatch(mention: bool) -> None:
    pipeline = _StubPipeline()
    observed = []
    stickers = SimpleNamespace(observe=Mock(side_effect=lambda ctx: observed.append(ctx)))
    watcher = SimpleNamespace(observe=Mock(), remember=Mock())
    gateway = QQBotGateway.build(_settings(), pipeline, watcher=watcher, stickers=stickers)
    url = "https://example.com/sticker.gif"
    message = _fake_message(
        text="",
        is_at=mention,
        image=[url],
        message={"attachments": [{"content_type": "image/gif", "url": url}]},
    )

    await _dispatch(gateway, message)

    stickers.observe.assert_called_once()
    ctx = observed[0]
    assert ctx.image_urls == [url]
    assert ctx.faces == []
    assert ctx.channel_id == "GROUP"
    if mention:
        assert pipeline.seen == [ctx]
        watcher.remember.assert_called_once_with("GROUP", ctx)
        watcher.observe.assert_not_called()
    else:
        assert pipeline.seen == []
        watcher.observe.assert_called_once_with("GROUP", ctx)
        watcher.remember.assert_not_called()


@pytest.mark.parametrize("mention", [False, True])
async def test_sticker_observe_failure_preserves_message_dispatch(
    mention: bool, caplog: pytest.LogCaptureFixture
) -> None:
    pipeline = _StubPipeline()
    stickers = SimpleNamespace(observe=Mock(side_effect=RuntimeError("sticker collection failed")))
    watcher = SimpleNamespace(observe=Mock(), remember=Mock())
    gateway = QQBotGateway.build(_settings(), pipeline, watcher=watcher, stickers=stickers)

    await _dispatch(gateway, _fake_message(text="看看这个", is_at=mention))

    stickers.observe.assert_called_once()
    ctx = stickers.observe.call_args.args[0]
    assert "sticker observe failed" in caplog.text
    if mention:
        assert pipeline.seen == [ctx]
        watcher.remember.assert_called_once_with("GROUP", ctx)
    else:
        assert pipeline.seen == []
        watcher.observe.assert_called_once_with("GROUP", ctx)


# ---------------------------------------------------------------------------
# 引用机器人自己的消息 = 被 @：不能记错标识，也不能被 @ 复核降级
# ---------------------------------------------------------------------------


class _LedgerPipeline(_StubPipeline):
    """带真实回复通道的桩 Pipeline：引用账本在通道上，网关从它读。"""

    def __init__(self) -> None:
        super().__init__()
        self.channel = AmiyaBotReplyChannel()


def _quote_payload(ref: str, quoted: str, *, other_bot_at: bool = False) -> dict[str, Any]:
    return {
        "content": "这个怎么改",
        "mentions": [{"id": "OTHER-BOT", "bot": True}] if other_bot_at else [],
        "msg_elements": [{"message_type": 103, "content": quoted, "author": {"bot": True}}],
        "message_scene": {"ext": [f"ref_msg_idx={ref}"]},
    }


async def test_quoted_self_triggers_reply_by_quote_index() -> None:
    """引用索引命中自己发出的消息 → 与 @ 等价，即使没写 @。"""
    pipeline = _LedgerPipeline()
    pipeline.channel.remember_sent(
        SimpleNamespace(response=SimpleNamespace(json={"id": "ROBOT1.0_x", "ext_info": {"ref_idx": "REFIDX_SELF=="}})),
        "银灰精二要 4 个芯片",
    )
    gateway = QQBotGateway.build(_settings(), pipeline)

    data = _fake_message(
        text="这个怎么改",
        reference_message_id="REFIDX_SELF==",
        message=_quote_payload("REFIDX_SELF==", "银灰精二要 4 个芯片"),
    )
    await _dispatch(gateway, data)

    assert len(pipeline.seen) == 1, "引用自己的消息必须进 Pipeline，不能掉成旁听"


async def test_quoted_self_survives_at_mark_downgrade_check() -> None:
    """引用块里带着别人的 @ 标记时，也不能把「引用我」降级成旁听。"""
    pipeline = _LedgerPipeline()
    pipeline.channel.remember_sent(
        SimpleNamespace(response=SimpleNamespace(json={"id": "ROBOT1.0_x", "ext_info": {"ref_idx": "REFIDX_SELF=="}})),
        "",
    )
    gateway = QQBotGateway.build(_settings(), pipeline)

    data = _fake_message(
        text="这个怎么改",
        reference_message_id="REFIDX_SELF==",
        message=_quote_payload("REFIDX_SELF==", "银灰精二要 4 个芯片", other_bot_at=True),
    )
    await _dispatch(gateway, data)

    assert len(pipeline.seen) == 1


async def test_quote_of_someone_else_stays_ambient() -> None:
    """引用别人的消息仍然只是旁听：引用 ≠ 点名。"""
    pipeline = _LedgerPipeline()
    gateway = QQBotGateway.build(_settings(), pipeline)

    data = _fake_message(
        text="这个怎么改",
        reference_message_id="REFIDX_OTHER==",
        message=_quote_payload("REFIDX_OTHER==", "别人说的话"),
    )
    await _dispatch(gateway, data)

    assert pipeline.seen == []


# ---------------------------------------------------------------------------
# 机器人互刷：连续点名同一人 → 网关静默
# ---------------------------------------------------------------------------


async def test_loop_guard_stops_runaway_bot() -> None:
    """另一个机器人每轮都 @ 我：到阈值后网关直接丢弃，不再进 Pipeline。"""
    pipeline = _StubPipeline()
    gateway = QQBotGateway.build(_settings(), pipeline)
    item = gateway.bot.message_handlers[0]

    for index in range(4):
        data = _fake_message(text=f"第{index}句", is_at=True, user_id="OTHERBOT", message_id=f"m{index}")
        if await item.custom_verify(data):
            await item.function(data)

    assert len(pipeline.seen) == 3, "第 4 次点名该被熔断挡在 Pipeline 之前"


async def test_loop_guard_releases_when_someone_else_speaks() -> None:
    """群里有人插话就恢复：真人追问不该被永久静音。"""
    pipeline = _StubPipeline()
    gateway = QQBotGateway.build(_settings(), pipeline)
    item = gateway.bot.message_handlers[0]

    async def dispatch(data: Any) -> bool:
        if await item.custom_verify(data):
            await item.function(data)
            return True
        return False

    for index in range(4):
        await dispatch(_fake_message(text=f"第{index}句", is_at=True, user_id="OTHERBOT", message_id=f"m{index}"))
    assert len(pipeline.seen) == 3

    await dispatch(_fake_message(text="我也问一句", is_at=True, user_id="HUMAN", message_id="h1"))
    # 换人说话即重置，原来的 OTHERBOT 又能触发一次
    assert await dispatch(_fake_message(text="再说一句", is_at=True, user_id="OTHERBOT", message_id="m9")) is True
    assert len(pipeline.seen) == 5


# ---------------------------------------------------------------------------
# 聊天记录：@ 机器人自己
# ---------------------------------------------------------------------------


async def test_mentioning_the_bot_records_its_own_at_name() -> None:
    """平台把机器人从 mentions 排除了：@ 它时聊天窗口会少一个 chip，网关要补回来。"""
    log = ChatLog(capacity=5)
    gateway = QQBotGateway.build(_settings(), _StubPipeline(), chatlog=log)

    await _dispatch(gateway, _fake_message(text="这关怎么打", is_at=True))

    items, _ = log.history("GROUP")
    assert items[0]["role"] == ROLE_USER
    assert items[0]["at"] == [], "官方行为：机器人不进 mentions"
    assert items[0]["at_bot"] == "阿米娅", "机器人自己的名字要单独补"


async def test_plain_group_message_has_no_bot_at_name() -> None:
    """旁边聊天不该被记成 @我：这个 chip 只在真被点名时出现。"""
    log = ChatLog(capacity=5)
    gateway = QQBotGateway.build(_settings(), _StubPipeline(), chatlog=log)

    await _dispatch(gateway, _fake_message(text="今晚打什么"))

    items, _ = log.history("GROUP")
    assert items[0]["at_bot"] == ""


async def test_bot_at_name_follows_group_ambient_names() -> None:
    """分群改了「名字」就按该群的名字显示，与机器人发言名一致。"""
    from stellar.config import AmbientConfig

    log = ChatLog(capacity=5)
    gateway = QQBotGateway.build(
        _settings(),
        _StubPipeline(),
        ambient_cfg_of=lambda _group: AmbientConfig(names=["兔兔"]),
        chatlog=log,
    )

    await _dispatch(gateway, _fake_message(text="在吗", is_at=True))

    items, _ = log.history("GROUP")
    assert items[0]["at_bot"] == "兔兔"


async def test_bare_mention_records_no_model_placeholder_text() -> None:
    """「只 @ 不说话」的正文是给模型看的占位标记：聊天窗口只留 @ chip，不铺括号。"""
    log = ChatLog(capacity=5)
    gateway = QQBotGateway.build(_settings(), _StubPipeline(), chatlog=log)

    await _dispatch(gateway, _fake_message(text="", is_at=True))

    items, _ = log.history("GROUP")
    assert items[0]["text"] == "", "占位标记不该出现在聊天记录里"
    assert items[0]["at_bot"] == "阿米娅"


@pytest.fixture
def demo_plugins(monkeypatch, work_dir):
    """用示例包的真实声明和 importlib 发现，不向测试解释器安装包。"""
    root = Path(__file__).resolve().parents[1] / "examples" / "plugins"
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    entries = project["entry-points"]["stellar.plugins"]
    dist = work_dir / "stellar_plugin_examples-0.1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Name: {project['name']}\nVersion: {project['version']}\n")
    (dist / "entry_points.txt").write_text("[stellar.plugins]\n" + "".join(f"{k} = {v}\n" for k, v in entries.items()))
    monkeypatch.syspath_prepend(root)
    monkeypatch.syspath_prepend(work_dir)
    return PluginsSection(enabled=True, items={name: PluginConfig(enabled=True) for name in reversed(entries)})


async def test_installed_plugins_work_without_ambient_and_return_to_agent(demo_plugins, channel):
    settings = _settings()
    settings.behavior.ambient.enabled = False
    pipeline = _StubPipeline()
    observers = Mock()
    journal = ReplyJournal()
    rt = PluginRuntime(demo_plugins, channel, journal=journal)
    await rt.start()
    assert rt.active == ("demo-counter", "demo-round")
    gateway = QQBotGateway.build(
        settings, pipeline, watcher=observers, style=observers, groupkb=observers,
        stickers=observers, plugins=rt.dispatcher,
    )
    item = gateway.bot.message_handlers[0]
    for text in ("开始接龙", "今天开始接龙吗", "兔兔开始接龙了", "准备"):
        assert not await item.custom_verify(_fake_message(text=text, message_id=text))
    start = _fake_message(text="兔兔开始接龙", message_id="start")
    assert await item.custom_verify(start)
    assert channel.sent == []
    await _dispatch(gateway, start)
    await _dispatch(gateway, start)
    assert len(channel.sent) == 1 and "准备" in channel.sent[0]
    assert not await item.custom_verify(_fake_message(text="准备", user_id="other", message_id="other"))
    await _dispatch(gateway, _fake_message(text="准备", message_id="ready"))
    assert not await item.custom_verify(_fake_message(text="1", channel_id="else", message_id="else"))
    for text in ("无关发言", "1", "2", "3"):
        await _dispatch(gateway, _fake_message(text=text, message_id=text, user_id="other"))
    assert channel.sent[-1] == "接龙成功，你已完成 1 次。"
    assert channel.contexts[-1].user_id == "other"
    assert journal.count() == 6 and not observers.mock_calls and not pipeline.seen
    assert not await item.custom_verify(_fake_message(text="1", message_id="later"))
    await _dispatch(gateway, _fake_message(text="正常聊天", is_at=True, message_id="normal"))
    assert [ctx.text for ctx in pipeline.seen] == ["正常聊天"]
    await rt.aclose()


@pytest.mark.parametrize("finish", ["timeout", "disable", "end"])
async def test_exclusive_release_restores_ambient_and_learning(demo_plugins, channel, finish):
    demo_plugins.items["demo-round"].options = {"timeout_s": 0.04}
    rt = PluginRuntime(demo_plugins, channel)
    await rt.start()
    watcher = Mock()
    pipeline = _StubPipeline()
    style = _StubStyle()
    gateway = QQBotGateway.build(_settings(), pipeline, watcher=watcher, style=style, plugins=rt.dispatcher)
    await _dispatch(gateway, _fake_message(text="开始接龙", is_at=True, message_id="start"))
    await _dispatch(gateway, _fake_message(text="准备", message_id="ready"))
    assert rt.dispatcher.is_exclusive(channel.contexts[-1])
    if finish == "timeout":
        async with asyncio.timeout(1):
            while len(channel.sent) < 3:
                await asyncio.sleep(0.005)
        assert channel.sent[-1] == "接龙超时。"
    elif finish == "disable":
        await rt.disable("demo-counter")
        assert rt.waiting == {"demo-round": ("demo.counter",)}
        await rt.enable("demo-counter")
    else:
        await _dispatch(gateway, _fake_message(text="结束", user_id="other", message_id="end"))
        assert channel.sent[-1] == "接龙结束。"
    assert not rt.dispatcher.is_exclusive(channel.contexts[-1])
    await _dispatch(gateway, _fake_message(text="路过", message_id="chat"))
    assert [ctx.text for ctx in style.seen] == ["路过"]
    watcher.observe.assert_called_once()
    await asyncio.sleep(0.06)
    assert len(channel.sent) == (2 if finish == "disable" else 3)
    await rt.aclose()


async def test_plugin_gateway_keeps_prefix_blocklist_and_at_checks(demo_plugins, channel):
    settings = _settings()
    settings.behavior.ambient.enabled = False
    settings.behavior.bot.prefix = "!"
    pipeline = _LedgerPipeline()
    pipeline.channel.bot_openid = AsyncMock(return_value="SELF")
    rt = PluginRuntime(demo_plugins, channel)
    await rt.start()
    blocklist = Mock()
    blocklist.level.return_value = "drop"
    gateway = QQBotGateway.build(settings, pipeline, blocklist=blocklist, plugins=rt.dispatcher)
    item = gateway.bot.message_handlers[0]
    assert not await item.custom_verify(_fake_message(text="兔兔开始接龙"))
    assert not await item.custom_verify(_fake_message(text="!兔兔开始接龙", is_self=True))
    assert not await item.custom_verify(_fake_message(text="!兔兔开始接龙", is_bot=True))
    await _dispatch(gateway, _fake_message(text="!兔兔开始接龙", message_id="d"))
    blocklist.level.return_value = "ignore"
    await _dispatch(gateway, _fake_message(text="!兔兔开始接龙", message_id="i"))
    blocklist.level.return_value = ""
    await _dispatch(gateway, _fake_message(
        text="!开始接龙", is_at=True, message_id="o", channel_openid="GROUP",
        message={"content": "<@OTHER> !开始接龙", "mentions": [{"id": "OTHER", "bot": True}]},
    ))
    assert not channel.sent and not pipeline.seen
    await _dispatch(gateway, _fake_message(text="!兔兔开始接龙", message_id="ok", user_id="new"))
    assert len(channel.sent) == 1
    await _dispatch(gateway, _fake_message(text="准备", message_id="ready", user_id="new"))
    await _dispatch(gateway, _fake_message(text="!/reset", is_at=True, message_id="reset", user_id="new"))
    assert [ctx.text for ctx in pipeline.seen] == ["/reset"]
    await rt.aclose()


async def test_assemble_and_shutdown_plugin_host(demo_plugins, channel, monkeypatch, work_dir):
    monkeypatch.chdir(work_dir)
    monkeypatch.setattr("stellar.app.StreamableHTTPToolProvider.probe", AsyncMock(return_value=ProbeReport(ok=False)))
    settings = _settings()
    settings.plugins.enabled = True
    settings.plugins.items = demo_plugins.items
    settings.behavior.ambient.enabled = False
    settings.behavior.stickers.enabled = False
    app = await assemble(settings)
    try:
        assert app.plugins.active == ("demo-counter", "demo-round")
        monkeypatch.setattr(app.channel, "send", channel.send)
        await _dispatch(app.gateway, _fake_message(text="兔兔开始接龙", message_id="1"))
        await _dispatch(app.gateway, _fake_message(text="准备", message_id="2"))
        assert app.pipeline.group_busy(channel.contexts[-1])
        assert await app.pipeline.handle_ambient(channel.contexts[-1], None, []) is None
    finally:
        await app.aclose()
    assert not app.plugins.active and not app.pipeline.group_busy(channel.contexts[-1])
    with pytest.raises(RuntimeError):
        await app.plugin_resources.get_bytes("amiya", "/api/v1/version")


async def test_plugin_image_bytes_pass_through_without_another_download() -> None:
    result = SimpleNamespace(response=SimpleNamespace(json={"id": "sent"}))
    data = _fake_message(send=AsyncMock(return_value=result))
    channel = AmiyaBotReplyChannel(ReplyConfig(), "100000001")
    ctx = RequestContext(text="image", user_id="member", channel_id="group", raw=data)
    await channel.send(ctx, "", sticker=b"image-payload")
    chain = data.send.await_args.args[0]
    assert chain.chain[0].content == b"image-payload"
