"""引用消息解析（``msg_elements``）测试。

背景：用户引用一张图再 @ 机器人说「看看这个」时，平台把原消息塞在
``msg_elements`` 里一起推过来，但 ``amiyabot`` 只解顶层 ``content`` /
``attachments``，所以机器人只看得见后半句。这里锁住三层：

1. 解析层能从官方事件体里取出被引用的文本 / 图片 / 卡片；
2. 契约层把「引用内容」与「用户说的话」分开，不混为一谈；
3. 编排层把引用图真的送进 Agent，且排在用户自己发的图前面。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from stellar.agent import Agent
from stellar.config import AmbientConfig, BotConfig
from stellar.conversation.ambient import AmbientBuffer, AmbientEntry
from stellar.conversation.payload import (
    collapse_forward,
    format_quoted,
    parse_forward,
    parse_quoted,
)
from stellar.conversation.reply import ListReplyChannel
from stellar.conversation.trigger import TRIGGER_MENTION, build_context
from stellar.core.contracts import ChatMessage, RequestContext
from tests.conftest import FakeLLMClient, make_ctx, text_response

QUOTED_IMAGE = "https://multimedia.nt.qq.com.cn/download?fileid=quoted"


def _msg(payload: dict[str, Any], own_images: Sequence[str] = ()) -> Any:
    """构造一个只带 ``message`` / ``image`` 的鸭子类型消息（与框架 Message 同形）。"""
    from types import SimpleNamespace

    return SimpleNamespace(message=payload, image=list(own_images))


def _img_attachment(url: str = QUOTED_IMAGE) -> list[dict[str, Any]]:
    return [{"content_type": "image/jpeg", "url": url, "filename": "a.jpg"}]


# ---------------------------------------------------------------------------
# 解析层
# ---------------------------------------------------------------------------


def test_quoted_image_is_extracted() -> None:
    """截图里的真实形态：引用一张图，正文只说「看看这个」。"""
    data = _msg(
        {
            "content": "看看这个",
            "msg_elements": [
                {
                    "message_type": 103,
                    "author": {"username": "vivi_826197"},
                    "content": "",
                    "attachments": _img_attachment(),
                }
            ],
        }
    )

    text, images, sender, _ = parse_quoted(data)

    assert images == [QUOTED_IMAGE]
    assert text == ""
    assert sender == "vivi_826197"


def test_quoted_text_is_extracted() -> None:
    data = _msg(
        {
            "content": "这是为什么",
            "msg_elements": [
                {"message_type": 103, "author": {"username": "小明"}, "content": "银灰精二要 4 个芯片"}
            ],
        }
    )

    text, images, sender, _ = parse_quoted(data)

    assert text == "银灰精二要 4 个芯片"
    assert images == []
    assert sender == "小明"


def test_quoted_card_title_is_extracted() -> None:
    """引用分享卡片时，信息本体在 ark_data 里，正文只有一句「这卡池值得抽吗」。"""
    data = _msg(
        {
            "content": "这卡池值得抽吗",
            "msg_elements": [
                {"message_type": 103, "ark_data": {"ark_type": "tuwen", "fields": {"title": "限时寻访"}}}
            ],
        }
    )

    text, _, _, _ = parse_quoted(data)

    assert text == "限时寻访"


def test_ark_prompt_wins_over_title() -> None:
    data = _msg(
        {
            "content": "看这个",
            "msg_elements": [{"ark_data": {"prompt": "来自哔哩哔哩的视频", "fields": {"title": "标题"}}}],
        }
    )

    text, _, _, _ = parse_quoted(data)

    assert text == "来自哔哩哔哩的视频"


def test_no_msg_elements_returns_empty() -> None:
    assert parse_quoted(_msg({"content": "在吗"})) == ("", [], "", "")


def test_payload_missing_entirely_is_safe() -> None:
    """非群聊消息 / 桩对象没有 message 属性时不能炸。"""
    from types import SimpleNamespace

    assert parse_quoted(SimpleNamespace()) == ("", [], "", "")
    assert parse_quoted(SimpleNamespace(message=None)) == ("", [], "", "")


def test_current_message_is_deduplicated() -> None:
    """某些推送形态会把当前消息也塞进列表，不能把它当成被引用的原话重复一遍。"""
    data = _msg(
        {
            "content": "看看这个",
            "msg_elements": [{"content": "看看这个", "author": {"username": "u1"}}],
        }
    )

    text, images, _, _ = parse_quoted(data)

    assert text == ""
    assert images == []


def test_nested_elements_are_walked() -> None:
    """聊天记录转发（102）会层层嵌套，被引用的图可能藏在第二层。"""
    data = _msg(
        {
            "content": "你看这段",
            "msg_elements": [
                {
                    "message_type": 102,
                    "content": "=== 消息 1 ===",
                    "msg_elements": [
                        {"content": "先看这个", "attachments": _img_attachment()},
                    ],
                }
            ],
        }
    )

    text, images, _, _ = parse_quoted(data)

    assert "先看这个" in text
    assert images == [QUOTED_IMAGE]


def test_quoted_text_is_truncated() -> None:
    data = _msg({"content": "看", "msg_elements": [{"content": "长" * 900}]})

    text, _, _, _ = parse_quoted(data)

    assert text.startswith("长" * 400)
    assert text.endswith("（引用内容过长，已截断）")
    # 明确告知被截断，模型才不会基于残缺上下文下结论
    assert "已截断" in text


def test_record_is_detected_by_message_type() -> None:
    """聊天记录（102）要单独识别：它是多人对话，不是某一个人的一句话。"""
    data = _msg(
        {
            "content": "看看这个",
            "msg_elements": [{"message_type": 102, "content": "=== 消息 1 ===\n今天吃什么"}],
        }
    )

    text, _, sender, kind = parse_quoted(data)

    assert kind == "record"
    assert sender == "", "聊天记录没有单一发送者，不能拿某一条的 author 冒充"
    assert "今天吃什么" in text


def test_record_is_detected_by_body_mark() -> None:
    """有些推送形态不带 message_type，只能靠正文的「=== 消息 N ===」认。"""
    data = _msg(
        {
            "content": "看",
            "msg_elements": [{"content": "=== 消息 1 ===\n甲：好\n=== 消息 2 ===\n乙：行"}],
        }
    )

    _, _, _, kind = parse_quoted(data)

    assert kind == "record"


def test_record_gets_larger_budget() -> None:
    """聊天记录的上限要宽于单条消息：400 字连一轮对话都装不下。"""
    body = "=== 消息 1 ===\n" + "长" * 1200
    data = _msg({"content": "看", "msg_elements": [{"message_type": 102, "content": body}]})

    text, _, _, _ = parse_quoted(data)

    assert len(text) > 1000, "聊天记录被按 400 字截断了，模型只能看到开头"


def test_record_falls_back_to_message_when_short() -> None:
    data = _msg({"content": "看", "msg_elements": [{"message_type": 102, "content": "短记录"}]})

    text, _, _, kind = parse_quoted(data)

    assert text == "短记录"
    assert kind == "record"


def test_format_quoted_marks_record() -> None:
    ctx = RequestContext(text="总结一下", user_id="u1", quoted_text="甲：好\n乙：行", quoted_kind="record")

    block = format_quoted(ctx)

    assert block.startswith("[引用了一段聊天记录（多人对话）]")
    assert "@" not in block.splitlines()[0], "聊天记录不该被渲染成「引用某人的消息」"


def test_quoted_images_are_capped() -> None:
    urls = [f"https://x/{i}.jpg" for i in range(9)]
    data = _msg(
        {
            "content": "看",
            "msg_elements": [
                {"attachments": [{"content_type": "image/png", "url": u} for u in urls]},
            ],
        }
    )

    _, images, _, _ = parse_quoted(data)

    assert len(images) == 4


def test_non_image_attachments_are_ignored() -> None:
    """语音 / 文件不是图，塞进多模态会让模型报错。"""
    data = _msg(
        {
            "content": "听这个",
            "msg_elements": [
                {
                    "attachments": [
                        {"content_type": "voice", "url": "https://x/a.silk"},
                        {"content_type": "file", "url": "https://x/b.pdf"},
                    ]
                }
            ],
        }
    )

    _, images, _, _ = parse_quoted(data)

    assert images == []


def test_own_images_are_not_duplicated() -> None:
    """引用图恰好等于自己发的图时只算一张。"""
    data = _msg(
        {"content": "看", "msg_elements": [{"attachments": _img_attachment()}]},
        own_images=[QUOTED_IMAGE],
    )

    _, images, _, _ = parse_quoted(data)

    assert images == []


# ---------------------------------------------------------------------------
# 契约与格式化
# ---------------------------------------------------------------------------


def test_format_quoted_marks_origin() -> None:
    ctx = RequestContext(
        text="看看这个",
        user_id="u1",
        quoted_images=[QUOTED_IMAGE],
        quoted_sender="vivi_826197",
    )

    block = format_quoted(ctx)

    assert block.startswith("[引用 @vivi_826197 的消息]")
    assert "1 张图片" in block
    assert block.endswith("[引用结束]")


def test_format_quoted_includes_text() -> None:
    ctx = RequestContext(text="这是为什么", user_id="u1", quoted_text="银灰要 4 个芯片", quoted_sender="小明")

    assert "银灰要 4 个芯片" in format_quoted(ctx)


def test_format_quoted_empty_without_quote() -> None:
    assert format_quoted(RequestContext(text="在吗", user_id="u1")) == ""


def test_has_quoted_requires_content_not_just_marker() -> None:
    """只有「引用」标记但内容没解出来时，不该假装有引用。"""
    assert RequestContext(text="看", user_id="u1").has_quoted is False
    assert RequestContext(text="看", user_id="u1", quoted_text="x").has_quoted is True
    assert RequestContext(text="看", user_id="u1", quoted_images=[QUOTED_IMAGE]).has_quoted is True


def test_quote_shape_reports_keys_only() -> None:
    """解不出内容时日志只暴露结构（键名），不暴露内容。"""
    from stellar.conversation.payload import quote_shape

    shape = quote_shape({"message_type": 103, "msg_elements": [{"content": "秘密", "author": {}}]})

    assert "103" in shape
    assert "content" in shape
    assert "秘密" not in shape


def test_quote_shape_handles_missing_elements() -> None:
    from stellar.conversation.payload import quote_shape

    assert "no_msg_elements" in quote_shape({"message_type": 103, "content": "看"})


# ---------------------------------------------------------------------------
# build_context
# ---------------------------------------------------------------------------


def test_build_context_carries_quoted_fields() -> None:
    data = _msg(
        {
            "content": "看看这个",
            "msg_elements": [{"author": {"username": "vivi"}, "attachments": _img_attachment()}],
        }
    )
    data.text = "看看这个"
    data.user_id = "u1"
    data.nickname = "甲"
    data.channel_id = "g1"

    ctx = build_context(data, BotConfig(), TRIGGER_MENTION)

    assert ctx is not None
    assert ctx.quoted_images == [QUOTED_IMAGE]
    assert ctx.quoted_sender == "vivi"
    assert ctx.has_image is True  # 引用图也算「有图可看」


def test_quote_only_message_is_not_dropped() -> None:
    """引用一张图但正文为空：这是「这个」，不是空消息。"""
    data = _msg({"content": "", "msg_elements": [{"attachments": _img_attachment()}]})
    data.text = ""
    data.user_id = "u1"
    data.nickname = "甲"
    data.channel_id = "g1"

    ctx = build_context(data, BotConfig(), TRIGGER_MENTION)

    assert ctx is not None
    assert ctx.has_image is True


# ---------------------------------------------------------------------------
# 编排层：真的进 Agent
# ---------------------------------------------------------------------------


class _RecordingFetcher:
    """记录被请求的 URL，并按序返回可识别的 data URL。"""

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def fetch(self, url: str) -> str:
        return f"data:image/png;base64,{abs(hash(url))%10000}"

    async def fetch_many(self, urls: list[str]) -> list[str]:
        self.urls.extend(urls)
        return [await self.fetch(url) for url in urls]

    async def aclose(self) -> None:
        pass


async def test_pipeline_sends_quoted_image_to_agent(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """端到端：引用图必须出现在送给模型的 user 消息里，文本带引用标记。"""
    fetcher = _RecordingFetcher()
    llm = FakeLLMClient([text_response("这是银灰")])
    pipeline = make_pipeline(make_agent(llm, []), image_fetcher=fetcher)
    ctx = make_ctx(text="看看这个", quoted_images=[QUOTED_IMAGE], quoted_sender="vivi", has_image=True)

    await pipeline.handle(ctx)

    assert fetcher.urls == [QUOTED_IMAGE]
    user_messages = [m for m in llm.messages_seen[0] if m.role == "user"]
    assert user_messages
    last = user_messages[-1]
    assert last.images, "引用图没有送进模型"
    assert "[引用 @vivi 的消息]" in last.content
    assert "看看这个" in last.content


async def test_quoted_image_comes_before_own_image(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """用户说「看看这个」时指的是引用那张，所以它必须排在截断顺序前面。"""
    fetcher = _RecordingFetcher()
    pipeline = make_pipeline(make_agent(FakeLLMClient([text_response("好")]), []), image_fetcher=fetcher)
    ctx = make_ctx(
        text="这两张对比一下",
        image_urls=["https://x/own.jpg"],
        quoted_images=[QUOTED_IMAGE],
        has_image=True,
    )

    await pipeline.handle(ctx)

    assert fetcher.urls == [QUOTED_IMAGE, "https://x/own.jpg"]


async def test_quote_text_reaches_agent_without_image(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """引用纯文本时不该触发「看不了图」的回执。"""
    llm = FakeLLMClient([text_response("因为材料不够")])
    pipeline = make_pipeline(make_agent(llm, []))
    ctx = make_ctx(text="这是为什么", quoted_text="银灰精二要 4 个芯片", quoted_sender="小明")

    await pipeline.handle(ctx)

    assert channel.sent and "看不了图" not in "".join(channel.sent)
    content = llm.messages_seen[0][-1].content
    assert "银灰精二要 4 个芯片" in content
    assert "这是为什么" in content


async def test_quoted_in_memory_for_next_turn(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
    memory: Any,
) -> None:
    """引用内容要落进记忆，否则下一轮「那张图」就断片了。"""
    llm = FakeLLMClient([text_response("收到"), text_response("还是那张")])
    pipeline = make_pipeline(make_agent(llm, []))
    ctx = make_ctx(text="看看这个", quoted_text="限时寻访", quoted_sender="小明")

    await pipeline.handle(ctx)
    await pipeline.handle(make_ctx(text="刚才那个卡池叫什么"))

    history = memory.snapshot(ctx.session_key)
    joined = "\n".join(m.content for m in history if isinstance(m, ChatMessage))
    assert "限时寻访" in joined


async def test_record_reaches_agent_with_marker(
    make_agent: Callable[..., Agent],
    make_pipeline: Callable[..., Any],
    channel: ListReplyChannel,
) -> None:
    """聊天记录引用进模型时要带「多人对话」标记，而不是「引用某人的消息」。"""
    llm = FakeLLMClient([text_response("总结好了")])
    pipeline = make_pipeline(make_agent(llm, []))
    ctx = make_ctx(
        text="总结一下",
        quoted_text="甲：今天打 H12-4\n乙：掉了个材料",
        quoted_kind="record",
    )

    await pipeline.handle(ctx)

    content = llm.messages_seen[0][-1].content
    assert "[引用了一段聊天记录（多人对话）]" in content
    assert "甲：今天打 H12-4" in content


# ---------------------------------------------------------------------------
# 旁听渲染
# ---------------------------------------------------------------------------


def test_ambient_render_includes_quoted() -> None:
    ctx = RequestContext(
        text="这个呢",
        user_id="u2",
        nickname="乙",
        channel="group",
        channel_id="g1",
        quoted_text="银灰精二要 4 个芯片",
    )

    line = AmbientEntry(ts=0.0, ctx=ctx).render()

    assert "（引用：银灰精二要 4 个芯片）" in line
    assert line.startswith("乙：")


def test_ambient_render_falls_back_to_image_count() -> None:
    ctx = RequestContext(
        text="这个呢",
        user_id="u2",
        nickname="乙",
        channel="group",
        channel_id="g1",
        quoted_images=[QUOTED_IMAGE],
        has_image=True,
    )

    line = AmbientEntry(ts=0.0, ctx=ctx).render()

    assert "〔1 张图片〕" in line


def test_ambient_buffer_still_holds_quoted_entries() -> None:
    """引用消息照常进缓冲，不影响窗口语义。"""
    buf = AmbientBuffer(AmbientConfig(window_size=4))
    ctx = RequestContext(text="这个呢", user_id="u2", channel="group", channel_id="g1", quoted_text="上文")

    assert buf.push("g1", ctx) == 1
    assert buf.recent("g1")[-1].ctx.quoted_text == "上文"


# ---------------------------------------------------------------------------
# 引用机器人自己的消息 = 被点名
# ---------------------------------------------------------------------------


def _full_msg(content: str, *, reference: str = "M-OWN", quoted: str = "银灰精二要 4 个芯片") -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        text=content,
        is_at=False,
        is_direct=False,
        is_self=False,
        guild_id="",
        channel_id="G1",
        message_id="M2",
        reference_message_id=reference,
        message={
            "content": content,
            "msg_elements": [
                {"message_type": 103, "author": {"username": "阿米娅", "bot": True}, "content": quoted}
            ],
        },
        image=[],
    )


def test_quoted_self_counts_as_mention() -> None:
    """用户引用机器人上一条消息说话，等于点名它。"""
    from stellar.conversation.trigger import classify

    trigger = classify(_full_msg("这个怎么改"), BotConfig(), AmbientConfig(), quoted_self=True)
    assert trigger == TRIGGER_MENTION


def test_quoted_self_respects_prefix() -> None:
    """配了前缀就照前缀的规矩来，引用也不例外。"""
    from stellar.conversation.trigger import TRIGGER_IGNORE, classify

    cfg = BotConfig(prefix="!")
    assert classify(_full_msg("这个怎么改"), cfg, AmbientConfig(), quoted_self=True) == TRIGGER_IGNORE
    assert classify(_full_msg("!这个怎么改"), cfg, AmbientConfig(), quoted_self=True) == TRIGGER_MENTION


def test_pure_quote_gets_placeholder_text() -> None:
    """只引用、不写字：正文补占位文本，否则会被当成空消息丢掉。"""
    from stellar.conversation.trigger import classify
    from stellar.core.contracts import QUOTED_SELF_TEXT

    data = _full_msg("")
    trigger = classify(data, BotConfig(), AmbientConfig(), quoted_self=True)
    ctx = build_context(data, BotConfig(), trigger)

    assert ctx is not None
    assert ctx.text == QUOTED_SELF_TEXT
    assert ctx.quoted_text == "银灰精二要 4 个芯片"
    assert ctx.origin == TRIGGER_MENTION


FORWARD_SAMPLE = """[群聊的聊天记录]
=== 消息 1 ===
[消息内容] byzc有批啊
[发送者] 小红帽
[附件1] 类型:图片 文件名:a.png 尺寸:1920x1080 大小:2.7MB URL:https://multimedia.nt.qq.com.cn/download?appid=1&fileid=x

=== 消息 2 ===
[消息内容] 现在白银之城才是最强的游戏
[发送者] 阿米娅

=== 消息 3 ===
[附件1] 类型:视频 文件名:b.mp4 URL:https://multimedia.nt.qq.com.cn/download?appid=1&fileid=v
"""


def test_forward_record_is_split_into_entries() -> None:
    """合并转发在正文里是序列化文本：要拆成「谁说了什么 + 图片」，不能原样铺在气泡里。"""
    items = parse_forward(FORWARD_SAMPLE)

    assert [item["name"] for item in items] == ["小红帽", "阿米娅"]
    assert items[0]["text"] == "byzc有批啊"
    assert items[0]["images"] == ["https://multimedia.nt.qq.com.cn/download?appid=1&fileid=x"]
    assert items[1]["images"] == []  # 非图片附件不当图片


def test_forward_record_requires_segment_mark() -> None:
    assert parse_forward("普通消息，不是转发") == []
    assert parse_forward("") == []


def test_forward_record_is_capped() -> None:
    body = "[群聊的聊天记录]\n" + "\n".join(
        f"=== 消息 {index} ===\n[消息内容] {'长' * 700} 第{index}条\n[发送者] 用户{index}" for index in range(1, 26)
    )
    items = parse_forward(body)

    assert len(items) == 20
    assert len(items[0]["text"]) == 600


SEGMENT = """[群聊的聊天记录]
=== 消息 {index} ===
[消息内容] {body}
[发送者] {name}
"""


def _segment(index: int, body: str, name: str) -> str:
    return SEGMENT.format(index=index, body=body, name=name)


def test_forward_record_written_twice_is_merged() -> None:
    """平台会把同一段记录连写两遍（预览 + 完整）：4 条不能显示成 8 条。"""
    a = _segment(1, "byzc有批啊", "小红帽")
    b = _segment(2, "现在白银之城才是最强的游戏", "邪恶帝尊")
    once = parse_forward("[群聊的聊天记录]\n" + a + b)
    twice = parse_forward("[群聊的聊天记录]\n" + a + b + a + b)
    thrice = parse_forward("[群聊的聊天记录]\n" + a + b + a + b + a + b)

    assert len(once) == 2
    assert [item["text"] for item in twice] == [item["text"] for item in once]
    assert [item["text"] for item in thrice] == [item["text"] for item in once]


def test_single_message_repeated_is_kept() -> None:
    """同一个人连发两条一样的（复读 / 手滑）是真实消息，不能当成重复删掉。"""
    one = _segment(1, "复读", "甲")

    items = parse_forward("[群聊的聊天记录]\n" + one + one)

    assert len(items) == 2


def test_collapse_forward_cleans_stored_entries() -> None:
    """归档里已经存好的重复条目：迁移时用同一套规则合并。"""
    stored = [
        {"name": "小红帽", "text": "byzc有批啊", "images": ["https://a/1"]},
        {"name": "阿米娅", "text": "现在白银之城", "images": []},
        {"name": "小红帽", "text": "byzc有批啊", "images": ["https://a/2"]},
        {"name": "阿米娅", "text": "现在白银之城", "images": []},
    ]

    assert collapse_forward(stored) == [
        {"name": "小红帽", "text": "byzc有批啊", "images": ["https://a/1"]},
        {"name": "阿米娅", "text": "现在白银之城", "images": []},
    ]
    assert collapse_forward(None) == []
