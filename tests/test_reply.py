"""长回复分片测试：不超限不切、句子边界、标点保留、硬切兜底、无空块。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from stellar.conversation.reply import ListReplyChannel, send_chunks, split_paragraphs, split_text
from stellar.core.contracts import RequestContext
from tests.conftest import make_ctx

SENTENCE = "一二三四五六七八九。"  # 10 个字符，以句号结尾


# ---------------------------------------------------------------------------
# split_text：不切的情形
# ---------------------------------------------------------------------------


def test_short_text_is_not_split() -> None:
    """未超过上限 → 原样返回一条。"""
    assert split_text("银灰精二需要近卫双芯片", 1500) == ["银灰精二需要近卫双芯片"]


def test_text_exactly_at_limit_is_not_split() -> None:
    """长度恰好等于上限 → 仍是一条。"""
    text = "银" * 50
    assert split_text(text, 50) == [text]


@pytest.mark.parametrize("text", ["", "   ", "\n\n", "\t \n"])
def test_blank_text_yields_no_chunks(text: str) -> None:
    """空文本 / 纯空白 → 空列表（不产生空块）。"""
    assert split_text(text, 100) == []


@pytest.mark.parametrize("limit", [0, -1])
def test_invalid_limit_raises(limit: int) -> None:
    """``limit <= 0`` 属于调用方错误，显式抛 ValueError。"""
    with pytest.raises(ValueError):
        split_text("内容", limit)


# ---------------------------------------------------------------------------
# split_text：切分质量
# ---------------------------------------------------------------------------


def test_chunks_respect_limit() -> None:
    """混合长文本：每一块都不超上限。"""
    text = "正文开始。" + "银灰的精二材料是近卫双芯片。" * 120 + "\n\n" + "H12-4 掉土块。" * 60
    limit = 1500

    chunks = split_text(text, limit)

    assert len(chunks) > 1
    assert all(len(chunk) <= limit for chunk in chunks)
    assert max(len(chunk) for chunk in chunks) > limit // 2, "应做贪心合并，而不是一句一块"


def test_split_on_sentence_boundary() -> None:
    """切点落在句子边界上：每块以句末标点结尾。"""
    text = SENTENCE * 5  # 50 字符

    chunks = split_text(text, 15)

    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.endswith("。"), f"句子被拆断了：{chunk!r}"


def test_punctuation_is_preserved() -> None:
    """拼回去必须与原文完全一致（标点、字符一个不少）。"""
    text = "第一句。第二句！第三句？第四句；第五句…第六句"

    chunks = split_text(text, 12)

    assert "".join(chunks) == text
    for mark in "。！？；…":
        assert mark in "".join(chunks)


def test_hard_cut_fallback_for_unbreakable_text() -> None:
    """没有任何可切分单元（无标点无换行）→ 按长度硬切兜底。"""
    text = "银" * 100

    chunks = split_text(text, 30)

    assert [len(chunk) for chunk in chunks] == [30, 30, 30, 10]
    assert "".join(chunks) == text


def test_newline_separator_is_kept_when_merging_lines() -> None:
    """相邻短行被合并时用换行连接（不把两行粘成一坨）。"""
    line = "银" * 20
    text = "\n".join([line, line, line])

    chunks = split_text(text, 50)

    assert chunks[0] == f"{line}\n{line}"
    assert chunks[1] == line


def test_no_empty_or_untidy_chunks() -> None:
    """不产生空块，且每块两端无多余空白。"""
    text = "\n\n".join(["银灰" * 200, "  \n  ", "H12-4" * 200])

    chunks = split_text(text, 137)

    assert chunks, "必须切出内容"
    for chunk in chunks:
        assert chunk.strip() == chunk, f"块两端有多余空白：{chunk[:20]!r}…"
        assert chunk != "", "不允许空块"


def test_long_paragraph_with_mixed_breaks() -> None:
    """长段落 + 长行 + 短句混合：仍满足所有硬约束。"""
    text = ("明日方舟。" * 40) + "\n" + ("a" * 400) + "\n\n" + ("干员。" * 30)

    chunks = split_text(text, 100)

    assert all(len(chunk) <= 100 for chunk in chunks)
    assert all(chunk for chunk in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")


# ---------------------------------------------------------------------------
# send_chunks
# ---------------------------------------------------------------------------


class _FlakyChannel(ListReplyChannel):
    """第 N 条发送抛异常，用于验证「失败即停、不重试轰炸」。"""

    def __init__(self, fail_at: int) -> None:
        super().__init__()
        self._fail_at = fail_at

    async def send(
        self,
        ctx: RequestContext,
        text: str,
        images: Sequence[str] = (),
        buttons: Sequence[Sequence[Any]] = (),
        at: bool = False,
        proactive: bool = False,
    ) -> None:
        if len(self.sent) + 1 == self._fail_at:
            raise RuntimeError("模拟发送失败")
        await super().send(ctx, text, images, buttons, at=at)


async def test_send_chunks_returns_sent_count() -> None:
    """全部成功 → 返回值等于块数，且顺序与内容一致。"""
    channel = ListReplyChannel()
    ctx = make_ctx()

    sent = await send_chunks(channel, ctx, ["一", "二", "三"], 0.0)

    assert sent == 3
    assert channel.sent == ["一", "二", "三"]
    assert all(recorded is ctx for recorded in channel.contexts)


async def test_send_chunks_skips_empty_chunk() -> None:
    """空块被跳过，不计入成功条数。"""
    channel = ListReplyChannel()

    sent = await send_chunks(channel, make_ctx(), ["一", "", "三"], 0.0)

    assert sent == 2
    assert channel.sent == ["一", "三"]


async def test_send_chunks_ats_only_first_chunk() -> None:
    """整轮只 @ 一次：第一条 @ 提问者，后续分片不再 @（每条都 @ 是刷屏）。"""
    channel = ListReplyChannel()

    await send_chunks(channel, make_ctx(), ["一", "二", "三"], 0.0, at=True)

    assert channel.at_flags == [True, False, False]


async def test_send_chunks_without_at_keeps_all_false() -> None:
    """没要求 @ 时一条都不带标记（主动接话走的就是这条）。"""
    channel = ListReplyChannel()

    await send_chunks(channel, make_ctx(), ["一", "二"], 0.0)

    assert channel.at_flags == [False, False]


async def test_send_chunks_stops_on_failure() -> None:
    """发送失败立即停止，返回已成功条数（不抛给上层）。"""
    channel = _FlakyChannel(fail_at=2)

    sent = await send_chunks(channel, make_ctx(), ["一", "二", "三"], 0.0)

    assert sent == 1
    assert channel.sent == ["一"]


async def test_send_chunks_reports_each_delivery() -> None:
    """逐条回调是回复记录「第几条发出去了」的唯一来源。"""
    channel = ListReplyChannel()
    seen: list[tuple[int, int, str, bool]] = []

    sent = await send_chunks(
        channel,
        make_ctx(),
        ["一", "二"],
        0.0,
        on_sent=lambda index, total, chunk, ok, ms: seen.append((index, total, chunk, ok)),
    )

    assert sent == 2
    assert seen == [(0, 2, "一", True), (1, 2, "二", True)]


async def test_send_chunks_reports_failed_delivery() -> None:
    """失败的那一条也要回调：记录里看不出「停在第几条」就等于没记。"""
    channel = _FlakyChannel(fail_at=2)
    seen: list[tuple[int, bool]] = []

    await send_chunks(
        channel,
        make_ctx(),
        ["一", "二", "三"],
        0.0,
        on_sent=lambda index, total, chunk, ok, ms: seen.append((index, ok)),
    )

    assert seen == [(0, True), (1, False)]


async def test_send_chunks_callback_error_does_not_break_sending() -> None:
    """回调是旁路：它抛异常不能改变「发了几条」。"""
    channel = ListReplyChannel()

    def boom(index, total, chunk, ok, ms):
        raise RuntimeError("回调坏了")

    sent = await send_chunks(channel, make_ctx(), ["一", "二"], 0.0, on_sent=boom)

    assert sent == 2
    assert channel.sent == ["一", "二"]


async def test_list_reply_channel_joined_helper() -> None:
    """``ListReplyChannel.joined`` 便于把多条拼回一条断言。"""
    channel = ListReplyChannel()

    await send_chunks(channel, make_ctx(), ["甲", "乙"], 0.0)

    assert channel.joined == "甲\n乙"
    channel.clear()
    assert channel.sent == [] and channel.joined == ""


@pytest.mark.parametrize(
    "text, limit, expected_count",
    [
        ("短", 100, 1),
        ("甲" * 100, 50, 2),
        ("甲" * 101, 50, 3),
    ],
)
def test_split_count_bounds(text: str, limit: int, expected_count: int) -> None:
    """分块数量的下界检查（避免过度切分）。"""
    chunks: list[str] = split_text(text, limit)
    assert len(chunks) == expected_count


# ---------------------------------------------------------------------------
# split_paragraphs：空行即消息边界（第二段起单独发一条）
# ---------------------------------------------------------------------------


def test_two_paragraphs_become_two_messages() -> None:
    """一段空行 → 拆成两条，而不是挤在一条里。"""
    assert split_paragraphs("第一句结论。\n\n补充说明。", 1500) == ["第一句结论。", "补充说明。"]


@pytest.mark.parametrize("gap", ["\n\n", "\n\n\n", "\n \n", "\n\t\n"])
def test_blank_line_variants_split(gap: str) -> None:
    """连续多个空行、带空格的空行都算段落边界（不产生空块）。"""
    assert split_paragraphs(f"甲{gap}乙", 100) == ["甲", "乙"]


def test_single_newline_is_not_a_boundary() -> None:
    """单换行仍属于同一段（列表项不该被拆成多条消息）。"""
    assert split_paragraphs("第一条\n第二条", 1500) == ["第一条\n第二条"]


def test_every_blank_line_splits() -> None:
    """每个空行都是一条消息（提示词里已把它定义为分条符）。"""
    assert split_paragraphs("甲\n\n乙\n\n丙", 100) == ["甲", "乙", "丙"]


def test_paragraph_over_limit_is_split_further() -> None:
    """单段超长时，段内继续按 limit 切。"""
    chunks = split_paragraphs("甲" * 120 + "\n\n乙", 50)
    assert chunks[-1] == "乙"
    assert all(len(chunk) <= 50 for chunk in chunks)


@pytest.mark.parametrize("text", ["", "   ", "\n\n\n"])
def test_paragraph_blank_text_yields_no_chunks(text: str) -> None:
    """空文本 / 纯空白 → 空列表。"""
    assert split_paragraphs(text, 100) == []


@pytest.mark.parametrize("limit", [0, -1])
def test_paragraph_invalid_limit_raises(limit: int) -> None:
    """``limit <= 0`` 同样显式抛 ValueError。"""
    with pytest.raises(ValueError):
        split_paragraphs("甲\n\n乙", limit)


# ---------------------------------------------------------------------------
# 回车归一（\r\n / \r → \n）
# ---------------------------------------------------------------------------


def test_normalize_newlines_handles_crlf_and_lone_cr() -> None:
    from stellar.conversation.reply import normalize_newlines

    assert normalize_newlines("一\r\n二\r三\n四") == "一\n二\n三\n四"
    assert normalize_newlines(None) == ""


def test_split_text_strips_carriage_returns() -> None:
    chunks = split_text("第一行\r\n第二行\r第三行", 100)

    assert chunks == ["第一行\n第二行\n第三行"]
    assert "\r" not in chunks[0]


def test_split_paragraphs_keeps_blank_line_boundary_with_crlf() -> None:
    """CRLF 下的空行仍然是分条符，但不能把 \r 带进消息里。"""
    chunks = split_paragraphs("第一段\r\n\r\n第二段", 100)

    assert chunks == ["第一段", "第二段"]


def test_extract_images_handles_crlf() -> None:
    from stellar.conversation.reply import extract_images

    url = "https://example.com/cards/a.png"
    text, images = extract_images(f"看图\r\n{url}\r\n完事")

    assert images == [url]
    assert "\r" not in text
    assert text == "看图\n完事"


def test_zero_width_space_line_does_not_create_blank_paragraph() -> None:
    """段落之间夹一行 \\u200b 时，不能把它当成独立一段（QQ 会渲染成开头空行）。"""
    chunks = split_paragraphs("第一段\n\u200b\n第二段", 100)

    assert chunks == ["第一段", "第二段"]


def test_leading_zero_width_space_is_removed() -> None:
    chunks = split_paragraphs("\u200b第二段", 100)

    assert chunks == ["第二段"]
    assert not chunks[0].startswith(("\n", "\u200b"))


def test_nbsp_and_ideographic_space_are_normalised() -> None:
    from stellar.conversation.reply import clean_text

    assert clean_text("\u3000开头\u00a0中间\u3000") == "开头 中间"
