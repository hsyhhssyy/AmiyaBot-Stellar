"""思考档位：官方取值归一化、按场景覆盖、以及 max_tokens 的默认值。

为什么要单独测：这三个东西写错都**不会报错**，只会静默失效——

- ``reasoning_effort`` 只认 low/high/max，写 ``none`` 会被服务端忽略，看起来"配了但没生效"；
- 别名（minimal/medium/xhigh/ultra）不归一，服务端映射表一变行为就漂移；
- ``max_tokens`` 设小了，模型思考完就没额度留给答案，表现为「回复突然被切断」。

参考：DeepSeek Thinking Mode 文档 —— OpenAI 格式的开关是
``{"thinking": {"type": "enabled/disabled"}}``，强度是 ``reasoning_effort: low/high/max``，
``none`` 属于 Anthropic 格式（表示关闭思考）。
"""

from __future__ import annotations

from typing import Any

import pytest

from stellar.agent import Agent
from stellar.agent.prompt import PromptBuilder
from stellar.config import AgentConfig, BehaviorConfig, LLMConfig
from stellar.core.contracts import EffortProfile
from stellar.integrations.llm import build_chat_request
from tests.conftest import FakeLLMClient, FakeToolProvider, text_response

USER = "银灰精二需要什么材料"


# ---------------------------------------------------------------------------
# 取值归一化
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("low", "low"),
        ("high", "high"),
        ("max", "max"),
        ("minimal", "low"),
        ("medium", "high"),
        ("xhigh", "high"),
        ("ultra", "max"),
        (" HIGH ", "high"),
    ],
)
def test_effort_aliases_are_normalised(raw: str, expected: str) -> None:
    """别名按官方映射表压到 low/high/max，发出去的请求体始终合法。"""
    assert LLMConfig(reasoning_effort=raw).reasoning_effort == expected


@pytest.mark.parametrize("raw", ["none", "off", "turbo", "1"])
def test_illegal_effort_is_rejected(raw: str) -> None:
    """``none`` 属于 Anthropic 格式；写进 reasoning_effort 只会被静默忽略，所以直接拒绝。"""
    with pytest.raises(ValueError):
        LLMConfig(reasoning_effort=raw)


def test_blank_effort_means_not_sent() -> None:
    """留空 = 不传，跟随服务端默认（不要用字面量 "none" 表达）。"""
    assert LLMConfig(reasoning_effort="").reasoning_effort is None
    assert LLMConfig(thinking="").thinking is None


@pytest.mark.parametrize("raw", ["on", "true", "yes", "1"])
def test_illegal_thinking_is_rejected(raw: str) -> None:
    """开关只认 enabled / disabled，避免写成 on/true 后被静默忽略。"""
    with pytest.raises(ValueError):
        LLMConfig(thinking=raw)


# ---------------------------------------------------------------------------
# 场景档位
# ---------------------------------------------------------------------------


def test_answer_mode_uses_main_profile() -> None:
    cfg = LLMConfig(thinking="enabled", reasoning_effort="max")

    assert cfg.effort_for("answer") == EffortProfile(thinking="enabled", reasoning_effort="max")


def test_join_mode_inherits_when_not_overridden() -> None:
    """没配 join_* 时继承主配置，行为与改造前一致。"""
    cfg = LLMConfig(thinking="enabled", reasoning_effort="high")

    assert cfg.effort_for("join") == EffortProfile(thinking="enabled", reasoning_effort="high")


def test_join_mode_can_override_to_low_effort() -> None:
    cfg = LLMConfig(
        thinking="enabled",
        reasoning_effort="high",
        join_thinking="enabled",
        join_reasoning_effort="low",
    )

    assert cfg.effort_for("join") == EffortProfile(thinking="enabled", reasoning_effort="low")
    assert cfg.effort_for("answer") == EffortProfile(thinking="enabled", reasoning_effort="high")


def test_disabling_thinking_drops_effort() -> None:
    """思考关掉时强度没有意义，不传（传了服务端也会忽略，徒增困惑）。"""
    cfg = LLMConfig(thinking="disabled", reasoning_effort="max", join_thinking="disabled")

    assert cfg.effort_for("answer") == EffortProfile(thinking="disabled", reasoning_effort=None)
    assert cfg.effort_for("join") == EffortProfile(thinking="disabled", reasoning_effort=None)


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------


def _request(cfg: LLMConfig, effort: EffortProfile | None = None) -> dict[str, Any]:
    from stellar.core.contracts import ChatMessage

    return build_chat_request("deepseek-flash", [ChatMessage(role="user", content="hi")], [], cfg, effort=effort)


def test_effort_overrides_config_in_request() -> None:
    """按调用传入的档位要压过全局配置（关闭思考时不再带 reasoning_effort）。"""
    cfg = LLMConfig(thinking="enabled", reasoning_effort="high")

    request = _request(cfg, EffortProfile(thinking="disabled"))

    assert "extra_body" not in request
    assert "reasoning_effort" not in request, "关闭思考时不该再带强度"


def test_effort_with_none_fields_does_not_fall_back() -> None:
    """传了 EffortProfile 就完全接管：字段为 None 表示本次不传，不回落到 cfg。"""
    cfg = LLMConfig(thinking="enabled", reasoning_effort="max")

    request = _request(cfg, EffortProfile())

    assert "extra_body" not in request
    assert "reasoning_effort" not in request


def test_openai_protocol_passes_reasoning_effort_without_vendor_thinking() -> None:
    """纯 OpenAI 协议只发标准 reasoning_effort，不主动塞入厂商私有 thinking。"""
    request = _request(LLMConfig(provider="openai", reasoning_effort="high"))

    assert "extra_body" not in request
    assert request["reasoning_effort"] == "high"


def test_openai_extra_body_preserves_custom_thinking() -> None:
    """需要厂商私有 thinking 字段时通过 extra_body 原样透传。"""
    request = _request(LLMConfig(provider="openai", extra_body={"thinking": {"type": "disabled"}}))

    assert request["extra_body"]["thinking"] == {"type": "disabled"}


def test_zero_max_tokens_is_omitted_from_request() -> None:
    """0 = 不传，跟随服务端默认（思考开关不同，默认值差好几倍）。"""
    request = _request(LLMConfig(max_tokens=0))

    assert "max_tokens" not in request, "0 不能原样发给服务端"


def test_positive_max_tokens_is_sent() -> None:
    request = _request(LLMConfig(max_tokens=4096))

    assert request["max_tokens"] == 4096


def test_default_max_tokens_is_not_hardcoded() -> None:
    """默认不再硬编码 1024：那会和 reply.max_chars=1500 打架，导致回复被截断。"""
    assert LLMConfig().max_tokens == 0


# ---------------------------------------------------------------------------
# Agent 真的把档位传下去了
# ---------------------------------------------------------------------------


def _agent(llm: FakeLLMClient, llm_cfg: LLMConfig) -> Agent:
    return Agent(
        llm=llm,
        provider=FakeToolProvider([]),
        prompt=PromptBuilder(BehaviorConfig(), None),
        cfg=AgentConfig(max_tool_rounds=2, total_timeout_s=10.0),
        llm_cfg=llm_cfg,
        server_timeouts={"fake": 5.0},
    )


async def test_agent_passes_answer_profile() -> None:
    llm = FakeLLMClient([text_response("答完了")])
    agent = _agent(llm, LLMConfig(thinking="enabled", reasoning_effort="high"))

    await agent.run(session_key="k", user_text=USER, history=[], mode="answer")

    assert llm.efforts_seen == [EffortProfile(thinking="enabled", reasoning_effort="high")]


async def test_agent_passes_join_profile_for_ambient() -> None:
    """主动接话必须走 join 档：它只有 ambient.budget_s 的预算，high 会吃掉大半。"""
    llm = FakeLLMClient([text_response("这个我刚查过")])
    cfg = LLMConfig(thinking="enabled", reasoning_effort="high", join_thinking="disabled")
    agent = _agent(llm, cfg)

    await agent.run(session_key="ambient:1", user_text="群聊记录", history=[], mode="join")

    assert llm.efforts_seen == [EffortProfile(thinking="disabled", reasoning_effort=None)]


async def test_agent_join_profile_does_not_leak_into_answer() -> None:
    """同一次进程里两种模式交替：档位不能串（Agent 是无状态的，按调用取）。"""
    llm = FakeLLMClient([text_response("接一句"), text_response("正经回答")])
    cfg = LLMConfig(thinking="enabled", reasoning_effort="high", join_thinking="disabled")
    agent = _agent(llm, cfg)

    await agent.run(session_key="ambient:1", user_text="群聊记录", history=[], mode="join")
    await agent.run(session_key="k", user_text=USER, history=[], mode="answer")

    assert [profile.thinking for profile in llm.efforts_seen] == ["disabled", "enabled"]
