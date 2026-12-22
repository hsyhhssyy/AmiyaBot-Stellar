"""回复记录测试：容量、字段、过滤、统计、落盘回填，以及「绝不抛异常」。

记录是旁路，它的失败不能再变成一条回复失败——所以除了功能，这里还锁住
「容量为 0 时什么都不做」与「写盘失败不影响内存」两条。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from stellar.core.contracts import RequestContext
from stellar.core.journal import (
    DATA_LIMIT,
    LEVEL_ERROR,
    LEVEL_INFO,
    MODE_ANSWER,
    MODE_COMMAND,
    MODE_JOIN,
    MODE_SKIP,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_SKIPPED,
    TRACE_BYTES,
    TRACE_LIMIT,
    ReplyJournal,
    clip,
    event,
    summary_of,
)
from tests.conftest import FakeLLMClient, FakeToolSession, make_ctx, make_tool, text_response, tool_call_response


def _ctx(text: str = "银灰精二需要什么材料", **kwargs) -> RequestContext:
    ctx = RequestContext(
        text=text,
        user_id="u-1",
        nickname="博士",
        channel=kwargs.pop("channel", "group"),
        channel_id="g-1",
        message_id="m-1",
        **kwargs,
    )
    ctx.session_key = "group:g-1:u-1"
    return ctx


def _record(journal: ReplyJournal, text: str = "你好", *, mode: str = MODE_ANSWER, ms: int = 1200):
    rec = journal.begin(_ctx(text), mode=mode)
    assert rec is not None
    rec["outbound"]["text"] = f"回复：{text}"
    journal.commit(rec, ms=ms)
    return rec


# ---------------------------------------------------------------------------
# 字段
# ---------------------------------------------------------------------------


def test_begin_captures_inbound_fields() -> None:
    """入向的每个字段都要进记录：排查「它为什么答错」第一眼看的就是这里。"""
    journal = ReplyJournal(capacity=10)
    ctx = _ctx("看看这个", image_urls=["https://example.com/a.png"], has_image=True)
    ctx.has_voice = True
    ctx.quoted_text = "被引用的那句话"
    ctx.quoted_kind = "message"
    ctx.quoted_sender = "凯尔希"
    ctx.quoted_images = ["https://example.com/q.png"]

    rec = journal.begin(ctx)
    assert rec is not None
    inbound = rec["inbound"]
    assert inbound["text"] == "看看这个"
    assert inbound["chars"] == len("看看这个")
    assert inbound["voice"] is True
    assert inbound["image_count"] == 2  # image_urls(1) + quoted_images(1)
    assert inbound["quoted"]["sender"] == "凯尔希"
    assert inbound["quoted"]["chars"] == len("被引用的那句话")
    assert rec["status"] == STATUS_OK
    assert rec["user"]["admin"] is False


def test_commit_sets_duration_and_keeps_status() -> None:
    journal = ReplyJournal(capacity=10)
    rec = _record(journal, "在吗", ms=4321)
    stored = journal.get(rec["id"])
    assert stored is not None
    assert stored["ms"] == 4321
    assert stored["ended"] >= stored["ts"]


def test_error_without_status_becomes_error() -> None:
    """异常写进了 ``error``，状态就不能还停在 ok（否则列表会显示成正常回复）。"""
    journal = ReplyJournal(capacity=10)
    rec = journal.begin(_ctx())
    assert rec is not None
    rec["error"] = {"type": "LLMError", "stage": "llm", "message": "x", "user_text": ""}
    journal.commit(rec, ms=10)
    assert journal.get(rec["id"])["status"] == STATUS_ERROR


# ---------------------------------------------------------------------------
# 容量与顺序
# ---------------------------------------------------------------------------


def test_capacity_drops_oldest() -> None:
    journal = ReplyJournal(capacity=2)
    first = _record(journal, "一")
    _record(journal, "二")
    third = _record(journal, "三")

    assert journal.count() == 2
    assert journal.get(first["id"]) is None
    records, total = journal.summaries()
    assert total == 2
    assert records[0]["id"] == third["id"], "最新的记录应该排在最前面"


def test_zero_capacity_disables_recording() -> None:
    journal = ReplyJournal(capacity=0)
    assert journal.enabled is False
    assert journal.begin(_ctx()) is None
    journal.commit({"id": "x"})  # 不该抛
    assert journal.stats()["total"] == 0


def test_clear_keeps_journal_usable() -> None:
    journal = ReplyJournal(capacity=5)
    _record(journal, "一")
    _record(journal, "二")
    assert journal.clear() == 2
    assert journal.count() == 0
    _record(journal, "三")
    assert journal.count() == 1


# ---------------------------------------------------------------------------
# 查询与统计
# ---------------------------------------------------------------------------


def test_summaries_filter_by_status_mode_and_query() -> None:
    journal = ReplyJournal(capacity=10)
    _record(journal, "银灰精二需要什么材料")
    skipped = journal.begin(_ctx("随便说说"), mode=MODE_JOIN)
    assert skipped is not None
    journal.commit(skipped, ms=5)
    journal.get(skipped["id"])["status"] = STATUS_SKIPPED

    ok_only, total = journal.summaries(status=STATUS_OK)
    assert total == 1
    assert ok_only[0]["text"].startswith("银灰")

    join_only, _ = journal.summaries(mode=MODE_JOIN)
    assert join_only[0]["text"] == "随便说说"

    hit, _ = journal.summaries(query="银灰")
    assert len(hit) == 1

    miss, _ = journal.summaries(query="不存在的关键词")
    assert miss == []


def test_summaries_paginate() -> None:
    journal = ReplyJournal(capacity=10)
    for index in range(5):
        _record(journal, f"第 {index} 条")

    page, total = journal.summaries(limit=2, offset=1)
    assert total == 5
    assert len(page) == 2
    assert page[0]["text"] == "第 3 条"


def test_stats_aggregate_latency_tokens_and_tools() -> None:
    journal = ReplyJournal(capacity=10)
    for ms in (100, 300, 900):
        rec = _record(journal, f"耗时 {ms}", ms=ms)
        stored = journal.get(rec["id"])
        stored["agent"] = {
            "llm_calls": [{"total_tokens": 100}],
            "tool_calls": [
                {"server": "amiya", "ok": True},
                {"server": "amiya", "ok": False},
            ],
        }

    stats = journal.stats()
    assert stats["total"] == 3
    assert stats["answered"] == 3
    assert stats["avg_ms"] == 433
    assert stats["max_ms"] == 900
    assert stats["p95_ms"] >= 800
    assert stats["tokens"] == 300
    assert stats["tool_calls"] == 6
    assert stats["tool_failures"] == 3
    assert stats["servers"] == {"amiya": 6}


def test_summary_of_clips_long_text() -> None:
    journal = ReplyJournal(capacity=2)
    rec = journal.begin(_ctx("长" * 500))
    assert rec is not None
    rec["outbound"]["text"] = "回" * 500
    journal.commit(rec, ms=1)
    summary = summary_of(journal.get(rec["id"]))
    assert len(summary["text"]) < 260
    assert "截断" in summary["text"]


def test_clip_marks_removed_chars() -> None:
    assert clip("abc", 10) == "abc"
    assert clip("abcdef", 3).startswith("abc")
    assert "截断 3 字" in clip("abcdef", 3)


# ---------------------------------------------------------------------------
# 事件流：链路详情靠它，不是靠摘要字段
# ---------------------------------------------------------------------------


def test_event_records_stage_level_and_offset() -> None:
    journal = ReplyJournal(capacity=5)
    rec = journal.begin(_ctx())
    assert rec is not None

    event(rec, "llm", "request", summary="第 1 轮", data={"round": 1})
    event(rec, "tool", "result", summary="工具失败", level=LEVEL_ERROR, data={"ok": False})
    journal.commit(rec, ms=10)

    stored = journal.get(rec["id"])
    assert [item["event"] for item in stored["trace"]] == ["request", "result"]
    first = stored["trace"][0]
    assert first["stage"] == "llm"
    assert first["level"] == LEVEL_INFO
    assert first["t"] >= 0, "时间偏移是相对记录起点的，不能是负数"
    assert first["data"] == {"round": 1}
    assert stored["trace"][1]["level"] == LEVEL_ERROR


def test_summary_exposes_trace_stats_and_last_step() -> None:
    """列表要能显示「卡在哪一步」：只有状态看不出问题出在链路末端的哪一段。"""
    journal = ReplyJournal(capacity=5)
    rec = journal.begin(_ctx())
    event(rec, "recv", "inbound", summary="收到")
    event(rec, "llm", "response", summary="超时", level="error")
    journal.commit(rec, ms=10)

    summary = summary_of(journal.get(rec["id"]))
    assert summary["trace"] == 2
    assert summary["warnings"] == 1
    assert summary["last_stage"] == "llm"
    assert summary["last_event"] == "response"
    assert summary["last_summary"] == "超时"


def test_trace_limit_drops_and_counts() -> None:
    """事件数封顶后只累加丢弃计数：砍掉开头会看不出「从哪进来」。"""
    rec = ReplyJournal(capacity=5).begin(_ctx())
    assert rec is not None
    for index in range(TRACE_LIMIT + 3):
        event(rec, "post", "step", summary=str(index))

    assert len(rec["trace"]) == TRACE_LIMIT
    assert rec["trace_dropped"] == 3
    assert summary_of(rec)["trace_dropped"] == 3


def test_event_shrinks_oversized_data() -> None:
    rec = ReplyJournal(capacity=5).begin(_ctx())
    assert rec is not None
    event(rec, "llm", "request", data={"text": "x" * (DATA_LIMIT + 200)})

    data = rec["trace"][0]["data"]
    assert data["_truncated"] > DATA_LIMIT
    assert len(data["preview"]) == DATA_LIMIT


def test_event_without_record_is_noop() -> None:
    """关闭记录时调用方不必判空：``rec=None`` 是合法输入。"""
    event(None, "recv", "inbound", summary="x", data={"a": 1})


def test_trace_data_budget_keeps_events_but_drops_payloads() -> None:
    """超预算时事件照记、data 换成说明：链路少一步比少一份 data 更难排。"""
    rec = ReplyJournal(capacity=5).begin(_ctx())
    assert rec is not None
    for index in range(8):
        event(rec, "tool", "result", summary=str(index), data={"text": "x" * 50_000})

    assert len(rec["trace"]) == 8, "事件不能因为超预算被丢掉"
    assert rec["trace_data_skipped"] >= 1
    assert "_skipped" in rec["trace"][-1]["data"]
    assert rec["trace_bytes"] <= TRACE_BYTES


def test_unknown_level_falls_back_to_info() -> None:
    rec = ReplyJournal(capacity=5).begin(_ctx())
    assert rec is not None
    event(rec, "recv", "inbound", level="verbose")
    assert rec["trace"][0]["level"] == LEVEL_INFO


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------


def test_records_survive_restart(tmp_path: Path) -> None:
    """落盘是「换容器后还能翻上一次运行」的唯一途径。"""
    path = tmp_path / "reply-log.jsonl"
    journal = ReplyJournal(capacity=10, path=path)
    _record(journal, "第一轮会话")
    journal.close()

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["inbound"]["text"] == "第一轮会话"

    reopened = ReplyJournal(capacity=10, path=path)
    assert reopened.count() == 1
    records, _ = reopened.summaries()
    assert records[0]["text"] == "第一轮会话"
    reopened.close()


def test_load_tail_keeps_only_capacity(tmp_path: Path) -> None:
    path = tmp_path / "reply-log.jsonl"
    journal = ReplyJournal(capacity=10, path=path)
    for index in range(6):
        _record(journal, f"第 {index} 条")
    journal.close()

    reopened = ReplyJournal(capacity=3, path=path)
    assert reopened.count() == 3
    records, _ = reopened.summaries()
    assert records[0]["text"] == "第 5 条"
    reopened.close()


def test_load_tail_skips_broken_lines(tmp_path: Path) -> None:
    """断电会留下半行 JSON；一条坏行不该让整份归档都读不出来。"""
    path = tmp_path / "reply-log.jsonl"
    journal = ReplyJournal(capacity=5, path=path)
    _record(journal, "正常的一条")
    journal.close()
    with path.open("a", encoding="utf-8") as fp:
        fp.write('{"id": "half' + "\n")

    reopened = ReplyJournal(capacity=5, path=path)
    assert reopened.count() == 1
    reopened.close()


def test_write_failure_keeps_memory_records(tmp_path: Path) -> None:
    """目录不可写时退回「只保留内存」，而不是让回复跟着失败。"""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    journal = ReplyJournal(capacity=5, path=blocked / "nested" / "log.jsonl")
    rec = _record(journal, "内存里也要在")
    journal.close()

    assert journal.get(rec["id"]) is not None
    assert journal.count() == 1


@pytest.mark.parametrize("mode", [MODE_ANSWER, MODE_JOIN, MODE_COMMAND])
def test_record_ids_are_unique_per_mode(mode: str) -> None:
    journal = ReplyJournal(capacity=10)
    ids = {journal.begin(_ctx("同一秒里连续进来"), mode=mode)["id"] for _ in range(5)}
    assert len(ids) == 5


# ---------------------------------------------------------------------------
# 端到端：管线写完一条消息，记录里该有什么
# ---------------------------------------------------------------------------


def _agent(make_agent, text: str = "银灰精二要 4 个近卫双芯片。"):
    """一个知识库可用（有工具）的 Agent：kb_ok=False 时结果会被标成降级。"""
    session = FakeToolSession("fake", [make_tool("fake", "search")])
    return make_agent(FakeLLMClient([text_response(text)]), [session])


@pytest.mark.asyncio
async def test_pipeline_records_answer_trace(make_agent, make_pipeline) -> None:
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(_agent(make_agent), journal=journal)

    await pipeline.handle(make_ctx("银灰精二需要什么材料"))

    items, total = journal.summaries()
    assert total == 1
    record = journal.get(items[0]["id"])
    assert record["status"] == STATUS_OK
    assert record["mode"] == MODE_ANSWER
    assert record["inbound"]["text"] == "银灰精二需要什么材料"
    assert "银灰精二" in record["outbound"]["text"]
    assert record["outbound"]["chunks"]
    assert record["outbound"]["at"] is True
    assert record["context"]["system"], "系统提示词要进记录，否则看不出它遵循了什么"
    assert record["agent"]["llm_calls"], "每轮 LLM 调用都要有耗时"
    assert record["agent"]["llm_calls"][0]["text"], "模型这一轮说了什么要能直接读"
    assert record["agent"]["tools_available"] == 1
    assert record["stages"], "分段耗时要能看出时间花在哪"


@pytest.mark.asyncio
async def test_pipeline_tags_context_with_record_id(make_agent, make_pipeline) -> None:
    """聊天记录里的机器人气泡按这个 id 打开抽屉详情；不写就等于气泡点不开。"""
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(_agent(make_agent), journal=journal)

    ctx = make_ctx("银灰精二需要什么材料")
    await pipeline.handle(ctx)

    items, _ = journal.summaries()
    assert items, "开着记录时这一轮应当留下一条"
    assert ctx.reply_record_id == items[0]["id"]


@pytest.mark.asyncio
async def test_pipeline_leaves_record_id_empty_when_disabled(make_agent, make_pipeline) -> None:
    """记录关掉时没有 id 可指：气泡不该显示成可点，点开只会是 404。"""
    pipeline = make_pipeline(_agent(make_agent), journal=ReplyJournal(capacity=0))

    ctx = make_ctx("银灰精二需要什么材料")
    await pipeline.handle(ctx)

    assert ctx.reply_record_id == ""


@pytest.mark.asyncio
async def test_pipeline_records_llm_call_details(make_agent, make_pipeline) -> None:
    """接口调用要留下模型、端点、请求次数、实际参数与返回预览。"""
    session = FakeToolSession("fake", [make_tool("fake", "search")])
    llm = FakeLLMClient(
        [tool_call_response("search", {"query": "银灰"}), text_response("银灰精二要 4 个近卫双芯片。")]
    )
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(make_agent(llm, [session]), journal=journal)

    await pipeline.handle(make_ctx("银灰精二需要什么材料"))

    record = journal.get(journal.summaries()[0][0]["id"])
    calls = record["agent"]["llm_calls"]
    assert len(calls) == 2
    assert calls[0]["requested_tools"] == ["search"], "这一轮要了哪个工具必须留下"
    assert calls[0]["finish_reason"] == "tool_calls", "结束原因要落成前端读的字段名"
    assert calls[1]["text"].startswith("银灰精二要"), "最终回答要能直接读"
    for call in calls:
        for key in ("model", "endpoint", "attempts", "request", "reasoning", "text"):
            assert key in call, f"接口调用缺少字段 {key}"


@pytest.mark.asyncio
async def test_pipeline_records_command(make_agent, make_pipeline) -> None:
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(_agent(make_agent, "不该走到这里"), journal=journal)

    await pipeline.handle(make_ctx("/help"))

    record = journal.get(journal.summaries()[0][0]["id"])
    assert record["mode"] == MODE_COMMAND
    assert record["agent"] is None, "命令不进 Agent，记录里不该有 LLM 调用"
    assert "命令" in "；".join(record["notes"])


@pytest.mark.asyncio
async def test_pipeline_records_error(make_agent, make_pipeline) -> None:
    from stellar.core.errors import LLMError

    class BrokenAgent:
        async def run(self, **kwargs):
            raise LLMError("端点 401")

    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(BrokenAgent(), journal=journal)

    await pipeline.handle(make_ctx("在吗"))

    record = journal.get(journal.summaries()[0][0]["id"])
    assert record["status"] == STATUS_ERROR
    assert record["error"]["type"] == "LLMError"
    assert record["error"]["stage"] == "llm"
    assert record["error"]["user_text"] == "", "出错不再回群，user_text 恒为空"
    assert record["outbound"]["text"] == record["error"]["user_text"]


@pytest.mark.asyncio
async def test_pipeline_records_full_trace(make_agent, make_pipeline) -> None:
    """一条问答记录的链路要覆盖：入向 → 判定 → 上下文 → 请求 → 工具 → 后处理 → 发送 → 记忆 → 收尾。"""
    session = FakeToolSession("fake", [make_tool("fake", "search")])
    llm = FakeLLMClient(
        [tool_call_response("search", {"query": "银灰"}), text_response("银灰精二要 4 个近卫双芯片。")]
    )
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(make_agent(llm, [session]), journal=journal)

    await pipeline.handle(make_ctx("银灰精二需要什么材料"))

    record = journal.get(journal.summaries()[0][0]["id"])
    names = [item["event"] for item in record["trace"]]
    for required in (
        "inbound",
        "merged",
        "start",
        "tools",
        "request",
        "response",
        "call",
        "result",
        "raw",
        "split",
        "chunk",
        "write",
        "finish",
    ):
        assert required in names, f"链路缺少事件 {required}"

    first_request = next(item for item in record["trace"] if item["event"] == "request")
    assert first_request["data"]["new"], "首轮请求要带完整输入（system + 本轮）"
    assert first_request["data"]["tools"] == 1

    tool_result = next(item for item in record["trace"] if item["event"] == "result")
    assert tool_result["data"]["model_input"], "工具结果要记录回填给模型的原文"

    assert record["context"]["messages"], "最后一次请求的消息快照要落库"
    assert record["context"]["messages"][0]["role"] == "system"
    assert any(item["event"] == "chunk" and item["data"]["ok"] for item in record["trace"])


@pytest.mark.asyncio
async def test_pipeline_trace_records_error_stage(make_agent, make_pipeline) -> None:
    """异常也要落在链路里，否则时间线会停在最后一步成功操作上，看不出是怎么断的。"""
    from stellar.core.errors import LLMError

    class BrokenAgent:
        async def run(self, **kwargs):
            raise LLMError("端点 401")

    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(BrokenAgent(), journal=journal)

    await pipeline.handle(make_ctx("在吗"))

    record = journal.get(journal.summaries()[0][0]["id"])
    raised = [item for item in record["trace"] if item["event"] == "raised"]
    assert raised, "出错必须有事件"
    assert raised[0]["level"] == "error"
    assert raised[0]["data"]["type"] == "LLMError"
    assert raised[0]["data"]["stage"] == "llm"


# ---------------------------------------------------------------------------
# 接话筛选：没开口的回合也要留下判定与判官执行
# ---------------------------------------------------------------------------


def _ambient_decision(**overrides):
    from stellar.conversation.ambient import ParticipationDecision

    data = {
        "action": "silent",
        "confidence": 0.0,
        "score": 0.0,
        "reason": "low_confidence:chime_in",
        "willingness": 1.0,
        "focus_text": "今天天气不错",
        "reply_chain": 0,
    }
    data.update(overrides)
    return ParticipationDecision(**data)


@pytest.mark.asyncio
async def test_pipeline_records_llm_http_wire(make_agent, make_pipeline) -> None:
    """模型调用要能回看原始报文：URL、状态码、头、体，而不是只有解析后的字段。"""
    response = text_response("银灰精二要 4 个近卫双芯片。")
    response.wire = {
        "target": "https://api.test/v1/chat/completions",
        "request": {
            "method": "POST",
            "url": "https://api.test/v1/chat/completions",
            "headers": {"authorization": "***", "content-type": "application/json"},
            "body": '{"model": "m", "messages": []}',
            "body_chars": 32,
        },
        "response": {
            "status": 200,
            "url": "https://api.test/v1/chat/completions",
            "headers": {"content-type": "application/json"},
            "body": '{"choices": [{"message": {"content": "ok"}}]}',
            "body_chars": 42,
        },
        "attempts": [
            {
                "attempt": 1,
                "ms": 12,
                "status": 200,
                "url": "https://api.test/v1/chat/completions",
                "method": "POST",
                "error": "",
            }
        ],
    }
    session = FakeToolSession("fake", [make_tool("fake", "search")])
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(make_agent(FakeLLMClient([response]), [session]), journal=journal)

    await pipeline.handle(make_ctx("银灰精二需要什么材料"))

    record = journal.get(journal.summaries()[0][0]["id"])
    call = record["agent"]["llm_calls"][0]
    assert call["wire"]["response"]["status"] == 200, "摘要字段里也要有报文"
    assert call["wire"]["request"]["headers"]["authorization"] == "***"

    event = next(item for item in record["trace"] if item["event"] == "response")
    assert event["data"]["http"]["request"]["url"] == "https://api.test/v1/chat/completions"
    assert event["data"]["http"]["response"]["status"] == 200

    request_event = next(item for item in record["trace"] if item["event"] == "request")
    assert "url" in request_event["data"], "请求事件要说明这一轮发往哪里"


@pytest.mark.asyncio
async def test_pipeline_records_http_wire_on_failure(make_agent, make_pipeline) -> None:
    """401/超时也要能看到请求与响应，否则只知道「失败了」。"""
    from stellar.core.errors import LLMError

    class BrokenAgent:
        async def run(self, **kwargs):
            exc = LLMError("端点 401")
            exc.wire = {
                "target": "https://api.test/v1/chat/completions",
                "request": {
                    "method": "POST",
                    "url": "https://api.test/v1/chat/completions",
                    "headers": {},
                    "body": "{}",
                    "body_chars": 2,
                },
                "response": {
                    "status": 401,
                    "headers": {},
                    "body": '{"error": "invalid key"}',
                    "body_chars": 24,
                },
                "attempts": [
                    {
                        "attempt": 1,
                        "ms": 5,
                        "status": 401,
                        "url": "https://api.test/v1/chat/completions",
                        "method": "POST",
                        "error": "",
                    }
                ],
            }
            raise exc

    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(BrokenAgent(), journal=journal)

    await pipeline.handle(make_ctx("在吗"))

    record = journal.get(journal.summaries()[0][0]["id"])
    assert record["error"]["wire"]["response"]["status"] == 401
    raised = next(item for item in record["trace"] if item["event"] == "raised")
    assert raised["data"]["http"]["response"]["status"] == 401


@pytest.mark.asyncio
async def test_note_ambient_skip_records_judge_execution(make_agent, make_pipeline) -> None:
    """判官否决的回合必须留记录：这是「为什么没接话」的唯一证据。"""
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(_agent(make_agent, "不该走到这里"), journal=journal)
    decision = _ambient_decision(
        action="join",
        score=0.6,
        confidence=0.6,
        reason="factual_question",
        needs_judge=True,
        detail={
            "window": 3,
            "score": 0.6,
            "threshold": 0.15,
            "effective": 0.6,
            "breakdown": {"question": 0.25, "domain": 0.2, "total": 0.6},
            "judge": {"verdict": False, "label": "不接", "ms": 260},
            "judge_events": [
                {
                    "stage": "judge",
                    "name": "request",
                    "summary": "判官请求",
                    "level": "info",
                    "data": {"prompt": "判官提示词"},
                },
                {
                    "stage": "judge",
                    "name": "response",
                    "summary": "判官判定：不接",
                    "level": "info",
                    "data": {"verdict": False},
                },
            ],
            "evaluate_ms": 320,
        },
    )

    pipeline.note_ambient_skip(_ctx("H12-4 掉什么材料啊", origin="ambient"), decision, [])

    records, total = journal.summaries()
    assert total == 1
    record = journal.get(records[0]["id"])
    assert record["mode"] == MODE_SKIP
    assert record["status"] == STATUS_SKIPPED
    names = [item["event"] for item in record["trace"]]
    assert names[:3] == ["inbound", "decision", "transcript"]
    assert "request" in names and "response" in names, "判官执行过程要进链路"
    verdict = next(item for item in record["trace"] if item["event"] == "decision")
    assert verdict["data"]["breakdown"]["question"] == 0.25
    assert verdict["data"]["evaluate_ms"] == 320
    assert any("判官" in note for note in record["notes"])


@pytest.mark.asyncio
async def test_note_ambient_skip_drops_low_score_noise(make_agent, make_pipeline) -> None:
    """低分闲聊每个话轮都有：落记录只会把真正的高分回合淹掉（日志里仍有那行）。"""
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(_agent(make_agent, "不该走到这里"), journal=journal)

    pipeline.note_ambient_skip(_ctx("哈哈", origin="ambient"), _ambient_decision(score=0.05), [])

    assert journal.count() == 0


@pytest.mark.asyncio
async def test_note_ambient_skip_records_gate_rejection(make_agent, make_pipeline) -> None:
    """本地分已过线却被配额/冷却拦下：这类回合调参最需要，必须留。"""
    journal = ReplyJournal(capacity=5)
    pipeline = make_pipeline(_agent(make_agent, "不该走到这里"), journal=journal)
    decision = _ambient_decision(
        action="silent",
        score=0.62,
        confidence=0.62,
        reason="cooldown",
        detail={"score": 0.62, "threshold": 0.15, "cooldown_s": 180.0, "breakdown": {"total": 0.62}},
    )

    pipeline.note_ambient_skip(_ctx("这个怎么打啊", origin="ambient"), decision, [])

    record = journal.get(journal.summaries()[0][0]["id"])
    assert record["mode"] == MODE_SKIP
    assert "cooldown" in "；".join(record["notes"])
