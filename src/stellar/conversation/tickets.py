"""按钮票据：记住「这条按钮是发给谁的、到什么时候有效」。

平台侧的按钮会过期（过期后点击不再推 ``INTERACTION_CREATE``），但过期时刻由平台说了算。
本地再记一份 TTL 解决的是另一个问题：**事件真的来了，也不能乱跑 Agent**。
会话记忆可能已经翻过页，一个孤零零的「看城市骑兵」只会答非所问；而在群里，
按钮的可见范围比提问范围大得多——别人顺手点一下，也不该让机器人从头查一遍。

四态判定（:meth:`ButtonTicketStore.check`）：

- ``ok``        —— 主人本人、且未过期，正常进 Agent；
- ``other_user``—— 别人点了这条按钮。平台权限（``permission.type=0``）是第一道闸，
  这里是第二道：事件真漏进来也只回应「没有权限」，不推理、不写记忆；
- ``expired``   —— 主人本人但已过期，回一句「过期了」比沉默好，也不硬答；
- ``unknown``   —— 没有票据（进程重启、或按钮不是本进程发的）。**放行**：
  宁可多答一次，也不要部署完就让全群按钮失效。

票据按会话键保存，同一会话**新发一条带按钮的回复就覆盖旧票**——
「只认最近一次问你的那个选择」比「攒一堆都能点」更接近真实对话。

本模块是纯数据（不 import 框架、不发消息），可离线测试。
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from stellar.config import ReplyConfig

TICKET_OK = "ok"
TICKET_OTHER_USER = "other_user"
TICKET_EXPIRED = "expired"
TICKET_UNKNOWN = "unknown"

TicketVerdict = Literal["ok", "other_user", "expired", "unknown"]

# 票据表上限：单群单人一条，2000 已远超「同时在等选择的会话数」；
# 超出按最早签发的淘汰（按钮早就不在了，留着也没用）。
DEFAULT_MAX_TICKETS = 2000


@dataclass(frozen=True)
class ButtonTicket:
    """一次「等你选」的凭证。``expires_at`` 为 ``math.inf`` 表示不判过期。"""

    session_key: str
    owner_id: str
    issued_at: float
    expires_at: float

    def expired(self, now: float) -> bool:
        return self.expires_at != math.inf and now >= self.expires_at


class ButtonTicketStore:
    """进程内的按钮票据表（单事件循环下同步操作，无需加锁）。"""

    def __init__(
        self,
        cfg: ReplyConfig,
        clock: Callable[[], float] = time.monotonic,
        max_entries: int = DEFAULT_MAX_TICKETS,
        cfg_of: Callable[[str], ReplyConfig] | None = None,
    ) -> None:
        self._cfg = cfg
        self._cfg_of = cfg_of
        self._clock = clock
        self._max_entries = max(1, int(max_entries))
        self._tickets: OrderedDict[str, ButtonTicket] = OrderedDict()

    def _cfg_for(self, session_key: str) -> ReplyConfig:
        if self._cfg_of is None:
            return self._cfg
        parts = session_key.split(":", 2)
        if len(parts) >= 2 and parts[0] in ("group", "ambient") and parts[1]:
            try:
                return self._cfg_of(parts[1])
            except Exception:
                return self._cfg
        return self._cfg

    # ---------- 写 ----------

    def issue(self, session_key: str, owner_id: str = "") -> ButtonTicket | None:
        """记录「这条按钮发给谁了」；会话键为空时返回 ``None``（无从校验）。"""
        key = (session_key or "").strip()
        if not key:
            return None

        now = self._clock()
        ttl = float(self._cfg_for(key).button_ttl_s)
        ticket = ButtonTicket(
            session_key=key,
            owner_id=(owner_id or "").strip(),
            issued_at=now,
            expires_at=(now + ttl) if ttl > 0 else math.inf,
        )
        self._tickets[key] = ticket
        self._tickets.move_to_end(key)
        self._enforce_limit()
        return ticket

    def drop(self, session_key: str) -> bool:
        """丢弃指定会话的票据（会话重置时用）。"""
        return self._tickets.pop((session_key or "").strip(), None) is not None

    def prune(self) -> int:
        """清掉已过期的票据，返回清理条数。"""
        now = self._clock()
        stale = [key for key, ticket in self._tickets.items() if ticket.expired(now)]
        for key in stale:
            del self._tickets[key]
        return len(stale)

    # ---------- 读 ----------

    def check(self, session_key: str, user_id: str = "") -> TicketVerdict:
        """判定这次点击该不该处理。**先判主人，再判过期**：

        别人点了一条早就过期的按钮，报「没有权限」比报「过期」更准确
        （他也不该知道这条按钮什么时候失效）。
        """
        ticket = self._tickets.get((session_key or "").strip())
        if ticket is None:
            return TICKET_UNKNOWN
        clicker = (user_id or "").strip()
        # 事件里没带点击者 id 时无法归因，只判过期：平台已经按 permission 拦过一道，
        # 本地没必要因为「认不出是谁」把主人挡在外面。
        if clicker and ticket.owner_id and clicker != ticket.owner_id:
            return TICKET_OTHER_USER
        if ticket.expired(self._clock()):
            return TICKET_EXPIRED
        return TICKET_OK

    def peek(self, session_key: str) -> ButtonTicket | None:
        """取出票据（调试/日志用，不做过期判定）。"""
        return self._tickets.get((session_key or "").strip())

    def size(self) -> int:
        return len(self._tickets)

    # ---------- 内部 ----------

    def _enforce_limit(self) -> None:
        """先清过期，再按签发顺序淘汰最旧的，保证表不会无限增长。"""
        if len(self._tickets) <= self._max_entries:
            return
        self.prune()
        while len(self._tickets) > self._max_entries:
            self._tickets.popitem(last=False)


__all__ = [
    "DEFAULT_MAX_TICKETS",
    "TICKET_EXPIRED",
    "TICKET_OK",
    "TICKET_OTHER_USER",
    "TICKET_UNKNOWN",
    "ButtonTicket",
    "ButtonTicketStore",
    "TicketVerdict",
]
