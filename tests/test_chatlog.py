"""聊天记录：按群保留、分页取用、落盘恢复，以及「发送成功才记录」这条边界。

核心性质有四条：

1. 一个群一份环形缓冲，容量满了从最旧的丢，翻页游标（``seq``）单调递增；
2. 记录是旁路：容量 0、群号为空、发送失败都只是「不记」，不抛异常；
3. 归档是 JSONL，重启后能把上一次运行的记录读回内存；
4. 只有群聊的**成功出站**才进记录——私聊与失败的发送不该在窗口里留痕。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from stellar.conversation.chat_channel import ChatLogChannel
from stellar.conversation.payload import collapse_forward, parse_forward
from stellar.conversation.reply import ListReplyChannel
from stellar.core.chatlog import AT_LIMIT, QUOTE_LIMIT, ROLE_BOT, ROLE_USER, TEXT_LIMIT, ChatLog
from stellar.core.contracts import RequestContext
from stellar.webui import server as console


def _fill(log: ChatLog, count: int, group: str = "g-1") -> None:
    for index in range(1, count + 1):
        log.append(group, ROLE_USER, text=f"第 {index} 条", name="博士", user_id="u-1")


def test_history_is_chronological_and_pages_backwards() -> None:
    log = ChatLog(capacity=10)
    _fill(log, 5)

    page, has_more = log.history("g-1", limit=2)
    assert [item["text"] for item in page] == ["第 4 条", "第 5 条"]
    assert has_more is True

    older, has_more = log.history("g-1", limit=2, before=page[0]["seq"])
    assert [item["text"] for item in older] == ["第 2 条", "第 3 条"]
    assert has_more is True

    oldest, has_more = log.history("g-1", limit=2, before=older[0]["seq"])
    assert [item["text"] for item in oldest] == ["第 1 条"]
    assert has_more is False

    fresh, has_more = log.history("g-1", after=page[0]["seq"])
    assert [item["text"] for item in fresh] == ["第 5 条"]
    assert has_more is False


def test_capacity_keeps_the_latest_messages() -> None:
    log = ChatLog(capacity=3)
    _fill(log, 5)
    items, _ = log.history("g-1", limit=10)
    assert [item["text"] for item in items] == ["第 3 条", "第 4 条", "第 5 条"]
    assert log.count("g-1") == 3


def test_groups_are_isolated() -> None:
    log = ChatLog(capacity=5)
    log.append("g-1", ROLE_USER, text="甲群")
    log.append("g-2", ROLE_BOT, text="乙群", name="阿米娅")
    assert [item["text"] for item in log.history("g-1")[0]] == ["甲群"]
    assert [item["text"] for item in log.history("g-2")[0]] == ["乙群"]
    assert set(log.groups()) == {"g-1", "g-2"}


def test_disabled_or_empty_appends_are_ignored() -> None:
    log = ChatLog(capacity=0)
    assert log.append("g-1", ROLE_USER, text="记不住的") is None
    assert log.history("g-1") == ([], False)

    active = ChatLog(capacity=5)
    assert active.append("", ROLE_USER, text="没有群号") is None
    assert active.append("g-1", ROLE_USER, text="   ") is None
    assert active.count("g-1") == 0


def test_long_text_and_many_images_are_clipped() -> None:
    log = ChatLog(capacity=5)
    entry = log.append(
        "g-1",
        ROLE_USER,
        text="正" * (TEXT_LIMIT + 200),
        name="博士",
        images=[f"https://example.test/{index}.png" for index in range(12)],
    )
    assert entry is not None
    assert entry["text"].startswith("正" * 100)
    assert "截断" in entry["text"]
    assert entry["images"][0] == "https://example.test/0.png"
    assert len(entry["images"]) <= 8


def test_forward_record_is_stored_and_reloaded(work_dir: Path) -> None:
    """合并转发要按条目落盘：重启后聊天窗口仍是卡片，而不是一坨序列化正文。"""
    path = work_dir / "chat-forward.jsonl"
    log = ChatLog(capacity=5, path=path)
    entry = log.append(
        "g-1",
        ROLE_USER,
        text="",
        name="鼎立",
        forward=[
            {"name": "小红帽", "text": "byzc有批啊", "images": ["https://multimedia.nt.qq.com.cn/download?appid=1"]},
            {"name": "阿米娅", "text": "现在白银之城才是最强的游戏", "images": []},
        ],
    )
    assert entry is not None, "只有转发内容的消息也要记录"
    assert entry["text"] == ""
    log.close()

    reopened = ChatLog(capacity=5, path=path)
    items, _ = reopened.history("g-1")
    assert [item["name"] for item in items[0]["forward"]] == ["小红帽", "阿米娅"]
    assert items[0]["forward"][0]["images"] == ["https://multimedia.nt.qq.com.cn/download?appid=1"]
    reopened.close()


def test_legacy_forward_text_is_migrated_on_load(work_dir: Path) -> None:
    """旧归档里存的是合并转发原文：启动时应当就地变成条目，而不是等它轮转掉。"""
    path = work_dir / "chat-legacy.jsonl"
    legacy = {
        "seq": 1,
        "ts": 1_767_000_000.0,
        "group": "g-1",
        "role": ROLE_USER,
        "user_id": "u1",
        "name": "鼎立",
        "text": "[群聊的聊天记录]\n=== 消息 1 ===\n[消息内容] byzc有批啊\n[发送者] 小红帽",
        "images": [],
        "voice": False,
        "sticker": False,
        "record": "",
        "at": [],
        "quoted": None,
        "admin": False,
    }
    path.write_text(__import__("json").dumps(legacy, ensure_ascii=False) + "\n", encoding="utf-8")

    log = ChatLog(capacity=5, path=path, forward_parser=parse_forward)
    items, _ = log.history("g-1")

    assert items[0]["text"] == ""
    assert items[0]["forward"] == [{"name": "小红帽", "text": "byzc有批啊", "images": []}]
    log.close()


def test_stored_duplicate_forward_is_merged_on_load(work_dir: Path) -> None:
    """旧归档里已经存成两遍的转发：重启后就地合并，卡片与弹窗都只显示一份。"""
    path = work_dir / "chat-forward-dup.jsonl"
    items = [
        {"name": "小红帽", "text": "byzc有批啊", "images": []},
        {"name": "阿米娅", "text": "现在白银之城", "images": []},
    ]
    entry = {
        "seq": 1,
        "ts": 1_767_000_000.0,
        "group": "g-1",
        "role": ROLE_USER,
        "user_id": "u1",
        "name": "鼎立",
        "text": "",
        "images": [],
        "voice": False,
        "sticker": False,
        "record": "",
        "at": [],
        "quoted": None,
        "admin": False,
        "forward": items + items,
    }
    path.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")

    log = ChatLog(capacity=5, path=path, forward_cleaner=collapse_forward)
    loaded, _ = log.history("g-1")

    assert [item["name"] for item in loaded[0]["forward"]] == ["小红帽", "阿米娅"]
    log.close()


def test_quoted_and_at_are_trimmed() -> None:
    log = ChatLog(capacity=3)
    entry = log.append(
        "g-1",
        ROLE_USER,
        text="广东哪有雪",
        at=[f"人{index}" for index in range(AT_LIMIT + 4)],
        quoted={"sender": "雾中灯火", "text": "引" * (QUOTE_LIMIT + 80), "images": 2, "kind": "message"},
    )
    assert entry is not None
    assert entry["at"] == [f"人{index}" for index in range(AT_LIMIT)]
    assert entry["quoted"]["text"].startswith("引" * 50)
    assert len(entry["quoted"]["text"]) < QUOTE_LIMIT + 20
    assert entry["quoted"]["images"] == 2


def test_bot_at_name_is_kept_apart_from_member_mentions(work_dir: Path) -> None:
    """@ 机器人时平台不给 mentions：名字要单独落盘，重启后聊天窗口仍有这个 chip。"""
    path = work_dir / "chat-at-bot.jsonl"
    log = ChatLog(capacity=5, path=path)
    entry = log.append(
        "g-1",
        ROLE_USER,
        text="这关怎么打",
        name="博士",
        user_id="u1",
        at=["MEMBER-1"],
        at_bot="阿米娅",
    )
    assert entry is not None
    assert entry["at"] == ["MEMBER-1"], "普通 @ 的人不受影响"
    assert entry["at_bot"] == "阿米娅"
    log.close()

    reopened = ChatLog(capacity=5, path=path)
    items, _ = reopened.history("g-1")
    assert items[0]["at_bot"] == "阿米娅"
    assert items[0]["at"] == ["MEMBER-1"]
    reopened.close()


def test_archive_round_trips_across_instances(work_dir: Path) -> None:
    path = work_dir / "chat-log.jsonl"
    log = ChatLog(capacity=10, path=path)
    log.append(
        "g-1",
        ROLE_USER,
        text="昨晚聊到深渊",
        name="博士",
        user_id="u-1",
        voice=True,
        admin=True,
        at=["雾中灯火"],
        quoted={"sender": "雾中灯火", "text": "（在学校的时候经常放假了才下雪）", "images": 0, "kind": "message"},
    )
    log.append(
        "g-1",
        ROLE_BOT,
        text="我记得",
        name="阿米娅",
        images=["https://example.test/a.png"],
        record="20261214-190512-ab12cd",
    )
    log.close()

    reopened = ChatLog(capacity=10, path=path)
    items, _ = reopened.history("g-1")
    assert [item["text"] for item in items] == ["昨晚聊到深渊", "我记得"]
    assert items[0]["voice"] is True
    # @、引用块与管理员标记不是正文的一部分，必须单独落盘，否则重启后聊天窗口只剩裸话
    assert items[0]["at"] == ["雾中灯火"]
    assert items[0]["quoted"]["sender"] == "雾中灯火"
    assert items[0]["quoted"]["kind"] == "message"
    assert items[0]["admin"] is True
    assert items[1]["quoted"] is None and items[1]["at"] == []
    assert items[1]["role"] == ROLE_BOT
    assert items[1]["images"] == ["https://example.test/a.png"]
    # 记录 id 要一起落盘：重启之后聊天窗口里的气泡还得能点开详情
    assert items[1]["record"] == "20261214-190512-ab12cd"
    # 重启后新消息的 seq 必须接在旧记录之后，否则前端游标会退回去
    fresh = reopened.append("g-1", ROLE_USER, text="继续")
    assert fresh is not None and fresh["seq"] > items[-1]["seq"]
    reopened.close()


async def test_chat_channel_records_only_group_sends() -> None:
    log = ChatLog(capacity=10)
    inner = ListReplyChannel()
    channel = ChatLogChannel(inner, log, name_of=lambda group: "阿米娅")
    group_ctx = RequestContext(
        text="在吗",
        user_id="u-1",
        nickname="博士",
        channel="group",
        channel_id="g-1",
        reply_record_id="20261214-190512-ab12cd",
    )

    await channel.send(group_ctx, "在", ["https://example.test/a.png"], at=True)
    assert inner.sent == ["在"]
    items, _ = log.history("g-1")
    assert len(items) == 1
    assert items[0]["role"] == ROLE_BOT
    assert items[0]["name"] == "阿米娅"
    assert items[0]["images"] == ["https://example.test/a.png"]
    # 出站消息要把回复记录 id 带上，控制台才知道抽屉里该打开哪一条
    assert items[0]["record"] == "20261214-190512-ab12cd"

    await channel.send(RequestContext(text="私聊", user_id="u-1", channel="direct"), "私聊不记")
    assert len(log.history("g-1")[0]) == 1


async def test_chat_channel_skips_failed_sends() -> None:
    log = ChatLog(capacity=10)

    class _Broken:
        async def send(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("平台拒收")

    channel = ChatLogChannel(_Broken(), log)
    ctx = RequestContext(text="在吗", user_id="u-1", channel="group", channel_id="g-1")
    with pytest.raises(RuntimeError):
        await channel.send(ctx, "发不出去")
    assert log.count("g-1") == 0


def test_group_chat_api_pages_and_clears(work_dir: Path) -> None:
    log = ChatLog(capacity=10)
    _fill(log, 5)
    state = console._State(config_path=work_dir / "config.yaml", settings=None, started_at=0.0, chatlog=log)

    body = state.group_chat({"group": ["g-1"], "limit": ["2"]})
    assert body["ok"] is True and body["has_more"] is True
    assert body["total"] == 5
    assert [item["text"] for item in body["messages"]] == ["第 4 条", "第 5 条"]

    older = state.group_chat({"group": ["g-1"], "limit": ["2"], "before": [str(body["messages"][0]["seq"])]})
    assert [item["text"] for item in older["messages"]] == ["第 2 条", "第 3 条"]

    status, cleared = state.clear_group_chat({"group": "g-1"})
    assert status == 200 and cleared["removed"] == 5
    assert state.group_chat({"group": ["g-1"]})["messages"] == []


def test_group_chat_api_without_store_is_readable(work_dir: Path) -> None:
    state = console._State(config_path=work_dir / "config.yaml", settings=None, started_at=0.0)
    body = state.group_chat({"group": ["g-1"]})
    assert body["ok"] is True and body["enabled"] is False and body["messages"] == []
    status, cleared = state.clear_group_chat({"group": "g-1"})
    assert status == 503 and cleared["ok"] is False
