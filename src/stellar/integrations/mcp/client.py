"""MCP Streamable HTTP 客户端实现（基于 mcp 2.x）。

三条硬约束（写错就跑不起来）：
1. ``mode="legacy"``：跳过 ``server/discover`` 探测，直接走 initialize（少一次往返，行为更确定）；
2. 默认 ``trust_env=False``：完全不读 ``HTTP_PROXY/NO_PROXY``，避免内网地址被本机代理劫持返回 502；
3. 属性全 snake_case：``input_schema`` / ``is_error`` / ``structured_content``。

会话生命周期为 **run-scoped**：一次 Agent 运行建立一组会话，运行结束立即关闭。
SDK 类型（``Client`` / ``CallToolResult`` / ``TextContent``）只在本模块出现，
出模块即转换为 ``contracts`` 中的自有类型。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from stellar.config import ServerConfig
from stellar.core import wire
from stellar.core.contracts import MCPToolInfo, ProbeReport, ServerProbe, ToolResult, ToolSession
from stellar.core.errors import MCPUnavailable
from stellar.core.logging import get_logger

_log = get_logger(stage="mcp")

# 工具 schema 缺失时的兜底（MCP 规范要求是 JSON Schema object）
EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

# SDK 缺失工具描述时的占位
_MISSING_DESCRIPTION = "（服务端未提供描述）"

# 退避重连的基准/上限（秒）
_RETRY_BASE_S = 0.5
_RETRY_CAP_S = 8.0

# 视为「连接失效、值得重建会话」的异常类型
_CONNECTION_ERROR_TYPES: tuple[type, ...] = (
    ConnectionError,
    BrokenPipeError,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    anyio.EndOfStream,
    httpx2.ConnectError,
    httpx2.ReadError,
    httpx2.RemoteProtocolError,
    httpx2.ReadTimeout,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
)


def _as_connection_error(exc: BaseException) -> BaseException | None:
    """把异常（可能是异常组）归一为「连接失效」的叶子异常，否则返回 ``None``。

    ``mcp`` 2.x 的传输层用 ``anyio`` 任务组驱动 SSE 读写，连接被断开或读超时时，
    抛到调用方的往往是被任务组包装过的 ``ExceptionGroup``，**不是**单个
    ``BrokenResourceError``——直接 ``except _CONNECTION_ERROR_TYPES`` 匹配不到。

    纯函数、无副作用、不抛异常：

    - ``exc`` 本身命中 ``_CONNECTION_ERROR_TYPES`` → 原样返回；
    - ``exc`` 是异常组 → 递归下钻 ``exc.exceptions``，返回第一个命中的叶子；
    - 其余情况返回 ``None``。

    异常组里若混有 ``CancelledError``，调用方应让它继续冒泡（取消不是连接故障，
    不能触发重连）。
    """
    if isinstance(exc, _CONNECTION_ERROR_TYPES):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            leaf = _as_connection_error(sub)
            if leaf is not None:
                return leaf
    return None


def proxy_label(server: ServerConfig) -> str:
    """返回日志里的 ``proxy=`` 维度：off / env / explicit。"""
    if server.proxy:
        return "explicit"
    return "env" if server.use_env_proxy else "off"


def make_http_client(server: ServerConfig, auth_token: str | None) -> httpx2.AsyncClient:
    """构造 MCP 专用 HTTP 客户端（代理旁路 + 可选鉴权头 + 超时交给 wait_for）。"""
    kwargs: dict[str, Any] = {
        "trust_env": server.use_env_proxy,
        "timeout": None,
    }
    if server.proxy:
        kwargs["proxy"] = server.proxy
    if auth_token:
        kwargs["headers"] = {"Authorization": f"Bearer {auth_token}"}
    return httpx2.AsyncClient(**kwargs)


@asynccontextmanager
async def _open(server: ServerConfig, auth_token: str | None) -> AsyncIterator[Client]:
    """建立一次 MCP 连接（transport + initialize），退出时关闭。"""
    http_client = make_http_client(server, auth_token)
    try:
        transport = streamable_http_client(server.url, http_client=http_client)
        client = Client(
            transport,
            mode="legacy",
            raise_exceptions=True,
            read_timeout_seconds=server.timeout_ms / 1000.0,
        )
        async with client:
            yield client
    finally:
        with contextlib.suppress(Exception):
            await http_client.aclose()


@asynccontextmanager
async def _open_with_retry(server: ServerConfig, auth_token: str | None) -> AsyncIterator[Client]:
    """带指数退避的建链（尝试次数 = ``max(1, server.max_retry)``）。"""
    attempts = max(1, int(server.max_retry))
    last_error: BaseException | None = None

    for attempt in range(1, attempts + 1):
        stack = AsyncExitStack()
        try:
            client = await stack.enter_async_context(_open(server, auth_token))
        except Exception as exc:  # 建链失败统一转 MCPUnavailable
            # 建链失败同样可能是异常组：拆出叶子，日志与最终文案才能给出真实原因
            # （否则只会看到 "ExceptionGroup"，运维无从判断到底是断流还是超时）。
            leaf = _as_connection_error(exc) or exc
            last_error = leaf
            with contextlib.suppress(Exception):
                await stack.aclose()
            _log.warning(
                f"mcp connect failed server={server.name} proxy={proxy_label(server)} url={server.url} "
                f"err={type(leaf).__name__}: {leaf} group={type(exc).__name__} attempt={attempt}/{attempts}"
            )
            if attempt < attempts:
                await asyncio.sleep(min(_RETRY_CAP_S, _RETRY_BASE_S * (2 ** (attempt - 1))))
            continue

        try:
            yield client
            return
        finally:
            with contextlib.suppress(Exception):
                await stack.aclose()

    raise MCPUnavailable(
        f"MCP 连接失败（server={server.name}）：{type(last_error).__name__}: {last_error}",
    )


def _normalize_text_blocks(content: Sequence[Any]) -> str:
    """把 ``CallToolResult.content`` 归一化为纯文本（图片/资源降级为占位符）。"""
    texts: list[str] = []
    skipped = 0
    for block in content or []:
        block_type = getattr(block, "type", "")
        if block_type == "text":
            text = getattr(block, "text", "") or ""
            if text:
                texts.append(text)
        else:
            skipped += 1
    if skipped:
        texts.append(f"[已省略 {skipped} 个非文本内容]")
    return "\n".join(texts).strip()


class _McpToolSession:
    """单个服务端的 ``ToolSession`` 实现。"""

    def __init__(
        self,
        server: ServerConfig,
        client: Client,
        auth_token: str | None,
        tools_cache: dict[str, tuple[float, list[MCPToolInfo]]] | None = None,
    ) -> None:
        self.server: str = server.name
        self.timeout_s: float = server.timeout_ms / 1000.0
        self._server = server
        self._client = client
        self._auth_token = auth_token
        self._closed = False
        # 工具清单缓存由 provider 持有（跨 run 复用）；会话自身是 run-scoped，
        # 所以缓存不能挂在实例上，否则每条消息都要重新 list_tools。
        self._tools_cache = tools_cache

    # ---------- 对外契约 ----------

    async def list_tools(self) -> list[MCPToolInfo]:
        """拉取当前服务端的最新工具清单（TTL 内直接返回缓存）。"""
        if self._closed:
            raise MCPUnavailable(f"MCP 会话已关闭（server={self.server}）", is_broken=True)

        ttl = float(getattr(self._server, "tools_cache_ttl_s", 0.0) or 0.0)
        if ttl > 0 and self._tools_cache is not None:
            cached = self._tools_cache.get(self.server)
            if cached is not None and (time.monotonic() - cached[0]) < ttl:
                return list(cached[1])

        result = await asyncio.wait_for(self._client.list_tools(), self.timeout_s + 1)
        tools: list[MCPToolInfo] = []
        for tool in getattr(result, "tools", None) or []:
            schema = getattr(tool, "input_schema", None) or dict(EMPTY_SCHEMA)
            tools.append(
                MCPToolInfo(
                    server=self.server,
                    name=str(getattr(tool, "name", "")),
                    description=str(getattr(tool, "description", "") or ""),
                    input_schema=schema,
                )
            )
        if ttl > 0 and self._tools_cache is not None:
            self._tools_cache[self.server] = (time.monotonic(), tools)
        return tools

    async def call(self, name: str, arguments: dict[str, Any], *, timeout_s: float) -> ToolResult:
        """按服务端**原始**工具名调用工具；连接类错误时重建会话重试一次。"""
        if self._closed:
            raise MCPUnavailable(f"MCP 会话已关闭（server={self.server}）", is_broken=True)
        try:
            return await self._invoke(self._client, name, arguments, timeout_s)
        except Exception as exc:  # 仅连接类故障才重连，其余原样上抛
            # 传输层断线常以 ExceptionGroup 形式抛出，必须先拆组再判定。
            leaf = _as_connection_error(exc)
            if leaf is None:
                # 工具报错（ToolResult.is_error）不是异常，走不到这里；
                # 到这里说明是非连接类异常（含 CancelledError 之类的组，由 BaseException 直接冒泡），
                # 保持既有行为：不重连、不改写，原样交给上层。
                raise
            _log.warning(
                f"mcp session broken server={self.server} tool={name} "
                f"err={type(leaf).__name__}: {leaf} group={type(exc).__name__}，尝试重建会话"
            )
            return await self._call_with_new_session(name, arguments, timeout_s)

    # ---------- 内部实现 ----------

    async def _invoke(
        self,
        client: Client,
        name: str,
        arguments: dict[str, Any],
        timeout_s: float,
    ) -> ToolResult:
        """在给定连接上执行一次工具调用并归一化结果。

        MCP 走官方 SDK，拿不到 HTTP 头（也不该为了「看起来完整」去编造），
        但 JSON-RPC 那一层是齐的：地址、方法、参数、结果、耗时。
        """
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(
                client.call_tool(name, arguments, read_timeout_seconds=timeout_s),
                timeout_s + 1,
            )
        except Exception as exc:  # 失败也要能回看「发给谁、什么方法」
            wire.attach(
                exc,
                self._wire(
                    name,
                    arguments,
                    status="failed",
                    ms=int((time.monotonic() - started) * 1000),
                    error=type(exc).__name__,
                ),
            )
            raise
        text = _normalize_text_blocks(getattr(result, "content", None) or [])
        if not text:
            structured = getattr(result, "structured_content", None)
            if structured:
                text = json.dumps(structured, ensure_ascii=False)
        is_error = bool(getattr(result, "is_error", False))
        return ToolResult(
            text=text,
            is_error=is_error,
            raw=result,
            wire=self._wire(
                name,
                arguments,
                status="error" if is_error else "ok",
                ms=int((time.monotonic() - started) * 1000),
                chars=len(text),
                result=text,
            ),
        )

    def _wire(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        status: str,
        ms: int,
        error: str = "",
        chars: int = 0,
        result: str = "",
    ) -> dict[str, Any]:
        """这次工具调用的原始报文（JSON-RPC 级）。"""
        size, body = wire.clip_text(result)
        return {
            "protocol": "mcp",
            "method": "tools/call",
            "server": self.server,
            "url": wire.safe_url(str(getattr(self._server, "url", "") or "")),
            "params": {"name": name, "arguments": arguments},
            "status": status,
            "ms": ms,
            "error": error,
            "result_chars": chars or size,
            "result": body,
        }

    async def _call_with_new_session(
        self,
        name: str,
        arguments: dict[str, Any],
        timeout_s: float,
    ) -> ToolResult:
        """重建一个临时会话完成本次调用。

        说明：重连会新建连接并**在本次调用的同一协程内**关闭，避免 anyio 取消作用域
        跨任务进出（那是 run-scoped 方案要规避的核心问题）。
        """
        attempts = max(1, int(self._server.max_retry))
        try:
            async with _open_with_retry(self._server, self._auth_token) as client:
                _log.info(f"mcp reconnect ok server={self.server} attempts<={attempts} tool={name}")
                return await self._invoke(client, name, arguments, timeout_s)
        except MCPUnavailable as exc:
            _log.error(
                f"mcp reconnect failed server={self.server} tool={name} "
                f"err={type(exc).__name__}: {exc} 重连后仍失败"
            )
            raise MCPUnavailable(f"会话重建失败（server={self.server}）：{exc}", is_broken=True) from exc
        except Exception as exc:  # 重连后的连接故障同样收敛为 MCPUnavailable
            # 新会话建起来了、但本次调用又断：同样是「重连后仍失败」，
            # 收敛成 MCPUnavailable，让上层降级成用户可读文案而不是裸异常组。
            leaf = _as_connection_error(exc)
            if leaf is None:
                raise
            _log.error(
                f"mcp reconnect still broken server={self.server} tool={name} "
                f"err={type(leaf).__name__}: {leaf} group={type(exc).__name__} 重连后仍失败"
            )
            raise MCPUnavailable(
                f"重连后仍失败（server={self.server}）：{type(leaf).__name__}: {leaf}",
                is_broken=True,
            ) from exc

    def invalidate(self) -> None:
        """标记会话失效（run 结束后防止被复用去重连）。"""
        self._closed = True


class StreamableHTTPToolProvider:
    """MCP 工具提供方：run-scoped 会话 + 启动期 probe。"""

    def __init__(self, servers: Sequence[ServerConfig], auth_token: str | None = None) -> None:
        self._servers: list[ServerConfig] = [server for server in servers if server.enabled]
        self._auth_token = auth_token
        self._closed = False
        # {server: (抓取时刻, 工具清单)}；TTL 由 ServerConfig.tools_cache_ttl_s 控制
        self._tools_cache: dict[str, tuple[float, list[MCPToolInfo]]] = {}

    @property
    def servers(self) -> list[ServerConfig]:
        return list(self._servers)

    @asynccontextmanager
    async def open_sessions(self) -> AsyncIterator[list[ToolSession]]:
        """建立本次运行所需的一组会话；单个服务端失败只跳过它，不抛异常。"""
        if self._closed:
            raise MCPUnavailable("MCP 工具提供方已关闭")

        async with AsyncExitStack() as stack:
            sessions: list[_McpToolSession] = []
            for server in self._servers:
                try:
                    client = await stack.enter_async_context(_open_with_retry(server, self._auth_token))
                except Exception as exc:  # 单点失败不影响其它服务端
                    _log.warning(
                        f"mcp session skipped server={server.name} proxy={proxy_label(server)} "
                        f"url={server.url} err={type(exc).__name__}: {exc}"
                    )
                    continue
                sessions.append(_McpToolSession(server, client, self._auth_token, self._tools_cache))
                _log.info(f"mcp session ready server={server.name} proxy={proxy_label(server)}")
            try:
                yield list(sessions)
            finally:
                for session in sessions:
                    # 先失效再退出栈：退出过程中若有残留调用，直接报「已关闭」而不是去重连
                    session.invalidate()

    async def probe(self) -> ProbeReport:
        """逐服务端探测，取回 instructions 与工具名后立即断开（失败不抛异常）。"""
        report = ProbeReport(ok=False)
        for server in self._servers:
            report.servers[server.name] = await self._probe_one(server)
        report.ok = any(result.ok for result in report.servers.values())
        return report

    async def _probe_one(self, server: ServerConfig) -> ServerProbe:
        try:
            async with _open_with_retry(server, self._auth_token) as client:
                listed = await asyncio.wait_for(client.list_tools(), server.timeout_ms / 1000.0 + 1)
                names = tuple(sorted(str(getattr(tool, "name", "")) for tool in (getattr(listed, "tools", None) or [])))
                instructions = (client.instructions or "").strip() or None
                _log.info(
                    f"mcp probe ok server={server.name} proxy={proxy_label(server)} "
                    f"tools={len(names)} instructions={'yes' if instructions else 'no'}"
                )
                return ServerProbe(
                    ok=True,
                    instructions=instructions,
                    tool_names=names,
                    tool_count=len(names),
                )
        except Exception as exc:  # 探测失败只记录，进程继续
            _log.error(
                f"mcp probe failed server={server.name} proxy={proxy_label(server)} "
                f"url={server.url} err={type(exc).__name__}: {exc}"
            )
            return ServerProbe(ok=False, error=f"{type(exc).__name__}: {exc}")

    async def aclose(self) -> None:
        """释放提供方资源（当前实现为 run-scoped，无长驻连接，仅置关闭标记）。"""
        self._closed = True


__all__ = [
    "EMPTY_SCHEMA",
    "StreamableHTTPToolProvider",
    "make_http_client",
    "proxy_label",
]
