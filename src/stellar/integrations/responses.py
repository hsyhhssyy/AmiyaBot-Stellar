"""OpenAI Responses 协议客户端（``/v1/responses``）。"""

from __future__ import annotations

import asyncio
import json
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
from stellar.integrations.llm import _parse_arguments, backoff_seconds, request_meta

_log = get_logger(stage="responses")

_MIN_CALL_S = 0.05
_OPENAI_DEFAULT = "https://api.openai.com/v1"
_EFFORT_MAP: dict[str, str] = {"low": "low", "high": "high", "max": "high"}
_INCOMPLETE_REASONS: dict[str, str] = {"max_output_tokens": "length", "content_filter": "content_filter"}
_RESERVED_KEYS = frozenset({"model", "input", "tools", "tool_choice", "stream"})
_CR_RE = re.compile(r"\r\n?")


def _clean(text: str) -> str:
    return _CR_RE.sub("\n", text or "")


def resolve_responses_url(base_url: str) -> str:
    """按 base_url 解析完整的 ``/responses`` 请求地址。"""
    base = (base_url or _OPENAI_DEFAULT).strip().rstrip("/")
    return base if base.endswith("/responses") else f"{base}/responses"


def to_responses_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    """Responses API 使用扁平化的工具定义，不套 ``function`` 外壳。"""
    return [
        {
            "type": "function",
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
        }
        for spec in tools
    ]


def to_responses_input(messages: Sequence[ChatMessage]) -> tuple[str | None, list[dict[str, Any]]]:
    """拆出首条 ``instructions`` 与 ``input`` 条目列表。"""
    instructions: str | None = None
    items: list[dict[str, Any]] = []

    for message in messages:
        if message.role == "system":
            if not message.content.strip():
                continue
            cleaned = _clean(message.content)
            if instructions is None:
                instructions = cleaned
            else:
                items.append({"role": "system", "content": cleaned})
            continue

        if message.role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.tool_call_id or "",
                    "output": _clean(message.content),
                }
            )
            continue

        if message.role == "assistant":
            if message.tool_calls:
                raw_reasoning = message.tool_calls[0].extra_content.get("responses_reasoning")
                if isinstance(raw_reasoning, list):
                    items.extend(entry for entry in raw_reasoning if isinstance(entry, dict))
                if message.content:
                    items.append({"role": "assistant", "content": _clean(message.content)})
                for call in message.tool_calls:
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": call.id,
                            "name": call.name,
                            "arguments": json.dumps(call.arguments, ensure_ascii=False),
                        }
                    )
            elif message.content:
                items.append({"role": "assistant", "content": _clean(message.content)})
            continue

        if message.images:
            parts: list[dict[str, Any]] = []
            if message.content:
                parts.append({"type": "input_text", "text": _clean(message.content)})
            parts.extend({"type": "input_image", "image_url": url} for url in message.images)
            items.append({"role": "user", "content": parts})
        else:
            items.append({"role": "user", "content": _clean(message.content)})

    return instructions, items


def build_responses_request(
    model: str,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolSpec],
    cfg: LLMConfig,
    *,
    effort: EffortProfile | None = None,
) -> dict[str, Any]:
    """组装 ``/v1/responses`` 请求体（纯函数）。"""
    thinking = effort.thinking if effort is not None else cfg.thinking
    level = effort.reasoning_effort if effort is not None else cfg.reasoning_effort
    instructions, items = to_responses_input(messages)

    request: dict[str, Any] = {
        "model": model,
        "input": items,
    }
    if instructions:
        request["instructions"] = instructions
    if cfg.max_tokens > 0:
        request["max_output_tokens"] = cfg.max_tokens

    reasoning_on = thinking != "disabled" and (bool(level) or thinking == "enabled")
    if reasoning_on:
        request["reasoning"] = {"effort": _EFFORT_MAP.get(level or "high", "high")}
    else:
        request["temperature"] = cfg.temperature

    if tools:
        request["tools"] = to_responses_tools(tools)
        request["tool_choice"] = "auto"

    for key, value in (cfg.extra_body or {}).items():
        if key not in _RESERVED_KEYS:
            request[key] = value
    return request


def parse_responses_response(data: Any) -> LLMResponse:
    """把 ``/v1/responses`` 响应解析成 :class:`LLMResponse`（纯函数）。"""
    if not isinstance(data, dict):
        raise LLMError("Responses 返回结果不是 JSON 对象")

    status = str(data.get("status") or "").lower()
    error = data.get("error")
    if status == "failed" or error:
        message = error.get("message") if isinstance(error, dict) else error
        raise LLMError(f"Responses 请求失败：{message or status}")

    output = data.get("output")
    if not isinstance(output, list):
        raise LLMError("Responses 返回结果缺少 output")

    texts: list[str] = []
    summaries: list[str] = []
    raw_reasoning: list[dict[str, Any]] = []
    calls: list[ToolCall] = []

    for index, item in enumerate(output):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "message":
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") in {"output_text", "text"} and isinstance(part.get("text"), str):
                    texts.append(part["text"])
        elif kind == "reasoning":
            raw_reasoning.append(item)
            for part in item.get("summary") or []:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    summaries.append(part["text"])
        elif kind == "function_call":
            name = str(item.get("name") or "")
            call_id = str(item.get("call_id") or item.get("id") or f"call_{index}")
            calls.append(
                ToolCall(
                    id=call_id,
                    name=name,
                    arguments=_parse_arguments(item.get("arguments"), name),
                )
            )

    if raw_reasoning and calls:
        calls[0].extra_content["responses_reasoning"] = raw_reasoning

    if calls:
        finish_reason: str | None = "tool_calls"
    elif status == "incomplete":
        reason = str((data.get("incomplete_details") or {}).get("reason") or "").lower()
        finish_reason = _INCOMPLETE_REASONS.get(reason, reason or "length")
    elif status == "completed":
        finish_reason = "stop"
    else:
        finish_reason = status or None

    return LLMResponse(
        text="".join(texts) or None,
        tool_calls=calls,
        finish_reason=finish_reason,
        reasoning="".join(summaries) or None,
        usage=json_usage(data, protocol="responses"),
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


class ResponsesClient:
    """OpenAI Responses 协议客户端（``complete()`` 语义与 OpenAI 客户端一致）。"""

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
        self._cfg = cfg or LLMConfig(provider="responses")
        self._base = (base_url or _OPENAI_DEFAULT).strip().rstrip("/")
        self._billing = BillingMeter(billing, self._cfg.provider, api_key, self._base, self._cfg.model_dump())
        self._client = httpx2.AsyncClient(
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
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
        return resolve_responses_url(self._base)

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
        request = build_responses_request(model, messages, tools, self._cfg, effort=effort)
        reasoning = request.get("reasoning") or {}
        meta = request_meta(
            model,
            messages,
            temperature=request.get("temperature"),
            max_output_tokens=request.get("max_output_tokens"),
            reasoning_effort=reasoning.get("effort"),
            tools=len(request.get("tools") or []),
            tool_choice=request.get("tool_choice"),
        )

        budget = max(0.1, float(timeout_s))
        deadline = time.monotonic() + budget
        attempts = 1 + max(0, int(self._cfg.max_retries))
        last_error: Exception = LLMTimeout(f"Responses 调用超时（timeout_s={timeout_s}）")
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
                                usage=json_usage(data, protocol="responses") if isinstance(data, dict) else {}
                            )
                        elif 400 <= response.status_code < 500 and response.status_code != 408:
                            charge.finish(status="rejected")
                except (TimeoutError, httpx2.TimeoutException):
                    last_error = LLMTimeout(f"Responses 调用超时（timeout_s={timeout_s}）")
                    reason = "timeout"
                except httpx2.TransportError as exc:
                    last_error = LLMError(f"Responses 连接失败：{type(exc).__name__}: {exc}")
                    reason = "connection"
                except Exception as exc:
                    failure = LLMError(f"Responses 调用失败：{type(exc).__name__}: {exc}")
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
                            failure = LLMError(f"Responses 响应不是 JSON：{exc}")
                            wire.close_attempt(
                                attempt,
                                ms=int((time.monotonic() - attempt_started) * 1000),
                                error="bad_json",
                            )
                            wire.attach(failure, wire_data)
                            raise failure from exc
                        parsed = parse_responses_response(payload)
                        parsed.model = model
                        parsed.endpoint = self.base_url_label
                        parsed.attempts = attempt
                        parsed.request = meta
                        wire.close_attempt(attempt, ms=int((time.monotonic() - attempt_started) * 1000))
                        parsed.wire = wire_data
                        return parsed
                    if status == 429:
                        last_error = LLMError(f"Responses 接口限流：{_error_text(response)}")
                        reason, hint = "rate_limit", _retry_after(response)
                    elif status >= 500:
                        last_error = LLMError(f"Responses 服务端错误（HTTP {status}）：{_error_text(response)}")
                        reason = "server_error"
                    else:
                        failure = LLMError(f"Responses 接口错误（HTTP {status}）：{_error_text(response)}")
                        wire.close_attempt(
                            attempt,
                            ms=int((time.monotonic() - attempt_started) * 1000),
                            error=f"http_{status}",
                        )
                        wire.attach(failure, wire_data)
                        raise failure

                wire.close_attempt(attempt, ms=int((time.monotonic() - attempt_started) * 1000), error=reason)
                if attempt >= attempts:
                    _log.error(f"responses failed attempts={attempt}/{attempts} reason={reason}")
                    break

                backoff = backoff_seconds(attempt, self._cfg.retry_base_s, deadline - time.monotonic(), hint=hint)
                if backoff <= 0:
                    _log.warning(
                        f"responses retry skipped reason={reason} attempt={attempt}/{attempts} "
                        f"budget_left={deadline - time.monotonic():.2f}s"
                    )
                    break
                _log.warning(
                    f"responses retry attempt={attempt}/{attempts} reason={reason} "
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
            _log.warning(f"关闭 Responses 客户端时出错：{type(exc).__name__}: {exc}")


__all__ = [
    "ResponsesClient",
    "build_responses_request",
    "parse_responses_response",
    "resolve_responses_url",
    "to_responses_input",
    "to_responses_tools",
]
