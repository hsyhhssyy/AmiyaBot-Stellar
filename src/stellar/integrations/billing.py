"""Scoped, read-only expense lookup exposed to the current conversation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import date
from typing import Any

from stellar.core.billing import BillingStore, day_of, scope_now
from stellar.core.contracts import SYSTEM_TOOL_SERVER, MCPToolInfo, ToolResult

_NAME = "query_expenses"
_DESCRIPTION = "查询当前群或当前私聊在指定日期范围内的已统计总费用（人民币）。不能查询其他会话。"
_SCHEMA = {
    "type": "object",
    "properties": {
        "start_date": {"type": "string", "description": "起始日期 YYYY-MM-DD，默认今天"},
        "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD，默认今天"},
    },
    "additionalProperties": False,
}
_DENIED = "当前会话不能查询费用。"
_BAD_DATE = "日期格式错误，或开始日期晚于结束日期。"


class BillingToolSession:
    server = SYSTEM_TOOL_SERVER

    def __init__(self, store: BillingStore, enabled: Callable[[], bool]) -> None:
        self._store = store
        self._enabled = enabled

    async def list_tools(self) -> list[MCPToolInfo]:
        channel, channel_id, _, _ = scope_now()
        if not self._enabled() or channel not in {"group", "direct"} or not channel_id:
            return []
        return [MCPToolInfo(self.server, _NAME, _DESCRIPTION, _SCHEMA)]

    async def call(self, name: str, arguments: dict[str, Any], *, timeout_s: float) -> ToolResult:
        channel, channel_id, _, _ = scope_now()
        if (name != _NAME or not self._enabled() or channel not in {"group", "direct"} or not channel_id
                or set(arguments) - {"start_date", "end_date"}):
            return ToolResult(_DENIED, is_error=True)
        today = day_of(time.time())
        try:
            start = date.fromisoformat(arguments.get("start_date") or today).isoformat()
            end = date.fromisoformat(arguments.get("end_date") or today).isoformat()
            if start > end:
                raise ValueError
            amount = await asyncio.wait_for(
                asyncio.to_thread(self._store.scope_total, channel, channel_id, start, end),
                timeout=timeout_s,
            )
        except (ValueError, TypeError):
            return ToolResult(_BAD_DATE, is_error=True)
        except TimeoutError:
            return ToolResult(_DENIED, is_error=True)
        return ToolResult(f"{start} 至 {end} 当前会话已统计费用：¥{amount}（未知费用按 0 计）。")
