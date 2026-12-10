"""上下文缓存的前提：前缀稳定。

DeepSeek / OpenAI / Gemini 的缓存都按**前缀**命中——system 里任何一个字随轮次变，
它之后的历史与本轮输入就整段重新计费。这几个用例锁住「什么该稳定、什么该漂移」，
免得后续往 system 里加日期、群近况一类的东西又把前缀打散。
"""

from __future__ import annotations

from stellar.agent.prompt import build_prompt_parts, build_turn_messages
from stellar.config import BehaviorConfig, MemoryConfig
from stellar.conversation.memory import SessionMemory
from stellar.core.contracts import ChatMessage
from stellar.integrations.gemini import _parse_usage as _parse_gemini_usage
from stellar.integrations.llm import _parse_usage
from tests.conftest import FakeLLMClient, text_response


class _Usage:
    """模拟各厂商的 usage 对象：SDK 未声明的字段落在 ``model_extra`` 里。"""

    def __init__(self, **fields: object) -> None:
        self.__dict__.update(fields)


def test_stable_system_ignores_per_turn_input() -> None:
    """轮次输入全变，稳定段也必须逐字节相同——否则缓存从 system 里就打断了。"""
    first = build_prompt_parts(
        BehaviorConfig(),
        "服务端说明",
        kb_ok=True,
        style="# 群风格\n1. 短",
        group_memory="# 群记忆\n1. 剿灭",
        group_context="# 群里刚才在聊什么\nA：龙门市区",
        sticker_block="# 表情包\n候选：打气",
    )
    second = build_prompt_parts(
        BehaviorConfig(),
        "服务端说明",
        kb_ok=False,
        style="# 群风格\n1. 更长一点",
        group_context="# 群里刚才在聊什么\nB：换一张",
        speak=True,
    )

    assert first.system == second.system
    assert first.turn != second.turn


def test_turn_context_sits_after_history() -> None:
    """本轮段排在本轮 user 之前、历史之后：历史留在缓存前缀里。"""
    parts = build_prompt_parts(BehaviorConfig(), kb_ok=True, group_context="# 群里刚才在聊什么")
    history = [
        ChatMessage(role="user", content="银灰是谁"),
        ChatMessage(role="assistant", content="喀兰贸易的干员"),
    ]

    messages = build_turn_messages(
        system=parts.system, turn=parts.turn, history=history, user_text="他精二要什么"
    )

    assert [item.role for item in messages] == ["system", "user", "assistant", "system", "user"]
    assert messages[0].content == parts.system
    assert messages[-2].content == parts.turn
    assert messages[-1].content == "他精二要什么"


def test_history_prefix_survives_between_trims() -> None:
    """裁剪成批发生：多轮之间历史前缀原样延长，不会每轮都把开头挪走。"""
    memory = SessionMemory(MemoryConfig(max_turns=10))
    for index in range(1, 12):
        memory.append("k", f"q{index}", f"a{index}")

    before = memory.snapshot("k")
    memory.append("k", "q12", "a12")
    after = memory.snapshot("k")

    assert after[: len(before)] == before
    assert [item.content for item in after[-2:]] == ["q12", "a12"]


def test_usage_cache_tokens_are_normalized() -> None:
    """DeepSeek 与 OpenAI 两种叫法归一成同一对键；缺项时按 prompt 总量补齐。"""
    deepseek = _parse_usage(_Usage(prompt_tokens=6000, completion_tokens=100, total_tokens=6100,
                                   prompt_cache_hit_tokens=5600, prompt_cache_miss_tokens=400))
    assert (deepseek["cache_hit_tokens"], deepseek["cache_miss_tokens"]) == (5600, 400)

    openai = _parse_usage(_Usage(prompt_tokens=6000, prompt_tokens_details=_Usage(cached_tokens=4800)))
    assert (openai["cache_hit_tokens"], openai["cache_miss_tokens"]) == (4800, 1200)

    assert "cache_hit_tokens" not in _parse_usage(_Usage(prompt_tokens=6000))


async def test_agent_records_cache_hit_tokens(make_agent) -> None:
    """命中量要进回复记录：没有这个数字，「命中率低」只能靠猜。"""
    response = text_response("好")
    response.usage = {"prompt_tokens": 6000, "cache_hit_tokens": 5600, "cache_miss_tokens": 400}
    llm = FakeLLMClient([response])
    agent = make_agent(llm, [])

    result = await agent.run(session_key="group:1:u", user_text="在吗", history=[])

    call = result.llm_calls[0]
    assert (call.cache_hit_tokens, call.cache_miss_tokens) == (5600, 400)


def test_gemini_usage_cache_tokens_are_normalized() -> None:
    """Gemini 原生命名 ``cachedContentTokenCount`` 也要归一成同一对键。

    隐式缓存这条端点不报该字段：缺键表示「不可观测」，不能写成命中 0。
    """
    hit = _parse_gemini_usage(
        {
            "promptTokenCount": 4611,
            "candidatesTokenCount": 7,
            "totalTokenCount": 4618,
            "cachedContentTokenCount": 4607,
        }
    )
    assert (hit["cache_hit_tokens"], hit["cache_miss_tokens"]) == (4607, 4)

    assert "cache_hit_tokens" not in _parse_gemini_usage({"promptTokenCount": 4611})


__all__ = []
