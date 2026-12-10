"""工具注册表：LLM 侧命名、去重、schema 转换与反向回填映射。

命名规则：
- 只有一个服务端 → 一律用原始工具名，不加前缀；
- 多个服务端 → 仅对**同名冲突**的工具加 ``{server}__`` 前缀，唯一名保持原名；
- 最终做确定性去重（仍受 64 字符与 ``^[A-Za-z0-9_-]+$`` 约束）。

回填：模型返回的 ``tool_call.name`` 即 LLM 侧名，``resolve()`` 映射回
``(server, original_name, session, timeout)``，再用**原始名**调用服务端。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from stellar.core.contracts import MCPToolInfo, ToolSession, ToolSpec
from stellar.core.logging import get_logger

_log = get_logger(stage="tool")

MAX_TOOL_NAME = 64
_TRUNCATE_KEEP = 46
_SLUG_MAX = 32
_DEFAULT_TOOL_TIMEOUT_S = 15.0
_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}
_MISSING_DESCRIPTION = "（服务端未提供描述）"

_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]")
_SLUG_STRIP_RE = re.compile(r"[^A-Za-z0-9_]")


@dataclass(frozen=True)
class ResolvedTool:
    """一次工具调用所需的全部信息（服务端名 + 原始名 + 会话 + 超时）。"""

    server: str
    original_name: str
    session: ToolSession
    timeout_s: float


def slug_server(server: str) -> str:
    """服务端名 → 可用于工具名前缀的 slug（非法字符逐个换 ``_``，最长 32）。"""
    slug = _SLUG_STRIP_RE.sub("_", server or "")[:_SLUG_MAX]
    return slug or "srv"


def _sanitize_name(candidate: str) -> str:
    """把候选名整形为符合 OpenAI 函数名规则的字符串。"""
    name = _SANITIZE_RE.sub("_", candidate or "") or "tool"
    if len(name) > MAX_TOOL_NAME:
        digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
        name = f"{name[:_TRUNCATE_KEEP]}__{digest}"
    return name


def _unique_name(candidate: str, used: dict[str, tuple[str, str]]) -> str:
    """确定性去重：冲突时追加 ``_2``/``_3``…（仍不超过 64 字符）。"""
    if candidate not in used:
        return candidate
    index = 2
    while True:
        suffix = f"_{index}"
        base = candidate[: max(1, MAX_TOOL_NAME - len(suffix))]
        name = f"{base}{suffix}"
        if name not in used:
            return name
        index += 1


def _normalize_schema(schema: Any) -> tuple[dict[str, Any], bool]:
    """保证 ``parameters`` 是 ``type == "object"`` 的 JSON Schema。

    Returns:
        ``(schema, wrapped)``；``wrapped=True`` 表示原 schema 非 object，被包进了 ``payload``。
    """
    if not isinstance(schema, dict) or not schema:
        return dict(_EMPTY_SCHEMA), False
    if schema.get("type") == "object":
        normalized = dict(schema)
        normalized.setdefault("properties", {})
        return normalized, False
    wrapped: dict[str, Any] = {
        "type": "object",
        "properties": {"payload": schema},
        "required": ["payload"],
    }
    return wrapped, True


class ToolRegistry:
    """本次运行的工具注册表（llm_name ↔ 原始工具 的双向映射）。"""

    def __init__(
        self,
        specs: Sequence[ToolSpec],
        mapping: dict[str, ResolvedTool],
    ) -> None:
        self._specs: list[ToolSpec] = list(specs)
        self._mapping: dict[str, ResolvedTool] = dict(mapping)

    @classmethod
    async def build(
        cls,
        sessions: Sequence[ToolSession],
        server_timeouts: dict[str, float] | None = None,
    ) -> ToolRegistry:
        """从一组会话构建注册表（工具清单一律运行时取自 ``list_tools()``）。

        Args:
            sessions: 本次运行可用的服务端会话。
            server_timeouts: ``{server: 单次调用超时（秒）}``；缺失时用内置默认值。

        Returns:
            ``ToolRegistry``；所有会话都不可用时是空注册表（``is_empty()==True``），不抛异常。
        """
        timeouts = dict(server_timeouts or {})
        entries: list[tuple[ToolSession, MCPToolInfo]] = []
        results = await asyncio.gather(
            *(session.list_tools() for session in sessions),
            return_exceptions=True,
        )
        for session, outcome in zip(sessions, results, strict=True):
            if isinstance(outcome, BaseException):  # 单个服务端失败只跳过
                _log.warning(
                    f"list_tools failed server={getattr(session, 'server', '?')} "
                    f"err={type(outcome).__name__}: {outcome}"
                )
                continue
            for info in outcome:
                entries.append((session, info))
        return cls._from_entries(entries, timeouts)

    @classmethod
    def _from_entries(
        cls,
        entries: Sequence[tuple[ToolSession, MCPToolInfo]],
        server_timeouts: dict[str, float],
    ) -> ToolRegistry:
        """完成命名、整形、去重并生成 ``ToolSpec``。"""
        ordered = sorted(entries, key=lambda item: (item[1].server, item[1].name))
        servers = {info.server for _, info in ordered}
        server_count = len(servers)

        name_servers: dict[str, set[str]] = {}
        for _, info in ordered:
            name_servers.setdefault(info.name, set()).add(info.server)

        candidates: list[tuple[str, ToolSession, MCPToolInfo]] = []
        for session, info in ordered:
            if server_count <= 1:
                candidate = info.name
            elif len(name_servers.get(info.name, set())) > 1:
                candidate = f"{slug_server(info.server)}__{info.name}"
            else:
                candidate = info.name
            candidates.append((_sanitize_name(candidate), session, info))

        used: dict[str, tuple[str, str]] = {}
        mapping: dict[str, ResolvedTool] = {}
        specs: list[ToolSpec] = []

        for candidate, session, info in sorted(
            candidates, key=lambda item: (item[0], item[2].server, item[2].name)
        ):
            llm_name = _unique_name(candidate, used)
            used[llm_name] = (info.server, info.name)

            parameters, wrapped = _normalize_schema(info.input_schema)
            description = info.description.strip() or _MISSING_DESCRIPTION
            if server_count > 1:
                description = f"[{info.server}] {description}"
            if wrapped:
                description = f"{description}（参数需放在 payload 字段内）"

            timeout_s = float(server_timeouts.get(info.server, _DEFAULT_TOOL_TIMEOUT_S))
            mapping[llm_name] = ResolvedTool(
                server=info.server,
                original_name=info.name,
                session=session,
                timeout_s=timeout_s,
            )
            specs.append(ToolSpec(name=llm_name, description=description, parameters=parameters))

        if specs:
            _log.info(
                f"tool registry built servers={','.join(sorted(servers)) or '-'} tools={len(specs)}"
            )
        return cls(specs=specs, mapping=mapping)

    def llm_tools(self) -> list[ToolSpec]:
        """返回可交给 LLM 的工具定义（按名字升序，保证请求稳定可复现）。"""
        return sorted(self._specs, key=lambda spec: spec.name)

    def resolve(self, llm_name: str) -> ResolvedTool | None:
        """把 LLM 侧工具名映射回真实调用目标；未知工具（模型幻觉）返回 None。"""
        return self._mapping.get(llm_name)

    def servers(self) -> set[str]:
        """本次可用工具覆盖的「服务端」集合（含内置 web 工具的伪服务端）。

        装配期用它区分两件事：知识库是否可用（决定提示词里的数据约束）、
        联网工具是否可用（决定要不要注入联网使用规则）。`is_empty()` 只回答
        「一个工具都没有」，分不出这两种情况。
        """
        return {tool.server for tool in self._mapping.values()}

    def is_empty(self) -> bool:
        """没有任何可用工具时为 True（等价于「知识库不可用」）。"""
        return not self._specs

    def describe(self) -> dict[str, tuple[str, str]]:
        """返回 ``{llm_name: (server, original_name)}``，供日志/排障使用。"""
        return {name: (tool.server, tool.original_name) for name, tool in self._mapping.items()}

    def __len__(self) -> int:
        return len(self._specs)


__all__ = ["ResolvedTool", "ToolRegistry", "slug_server"]
