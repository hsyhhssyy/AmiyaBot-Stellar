"""群名称解析：成功缓存、失败缓存、11253 熔断，以及控制台线程的同步入口。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from stellar.integrations.qq.channel import AmiyaBotReplyChannel
from stellar.integrations.qq.groupinfo import GroupInfoCache, GroupNameDirectory
from stellar.webui.server import _State


class _FakeAPI:
    """按群返回预置响应；``responses`` 里的异常会被 ``get_group_info`` 抛出。"""

    def __init__(self, responses: dict[str, Any] | Any) -> None:
        self._responses = responses if isinstance(responses, dict) else {"*": responses}
        self.calls: list[str] = []

    async def get_group_info(self, group_id: str) -> Any:
        self.calls.append(group_id)
        value = self._responses.get(group_id, self._responses.get("*"))
        if isinstance(value, Exception):
            raise value
        return value


@pytest.mark.asyncio
async def test_group_name_is_cached() -> None:
    cache = GroupInfoCache()
    api = _FakeAPI({"*": {"group_name": "读书分享会"}})
    cache.bind(api)

    assert await cache.get("g1") == "读书分享会"
    assert await cache.get("g1") == "读书分享会"
    assert api.calls == ["g1"], "第二次应命中缓存"
    assert cache.cached("g1") == "读书分享会"


@pytest.mark.asyncio
async def test_permission_error_trips_the_breaker() -> None:
    """11253 是所有群共用的失败：第二次请求不能再打接口。"""
    cache = GroupInfoCache()
    api = _FakeAPI({"*": {"code": 11253, "message": "应用无接口访问权限"}})
    cache.bind(api)

    assert await cache.get("g1") == ""
    assert "11253" in cache.error

    assert await cache.get("g2") == ""
    assert api.calls == ["g1"], "熔断期内不应再请求"


@pytest.mark.asyncio
async def test_failure_is_cached() -> None:
    cache = GroupInfoCache()
    api = _FakeAPI(TimeoutError("slow"))
    cache.bind(api)

    assert await cache.get("g1") == ""
    assert await cache.get("g1") == ""
    assert api.calls == ["g1"], "失败也要缓存，避免翻一次页等一次超时"


@pytest.mark.asyncio
async def test_empty_name_is_treated_as_failure() -> None:
    cache = GroupInfoCache()
    cache.bind(_FakeAPI({"*": {"group_openid": "g1"}}))

    assert await cache.get("g1") == ""
    assert cache.error == ""


@pytest.mark.asyncio
async def test_unbound_api_degrades_quietly() -> None:
    cache = GroupInfoCache()

    assert await cache.get("g1") == ""
    assert "尚未就绪" in cache.error


@pytest.mark.asyncio
async def test_resolve_many_dedupes() -> None:
    cache = GroupInfoCache()
    api = _FakeAPI({"g1": {"group_name": "群一"}, "g2": {"group_name": "群二"}})
    cache.bind(api)

    names = await cache.resolve_many(["g1", "g1", "g2", "", "g1"])

    assert names == {"g1": "群一", "g2": "群二"}
    assert api.calls == ["g1", "g2"]


@pytest.mark.asyncio
async def test_directory_resolves_from_console_thread() -> None:
    """控制台是同步线程：必须能投递回事件循环并拿到结果。"""
    cache = GroupInfoCache()
    cache.bind(_FakeAPI({"g1": {"group_name": "群一"}}))
    directory = GroupNameDirectory(cache, asyncio.get_running_loop())

    names, error = await asyncio.to_thread(directory.resolve, ["g1"])
    assert names == {"g1": "群一"}
    assert error == ""


@pytest.mark.asyncio
async def test_directory_without_loop_reports_reason() -> None:
    directory = GroupNameDirectory(GroupInfoCache(), None)

    names, error = await asyncio.to_thread(directory.resolve, ["g1"])
    assert names == {}
    assert "未就绪" in error


@pytest.mark.asyncio
async def test_channel_binds_api_for_group_directory() -> None:
    """装配根只调一次 ``bind_api``：群状态与群名必须同时拿到 api。"""
    channel = AmiyaBotReplyChannel()
    channel.bind_api(_FakeAPI({"*": {"group_name": "读书分享会"}}))

    names, error = await asyncio.to_thread(
        channel.group_directory(asyncio.get_running_loop()).resolve, ["g1"]
    )

    assert names == {"g1": "读书分享会"}
    assert error == ""


class _StubDirectory:
    def __init__(self, names: dict[str, str], error: str = "") -> None:
        self.names = names
        self.error = error
        self.seen: list[str] = []

    def resolve(self, group_ids: list[str]) -> tuple[dict[str, str], str]:
        self.seen = list(group_ids)
        return self.names, self.error


def test_state_group_names_uses_injected_directory(tmp_path: Path) -> None:
    state = _State(config_path=tmp_path / "config.yaml", settings=None, started_at=0.0)
    directory = _StubDirectory({"g1": "群一"})
    state.group_directory = directory

    body = state.group_names(["g1", "g2"])

    assert body == {"ok": True, "names": {"g1": "群一"}, "error": ""}
    assert directory.seen == ["g1", "g2"]


def test_state_group_names_without_directory_returns_reason(tmp_path: Path) -> None:
    state = _State(config_path=tmp_path / "config.yaml", settings=None, started_at=0.0)

    body = state.group_names(["g1"])

    assert body["ok"] is True
    assert body["names"] == {}
    assert "未连上机器人" in body["error"]


class _DetailAPI:
    """群信息与机器人群内状态两组响应；任何一侧可以单独抛错。"""

    def __init__(self, info: Any, state: Any) -> None:
        self._info = info
        self._state = state
        self.info_calls = 0
        self.state_calls = 0

    async def get_group_info(self, group_id: str) -> Any:
        self.info_calls += 1
        if isinstance(self._info, Exception):
            raise self._info
        return self._info

    async def get_group_bot_state(self, group_id: str) -> Any:
        self.state_calls += 1
        if isinstance(self._state, Exception):
            raise self._state
        return self._state


INFO = {
    "group_openid": "g1",
    "group_name": "读书分享会",
    "group_finger_memo": "每周共读一本好书",
    "group_class_text": "文化",
    "group_tags": ["阅读", "文学"],
    "group_member_num": 256,
}
BOT_STATE = {
    "member_openid": "bot-1",
    "joined_at": "2025-06-15T14:30:00+08:00",
    "allow_proactive_msg": False,
    "recv_msg_setting": "only_mention",
    "member_role": "member",
}


@pytest.mark.asyncio
async def test_detail_merges_both_endpoints() -> None:
    """两个接口各管一半：群名/人数与机器人入群状态都要拼进同一份档案。"""
    cache = GroupInfoCache()
    cache.bind(_DetailAPI(INFO, BOT_STATE))

    data, error = await cache.detail("g1")

    assert error == ""
    assert data["name"] == "读书分享会" and data["member_num"] == 256
    assert data["tags"] == ["阅读", "文学"]
    assert data["bot"]["recv_msg_setting"] == "only_mention"
    assert data["bot"]["allow_proactive_msg"] is False
    assert data["bot"]["joined_at"].startswith("2025-06-15")


@pytest.mark.asyncio
async def test_detail_keeps_info_when_bot_state_fails() -> None:
    """状态接口失败只丢那一块：群名拿不到才是整页没内容。"""
    cache = GroupInfoCache()
    cache.bind(_DetailAPI(INFO, TimeoutError("slow")))

    data, error = await cache.detail("g1")

    assert data["name"] == "读书分享会"
    assert data["bot"] == {}
    assert "TimeoutError" in error


@pytest.mark.asyncio
async def test_detail_is_cached() -> None:
    cache = GroupInfoCache()
    api = _DetailAPI(INFO, BOT_STATE)
    cache.bind(api)

    await cache.detail("g1")
    await cache.detail("g1")
    assert (api.info_calls, api.state_calls) == (1, 1)


@pytest.mark.asyncio
async def test_detail_without_bot_state_api() -> None:
    """老适配器没有 ``get_group_bot_state``：群信息照给，只提示少一块。"""
    cache = GroupInfoCache()
    cache.bind(_FakeAPI({"*": INFO}))

    data, error = await cache.detail("g1")

    assert data["name"] == "读书分享会"
    assert data["bot"] == {}
    assert "机器人状态接口" in error


class _StateAPI:
    """只实现 bot_state 的适配器：在群状态判定只看这一个接口。"""

    def __init__(self, state: Any) -> None:
        self._state = state
        self.calls = 0

    async def get_group_bot_state(self, group_id: str) -> Any:
        self.calls += 1
        if isinstance(self._state, Exception):
            raise self._state
        return self._state


@pytest.mark.asyncio
async def test_membership_true_when_bot_state_has_identity() -> None:
    cache = GroupInfoCache()
    cache.bind(_StateAPI(BOT_STATE))

    state, reason = await cache.membership("g1")

    assert state is True and reason == ""


@pytest.mark.asyncio
async def test_membership_false_when_platform_says_not_member() -> None:
    """「机器人非群成员」是官方发送接口的明确措辞：可以据此标「已退群」。"""
    cache = GroupInfoCache()
    cache.bind(_StateAPI({"code": 40034101, "message": "机器人非群成员"}))

    state, reason = await cache.membership("g1")

    assert state is False
    assert "40034101" in reason


@pytest.mark.asyncio
async def test_membership_unknown_on_permission_or_timeout() -> None:
    """没白名单（11253）与超时都判不出来，不能误报「已退群」。"""
    cache = GroupInfoCache()
    cache.bind(_StateAPI({"code": 11253, "message": "应用无接口访问权限"}))
    state, _reason = await cache.membership("g1")
    assert state is None

    other = GroupInfoCache()
    other.bind(_StateAPI(TimeoutError("slow")))
    state, _reason = await other.membership("g2")
    assert state is None


@pytest.mark.asyncio
async def test_membership_unknown_when_state_is_empty() -> None:
    cache = GroupInfoCache()
    cache.bind(_StateAPI({}))
    state, reason = await cache.membership("g1")
    assert state is None and "为空" in reason


@pytest.mark.asyncio
async def test_membership_is_cached_and_batchable() -> None:
    cache = GroupInfoCache()
    api = _StateAPI(BOT_STATE)
    cache.bind(api)

    assert await cache.membership_many(["g1", "g1", "g2"]) == {"g1": True, "g2": True}
    assert api.calls == 2, "同一个群重复问只打一次接口"

    api.calls = 0
    assert await cache.membership("g1") == (True, "")
    assert api.calls == 0, "缓存期内不再请求"


@pytest.mark.asyncio
async def test_membership_false_on_real_11293_signal() -> None:
    """线上实测：机器人被移出群后，群接口返回 11293「鉴权失败，机器人非群成员」。"""
    cache = GroupInfoCache()
    cache.bind(_StateAPI({"code": 11293, "message": "鉴权失败，机器人非群成员"}))

    state, reason = await cache.membership("g1")

    assert state is False
    assert reason.startswith("11293")


@pytest.mark.asyncio
async def test_detail_does_not_repeat_same_error() -> None:
    """退群时 info 与 bot_state 返回同一句 11293：详情只该显示一遍。"""
    cache = GroupInfoCache()
    api = _DetailAPI(
        {"code": 11293, "message": "鉴权失败，机器人非群成员"},
        {"code": 11293, "message": "鉴权失败，机器人非群成员"},
    )
    cache.bind(api)

    data, error = await cache.detail("g1")

    assert data["in_group"] is False
    assert error.count("11293") == 1
