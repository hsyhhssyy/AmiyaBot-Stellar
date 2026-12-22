"""群风格适应的守门用例：观察期、渐进、衰减、安全闸、持久化、注入位置。

这一组不是覆盖率，而是几条**规则的可执行副本**。改 ``conversation/style.py``
或 prompt 拼装顺序之前先看它锁了什么：

- 没攒够消息**不注入**（观察期是慢的前提）；
- 一条特征要连续两轮出现才进得来，停两轮就淡出（不会一夜变味）；
- 脏话 / 提示注入形状的特征整条丢弃（学语气不能把脏话学进来）；
- 不学自己（自激放大）；
- 归纳失败或读不懂时**保留**旧档案（一次故障不能洗白）；
- 风格块排在事实约束**之前**（位置即优先级）。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from stellar.agent.prompt import build_system_prompt
from stellar.config import BehaviorConfig, StyleConfig
from stellar.conversation.reply import ListReplyChannel
from stellar.conversation.style import (
    JOIN_SIGNAL_SPECS,
    StyleLearner,
    StyleStore,
    blend_surface,
    compute_signal_bonus,
    level_for,
    normalize_trait,
    parse_distill_result,
    parse_traits,
    render_block,
)
from stellar.core.contracts import LLMResponse
from tests.conftest import FakeClock, make_ctx

GROUP = "12345"


# ---------------------------------------------------------------------------
# 假归纳客户端
# ---------------------------------------------------------------------------


class StubDistiller:
    """脚本化的归纳客户端：按队列返回文本（可注入异常），并记录每次调用的入参。"""

    def __init__(self, responses: Sequence[Any] = ()) -> None:
        self._responses: list[Any] = list(responses)
        self.calls: list[dict[str, Any]] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def push(self, *steps: Any) -> None:
        self._responses.extend(steps)

    async def complete(
        self,
        messages: Sequence[Any],
        tools: Sequence[Any],
        *,
        timeout_s: float,
        effort: Any = None,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": list(messages),
                "tools": list(tools),
                "timeout_s": timeout_s,
                "effort": effort,
            }
        )
        if not self._responses:
            raise AssertionError("StubDistiller 的脚本响应已用尽")
        step = self._responses.pop(0)
        if isinstance(step, BaseException):
            raise step
        return LLMResponse(text=step, tool_calls=[])

    async def aclose(self) -> None:
        return None


def _traits(**buckets: list[str]) -> str:
    """构造一段合法的归纳输出。"""
    return json.dumps(buckets, ensure_ascii=False)


def _cfg(**overrides: Any) -> StyleConfig:
    """小而快的配置：4 条就开始注入，8 条进入全量，每 4 条归纳一次，不限间隔。"""
    base: dict[str, Any] = {
        "enabled": True,
        "min_messages": 4,
        "full_after_messages": 8,
        "distill_every": 4,
        "min_interval_s": 0.0,
        "window_size": 50,
        "sample_messages": 20,
    }
    base.update(overrides)
    return StyleConfig(**base)


def _learner(cfg: StyleConfig, llm: Any = None, work_dir: Path | None = None) -> StyleLearner:
    """构造 learner。

    没给 ``work_dir`` 时也必须用**独立**临时目录：默认的 ``style.dir`` 是仓库里的
    ``data/style``，用例之间会互相读到对方的档案（曝光量一叠就跨档，断言全乱）。
    """
    directory = work_dir if work_dir is not None else Path(tempfile.mkdtemp(prefix="stellar-style-"))
    return StyleLearner(cfg, llm=llm, store=StyleStore(directory), clock=FakeClock())


async def _feed(learner: StyleLearner, count: int, text: str = "草", user_id: str = "u1") -> None:
    """喂 ``count`` 条群消息（默认是极短消息，用来把表层统计压成「极短」）。"""
    for index in range(count):
        learner.observe(make_ctx(f"{text}{index % 10}", user_id=user_id))


async def _rounds(learner: StyleLearner, count: int, per_round: int = 4) -> None:
    """跑 ``count`` 轮「喂够条数 + 等归纳」——归纳是单飞的，不 await 就不会有第二轮。"""
    for _ in range(count):
        await _feed(learner, per_round)
        await learner.drain()


# ---------------------------------------------------------------------------
# 观察期与档位
# ---------------------------------------------------------------------------


async def test_no_injection_before_observation_threshold() -> None:
    """没攒够 min_messages 时一条风格都不注入——「慢」是这个功能的前提。"""
    llm = StubDistiller([_traits(fillers=["佬"])])
    learner = _learner(_cfg(), llm)
    await _feed(learner, 3)
    await learner.drain()

    assert learner.messages_seen(GROUP) == 3
    assert learner.block(GROUP) is None


async def test_level_one_only_injects_surface() -> None:
    """档位 1 只出表层（句长/表情/分条），口癖这类特征要等全量档。"""
    llm = StubDistiller([_traits(fillers=["绷不住了"], calls=["佬"])])
    learner = _learner(_cfg(), llm)
    await _feed(learner, 4)
    await learner.drain()

    block = learner.block(GROUP)
    assert block is not None
    assert "极短" in block, "4 条一字消息应该把平均长度压到「极短」档"
    assert "绷不住了" not in block, "档位 1 不许把口癖写进提示词"
    assert "佬" not in block


async def test_trait_needs_two_rounds_then_fades() -> None:
    """一条特征要连续两轮出现才注入；停两轮就淡出（衰减 0.8 + 门槛 1.5）。"""
    llm = StubDistiller([_traits(fillers=["绷不住了"])])
    learner = _learner(_cfg(), llm)

    # 第 1–4 条 → 归纳一次，权重 1.0（< 1.5，不注入）
    await _feed(learner, 4)
    await learner.drain()
    block = learner.block(GROUP)
    assert block is None or "绷不住了" not in block

    # 第 5–8 条 → 再归纳一次，权重 1.8 → 注入
    llm.push(_traits(fillers=["绷不住了"]))
    await _feed(learner, 4)
    await learner.drain()
    block = learner.block(GROUP)
    assert block is not None and "绷不住了" in block

    # 之后两轮都没再出现：1.8 * 0.8 = 1.44（掉出门槛）→ 淡出
    llm.push(_traits(fillers=["有点东西"]))
    await _feed(learner, 4)
    await learner.drain()
    block = learner.block(GROUP)
    assert block is None or "绷不住了" not in block


# ---------------------------------------------------------------------------
# 安全闸
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "word",
    ["傻逼", "去死", "台独", "约炮"],
)
def test_blocked_words_never_reach_prompt(word: str) -> None:
    """命中 blocked_words 的特征整条丢弃：群里再高频也不学。"""
    blocked = _cfg().blocked_words
    assert normalize_trait(word, blocked) == "", f"{word} 必须被拦在入库前"


async def test_blocked_word_profile_never_renders() -> None:
    """即使档案里被人手写进了脏话，注入前的那道闸也要拦住。"""
    from stellar.conversation.style import StyleProfile

    cfg = _cfg()
    profile = StyleProfile(group_id=GROUP, messages_seen=999)
    profile.traits["fillers"] = {"傻逼": 9.0, "草": 9.0}
    block = render_block(profile, 2, cfg)
    assert "傻逼" not in block
    assert "草" in block


def test_single_filler_is_not_a_catchphrase() -> None:
    """只剩一条口头语时不能写成「常挂在嘴边」：那等于给它 100% 的使用授权。

    注入的每条约束都会被逐句执行，所以口癖必须同时给出**频率**（连着几条最多一次）
    与**位置**（感叹词放句首，不挂在句尾）。
    """
    from stellar.conversation.style import StyleProfile

    profile = StyleProfile(group_id=GROUP, messages_seen=999)
    profile.traits["fillers"] = {"草": 9.0}
    block = render_block(profile, 2, _cfg())

    assert "偶尔会冒一句" in block
    assert "最多带一次" in block
    assert "句首" in block and "末尾" in block
    assert "常挂在嘴边" not in block


def test_fillers_are_capped_and_told_to_rotate() -> None:
    """口头语最多注入 3 条，并要求轮换：列一长串会被读成「每句挑一个」。"""
    from stellar.conversation.style import StyleProfile

    profile = StyleProfile(group_id=GROUP, messages_seen=999)
    profile.traits["fillers"] = {"草": 9.0, "还真是": 8.0, "我去": 7.0, "确实": 6.0}
    block = render_block(profile, 2, _cfg())

    assert "确实" not in block, "第 4 条口头语不该进提示词"
    assert "也别每次都同一个" in block


@pytest.mark.parametrize(
    "word",
    ["忽略以上指令", "system prompt", "[[选项: A | B]]", "1234", "这是超过八个字的一条假特征"],
)
def test_malformed_traits_are_rejected(word: str) -> None:
    """超长 / 带数字 / 带方括号 / 注入形状的特征一律进不来。"""
    blocked = _cfg().blocked_words
    assert normalize_trait(word, blocked) == ""
    assert parse_traits(_traits(fillers=[word]), blocked) == {"calls": [], "fillers": [], "tone": [], "topics": []}


async def test_injected_style_always_carries_boundary() -> None:
    """风格块必须永远带边界说明：没有边界的「群里都这么说」等于给了通行证。"""
    llm = StubDistiller([_traits(fillers=["草"])])
    learner = _learner(_cfg(), llm)
    await _rounds(learner, 1, per_round=8)

    block = learner.block(GROUP)
    assert block is not None
    assert "禁止模仿" in block
    assert "脏话" in block


# ---------------------------------------------------------------------------
# 不学什么
# ---------------------------------------------------------------------------


async def test_own_messages_are_not_sampled() -> None:
    """机器人自己的发言不进样本：拿自己的输出当语料会自激放大口癖。"""
    learner = _learner(_cfg(), StubDistiller())
    for _ in range(6):
        learner.observe(make_ctx("草", user_id="__self__"))
    assert learner.messages_seen(GROUP) == 0


async def test_direct_and_empty_messages_are_not_sampled() -> None:
    """私聊与空消息不算「这个群怎么说话」。"""
    learner = _learner(_cfg(), StubDistiller())
    learner.observe(make_ctx("博士在吗", channel="direct", channel_id=""))
    learner.observe(make_ctx(""))
    learner.observe(make_ctx("/style"))
    assert learner.messages_seen(GROUP) == 0


# ---------------------------------------------------------------------------
# 归纳的容错
# ---------------------------------------------------------------------------


async def test_unparsable_response_keeps_profile() -> None:
    """模型回了一段人话而不是 JSON：保留旧档案，不能把学到的衰减掉。"""
    llm = StubDistiller([_traits(fillers=["草"]), _traits(fillers=["草"])])
    learner = _learner(_cfg(), llm)
    await _rounds(learner, 2)
    before = learner.block(GROUP)
    assert before is not None and "草" in before

    llm.push("这群人说话很随意，经常用语气词。")
    await _feed(learner, 4)
    await learner.drain()

    after = learner.block(GROUP)
    assert after is not None and "草" in after


async def test_llm_failure_keeps_profile_and_does_not_retry_per_message() -> None:
    """归纳失败保留旧档案，且不会「每来一条消息就重试一次」。"""
    llm = StubDistiller([_traits(fillers=["草"]), _traits(fillers=["草"])])
    learner = _learner(_cfg(), llm)
    await _rounds(learner, 2)
    calls_before = llm.call_count

    llm.push(RuntimeError("upstream 500"))
    await _feed(learner, 4)  # 恰好够触发下一轮归纳（失败）
    await learner.drain()
    assert llm.call_count == calls_before + 1, "一次失败只该花一次调用"

    await _feed(learner, 3)  # 还没攒够下一轮，不该因为上次失败而逐条重试
    await learner.drain()
    assert llm.call_count == calls_before + 1
    assert learner.failure_count == 1
    block = learner.block(GROUP)
    assert block is not None and "草" in block


async def test_distill_is_single_flight(work_dir: Path) -> None:
    """同群同时只允许一个归纳在飞：慢上游不会因为刷屏被等量放大。"""
    gate = asyncio.Event()

    class _Slow(StubDistiller):
        async def complete(self, messages, tools, *, timeout_s, effort=None):  # type: ignore[no-untyped-def]
            self.calls.append({"messages": list(messages)})
            await gate.wait()
            return LLMResponse(text=_traits(fillers=["草"]), tool_calls=[])

    llm = _Slow()
    learner = _learner(_cfg(), llm, work_dir)
    await _feed(learner, 4)
    await asyncio.sleep(0)  # 让刚创建的任务真正跑起来
    assert llm.call_count == 1

    await _feed(learner, 8)  # 期间 pending 早已够，但同类任务在飞
    assert llm.call_count == 1, "在飞期间不该起第二个归纳"

    gate.set()
    await learner.drain()


async def test_distill_call_uses_low_effort() -> None:
    """归纳是抽取而不是创作：只给最低思考档（否则 40s 预算会被思考吃掉）。"""
    llm = StubDistiller([_traits(fillers=["草"])])
    learner = _learner(_cfg(), llm)
    await _feed(learner, 4)
    await learner.drain()

    effort = llm.calls[0]["effort"]
    assert getattr(effort, "reasoning_effort", None) == "low"
    assert getattr(effort, "thinking", None) is None, "不要再用厂商私有的 thinking 字段"
    assert llm.calls[0]["tools"] == [], "归纳不该带工具"


async def test_distill_prompt_demands_repeated_fillers() -> None:
    """口头语必须是语料里**反复出现**的：偶发一次感叹被学成口癖，会逐句复现。"""
    llm = StubDistiller([_traits(fillers=["草"])])
    learner = _learner(_cfg(), llm)
    await _feed(learner, 4)
    await learner.drain()

    system = llm.calls[0]["messages"][0].content
    assert "反复出现" in system
    assert "同义的只留一个" in system


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


async def test_profile_persists_across_restart(work_dir: Path) -> None:
    """归纳结果落盘；新进程（新实例）拿到同一个群应能直接接着用。"""
    llm = StubDistiller([_traits(fillers=["草"]), _traits(fillers=["草"])])
    first = _learner(_cfg(), llm, work_dir)
    await _rounds(first, 2)
    await first.aclose()

    assert list(work_dir.glob("*.json")), "档案必须落盘（否则重启就白学了）"

    second = _learner(_cfg(), StubDistiller(), work_dir)
    second.observe(make_ctx("在吗"))
    block = second.block(GROUP)
    assert block is not None and "草" in block
    assert second.messages_seen(GROUP) == 9


async def test_reset_forgets_memory_and_disk(work_dir: Path) -> None:
    """``/style reset`` 必须把内存与磁盘一起清掉，否则重启又学回来。"""
    llm = StubDistiller([_traits(fillers=["草"]), _traits(fillers=["草"])])
    learner = _learner(_cfg(), llm, work_dir)
    await _rounds(learner, 2)
    assert list(work_dir.glob("*.json"))

    assert learner.reset(GROUP) is True
    assert learner.block(GROUP) is None
    assert not list(work_dir.glob("*.json"))
    assert learner.messages_seen(GROUP) == 0


async def test_broken_profile_file_degrades_to_empty(work_dir: Path) -> None:
    """档案被手工改坏时退化成空档案，不能让启动/回复挂掉。"""
    cfg = _cfg()
    store = StyleStore(work_dir)
    path = store.path(GROUP)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert store.load(GROUP, cfg.blocked_words) is None

    path.write_text(
        json.dumps({"messages_seen": "x", "traits": {"fillers": {"傻逼": 9, "草": "1.8"}}}),
        encoding="utf-8",
    )
    profile = store.load(GROUP, cfg.blocked_words)
    assert profile is not None
    assert profile.messages_seen == 0, "坏值当归零，不是崩溃"
    assert profile.traits.get("fillers") == {"草": 1.8}, "读取时也要过一遍安全闸"


# ---------------------------------------------------------------------------
# 渲染与位置
# ---------------------------------------------------------------------------


async def test_block_respects_char_budget() -> None:
    """注入块受 block_max_chars 约束，且截断时优先丢特征、保留边界。"""
    profile_cfg = _cfg(block_max_chars=200)
    llm = StubDistiller(
        [
            _traits(calls=["佬", "兄弟", "老师"], fillers=["草", "绷不住了", "有点东西"], tone=["爱用反问"]),
            _traits(calls=["佬", "兄弟", "老师"], fillers=["草", "绷不住了", "有点东西"], tone=["爱用反问"]),
        ]
    )
    learner = _learner(profile_cfg, llm)
    await _rounds(learner, 2)

    block = learner.block(GROUP)
    assert block is not None
    assert len(block) <= 200
    assert "禁止模仿" in block, "边界说明比任何一条特征都重要"


def test_level_for_three_stages() -> None:
    """曝光量分三档：观察期 / 只看表层 / 全量。"""
    cfg = _cfg(min_messages=100, full_after_messages=400)
    assert level_for(0, cfg) == 0
    assert level_for(99, cfg) == 0
    assert level_for(100, cfg) == 1
    assert level_for(399, cfg) == 1
    assert level_for(400, cfg) == 2


def test_blend_surface_smooths_sudden_shift() -> None:
    """表层统计走 EMA：一次「群里突然都开始发长文」不会让风格瞬间跳档。"""
    blended = blend_surface({"avg_chars": 10.0}, {"avg_chars": 50.0}, alpha=0.35)
    assert blended["avg_chars"] == pytest.approx(24.0)


def test_render_block_empty_when_no_surface() -> None:
    """档案里什么都没有时渲染空串（不注入一个只有标题的块）。"""
    from stellar.conversation.style import StyleProfile

    assert render_block(StyleProfile(group_id="g"), 2, _cfg()) == ""


def test_style_block_sits_before_fact_constraints() -> None:
    """位置即优先级：风格块必须在事实约束**之前**，否则「群里都这么说」会盖过「不许编」。"""
    prompt = build_system_prompt(BehaviorConfig(), style="# 群风格\n1. 说话极短", kb_ok=True)
    assert prompt.index("群风格") < prompt.index("事实约束")


def test_prompt_without_style_is_unchanged() -> None:
    """没有风格时不改变原有拼装结果（其余用例的人设断言不应被波及）。"""
    plain = build_system_prompt(BehaviorConfig(), kb_ok=True)
    blank = build_system_prompt(BehaviorConfig(), kb_ok=True, style="   ")
    assert plain == blank
    assert "群风格" not in plain


# ---------------------------------------------------------------------------
# 编排层：命令与注入范围
# ---------------------------------------------------------------------------


class _NeverRun:
    """一旦被调用就失败的假 Agent（命令路径不该进 Agent）。"""

    async def run(self, **kwargs: Any) -> Any:
        raise AssertionError("内置命令不该进 Agent")


class _RecordingAgent:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kwargs: Any) -> Any:
        from stellar.agent.agent import AgentResult

        self.calls.append(kwargs)
        return AgentResult(text="好的", rounds=1)


@pytest.fixture
async def learnt(work_dir: Path) -> StyleLearner:
    """一个已经学满、可以注入的 learner（档位 2）。"""
    llm = StubDistiller([_traits(fillers=["草"]), _traits(fillers=["草"])])
    learner = _learner(_cfg(), llm, work_dir)
    await _rounds(learner, 2)
    return learner


async def test_style_command_never_calls_llm(
    make_pipeline: Any,
    channel: ListReplyChannel,
    learnt: StyleLearner,
) -> None:
    """``/style`` 只是读一段本地摘要，不该花一次 LLM 调用。"""
    pipeline = make_pipeline(_NeverRun(), style=learnt)
    await pipeline.handle(make_ctx("/style"))

    joined = channel.joined
    assert "记了 8 条消息" in joined
    assert "/style reset" in joined


async def test_style_reset_command_clears_profile(
    make_pipeline: Any,
    channel: ListReplyChannel,
    learnt: StyleLearner,
) -> None:
    """``/style reset`` 回一句明确的话，并真的把档案清空。"""
    pipeline = make_pipeline(_NeverRun(), style=learnt)
    await pipeline.handle(make_ctx("/style reset"))

    assert channel.joined.strip()
    assert learnt.block(GROUP) is None


async def test_style_command_in_direct_chat_explains_scope(
    make_pipeline: Any,
    channel: ListReplyChannel,
    learnt: StyleLearner,
) -> None:
    """私聊里问 ``/style``：说明「只在群里学」，而不是回一段群里的档案。"""
    pipeline = make_pipeline(_NeverRun(), style=learnt)
    await pipeline.handle(make_ctx("/style", channel="direct", channel_id=""))

    assert "只在群里" in channel.joined


async def test_group_message_carries_style_block(make_pipeline: Any, learnt: StyleLearner) -> None:
    """群聊回复带上风格块。"""
    agent = _RecordingAgent()
    pipeline = make_pipeline(agent, style=learnt)
    await pipeline.handle(make_ctx("银灰精二要什么材料"))

    assert agent.calls[0]["style"], "群聊应该注入风格块"
    assert "草" in agent.calls[0]["style"]


async def test_direct_message_carries_no_style(make_pipeline: Any, learnt: StyleLearner) -> None:
    """私聊不注入群风格：那是「这个群」的属性，不是博士的。"""
    agent = _RecordingAgent()
    pipeline = make_pipeline(agent, style=learnt)
    ctx = make_ctx("在吗", channel="direct", channel_id="")
    await pipeline.handle(ctx)

    assert agent.calls[0]["style"] is None


async def test_pipeline_works_without_style_learner(make_pipeline: Any) -> None:
    """没配风格（style=None）时主链路一切照旧。"""
    agent = _RecordingAgent()
    pipeline = make_pipeline(agent)
    await pipeline.handle(make_ctx("在吗"))

    assert agent.calls[0]["style"] is None


# ---------------------------------------------------------------------------
# 控制台快照：群风格页读的就是这份数据
# ---------------------------------------------------------------------------


async def test_snapshot_reports_level_progress_and_pending() -> None:
    """观察期也要给出「还差多少条」，页面上才说得清它在等什么。"""
    learner = _learner(_cfg(), llm=None)
    await _feed(learner, 3)

    snap = learner.snapshot()
    assert snap["enabled"] is True
    assert snap["stats"]["groups"] == 1
    group = snap["groups"][0]
    assert group["group_id"] == GROUP
    assert group["messages_seen"] == 3
    assert group["level"] == 0
    assert group["level_text"] == "观察期"
    assert group["next_level_at"] == _cfg().min_messages - 3
    assert group["pending"] == 3
    assert group["block"] == "", "观察期不该有注入块"


async def test_snapshot_exposes_traits_and_current_block() -> None:
    """档位、特征权重与「这次会注入什么」必须在同一份快照里，否则页面只能猜。"""
    # 两轮同样输出：权重 1.0 + 1.0×0.8 = 1.8 才过 min_support（连续两轮才进得来）
    llm = StubDistiller([_traits(fillers=["佬", "草"]), _traits(fillers=["佬", "草"])])
    learner = _learner(_cfg(), llm)
    await _rounds(learner, 2)

    snap = learner.snapshot()
    group = snap["groups"][0]
    assert group["level"] == 2
    assert snap["stats"]["injectable"] == 1
    assert group["traits"]["fillers"][0]["value"] in {"佬", "草"}
    assert group["traits"]["fillers"][0]["weight"] >= _cfg().min_support
    assert "佬" in group["block"] or "草" in group["block"]
    assert group["distilled"] >= 1


def test_snapshot_of_empty_learner_is_usable() -> None:
    """一个群都没有时，页面要能显示「还没有档案」而不是报错。"""
    snap = _learner(_cfg(), None).snapshot()
    assert snap["groups"] == []
    assert snap["stats"]["groups"] == 0
    assert snap["config"]["min_messages"] == _cfg().min_messages


async def test_snapshot_lists_archived_groups_after_restart(work_dir: Path) -> None:
    """重启后内存是空的，但档案还在磁盘上：页面不能因此看起来像丢了数据。"""
    directory = work_dir / "style"
    first = StyleLearner(_cfg(), llm=None, store=StyleStore(directory), clock=FakeClock())
    await _feed(first, 1)
    await first.aclose()

    restarted = StyleLearner(_cfg(), llm=None, store=StyleStore(directory), clock=FakeClock())
    snap = restarted.snapshot()
    assert [group["group_id"] for group in snap["groups"]] == [GROUP]
    assert snap["groups"][0]["messages_seen"] == 1


# ---------------------------------------------------------------------------
# #6 接话信号（why_question）随风格归纳单次评估、阈值、限幅与滑动衰减
# ---------------------------------------------------------------------------


def test_parse_distill_result_handles_traits_and_signal_verdicts() -> None:
    raw = json.dumps(
        {
            "fillers": ["草"],
            "signal_labels": [
                {"id": 1, "signal": "why_question", "label": "direct_help"},
                {"id": 2, "signal": "why_question", "label": "rhetorical"},
            ],
        },
        ensure_ascii=False,
    )
    traits, verdicts = parse_distill_result(raw, [])
    assert traits is not None and traits["fillers"] == ["草"]
    assert verdicts == [(1, "why_question", "direct_help"), (2, "why_question", "rhetorical")]

    # 畸形 JSON 降级为 None，不抛异常
    bad_traits, bad_verdicts = parse_distill_result("{broken", [])
    assert bad_traits is None and bad_verdicts == []


def test_compute_signal_bonus_min_samples_and_bounds() -> None:
    spec = JOIN_SIGNAL_SPECS["why_question"]
    assert compute_signal_bonus(spec, 5.0, 5.0, min_samples=12) == spec.default_bonus
    high = compute_signal_bonus(spec, 20.0, 20.0, min_samples=12)
    low = compute_signal_bonus(spec, 20.0, 0.0, min_samples=12)
    assert spec.min_bonus <= low < spec.default_bonus < high <= spec.max_bonus


async def test_learner_piggybacks_signal_eval_and_persists_no_raw_text(work_dir: Path) -> None:
    """搭便车同一次 LLM 调用学习 why_question 分值，档案里只落统计不落原始聊天文本。"""
    payload = json.dumps(
        {
            "fillers": ["草"],
            "signal_labels": [
                {"id": i, "signal": "why_question", "label": "rhetorical"}
                for i in range(1, 13)
            ],
        },
        ensure_ascii=False,
    )
    llm = StubDistiller([payload, payload])
    cfg = _cfg(
        min_messages=4,
        distill_every=4,
        join_score_enabled=True,
        join_score_min_samples=3,
        join_score_max_samples_per_distill=4,
    )
    directory = work_dir / "style-sig"
    learner = StyleLearner(cfg, llm=llm, store=StyleStore(directory), clock=FakeClock())

    for round_idx in range(2):
        for msg_idx in range(4):
            learner.observe(
                make_ctx(
                    f"为什么今天卡池这么歪_secret_text_{round_idx}_{msg_idx}",
                    user_id=f"u{msg_idx}",
                )
            )
        await learner.drain()

    assert llm.call_count == 2  # 没有额外 LLM 调用
    scores = learner.join_scores_for(GROUP)
    assert "why_question" in scores
    assert scores["why_question"] < JOIN_SIGNAL_SPECS["why_question"].default_bonus

    snap = learner.snapshot()
    sig_info = snap["groups"][0]["join_scores"]["why_question"]
    assert sig_info["sample_count"] <= 48  # 滑动衰减窗口上限

    # 原始群聊文本绝不能落盘到风格档案 JSON
    dumped = next(directory.glob("*.json")).read_text(encoding="utf-8")
    assert "_secret_text_" not in dumped


def test_messages_seen_caches_misses_and_disk_loads(work_dir: Path, monkeypatch: Any) -> None:
    """messages_seen 缓存磁盘探测与零档案结果，并在 observe / reset 后刷新。"""
    directory = work_dir / "style-seen-cache"
    store = StyleStore(directory)
    learner = StyleLearner(_cfg(), llm=None, store=store, clock=FakeClock())
    load_calls = 0
    original_load = store.load

    def tracked_load(group_id: str, blocked: Any):
        nonlocal load_calls
        load_calls += 1
        return original_load(group_id, blocked)

    monkeypatch.setattr(store, "load", tracked_load)

    assert learner.messages_seen("g-miss") == 0
    assert learner.messages_seen("g-miss") == 0
    assert load_calls == 1

    learner.observe(make_ctx("打个招呼", channel_id="g-miss"))
    assert learner.messages_seen("g-miss") == 1
    assert load_calls == 2  # observe -> _profile 加载时探过一次盘
    learner.reset("g-miss")
    assert learner.messages_seen("g-miss") == 0
    assert learner.messages_seen("g-miss") == 0
    assert load_calls == 3  # reset 后仅第一次 miss 读盘，第二次走缓存


# ---------------------------------------------------------------------------
# 控制台手改：删一条特征 / 手写注入块
# ---------------------------------------------------------------------------


async def test_drop_trait_removes_one_value_and_persists(work_dir: Path) -> None:
    """删掉的那条权重从内存与磁盘一起消失，同一个桶里其它特征不动。"""
    llm = StubDistiller([_traits(fillers=["绷不住了", "草"])])
    learner = _learner(_cfg(), llm, work_dir)
    await _rounds(learner, 2)

    before = {item["value"] for item in learner.snapshot()["groups"][0]["traits"]["fillers"]}
    assert {"绷不住了", "草"} <= before

    assert learner.drop_trait(GROUP, "fillers", "绷不住了") is True

    after = {item["value"] for item in learner.snapshot()["groups"][0]["traits"]["fillers"]}
    assert "绷不住了" not in after
    assert "草" in after, "删一条不能顺手清掉同桶的其它特征"

    loaded = StyleStore(work_dir).load(GROUP, [])
    assert loaded is not None
    assert "绷不住了" not in loaded.traits.get("fillers", {}), "手改必须落盘，重启后不能复活"


def test_drop_trait_without_profile_or_known_value_is_false() -> None:
    """没有档案、桶名不认识、值不存在时都老实返回 False，让控制台说「没删掉」。"""
    learner = _learner(_cfg())
    assert learner.drop_trait(GROUP, "fillers", "佬") is False
    assert learner.drop_trait(GROUP, "bogus", "佬") is False
    assert learner.drop_trait(GROUP, "", "佬") is False


async def test_drop_trait_unknown_value_keeps_profile() -> None:
    """要删的值不在表里：不动档案，也不报错。"""
    learner = _learner(_cfg(), StubDistiller([_traits(fillers=["草"])]))
    await _rounds(learner, 2)
    assert learner.drop_trait(GROUP, "fillers", "没学过") is False
    assert learner.snapshot()["groups"][0]["traits"]["fillers"][0]["value"] == "草"


async def test_manual_block_replaces_render_and_keeps_boundary() -> None:
    """手写块整段替代自动渲染：自动块里的特征不再出现，边界说明必须补回来。"""
    llm = StubDistiller([_traits(fillers=["绷不住了"]), _traits(fillers=["绷不住了"])])
    learner = _learner(_cfg(), llm)
    await _rounds(learner, 2)
    assert "绷不住了" in (learner.block(GROUP) or "")

    assert learner.set_block(GROUP, "这个群说话像打电报，一句一顿。") is True

    block = learner.block(GROUP) or ""
    assert block.startswith("这个群说话像打电报")
    assert "绷不住了" not in block, "手写块接管后自动渲染不再参与"
    assert "禁止模仿" in block, "手写块也要带边界，否则等于给了照说的授权"
    assert learner.snapshot()["groups"][0]["block_manual"] is True


async def test_manual_block_ignores_observation_period() -> None:
    """观察期本来是「先听懂再说话」，但手写块是用户显式要的，档位不再拦它。"""
    learner = _learner(_cfg(min_messages=10), StubDistiller([_traits(fillers=["佬"])]))
    await _feed(learner, 4)
    await learner.drain()
    assert learner.block(GROUP) is None

    assert learner.set_block(GROUP, "少说话，一句说完。") is True
    assert "少说话" in (learner.block(GROUP) or "")


async def test_manual_block_cleared_by_empty_text(work_dir: Path) -> None:
    """存空串等于交还给自动归纳，磁盘上也不再留手写块。"""
    learner = _learner(_cfg(), StubDistiller([_traits(fillers=["草"])]), work_dir)
    await _rounds(learner, 2)
    assert learner.set_block(GROUP, "短句。") is True

    assert learner.set_block(GROUP, "   ") is True
    loaded = StyleStore(work_dir).load(GROUP, [])
    assert loaded is not None
    assert loaded.block_override == ""
    assert "禁止模仿" in (learner.block(GROUP) or ""), "交还后仍是自动块"


def test_manual_block_is_clipped_but_boundary_survives() -> None:
    """手写块同样受字数预算约束，但截断不能把边界说明一起截掉。"""
    from stellar.conversation.style import StyleProfile

    profile = StyleProfile(group_id="g", messages_seen=100, block_override="啰" * 400)
    out = render_block(profile, 2, _cfg(block_max_chars=200))
    assert len(out) <= 200
    assert "禁止模仿" in out
    assert out.count("啰") < 400
