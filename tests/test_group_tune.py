"""本群发言倾向内置工具（stellar_group）与提示词/记忆隔离守门用例。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from stellar.agent.prompt import build_system_prompt
from stellar.config import AmbientConfig, BehaviorConfig, GroupConfigStore
from stellar.core.contracts import (
    GROUP_TUNE_TOOL_SERVER,
    tool_call_scope,
)
from stellar.integrations.group_tune import (
    GET_PROFILE_TOOL,
    SET_PROFILE_TOOL,
    GroupTuningToolSession,
    ambient_to_levels,
    levels_to_ambient_patch,
)


class _Clock:
    def __init__(self, now: float = 10_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _store(tmp_path: Path, **ambient_overrides: Any) -> GroupConfigStore:
    cfg = BehaviorConfig(ambient=AmbientConfig(**ambient_overrides))
    return GroupConfigStore(tmp_path / "group-config", cfg)


def test_levels_mapping_is_monotonic_and_safe() -> None:
    low = levels_to_ambient_patch({"proactive_level": 0.0, "question_sensitivity": 0.0, "followup_level": 0.0})
    mid = levels_to_ambient_patch({"proactive_level": 0.5, "question_sensitivity": 0.5, "followup_level": 0.5})
    high = levels_to_ambient_patch({"proactive_level": 1.0, "question_sensitivity": 1.0, "followup_level": 1.0})

    assert low["cooldown_s"] > mid["cooldown_s"] > high["cooldown_s"]
    assert low["quota_per_hour"] < mid["quota_per_hour"] < high["quota_per_hour"]
    assert low["join_confidence"] > mid["join_confidence"] > high["join_confidence"]
    assert low["question_bonus_scale"] < mid["question_bonus_scale"] < high["question_bonus_scale"]
    assert low["max_reply_chain"] < mid["max_reply_chain"] < high["max_reply_chain"]

    for patch in (low, mid, high):
        assert patch["addressed_confidence"] < patch["join_confidence"]
        ambient = AmbientConfig.model_validate(patch)
        restored = ambient_to_levels(ambient)
        assert all(0.0 <= v <= 1.0 for v in restored.values())


async def test_group_tune_hidden_outside_group_or_when_disabled(tmp_path: Path) -> None:
    store = _store(tmp_path, self_tune_enabled=False)
    session = GroupTuningToolSession(store, clock=_Clock())

    with tool_call_scope("private", "u1", user_id="u1", is_admin=True):
        assert await session.list_tools() == []
        res = await session.call(GET_PROFILE_TOOL, {}, timeout_s=5.0)
        assert res.is_error is True

    with tool_call_scope("group", "g1", user_id="u1", is_admin=True):
        assert await session.list_tools() == []
        res = await session.call(SET_PROFILE_TOOL, {"proactive_level": 0.2, "reason": "太吵"}, timeout_s=5.0)
        assert res.is_error is True


async def test_group_tune_schema_never_accepts_group_id(tmp_path: Path) -> None:
    store = _store(tmp_path, self_tune_enabled=True)
    session = GroupTuningToolSession(store, clock=_Clock())

    with tool_call_scope("group", "g1", user_id="admin1", is_admin=True):
        tools = await session.list_tools()
        assert [tool.name for tool in tools] == [GET_PROFILE_TOOL, SET_PROFILE_TOOL]
        assert tools[0].server == GROUP_TUNE_TOOL_SERVER
        set_tool = tools[1]
        assert "group" not in set_tool.input_schema["properties"]
        assert "group_id" not in set_tool.input_schema["properties"]

        bad = await session.call(
            SET_PROFILE_TOOL,
            {"group_id": "g2", "proactive_level": 0.2, "reason": "跨群"},
            timeout_s=5.0,
        )
        assert bad.is_error is True
        assert store.override_sections("g2") == {}


async def test_group_tune_step_clamp_and_cooldown_for_admin(tmp_path: Path) -> None:
    clock = _Clock(10_000.0)
    store = _store(
        tmp_path,
        self_tune_enabled=True,
        self_tune_max_step=0.25,
        self_tune_cooldown_s=1800.0,
    )
    session = GroupTuningToolSession(store, clock=clock)

    with tool_call_scope("group", "g1", user_id="admin1", is_admin=True):
        res = await session.call(
            SET_PROFILE_TOOL,
            {"proactive_level": 0.0, "reason": "群友嫌话多"},
            timeout_s=5.0,
        )
        assert res.is_error is False
        data = json.loads(res.text)
        # 默认 AmbientConfig 初始 proactive_level 约为 0.61，单步上限 0.25 -> 下调到 0.36
        assert data["after"]["proactive_level"] == pytest.approx(data["before"]["proactive_level"] - 0.25, abs=0.02)
        first_level = data["after"]["proactive_level"]

        # 冷却期内拒绝再次调节
        blocked = await session.call(
            SET_PROFILE_TOOL,
            {"proactive_level": 0.0, "reason": "继续下调"},
            timeout_s=5.0,
        )
        assert blocked.is_error is True

        # 冷却期满后允许第二步
        clock.now += 1805.0
        res2 = await session.call(
            SET_PROFILE_TOOL,
            {"proactive_level": 0.0, "reason": "继续下调"},
            timeout_s=5.0,
        )
        assert res2.is_error is False
        data2 = json.loads(res2.text)
        assert data2["after"]["proactive_level"] == pytest.approx(first_level - 0.25, abs=0.02)


async def test_group_tune_non_admin_requires_consensus(tmp_path: Path) -> None:
    clock = _Clock(10_000.0)
    store = _store(
        tmp_path,
        self_tune_enabled=True,
        self_tune_min_reporters=2,
        self_tune_cooldown_s=1800.0,
    )
    session = GroupTuningToolSession(store, clock=clock)

    with tool_call_scope("group", "g1", user_id="u1", is_admin=False):
        r1 = await session.call(SET_PROFILE_TOOL, {"proactive_level": 0.3, "reason": "太吵了"}, timeout_s=5.0)
        assert r1.is_error is False
        assert "1/2" in r1.text
        assert store.override("g1") == {}

        # 同一位成员重复抱怨不计数
        r1_dup = await session.call(SET_PROFILE_TOOL, {"proactive_level": 0.3, "reason": "还是吵"}, timeout_s=5.0)
        assert "1/2" in r1_dup.text
        assert store.override("g1") == {}

    with tool_call_scope("group", "g1", user_id="u2", is_admin=False):
        r2 = await session.call(SET_PROFILE_TOOL, {"proactive_level": 0.3, "reason": "我也觉得"}, timeout_s=5.0)
        assert r2.is_error is False
        result2 = json.loads(r2.text)
        assert result2["status"] == "updated"
        assert store.self_tune_state("g1")["profile"]["proactive_level"] == pytest.approx(
            max(0.3, result2["before"]["proactive_level"] - 0.25), abs=0.02
        )


async def test_group_tune_reset_preserves_manual_overrides(tmp_path: Path) -> None:
    clock = _Clock(10_000.0)
    store = _store(tmp_path, self_tune_enabled=True, self_tune_cooldown_s=1800.0)
    # 管理员预先手工设置了 observe_follow_style 与 names
    store.patch_group("g1", set_sections={"ambient": {"observe_follow_style": True, "names": ["兔兔"]}})
    session = GroupTuningToolSession(store, clock=clock)

    with tool_call_scope("group", "g1", user_id="admin1", is_admin=True):
        await session.call(SET_PROFILE_TOOL, {"proactive_level": 0.25, "reason": "降低插话"}, timeout_s=5.0)
        assert "cooldown_s" in store.override("g1")

        # 管理员在冷却期内也能 reset
        reset_res = await session.call(SET_PROFILE_TOOL, {"reset": True, "reason": "恢复"}, timeout_s=5.0)
        assert reset_res.is_error is False
        assert store.override("g1") == {"observe_follow_style": True, "names": ["兔兔"]}
        assert store.self_tune_state("g1") == {}


def test_prompt_injects_group_tune_block_only_when_enabled() -> None:
    cfg = BehaviorConfig()
    enabled_prompt = build_system_prompt(cfg, kb_ok=False, group_tune_ok=True)
    disabled_prompt = build_system_prompt(cfg, kb_ok=False, group_tune_ok=False)
    assert GET_PROFILE_TOOL in enabled_prompt
    assert SET_PROFILE_TOOL in enabled_prompt
    assert GET_PROFILE_TOOL not in disabled_prompt
