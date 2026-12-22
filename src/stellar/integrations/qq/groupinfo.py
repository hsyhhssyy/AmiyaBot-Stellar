"""群信息解析：把 ``group_openid`` 换成用户认得出的群名、群档案与在群状态。

QQ 群消息只带 ``group_openid``，控制台里直接显示它，用户不知道是哪个群。
名称来源是 ``GET /v2/groups/{openid}/info``；群档案与「机器人在不在群」都靠
``GET /v2/groups/{openid}/bot_state``（入群时间、接收消息设置、能否主动推送）。
两个接口都需要白名单，普通机器人会返回 **11253 应用无接口访问权限**，所以这里必须做到：

- 名称缓存 6 小时：群名不常改，控制台每次翻页都请求会打满 30 QPM；
- 档案缓存 10 分钟：``recv_msg_setting`` 与主动推送开关随时可能被群主改；
- 在群状态缓存 10 分钟：列表每个群只问一次 bot_state，超过 24 个群的尾部不探测；
- 失败也缓存 5 分钟：一次网络抖动不该让下一次翻页再等一遍；
- 11253 全局熔断 30 分钟：所有群都会失败，逐个试只是把同一份错误重复 N 次；
- 只有平台明确说「非群成员」（实测 11293）才判「已退群」，超时与无权限一律「判不出来」；
- 任何失败都只返回空——群名是展示层信息，不能影响机器人回消息。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from stellar.core.logging import get_logger
from stellar.integrations.qq.payload import payload_dict

_log = get_logger(stage="qq")

# 群名 TTL：群名很少改，6 小时只影响「改了名多久后控制台才更新」
_NAME_TTL_S = 6 * 3600.0
# 单群失败 TTL：网络抖动、超时、5xx 都按这个冷却
_FAIL_TTL_S = 300.0
# 群档案 TTL：接收设置与主动推送开关会被群主随时改，10 分钟够新也不至于打满配额
_DETAIL_TTL_S = 600.0
# 在群状态 TTL：退群/重新入群不会很频繁，10 分钟足够；比档案短，重新拉回来能较快恢复
_MEMBERSHIP_TTL_S = 600.0
# 「机器人不在群」的错误码与文案：11293 是实测的群接口拒绝码（「鉴权失败，机器人非群成员」），
# 40034101 / 40054003 是官方发送接口的「非群成员」。其余失败一律当「状态未知」，不误报。
_LEFT_CODES = frozenset({"11293", "40034101", "40054003", "404"})
_LEFT_WORDS = ("非群成员", "不是群成员", "不在群", "not in group", "群不存在", "已解散", "group not found")
# 11253 全局限流：所有群都没权限，继续请求只是刷同一份错误
_PERMISSION_TTL_S = 1800.0
# 单次请求超时：控制台是同步等待，不能让它跟着网络一起卡住
_REQUEST_TIMEOUT_S = 2.5
# 并发上限：接口 30 QPM，一页最多几十个群，4 路足够且不会瞬时限流
_MAX_CONCURRENCY = 4


@dataclass(frozen=True)
class _Entry:
    """一个群的解析结果（成功或失败都缓存）。"""

    name: str
    error: str
    fetched_at: float


@dataclass(frozen=True)
class _Detail:
    """一次群档案读取的结果：两个接口各自的内容与错误，互不覆盖。"""

    data: dict[str, Any]
    error: str
    fetched_at: float


@dataclass(frozen=True)
class _Member:
    """机器人在群状态：``None`` 表示判不出来（无权限、超时），不能当「已退群」。"""

    in_group: bool | None
    reason: str
    fetched_at: float


class GroupInfoCache:
    """按群缓存群名；失败同样缓存，11253 时整段时间不再请求。"""

    def __init__(
        self,
        *,
        ttl_s: float = _NAME_TTL_S,
        fail_ttl_s: float = _FAIL_TTL_S,
        permission_ttl_s: float = _PERMISSION_TTL_S,
        detail_ttl_s: float = _DETAIL_TTL_S,
        membership_ttl_s: float = _MEMBERSHIP_TTL_S,
    ) -> None:
        self._ttl = max(1.0, float(ttl_s))
        self._fail_ttl = max(1.0, float(fail_ttl_s))
        self._permission_ttl = max(1.0, float(permission_ttl_s))
        self._detail_ttl = max(1.0, float(detail_ttl_s))
        self._member_ttl = max(1.0, float(membership_ttl_s))
        self._api: Any = None
        self._items: dict[str, _Entry] = {}
        # 成员昵称：控制台把 @ 的 openid 还原成名字；键是 (群, 成员)
        self._members_info: dict[tuple[str, str], _Entry] = {}
        self._details: dict[str, _Detail] = {}
        self._members: dict[str, _Member] = {}
        self._unavailable_until = 0.0
        self._unavailable_reason = ""
        # 成员接口是另一个白名单：它被拒不能连带把群名也关掉 30 分钟
        self._member_unavailable_until = 0.0
        self._member_unavailable_reason = ""
        self._semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)

    def bind(self, api: Any) -> None:
        """适配器就绪后绑定 API（与 ``GroupStateCache.bind`` 同一时机）。"""
        self._api = api

    @property
    def error(self) -> str:
        """当前是否有全局性失败（11253 / API 未绑定）。空串表示可用。"""
        return self._unavailable_reason if time.monotonic() < self._unavailable_until else ""

    @property
    def member_error(self) -> str:
        """成员接口自己的熔断状态（与群名分开，一个没权限不该拖垮另一个）。"""
        return (
            self._member_unavailable_reason
            if time.monotonic() < self._member_unavailable_until
            else ""
        )

    def cached(self, group_id: str) -> str | None:
        """只读缓存；未命中、已过期或上次失败都返回 ``None``。"""
        entry = self._items.get(group_id)
        if entry is None or entry.error:
            return None
        if time.monotonic() - entry.fetched_at >= self._ttl:
            return None
        return entry.name

    def reason(self, group_id: str) -> str:
        """最近一次失败的原因（只在失败缓存有效期内）；成功或没请求过返回空串。

        控制台拿它当 tooltip：同一个「群 + 短标识」，是没白名单、超时，还是群已注销，
        原因不同，处理方式也不同。
        """
        entry = self._items.get(group_id)
        if entry is None or not entry.error:
            return ""
        if time.monotonic() - entry.fetched_at >= self._fail_ttl:
            return ""
        return entry.error

    async def get(self, group_id: str) -> str:
        """取群名；任何失败都返回空串（调用方显示短标识兜底）。"""
        target = (group_id or "").strip()
        if not target:
            return ""
        if not self._fresh(target):
            return self._items[target].name
        if self.error:
            return ""
        if self._api is None:
            self._unavailable_until = time.monotonic() + self._fail_ttl
            self._unavailable_reason = "机器人 API 尚未就绪"
            return ""

        async with self._semaphore:
            # 等锁期间可能已被别的请求填好，也可能刚被 11253 熔断
            if not self._fresh(target):
                return self._items[target].name
            if self.error:
                return ""
            name, error = await self._fetch(target)
            self._items[target] = _Entry(name=name, error=error, fetched_at=time.monotonic())
            if name:
                _log.info(f"group name group={target[:8]}… name={name!r}")
            else:
                _log.warning(f"group name failed group={target[:8]}… err={error or 'unknown'}")
            return name

    async def resolve_many(self, group_ids: Sequence[str]) -> dict[str, str]:
        """并发解析一批群名，只返回成功的项。"""
        unique: list[str] = []
        for raw in group_ids:
            text = str(raw or "").strip()
            if text and text not in unique:
                unique.append(text)
        if not unique:
            return {}
        results = await asyncio.gather(*(self.get(group_id) for group_id in unique), return_exceptions=True)
        names: dict[str, str] = {}
        for group_id, result in zip(unique, results, strict=True):
            if isinstance(result, str) and result:
                names[group_id] = result
        return names

    async def member(self, group_id: str, member_id: str) -> tuple[str, str]:
        """群成员昵称；取不到返回空串（调用方显示短标识兜底）。

        与群名同一套缓存策略：成功 6 小时、失败 5 分钟、11253 共用熔断。
        群消息里 @ 人只带 member_openid，不还原的话控制台只能显示一串十六进制。
        """
        group = (group_id or "").strip()
        member = (member_id or "").strip()
        if not group or not member:
            return "", "缺少群或成员标识"
        key = (group, member)
        cached = self._members_info.get(key)
        if cached is not None:
            ttl = self._fail_ttl if cached.error else self._ttl
            if time.monotonic() - cached.fetched_at < ttl:
                return cached.name, cached.error
        if self.member_error:
            return "", self.member_error
        if self._api is None:
            return "", "机器人 API 尚未就绪"

        async with self._semaphore:
            cached = self._members_info.get(key)
            if cached is not None:
                ttl = self._fail_ttl if cached.error else self._ttl
                if time.monotonic() - cached.fetched_at < ttl:
                    return cached.name, cached.error
            if self.member_error:
                return "", self.member_error
            name, error = await self._fetch_member(group, member)
            self._members_info[key] = _Entry(name=name, error=error, fetched_at=time.monotonic())
            return name, error

    async def members_many(self, group_id: str, member_ids: Sequence[str]) -> dict[str, str]:
        """批量取成员昵称，只返回成功的项（失败的等调用方用短标识兜底）。"""
        unique: list[str] = []
        for raw in member_ids:
            text = str(raw or "").strip()
            if text and text not in unique:
                unique.append(text)
        if not unique:
            return {}
        results = await asyncio.gather(
            *(self.member(group_id, member_id) for member_id in unique),
            return_exceptions=True,
        )
        names: dict[str, str] = {}
        for member_id, result in zip(unique, results, strict=True):
            if isinstance(result, tuple) and result[0]:
                names[member_id] = result[0]
        return names

    async def detail(self, group_id: str) -> tuple[dict[str, Any], str]:
        """群档案：基本信息 + 机器人入群状态；返回 ``(数据, 错误)``。

        两个接口独立成败：群名拿不到不该让「接收消息设置」也跟着空。
        """
        target = (group_id or "").strip()
        if not target:
            return {}, "缺少群标识"
        cached = self._details.get(target)
        if cached is not None:
            ttl = self._fail_ttl if cached.error else self._detail_ttl
            if time.monotonic() - cached.fetched_at < ttl:
                return dict(cached.data), cached.error
        if self.error:
            return {}, self.error
        if self._api is None:
            return {}, "机器人 API 尚未就绪"

        async with self._semaphore:
            cached = self._details.get(target)
            if cached is not None:
                ttl = self._fail_ttl if cached.error else self._detail_ttl
                if time.monotonic() - cached.fetched_at < ttl:
                    return dict(cached.data), cached.error
            if self.error:
                return {}, self.error
            data, error = await self._fetch_detail(target)
            self._details[target] = _Detail(data=data, error=error, fetched_at=time.monotonic())
            if error:
                _log.warning(f"group detail failed group={target[:8]}… err={error}")
            return dict(data), error

    def _fresh(self, group_id: str) -> bool:
        """缓存是否需要刷新（失败项用更短的 TTL）。"""
        entry = self._items.get(group_id)
        if entry is None:
            return True
        ttl = self._fail_ttl if entry.error else self._ttl
        return time.monotonic() - entry.fetched_at >= ttl

    async def _payload(self, call: Any, *, member: bool = False) -> tuple[dict[str, Any] | None, str]:
        """发一次请求并拆出 ``(数据, 错误)``；平台错误码在这里统一翻译。"""
        try:
            raw = await asyncio.wait_for(call(), timeout=_REQUEST_TIMEOUT_S)
        except Exception as exc:  # 展示层失败一律降级
            return None, type(exc).__name__

        raw_error = getattr(raw, "error", None)
        if raw_error is not None:
            return None, type(raw_error).__name__

        data = payload_dict(raw)
        if data is None:
            return None, "unexpected_response"

        code = data.get("code")
        if code not in (None, 0, "0"):
            message = str(data.get("message") or data.get("msg") or "").strip()
            reason = f"{code} {message}".strip()
            if str(code) == "11253":
                reason = "11253 应用无接口访问权限（"
                reason += "群成员接口需要白名单）" if member else "群信息接口需要白名单）"
                if member:
                    self._member_unavailable_until = time.monotonic() + self._permission_ttl
                    self._member_unavailable_reason = reason
                else:
                    self._unavailable_until = time.monotonic() + self._permission_ttl
                    self._unavailable_reason = reason
            return None, reason
        return data, ""

    async def _fetch(self, group_id: str) -> tuple[str, str]:
        """请求一次群信息；返回 ``(名称, 错误)``，两者最多一个非空。"""
        data, error = await self._payload(lambda: self._api.get_group_info(group_id))
        if data is None:
            return "", error
        name = str(data.get("group_name") or "").strip()
        if not name:
            return "", "empty_group_name"
        return name, ""

    async def _fetch_member(self, group_id: str, member_id: str) -> tuple[str, str]:
        """请求一次成员信息；不同适配器字段名不同，按常见三种取第一个非空的。"""
        call = getattr(self._api, "get_group_member", None)
        if call is None:
            return "", "适配器不支持群成员接口"
        data, error = await self._payload(lambda: call(group_id, member_id), member=True)
        if data is None:
            return "", error
        for key in ("nickname", "username", "name", "member_name"):
            name = str(data.get(key) or "").strip()
            if name:
                return name, ""
        return "", "empty_nickname"

    async def _fetch_detail(self, group_id: str) -> tuple[dict[str, Any], str]:
        """并发取群信息与机器人群内状态；任一失败只降级该块。"""
        state_call = getattr(self._api, "get_group_bot_state", None)
        if state_call is None:
            # 老版本适配器没有 bot_state：群名照常给，只是少一块机器人状态
            info = await self._payload(lambda: self._api.get_group_info(group_id))
            info_data, info_error = info
            state_data, state_error = None, "机器人状态接口不可用（适配器版本偏低）"
        else:
            info, state = await asyncio.gather(
                self._payload(lambda: self._api.get_group_info(group_id)),
                self._payload(lambda: state_call(group_id)),
            )
            info_data, info_error = info
            state_data, state_error = state

        data: dict[str, Any] = {
            "openid": group_id,
            "name": "",
            "memo": "",
            "class_text": "",
            "tags": [],
            "member_num": None,
            "bot": {},
        }
        if info_data is not None:
            data["name"] = str(info_data.get("group_name") or "").strip()
            data["memo"] = str(info_data.get("group_finger_memo") or "").strip()
            data["class_text"] = str(info_data.get("group_class_text") or "").strip()
            tags = info_data.get("group_tags")
            if isinstance(tags, list):
                data["tags"] = [str(item).strip() for item in tags if str(item).strip()]
            member_num = info_data.get("group_member_num")
            if isinstance(member_num, int | str) and str(member_num).strip().isdigit():
                data["member_num"] = int(member_num)

        if state_data is not None:
            allow = state_data.get("allow_proactive_msg")
            data["bot"] = {
                "member_openid": str(state_data.get("member_openid") or ""),
                "joined_at": str(state_data.get("joined_at") or ""),
                "allow_proactive_msg": allow if isinstance(allow, bool) else None,
                "recv_msg_setting": str(state_data.get("recv_msg_setting") or ""),
                "member_role": str(state_data.get("member_role") or ""),
            }
            data["in_group"] = True
        elif state_error and _left_like(state_error):
            data["in_group"] = False
        else:
            # 无权限、超时、适配器太老：判不出来就不下结论，页面不该误报「已退群」
            data["in_group"] = None

        # 两个接口在退群时会返回同一句 11293：去重后再拼，别让页面重复两遍
        errors = list(dict.fromkeys(item for item in (info_error, state_error) if item))
        return data, "；".join(errors)

    async def membership(self, group_id: str) -> tuple[bool | None, str]:
        """机器人在不在这个群：``True`` / ``False`` / ``None``（判不出来）。

        只读 ``bot_state`` 一个接口：控制台列表要给每个群标「已退群」，
        再顺带取群信息会把两个 30 QPM 的配额一起烧掉。
        """
        target = (group_id or "").strip()
        if not target:
            return None, "缺少群标识"
        cached = self._members.get(target)
        if cached is not None and self._member_fresh(cached):
            return cached.in_group, cached.reason
        if self.error:
            return None, self.error
        if self._api is None:
            return None, "机器人 API 尚未就绪"

        async with self._semaphore:
            cached = self._members.get(target)
            if cached is not None and self._member_fresh(cached):
                return cached.in_group, cached.reason
            if self.error:
                return None, self.error
            state, reason = await self._fetch_membership(target)
            self._members[target] = _Member(in_group=state, reason=reason, fetched_at=time.monotonic())
            if state is False:
                _log.info(f"bot left group group={target[:8]}… reason={reason}")
            return state, reason

    async def membership_many(self, group_ids: Sequence[str]) -> dict[str, bool]:
        """批量取在群状态，只返回判定成功的项（未知的不进结果）。"""
        unique: list[str] = []
        for raw in group_ids:
            text = str(raw or "").strip()
            if text and text not in unique:
                unique.append(text)
        if not unique:
            return {}
        results = await asyncio.gather(*(self.membership(group_id) for group_id in unique), return_exceptions=True)
        states: dict[str, bool] = {}
        for group_id, result in zip(unique, results, strict=True):
            if isinstance(result, tuple) and result[0] is not None:
                states[group_id] = bool(result[0])
        return states

    def _member_fresh(self, entry: _Member) -> bool:
        ttl = self._member_ttl if entry.in_group is not False else self._fail_ttl
        return time.monotonic() - entry.fetched_at < ttl

    async def _fetch_membership(self, group_id: str) -> tuple[bool | None, str]:
        state_call = getattr(self._api, "get_group_bot_state", None)
        if state_call is None:
            return None, "机器人状态接口不可用（适配器版本偏低）"
        data, error = await self._payload(lambda: state_call(group_id))
        if data is None:
            return (False, error) if _left_like(error) else (None, error)
        filled = any(
            str(data.get(key) or "").strip() for key in ("member_openid", "joined_at", "member_role")
        )
        # 成功但三个字段全空：平台没说清楚，按未知处理，别把好好的群标成已退
        return (True, "") if filled else (None, "机器人状态为空")


class GroupNameDirectory:
    """控制台线程的同步入口：把批量解析投递回机器人事件循环。

    控制台是 ``ThreadingHTTPServer``（同步线程），而 API 客户端属于主事件循环；
    直接 ``await`` 不行，所以用 ``run_coroutine_threadsafe`` 投递并限时等待。
    """

    def __init__(
        self,
        cache: GroupInfoCache,
        loop: asyncio.AbstractEventLoop | None,
        *,
        timeout_s: float = 4.0,
    ) -> None:
        self._cache = cache
        self._loop = loop
        self._timeout = max(0.5, float(timeout_s))

    @property
    def error(self) -> str:
        return self._cache.error

    def resolve(self, group_ids: Sequence[str]) -> tuple[dict[str, str], str]:
        """返回 ``(群名映射, 错误)``；拿不到名字的群由调用方用短标识兜底。

        批量等待有总时限（控制台的 HTTP 请求不能跟着网络一起拖）。**超时不全丢**：
        并发解析时前面几个群通常已经写进缓存，这里把它们带回去，界面上少几个短标识，
        剩下那些等下一条消息或下一次刷新再补。
        """
        ids = [str(item or "").strip() for item in group_ids]
        ids = [item for item in ids if item]
        if not ids:
            return {}, self._cache.error

        loop = self._loop
        if loop is None or loop.is_closed():
            return {}, "群名称解析未就绪（控制台未连上机器人）"
        try:
            if asyncio.get_running_loop() is loop:
                # 理论上不会走到：控制台在独立线程。真走到这里也只能放弃，
                # 在事件循环里同步等待自己会一直等到超时。
                return {}, "群名称解析不能阻塞事件循环"
        except RuntimeError:
            pass

        future: asyncio.Future[dict[str, str]] | None = None
        try:
            future = asyncio.run_coroutine_threadsafe(self._cache.resolve_many(ids), loop)
            names = future.result(timeout=self._timeout)
        except TimeoutError:
            if future is not None:
                future.cancel()
            return self._cached_names(ids), self._cache.error or "群名称解析超时（先显示已取到的）"
        except Exception as exc:  # 展示层失败一律降级
            if future is not None:
                future.cancel()
            return self._cached_names(ids), self._cache.error or f"群名称解析失败（{type(exc).__name__}）"
        return names, self._cache.error

    def members(self, group_id: str, member_ids: Sequence[str]) -> tuple[dict[str, str], str]:
        """控制台线程入口：批量取成员昵称，失败返回空表与原因。"""
        target = str(group_id or "").strip()
        ids = [str(item or "").strip() for item in member_ids]
        ids = [item for item in ids if item]
        if not target or not ids:
            return {}, self._cache.member_error
        loop = self._loop
        if loop is None or loop.is_closed():
            return {}, "成员昵称解析未就绪（控制台未连上机器人）"
        future: asyncio.Future[dict[str, str]] | None = None
        try:
            future = asyncio.run_coroutine_threadsafe(self._cache.members_many(target, ids), loop)
            return future.result(timeout=self._timeout), self._cache.member_error
        except Exception as exc:  # 展示层失败一律降级
            if future is not None:
                future.cancel()
            return {}, self._cache.member_error or f"成员昵称解析失败（{type(exc).__name__}）"

    def reasons(self, group_ids: Sequence[str]) -> dict[str, str]:
        """这批群里已经失败过的那些群的原因（成功或没请求过的不进结果）。"""
        out: dict[str, str] = {}
        for raw in group_ids:
            target = str(raw or "").strip()
            if not target:
                continue
            reason = self._cache.reason(target)
            if reason:
                out[target] = reason
        return out

    def _cached_names(self, ids: Sequence[str]) -> dict[str, str]:
        """把已经缓存到的名字捞回来（失败项 ``cached`` 返回 ``None``，不进结果）。"""
        names: dict[str, str] = {}
        for group_id in ids:
            name = self._cache.cached(group_id)
            if name:
                names[group_id] = name
        return names

    def detail(self, group_id: str) -> tuple[dict[str, Any], str]:
        """单个群的档案（名称、成员数、机器人入群状态）；失败返回 ``({}, 原因)``。"""
        target = str(group_id or "").strip()
        if not target:
            return {}, "缺少群标识"

        loop = self._loop
        if loop is None or loop.is_closed():
            return {}, "群信息解析未就绪（控制台未连上机器人）"
        try:
            if asyncio.get_running_loop() is loop:
                return {}, "群信息解析不能阻塞事件循环"
        except RuntimeError:
            pass

        future: asyncio.Future[tuple[dict[str, Any], str]] | None = None
        try:
            future = asyncio.run_coroutine_threadsafe(self._cache.detail(target), loop)
            data, error = future.result(timeout=self._timeout)
        except Exception as exc:  # 展示层失败一律降级
            if future is not None:
                future.cancel()
            return {}, self._cache.error or f"群信息解析失败（{type(exc).__name__}）"
        return data, error or self._cache.error

    def membership(self, group_ids: Sequence[str]) -> tuple[dict[str, bool], str]:
        """批量取「机器人在不在群」；判不出来的群不进结果，页面不该误标。"""
        ids = [str(item or "").strip() for item in group_ids]
        ids = [item for item in ids if item]
        if not ids:
            return {}, self._cache.error

        loop = self._loop
        if loop is None or loop.is_closed():
            return {}, "在群状态解析未就绪（控制台未连上机器人）"
        try:
            if asyncio.get_running_loop() is loop:
                return {}, "在群状态解析不能阻塞事件循环"
        except RuntimeError:
            pass

        future: asyncio.Future[dict[str, bool]] | None = None
        try:
            future = asyncio.run_coroutine_threadsafe(self._cache.membership_many(ids), loop)
            states = future.result(timeout=self._timeout)
        except Exception as exc:  # 展示层失败一律降级
            if future is not None:
                future.cancel()
            return {}, self._cache.error or f"在群状态解析失败（{type(exc).__name__}）"
        return states, self._cache.error


def _left_like(reason: str) -> bool:
    """这个错误是不是在说「机器人已经不在群」。只认明确信号，其余算未知。"""
    text = (reason or "").strip().lower()
    if not text:
        return False
    head = text.split(" ", 1)[0]
    if head in _LEFT_CODES:
        return True
    return any(word in text for word in _LEFT_WORDS)


class AccountGroupDirectory:
    """多账号群目录路由：按 ``account`` 选该账号的同步目录，缺省回落默认账号。

    每个账号有独立的群名/群档案/在群状态缓存（API 凭据也不同），控制台请求带
    账号参数时只查对应账号的目录；不带账号（老界面/单账号）沿用默认账号。
    """

    def __init__(self, directories: dict[str, Any], default: str = "") -> None:
        self._directories = {str(key): value for key, value in directories.items() if value is not None}
        self._default = default if default in self._directories else next(iter(self._directories), "")

    @property
    def error(self) -> str:
        directory = self._directories.get(self._default)
        return str(getattr(directory, "error", "") or "") if directory is not None else ""

    def _dir(self, account: str = "") -> Any | None:
        target = str(account or "").strip()
        return self._directories.get(target) or self._directories.get(self._default)

    def _call(self, name: str, account: str, *args: Any, default: Any) -> Any:
        directory = self._dir(account)
        if directory is None:
            return default
        fn = getattr(directory, name, None)
        if not callable(fn):
            return default
        # 不同版本/测试替身的方法签名可能不带 account；只有本包装层知道账号路由
        return fn(*args)

    def resolve(self, group_ids: Sequence[str], *, account: str = "") -> tuple[dict[str, str], str]:
        return self._call("resolve", account, group_ids, default=({}, "群名称解析未就绪（控制台未连上机器人）"))

    def reasons(self, group_ids: Sequence[str], *, account: str = "") -> dict[str, str]:
        return self._call("reasons", account, group_ids, default={})

    def members(self, group_id: str, member_ids: Sequence[str], *, account: str = "") -> tuple[dict[str, str], str]:
        return self._call(
            "members", account, group_id, member_ids, default=({}, "成员昵称解析未就绪（控制台未连上机器人）")
        )

    def detail(self, group_id: str, *, account: str = "") -> tuple[dict[str, Any], str]:
        return self._call("detail", account, group_id, default=({}, "群信息解析未就绪（控制台未连上机器人）"))

    def membership(self, group_ids: Sequence[str], *, account: str = "") -> tuple[dict[str, bool], str]:
        return self._call("membership", account, group_ids, default=({}, "在群状态解析未就绪（控制台未连上机器人）"))


__all__ = ["AccountGroupDirectory", "GroupInfoCache", "GroupNameDirectory"]