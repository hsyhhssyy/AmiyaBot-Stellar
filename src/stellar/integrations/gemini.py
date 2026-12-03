"""Gemini 原生协议客户端（``/v1beta/models/{model}:generateContent``）。

为什么不复用 ``OpenAICompatibleClient``：AstraFlow 的 Gemini 只在原生协议上提供
（``/v1/chat/completions`` 的模型目录里没有 gemini-*），请求体是
``contents`` / ``parts`` / ``functionDeclarations`` 而非 ``messages`` / ``tools``，
两者只能各自组装。

与 OpenAI 那条链路保持一致的三件事：

- **重试策略**：429 / 5xx / 连接失败 / 超时重试，4xx 立刻失败（同一份错误再花一次钱）；
  总预算由调用方给的 ``timeout_s`` 夹住，重试绝不突破它。
- **思考档位**：``effort`` 覆盖本次调用的 ``thinking`` / ``reasoning_effort``，
  Gemini 侧落到 ``generationConfig.thinkingConfig.thinkingBudget``。
- **错误类型**：只抛 :class:`LLMTimeout` / :class:`LLMError`，用户文案由上层映射。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx2

from stellar.config import LLMConfig
from stellar.core.billing import BillingMeter, BillingStore
from stellar.core.contracts import ChatMessage, EffortProfile, LLMResponse, ToolCall, ToolSpec
from stellar.core.errors import LLMError, LLMTimeout
from stellar.core.logging import get_logger
from stellar.integrations.llm import backoff_seconds, request_meta

_log = get_logger(stage="gemini")

# 退避至少留这么多秒给真正的调用（与 llm.py 同义）
_MIN_CALL_S = 0.05

# 思考档位 → thinkingBudget。数字取 Gemini 2.5 的合法区间中段：
# low 够快、high 是默认体感、max 顶到接近 2.5-pro 的上限。
_THINKING_BUDGETS: dict[str, int] = {"low": 1024, "high": 8192, "max": 24576}

# 响应里的 finishReason → 内部用语（只影响记录页展示）
_FINISH_REASONS: dict[str, str] = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "BLOCKLIST": "content_filter",
    "SPII": "content_filter",
    "MALFORMED_FUNCTION_CALL": "error",
    "OTHER": "stop",
}

_DATA_URL_RE = re.compile(r"^data:(?P<mime>[\w.+-]+/[\w.+-]+);base64,(?P<data>.+)$", re.S)
_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_CR_RE = re.compile(r"\r\n?")

# Gemini 的 Schema 是 OpenAPI 3.0 的子集：多出来的键（MCP 常见的
# additionalProperties / $schema / examples）会让整个请求 400，所以按白名单裁剪。
_SCHEMA_KEYS = frozenset(
    {
        "type",
        "format",
        "title",
        "description",
        "nullable",
        "enum",
        "items",
        "properties",
        "required",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "anyOf",
        "propertyOrdering",
        "default",
    }
)


def _clean(text: str) -> str:
    """把 \\r\\n 归一成 \\n（与 OpenAI 请求侧同一处理）。"""
    return _CR_RE.sub("\n", text or "")


def clean_schema(node: Any) -> Any:
    """递归裁掉 Gemini 不认的 JSON Schema 键。"""
    if isinstance(node, list):
        return [clean_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    cleaned: dict[str, Any] = {}
    for key, value in node.items():
        if key not in _SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            cleaned["properties"] = {name: clean_schema(sub) for name, sub in value.items()}
        elif key in ("items", "anyOf"):
            cleaned[key] = clean_schema(value)
        else:
            cleaned[key] = value
    return cleaned


def to_gemini_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    """``ToolSpec`` → ``tools[].functionDeclarations[]``（空列表表示不给工具）。"""
    if not tools:
        return []
    return [
        {
            "functionDeclarations": [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": clean_schema(spec.parameters),
                }
                for spec in tools
            ]
        }
    ]


def _image_part(url: str) -> dict[str, Any] | None:
    """图片引用 → ``inlineData``（data URL）或 ``fileData``（公网 URL）。"""
    match = _DATA_URL_RE.match(url or "")
    if match:
        return {"inlineData": {"mimeType": match.group("mime"), "data": match.group("data")}}
    if url.startswith(("http://", "https://")):
        name = urlsplit(url).path.rsplit("/", 1)[-1]
        suffix = f".{name.rsplit('.', 1)[-1].lower()}" if "." in name else ""
        return {"fileData": {"fileUri": url, "mimeType": _MIME_BY_SUFFIX.get(suffix, "image/jpeg")}}
    return None


def _function_response(message: ChatMessage) -> dict[str, Any]:
    """工具结果 → ``functionResponse``。Gemini 靠**函数名**配对，不认 call id。"""
    return {
        "functionResponse": {
            "name": message.name or "tool",
            "response": {"result": _clean(message.content)},
        }
    }


def to_gemini_contents(messages: Sequence[ChatMessage]) -> tuple[str | None, list[dict[str, Any]]]:
    """拆出 system 指令与 ``contents``（纯函数，便于离线测试）。

    ``tool`` 结果的 role 在 Gemini 里是 ``user``；连续多条结果合成一个回合，
    才能与上一轮的多个 ``functionCall`` 一一对上。
    """
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []

    for message in messages:
        if message.role == "system":
            if message.content.strip():
                system_parts.append(message.content)
            continue

        if message.role == "tool":
            part = _function_response(message)
            last = contents[-1] if contents else None
            if last is not None and last.get("role") == "user" and last.get("_tool_turn"):
                last["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part], "_tool_turn": True})
            continue

        if message.role == "assistant":
            parts: list[dict[str, Any]] = []
            if message.content:
                parts.append({"text": _clean(message.content)})
            for call in message.tool_calls:
                part: dict[str, Any] = {"functionCall": {"name": call.name, "args": call.arguments or {}}}
                # Gemini 3 的 thoughtSignature 必须原样带回，缺了 400
                signature = call.extra_content.get("thoughtSignature") or call.extra_content.get("thought_signature")
                if signature:
                    part["thoughtSignature"] = signature
                parts.append(part)
            if parts:
                contents.append({"role": "model", "parts": parts})
            continue

        parts = []
        if message.content:
            parts.append({"text": _clean(message.content)})
        for url in message.images:
            image = _image_part(url)
            if image is not None:
                parts.append(image)
        if parts:
            contents.append({"role": "user", "parts": parts})

    # _tool_turn 只是合并标记，不能进请求体
    for item in contents:
        item.pop("_tool_turn", None)

    system = "\n\n".join(system_parts) or None
    return system, contents


def build_generate_request(
    cfg: LLMConfig,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolSpec],
    *,
    effort: EffortProfile | None = None,
) -> dict[str, Any]:
    """组装 ``:generateContent`` 请求体（纯函数）。

    ``effort`` 非 ``None`` 时完全接管思考两项（与 OpenAI 侧语义一致）。
    ``temperature`` 原样发送：Gemini 3/4 建议保持 1.0，配低了容易进循环。
    """
    thinking = effort.thinking if effort is not None else cfg.thinking
    level = effort.reasoning_effort if effort is not None else cfg.reasoning_effort

    system, contents = to_gemini_contents(messages)
    request: dict[str, Any] = {"contents": contents}
    if system:
        request["systemInstruction"] = {"parts": [{"text": system}]}

    generation: dict[str, Any] = {"temperature": cfg.temperature}
    if cfg.max_tokens > 0:
        generation["maxOutputTokens"] = cfg.max_tokens
    if cfg.stop_sequences:
        # Gemini 最多 5 条 stopSequences
        generation["stopSequences"] = list(cfg.stop_sequences)[:5]

    thinking_config: dict[str, Any] = {}
    if thinking == "disabled":
        thinking_config["thinkingBudget"] = 0
    elif level:
        thinking_config["thinkingBudget"] = _THINKING_BUDGETS.get(level, _THINKING_BUDGETS["high"])
    if thinking_config:
        generation["thinkingConfig"] = thinking_config

    request["generationConfig"] = generation

    declarations = to_gemini_tools(tools)
    if declarations:
        request["tools"] = declarations
        request["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
    return request


def _parse_usage(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    usage: dict[str, int] = {}
    for source, target in (
        ("promptTokenCount", "prompt_tokens"),
        ("candidatesTokenCount", "completion_tokens"),
        ("totalTokenCount", "total_tokens"),
    ):
        value = raw.get(source)
        if isinstance(value, int):
            usage[target] = value
    if isinstance(cached := raw.get("cachedContentTokenCount"), int):
        usage["cache_hit_tokens"] = cached
        if "prompt_tokens" in usage:
            usage["cache_miss_tokens"] = max(0, usage["prompt_tokens"] - cached)
    if isinstance(thoughts := raw.get("thoughtsTokenCount"), int):
        usage["reasoning_tokens"] = thoughts
        usage["completion_tokens"] = usage.get("completion_tokens", 0) + thoughts
    return usage


def parse_generate_response(data: Any) -> LLMResponse:
    """把 ``:generateContent`` 的响应解析成 :class:`LLMResponse`（纯函数）。"""
    if not isinstance(data, dict):
        raise LLMError("Gemini 返回结果不是 JSON 对象")

    candidates = data.get("candidates") or []
    if not candidates:
        blocked = (data.get("promptFeedback") or {}).get("blockReason")
        if blocked:
            raise LLMError(f"Gemini 请求被拦截：{blocked}")
        raise LLMError("Gemini 返回结果缺少 candidates")

    candidate = candidates[0] or {}
    parts = (candidate.get("content") or {}).get("parts") or []

    texts: list[str] = []
    thoughts: list[str] = []
    calls: list[ToolCall] = []
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        call = part.get("functionCall")
        if isinstance(call, dict):
            extra: dict[str, Any] = {}
            signature = part.get("thoughtSignature")
            if signature:
                extra["thoughtSignature"] = signature
            arguments = call.get("args")
            calls.append(
                ToolCall(
                    id=str(call.get("id") or f"call_{index}"),
                    name=str(call.get("name") or ""),
                    arguments=arguments if isinstance(arguments, dict) else {},
                    extra_content=extra,
                )
            )
            continue
        text = part.get("text")
        if isinstance(text, str):
            (thoughts if part.get("thought") else texts).append(text)

    reason = str(candidate.get("finishReason") or "").upper()
    text = "".join(texts)
    return LLMResponse(
        text=text or None,
        tool_calls=calls,
        finish_reason=_FINISH_REASONS.get(reason, reason.lower() or None),
        reasoning="".join(thoughts) or None,
        usage=_parse_usage(data.get("usageMetadata")),
    )


def _error_text(response: httpx2.Response) -> str:
    """从错误响应里抠出 ``error.message``；抠不到就用原文截断。"""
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


class GeminiClient:
    """Gemini 原生协议客户端（``complete()`` 语义与 OpenAI 客户端一致）。"""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        cfg: LLMConfig | None = None,
        vision_model: str | None = None,
        proxy: str | None = None,
        billing: BillingStore | None = None,
    ) -> None:
        self._model = model
        self._vision_model = (vision_model or "").strip() or None
        self._cfg = cfg or LLMConfig()
        self._base = (base_url or "").rstrip("/")
        self._billing = BillingMeter(billing, self._cfg.provider, api_key, self._base, self._cfg.model_dump())
        headers = {
            "Content-Type": "application/json",
            # 两家都要：AstraFlow 认 Bearer，官方 Gemini 认 x-goog-api-key
            "Authorization": f"Bearer {api_key}",
            "x-goog-api-key": api_key,
        }
        # 配了显式代理就关掉 trust_env，避免环境变量再插一脚（与 llm.py 同因）
        self._client = (
            httpx2.AsyncClient(headers=headers, timeout=self._cfg.timeout_s, proxy=proxy, trust_env=False)
            if proxy
            else httpx2.AsyncClient(headers=headers, timeout=self._cfg.timeout_s)
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def base_url_label(self) -> str:
        """端点主机名（日志只打 host：完整 URL 可能带查询串里的凭据）。"""
        return urlsplit(self._base).netloc or "default"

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
        request = build_generate_request(self._cfg, messages, tools, effort=effort)
        url = f"{self._base}/models/{model}:generateContent"
        generation = request.get("generationConfig") or {}
        thinking = generation.get("thinkingConfig") or {}
        meta = request_meta(
            model,
            messages,
            temperature=generation.get("temperature"),
            max_output_tokens=generation.get("maxOutputTokens"),
            thinking_budget=thinking.get("thinkingBudget"),
            tools=len(request.get("tools") or []),
            function_calling=(request.get("toolConfig") or {}).get("functionCallingConfig", {}).get("mode"),
            stop=len(generation.get("stopSequences") or []) or None,
        )

        budget = max(0.1, float(timeout_s))
        deadline = time.monotonic() + budget
        attempts = 1 + max(0, int(self._cfg.max_retries))
        last_error: Exception = LLMTimeout(f"Gemini 调用超时（timeout_s={timeout_s}）")

        for attempt in range(1, attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= _MIN_CALL_S:
                break

            hint: float | None = None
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
                        charge.finish(usage=_parse_usage(data.get("usageMetadata") if isinstance(data, dict) else None))
                    elif 400 <= response.status_code < 500 and response.status_code != 408:
                        charge.finish(status="rejected")
            except (TimeoutError, httpx2.TimeoutException):
                last_error = LLMTimeout(f"Gemini 调用超时（timeout_s={timeout_s}）")
                reason = "timeout"
            except httpx2.TransportError as exc:
                last_error = LLMError(f"Gemini 连接失败：{type(exc).__name__}: {exc}")
                reason = "connection"
            except Exception as exc:  # 兜底成统一异常类型，上层据此回话
                raise LLMError(f"Gemini 调用失败：{type(exc).__name__}: {exc}") from exc
            else:
                status = response.status_code
                if status == 200:
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        raise LLMError(f"Gemini 响应不是 JSON：{exc}") from exc
                    parsed = parse_generate_response(payload)
                    parsed.model = model
                    parsed.endpoint = self.base_url_label
                    parsed.attempts = attempt
                    parsed.request = meta
                    return parsed
                if status == 429:
                    last_error = LLMError(f"Gemini 接口限流：{_error_text(response)}")
                    reason, hint = "rate_limit", _retry_after(response)
                elif status >= 500:
                    last_error = LLMError(f"Gemini 服务端错误（HTTP {status}）：{_error_text(response)}")
                    reason = "server_error"
                else:
                    # 4xx：参数错、鉴权失败、模型不存在。重试不会改变结果。
                    raise LLMError(f"Gemini 接口错误（HTTP {status}）：{_error_text(response)}")

            if attempt >= attempts:
                _log.error(f"gemini failed attempts={attempt}/{attempts} reason={reason}")
                break

            backoff = backoff_seconds(attempt, self._cfg.retry_base_s, deadline - time.monotonic(), hint=hint)
            if backoff <= 0:
                _log.warning(
                    f"gemini retry skipped reason={reason} attempt={attempt}/{attempts} "
                    f"budget_left={deadline - time.monotonic():.2f}s"
                )
                break
            _log.warning(
                f"gemini retry attempt={attempt}/{attempts} reason={reason} "
                f"backoff={backoff:.2f}s budget_left={deadline - time.monotonic():.2f}s"
            )
            await asyncio.sleep(backoff)

        raise last_error

    async def aclose(self) -> None:
        """关闭底层连接池（吞掉关闭期异常）。"""
        try:
            await self._client.aclose()
        except Exception as exc:  # 关闭失败不应影响退出流程
            _log.warning(f"关闭 Gemini 客户端时出错：{type(exc).__name__}: {exc}")


__all__ = [
    "GeminiClient",
    "build_generate_request",
    "clean_schema",
    "parse_generate_response",
    "to_gemini_contents",
    "to_gemini_tools",
]
