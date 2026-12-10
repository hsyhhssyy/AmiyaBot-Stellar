"""HTTP 报文采集：一次外部调用到底发了什么、收回了什么。

为什么单独成模块：两个 LLM 客户端（OpenAI 兼容 / Gemini）走的是同一套 httpx，
但一个经过 SDK、一个直接 post。报文采集必须挂在 httpx 的 event hooks 上，
否则只能拿到 SDK 解析后的字段——排障时最缺的恰恰是「原始请求与响应」。

三条约束：

1. **按调用隔离**：采集器放在 ``ContextVar`` 里，不走实例属性。同一个客户端会被
   多个会话并发使用，实例属性一定会串数据。
2. **凭据不进记录**：请求头的 Authorization / x-goog-api-key / Cookie 一律打码；
   URL 去掉查询串与 fragment（key 常放在那里）。
3. **体积有上限**：请求体里就是完整 messages，原样存会让一条记录上兆；
   头和体都截断，并注明原来多少字。

拿不到的东西不编造：MCP 走官方 SDK，只有 JSON-RPC 级信息，就记那一层。
"""

from __future__ import annotations

import json
from contextvars import ContextVar, Token
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# 单个 body 的保留长度：够看清请求结构，又不至于让一次调用吃掉整条记录预算
WIRE_BODY_LIMIT = 6_000
WIRE_HEADER_LIMIT = 300
# 头部里这几类必须打码（大小写不敏感）
_REDACT = frozenset(
    {
        "authorization",
        "x-goog-api-key",
        "x-api-key",
        "api-key",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-qwen-dashscope-apikey",
    }
)

_wire: ContextVar[dict[str, Any] | None] = ContextVar("stellar_wire", default=None)


def safe_url(raw: str) -> str:
    """去掉查询串与 fragment 再记录：凭据常挂在 ``?key=`` 上。"""
    try:
        parts = urlsplit(str(raw))
    except ValueError:
        return str(raw)
    if not parts.scheme:
        return str(raw)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def redact_headers(headers: Any) -> dict[str, str]:
    """复制一份请求/响应头，敏感项打码。"""
    out: dict[str, str] = {}
    try:
        items = headers.items()
    except AttributeError:
        return out
    for key, value in items:
        text = str(value)
        if key.lower() in _REDACT:
            out[key] = "***"
        elif len(text) > WIRE_HEADER_LIMIT:
            out[key] = f"{text[:WIRE_HEADER_LIMIT]}…（{len(text)} 字符）"
        else:
            out[key] = text
    return out


def _clip_body(raw: bytes | str) -> tuple[int, str]:
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    if len(text) <= WIRE_BODY_LIMIT:
        return len(text), text
    return len(text), f"{text[:WIRE_BODY_LIMIT]}…（截断 {len(text) - WIRE_BODY_LIMIT} 字）"


def clip_text(text: str) -> tuple[int, str]:
    """按 body 上限截断任意文本，返回 ``(原长, 截断后)``。"""
    return _clip_body(text)


def start(target: str = "") -> tuple[dict[str, Any], Token]:
    """开始采集一次调用；返回 ``(wire, token)``，结束时用 :func:`finish` 复位。"""
    wire: dict[str, Any] = {"target": safe_url(target), "attempts": []}
    return wire, _wire.set(wire)


def finish(token: Token) -> None:
    """复位采集上下文（必须与 :func:`start` 成对，否则会串到下一条消息）。"""
    _wire.reset(token)


def current() -> dict[str, Any] | None:
    """当前协程正在采集的 wire；没有采集时返回 ``None``。"""
    return _wire.get()


def begin_attempt() -> None:
    """标记一次新的尝试：hooks 写的报文归到这一个 attempt 上。"""
    wire = current()
    if wire is not None:
        wire["pending"] = {}


async def on_request(request: Any) -> None:
    """httpx 请求钩子：记方法、URL、头与体（体读取是幂等的，SDK 仍能正常发送）。"""
    wire = current()
    if wire is None:
        return
    body = b""
    try:
        body = await request.aread()
    except Exception:  # 流式请求读不到体：记个 None，不编造
        body = b""
    size, text = _clip_body(body)
    pending = wire.setdefault("pending", {})
    pending["request"] = {
        "method": request.method,
        "url": safe_url(str(request.url)),
        "headers": redact_headers(request.headers),
        "body_chars": size,
        "body": text,
    }


async def on_response(response: Any) -> None:
    """httpx 响应钩子：记状态、头与体（``aread`` 之后 SDK 仍可正常解析）。"""
    wire = current()
    if wire is None:
        return
    try:
        await response.aread()
        raw = response.content
    except Exception:
        raw = b""
    size, text = _clip_body(raw)
    pending = wire.setdefault("pending", {})
    pending["response"] = {
        "status": int(response.status_code),
        "url": safe_url(str(response.url)),
        "headers": redact_headers(response.headers),
        "body_chars": size,
        "body": text,
    }


def close_attempt(attempt: int, *, ms: int = 0, error: str = "") -> None:
    """收尾一次尝试：把 pending 提升为本次调用与 attempts 里的记录。

    ``attempts`` 只留摘要（状态/地址/耗时/错误），完整报文只保留最后一次——
    重试三次就存三份 body，一条记录会被同一个请求撑爆。
    """
    wire = current()
    if wire is None:
        return
    pending = wire.pop("pending", {}) or {}
    request = pending.get("request") or {}
    response = pending.get("response") or {}
    wire["request"] = request
    wire["response"] = response
    wire["attempts"].append(
        {
            "attempt": attempt,
            "ms": ms,
            "status": response.get("status"),
            "url": request.get("url") or response.get("url") or "",
            "method": request.get("method") or "",
            "error": error,
        }
    )


def attach(exc: BaseException, wire: dict[str, Any] | None) -> None:
    """把报文挂到异常上：失败时也要能看到请求与响应（401/超时最需要）。"""
    if wire is not None:
        try:
            exc.wire = wire  # type: ignore[attr-defined]
        except Exception:  # 极少数异常禁止设属性
            pass


def wire_of(exc: BaseException) -> dict[str, Any] | None:
    """取异常上挂的报文（没有则 ``None``）。"""
    value = getattr(exc, "wire", None)
    return value if isinstance(value, dict) else None


def json_body(data: Any) -> str:
    """把请求体（dict）压成可读文本，给没有 httpx 的调用方（MCP）用。"""
    try:
        return json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(data)


__all__ = [
    "WIRE_BODY_LIMIT",
    "attach",
    "begin_attempt",
    "clip_text",
    "close_attempt",
    "current",
    "finish",
    "json_body",
    "on_request",
    "on_response",
    "redact_headers",
    "safe_url",
    "start",
    "wire_of",
]
