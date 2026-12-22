"""Anthropic Messages 协议客户端（``/v1/messages``）。"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx2

from stellar.config import LLMConfig
from stellar.core import wire
from stellar.core.billing import BillingMeter, BillingStore, json_usage
from stellar.core.contracts import ChatMessage, EffortProfile, LLMResponse, ToolCall, ToolSpec
from stellar.core.errors import LLMError, LLMTimeout
from stellar.core.logging import get_logger
from stellar.integrations.llm import backoff_seconds, request_meta

_log = get_logger(stage="anthropic")

_MIN_CALL_S = 0.05
_ANTHROPIC_DEFAULT = "https://api.anthropic.com/v1"
_ANTHROPIC_VERSION = "2023-06-01"
_THINKING_BUDGETS: dict[str, int] = {"low": 1024, "high": 8192, "max": 24576}
_STOP_REASONS: dict[str, str] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}
_RESERVED_KEYS = frozenset({"model", "messages", "tools", "tool_choice", "stream"})
_DATA_URL_RE = re.compile(r"^data:(?P<mime>[\w.+-]+/[\w.+-]+);base64,(?P<data>.+)$", re.S)
_CR_RE = re.compile(r"\r\n?")


def _clean(text: str) -> str:
    return _CR_RE.sub("\n", text or "")


def resolve_anthropic_url(base_url: str) -> str:
    """按 base_url 解析完整的 ``/messages`` 请求地址。"""
    base = (base_url or _ANTHROPIC_DEFAULT).strip().rstrip("/")
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def to_anthropic_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    """把 ``ToolSpec`` 转成 Anthropic ``tools`` 数组。"""
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "input_schema": spec.parameters or {"type": "object", "properties": {}},
        }
        for spec in tools
    ]


def _image_block(url: str) -> dict[str, Any] | None:
    match = _DATA_URL_RE.match(url or "")
    if match:
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": match.group("mime"), "data": match.group("data")},
        }
    if url.startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


def to_anthropic_messages(messages: Sequence[ChatMessage]) -> tuple[str | None, list[dict[str, Any]]]:
    """拆出顶层 ``system`` 与严格交替的 ``messages`` 列表。"""
    system: str | None = None
    pending: str | None = None
    result: list[dict[str, Any]] = []

    def _append(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if result and result[-1]["role"] == role:
            result[-1]["content"].extend(blocks)
        else:
            result.append({"role": role, "content": list(blocks)})

    for message in messages:
        if message.role == "system":
            if not message.content.strip():
                continue
            cleaned = _clean(message.content)
            if system is None:
                system = cleaned
            else:
                pending = f"{pending}\n\n{cleaned}" if pending else cleaned
            continue

        if message.role == "tool":
            _append(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": message.tool_call_id or "",
                        "content": _clean(message.content),
                    }
                ],
            )
            continue

        if message.role == "assistant":
            blocks: list[dict[str, Any]] = []
            if message.tool_calls:
                raw_thinking = message.tool_calls[0].extra_content.get("anthropic_thinking")
                if isinstance(raw_thinking, list):
                    blocks.extend(item for item in raw_thinking if isinstance(item, dict))
            if message.content:
                blocks.append({"type": "text", "text": _clean(message.content)})
            for call in message.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.name,
                        "input": call.arguments or {},
                    }
                )
            _append("assistant", blocks)
            continue

        blocks = []
        if pending:
            blocks.append({"type": "text", "text": f"# 本轮系统注入（不是用户说的话）\n{pending}"})
            pending = None
        if message.content:
            blocks.append({"type": "text", "text": _clean(message.content)})
        for url in message.images:
            image = _image_block(url)
            if image is not None:
                blocks.append(image)
        _append("user", blocks)

    if pending:
        _append("user", [{"type": "text", "text": f"# 本轮系统注入（不是用户说的话）\n{pending}"}])

    return system, result


def build_anthropic_request(
    model: str,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolSpec],
    cfg: LLMConfig,
    *,
    effort: EffortProfile | None = None,
) -> dict[str, Any]:
    """组装 ``/v1/messages`` 请求体（纯函数）。"""
    thinking = effort.thinking if effort is not None else cfg.thinking
    level = effort.reasoning_effort if effort is not None else cfg.reasoning_effort
    system, body_messages = to_anthropic_messages(messages)

    request: dict[str, Any] = {
        "model": model,
        "messages": body_messages,
    }
    if system:
        request["system"] = system

    thinking_on = thinking == "enabled" or (thinking is None and bool(level))
    if thinking_on:
        budget = _THINKING_BUDGETS.get(level or "high", _THINKING_BUDGETS["high"])
        request["thinking"] = {"type": "enabled", "budget_tokens": budget}
        request["max_tokens"] = cfg.max_tokens if cfg.max_tokens > budget else budget + 4096
    else:
        request["max_tokens"] = cfg.max_tokens if cfg.max_tokens > 0 else 4096
        request["temperature"] = min(1.0, max(0.0, float(cfg.temperature)))

    if cfg.stop_sequences:
        request["stop_sequences"] = list(cfg.stop_sequences)

    if tools:
        request["tools"] = to_anthropic_tools(tools)
        request["tool_choice"] = {"type": "auto"}

    for key, value in (cfg.extra_body or {}).items():
        if key not in _RESERVED_KEYS:
            request[key] = value
    return request


def parse_anthropic_response(data: Any) -> LLMResponse:
    """把 ``/v1/messages`` 响应解析成 :class:`LLMResponse`（纯函数）。"""
    if not isinstance(data, dict):
        raise LLMError("Anthropic 返回结果不是 JSON 对象")

    content = data.get("content")
    if not isinstance(content, list):
        raise LLMError("Anthropic 返回结果缺少 content")

    texts: list[str] = []
    thoughts: list[str] = []
    raw_thinking: list[dict[str, Any]] = []
    calls: list[ToolCall] = []

    for index, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            text = block.get("text")
            if isinstance(text, str):
                texts.append(text)
        elif kind in {"thinking", "redacted_thinking"}:
            raw_thinking.append(block)
            thought = block.get("thinking")
            if isinstance(thought, str):
                thoughts.append(thought)
        elif kind == "tool_use":
            raw_input = block.get("input")
            calls.append(
                ToolCall(
                    id=str(block.get("id") or f"call_{index}"),
                    name=str(block.get("name") or ""),
                    arguments=raw_input if isinstance(raw_input, dict) else {},
                )
            )

    if raw_thinking and calls:
        calls[0].extra_content["anthropic_thinking"] = raw_thinking

    raw_reason = str(data.get("stop_reason") or "")
    finish_reason = _STOP_REASONS.get(raw_reason, raw_reason.lower() or None)
    return LLMResponse(
        text="".join(texts) or None,
        tool_calls=calls,
        finish_reason=finish_reason,
        reasoning="".join(thoughts) or None,
        usage=json_usage(data, protocol="anthropic"),
    )


def _error_text(response: httpx2.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return (response.text or "")[:200]
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        message = error.get("message") or ""
        return str(message)[:200] or (response.text or "")[:200]
    if isinstance(error, str):
        return error[:200]
    return (response.text or "")[:200]


def _retry_after(response: httpx2.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


class AnthropicClient:
    """Anthropic Messages 协议客户端（``complete()`` 语义与 OpenAI 客户端一致）。"""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str | None = None,
        cfg: LLMConfig | None = None,
        vision_model: str | None = None,
        proxy: str | None = None,
        billing: BillingStore | None = None,
    ) -> None:
        self._model = model
        self._vision_model = (vision_model or "").strip() or None
        self._cfg = cfg or LLMConfig(provider="anthropic")
        self._base = (base_url or _ANTHROPIC_DEFAULT).strip().rstrip("/")
        self._billing = BillingMeter(billing, self._cfg.provider, api_key, self._base, self._cfg.model_dump())
        self._client = httpx2.AsyncClient(
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": _ANTHROPIC_VERSION,
            },
            timeout=self._cfg.timeout_s,
            proxy=proxy or None,
            trust_env=not bool(proxy),
            follow_redirects=True,
            event_hooks={"request": [wire.on_request], "response": [wire.on_response]},
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def base_url_label(self) -> str:
        return urlsplit(self._base).netloc or "default"

    @property
    def request_target(self) -> str:
        return resolve_anthropic_url(self._base)

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec],
        *,
        timeout_s: float,
        effort: EffortProfile | None = None,
    ) -> LLMResponse:
        has_image = any(message.images for message in messages)
        model = self._vision_model if (has_image and self._vision_model) else self._model
        request = build_anthropic_request(model, messages, tools, self._cfg, effort=effort)
        thinking = request.get("thinking") or {}
        meta = request_meta(
            model,
            messages,
            temperature=request.get("temperature"),
            max_tokens=request.get("max_tokens"),
            thinking_budget=thinking.get("budget_tokens"),
            tools=len(request.get("tools") or []),
            stop=len(request.get("stop_sequences") or []) or None,
        )

        budget = max(0.1, float(timeout_s))
        deadline = time.monotonic() + budget
        attempts = 1 + max(0, int(self._cfg.max_retries))
        last_error: Exception = LLMTimeout(f"Anthropic 调用超时（timeout_s={timeout_s}）")
        url = self.request_target
        wire_data, wire_token = wire.start(url)
        try:
            for attempt in range(1, attempts + 1):
                remaining = deadline - time.monotonic()
                if remaining <= _MIN_CALL_S:
                    break

                hint: float | None = None
                wire.begin_attempt()
                attempt_started = time.monotonic()
                try:
                    with self._billing.attempt(model, attempt, vision=has_image) as charge:
                        response = await asyncio.wait_for(
                            self._client.post(url, json=request, timeout=remaining),
                            timeout=remaining,
                        )
                        if response.status_code == 200:
                            try:
                                data = response.json()
                            except ValueError:
                                data = None
                            charge.finish(
                                usage=json_usage(data, protocol="anthropic") if isinstance(data, dict) else {}
                            )
                        elif 400 <= response.status_code < 500 and response.status_code != 408:
                            charge.finish(status="rejected")
                except (TimeoutError, httpx2.TimeoutException):
                    last_error = LLMTimeout(f"Anthropic 调用超时（timeout_s={timeout_s}）")
                    reason = "timeout"
                except httpx2.TransportError as exc:
                    last_error = LLMError(f"Anthropic 连接失败：{type(exc).__name__}: {exc}")
                    reason = "connection"
                except Exception as exc:
                    failure = LLMError(f"Anthropic 调用失败：{type(exc).__name__}: {exc}")
                    wire.close_attempt(
                        attempt,
                        ms=int((time.monotonic() - attempt_started) * 1000),
                        error=type(exc).__name__,
                    )
                    wire.attach(failure, wire_data)
                    raise failure from exc
                else:
                    status = response.status_code
                    if status == 200:
                        try:
                            payload = response.json()
                        except ValueError as exc:
                            failure = LLMError(f"Anthropic 响应不是 JSON：{exc}")
                            wire.close_attempt(
                                attempt,
                                ms=int((time.monotonic() - attempt_started) * 1000),
                                error="bad_json",
                            )
                            wire.attach(failure, wire_data)
                            raise failure from exc
                        parsed = parse_anthropic_response(payload)
                        parsed.model = model
                        parsed.endpoint = self.base_url_label
                        parsed.attempts = attempt
                        parsed.request = meta
                        wire.close_attempt(attempt, ms=int((time.monotonic() - attempt_started) * 1000))
                        parsed.wire = wire_data
                        return parsed
                    if status == 429:
                        last_error = LLMError(f"Anthropic 接口限流：{_error_text(response)}")
                        reason, hint = "rate_limit", _retry_after(response)
                    elif status >= 500:
                        last_error = LLMError(f"Anthropic 服务端错误（HTTP {status}）：{_error_text(response)}")
                        reason = "server_error"
                    else:
                        failure = LLMError(f"Anthropic 接口错误（HTTP {status}）：{_error_text(response)}")
                        wire.close_attempt(
                            attempt,
                            ms=int((time.monotonic() - attempt_started) * 1000),
                            error=f"http_{status}",
                        )
                        wire.attach(failure, wire_data)
                        raise failure

                wire.close_attempt(attempt, ms=int((time.monotonic() - attempt_started) * 1000), error=reason)
                if attempt >= attempts:
                    _log.error(f"anthropic failed attempts={attempt}/{attempts} reason={reason}")
                    break

                backoff = backoff_seconds(attempt, self._cfg.retry_base_s, deadline - time.monotonic(), hint=hint)
                if backoff <= 0:
                    _log.warning(
                        f"anthropic retry skipped reason={reason} attempt={attempt}/{attempts} "
                        f"budget_left={deadline - time.monotonic():.2f}s"
                    )
                    break
                _log.warning(
                    f"anthropic retry attempt={attempt}/{attempts} reason={reason} "
                    f"backoff={backoff:.2f}s budget_left={deadline - time.monotonic():.2f}s"
                )
                await asyncio.sleep(backoff)

            wire.attach(last_error, wire_data)
            raise last_error
        finally:
            wire.finish(wire_token)

    async def aclose(self) -> None:
        try:
            await self._client.aclose()
        except Exception as exc:
            _log.warning(f"关闭 Anthropic 客户端时出错：{type(exc).__name__}: {exc}")


__all__ = [
    "AnthropicClient",
    "build_anthropic_request",
    "parse_anthropic_response",
    "resolve_anthropic_url",
    "to_anthropic_messages",
    "to_anthropic_tools",
]
