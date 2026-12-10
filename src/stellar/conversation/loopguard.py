"""机器人互刷熔断：连续被同一个人点名就停下。

为什么需要：群里另有一个 AI 机器人时，它会「引用你的回复再说话」——
引用命中「引用 = 点名」，于是你回它、它再引用你，两条自动流水线可以互相喂一整天。
平台的 ``author.bot`` 标不出来这类号（第三方框架接入的号常常没有这个字段），
只能从**对话形状**上认：人类不会在没人插话的情况下，连续 N 次只对着机器人引用。

判据只有一条：同一 ``user_id`` 连续 N 次点名，且这期间没有第二个人说过话。
出现任何别的发言人、或闲置超过 :data:`IDLE_RESET_S`，计数就重置——
群友一插话就恢复正常，不会把一个真人的追问永久静音。

本模块只做纯数据判定，不依赖框架，可离线覆盖。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

# 连续点名几次后判定为自动对话。4 次是「真人也可能做到、机器人必然超出」的分界：
# 真人追问通常一两句就够，机器人每一轮都必须点名才能继续。
LOOP_LIMIT = 4

# 闲置多久后计数归零：同一人隔很久再点名，不该背上一小时的旧账
IDLE_RESET_S = 900.0

# 已判定过的 message_id 记多少条。``_trig`` 对同一条消息会调用两次（verify + handler），
# 不去重就会把一次点名算成两次，熔断阈值等于砍半。
_SEEN_MAX = 200


@dataclass
class _Streak:
    """某个群里「正在点名的那一个人」的连续次数。"""

    user_id: str
    count: int
    at: float


class LoopGuard:
    """按群维护「连续被同一个人点名」的计数，到阈值后静默丢弃。

    ``limit`` 为 0 时关闭（永远返回 ``False``）。
    """

    def __init__(self, limit: int = LOOP_LIMIT, *, idle_reset_s: float = IDLE_RESET_S) -> None:
        self._limit = max(0, int(limit))
        self._idle_reset_s = idle_reset_s
        self._streaks: dict[str, _Streak] = {}
        self._seen: OrderedDict[str, bool] = OrderedDict()

    def check(
        self,
        channel_id: str,
        user_id: str,
        message_id: str,
        *,
        addressed: bool,
        now: float,
        limit: int | None = None,
    ) -> bool:
        """记一条消息，返回是否应当静默丢弃。

        Args:
            addressed: 这条消息是不是在**点名**（@ / 引用 / 叫名字）。
                非点名的发言只用来判断「有没有第三方插话」，不参与计数。
            limit: 本群生效的连续点名上限（留空用全局默认）。
        """
        effective_limit = self._limit if limit is None else max(0, int(limit))
        if not effective_limit:
            return False

        cached = self._seen.get(message_id)
        if cached is not None:
            return cached

        streak = self._streaks.get(channel_id)
        # 换人说话 = 第三方介入：不管是围观还是插话，都说明这不是一对一自动对话
        if streak is not None and streak.user_id != user_id:
            streak = None
            self._streaks.pop(channel_id, None)

        if not addressed:
            return self._remember(message_id, False)

        if streak is None or now - streak.at > self._idle_reset_s:
            streak = _Streak(user_id, 0, now)
            self._streaks[channel_id] = streak
        streak.count += 1
        streak.at = now
        return self._remember(message_id, streak.count >= effective_limit)

    def reset(self, channel_id: str = "") -> None:
        """清掉某个群（或全部）的计数；换会话 / 测试用。"""
        if channel_id:
            self._streaks.pop(channel_id, None)
        else:
            self._streaks.clear()
            self._seen.clear()

    def _remember(self, message_id: str, blocked: bool) -> bool:
        if message_id:
            self._seen[message_id] = blocked
            while len(self._seen) > _SEEN_MAX:
                self._seen.popitem(last=False)
        return blocked


__all__ = ["IDLE_RESET_S", "LOOP_LIMIT", "LoopGuard"]
