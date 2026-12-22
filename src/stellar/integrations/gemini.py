"""Gemini 原生协议客户端（``/v1beta/models/{model}:generateContent``）。

为什么不复用 ``OpenAICompatibleClient``：官方 Gemini 与 AstraFlow 等网关的原生协议
请求体是 ``contents`` / ``parts`` / ``functionDeclarations`` 而非 ``messages`` / ``tools``，
两者只能各自组装（``provider == "gemini"`` 时走本客户端）。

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
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2

from stellar.config import LLMConfig
from stellar.core import wire
from stellar.core.billing import BillingMeter, BillingStore
from stellar.core.contracts import ChatMessage, EffortProfile, LLMResponse, ToolCall, ToolSpec
from stellar.core.errors import LLMError, LLMTimeout
from stellar.core.logging import get_logger
from stellar.integrations.gemini_cache import CacheStore, GeminiCache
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

    **只有第一条 system 进 ``systemInstruction``**：它是跨轮次逐字节稳定的前缀，
    显式缓存与隐式前缀缓存都只认它。其后的 system（本轮段：日期/群风格/群记忆/
    群近况）原位折进紧随其后的 user——拼进 ``systemInstruction`` 会让前缀每轮
    从第一个字节起就分叉，后面整段历史都重新计费。

    ``tool`` 结果的 role 在 Gemini 里是 ``user``；连续多条结果合成一个回合，
    才能与上一轮的多个 ``functionCall`` 一一对上。
    """
    system: str | None = None
    contents: list[dict[str, Any]] = []
    # 历史之后、本轮 user 之前的 system（本轮段）；遇到 user 时挂到它前面
    pending: str | None = None

    for message in messages:
        if message.role == "system":
            if not message.content.strip():
                continue
            if system is None:
                system = message.content
            else:
                pending = f"{pending}\n\n{message.content}" if pending else message.content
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
        if pending:
            # 降级成 user 侧内容后必须标明来源：不写这句，模型会把它当用户说的话
            parts.append({"text": f"# 本轮系统注入（不是用户说的话）\n{pending}"})
            pending = None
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

    return system, contents


def build_generate_request(
    cfg: LLMConfig,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolSpec],
    *,
    effort: EffortProfile | None = None,
    cache_id: str | None = None,
) -> dict[str, Any]:
    """组装 ``:generateContent`` 请求体（纯函数）。

    ``effort`` 非 ``None`` 时完全接管思考两项（与 OpenAI 侧语义一致）。
    ``temperature`` 原样发送：Gemini 3/4 建议保持 1.0，配低了容易进循环。

    ``cache_id`` 非空表示这次走显式缓存：稳定段已经在缓存里，请求只带
    ``cachedContent``，**不能再传 ``systemInstruction`` / ``tools``**——
    平台会以 400 拒绝，这是缓存的硬约束而不是可选项。
    """
    thinking = effort.thinking if effort is not None else cfg.thinking
    level = effort.reasoning_effort if effort is not None else cfg.reasoning_effort

    system, contents = to_gemini_contents(messages)
    request: dict[str, Any] = {"contents": contents}
    if cache_id:
        request["cachedContent"] = cache_id
    elif system:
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

    for key, value in (cfg.extra_body or {}).items():
        if key not in {"contents", "cachedContent", "systemInstruction", "tools", "toolConfig"}:
            request[key] = value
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

    # 显式缓存（cachedContent）复用掉的部分。隐式缓存这条端点不报该字段，
    # 所以「缺键」与「命中 0」必须分开：前者是端点不给数，后者是真的没命中。
    hit = raw.get("cachedContentTokenCount")
    if isinstance(hit, int) and hit > 0:
        usage["cache_hit_tokens"] = hit
        prompt = usage.get("prompt_tokens")
        if prompt is not None:
            usage["cache_miss_tokens"] = max(0, prompt - hit)
    # 思考 token 不计入 candidatesTokenCount，但按输出计费，必须并进去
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
        cache_store: str | Path | None = None,
        billing: BillingStore | None = None,
    ) -> None:
        self._model = model
        self._vision_model = (vision_model or "").strip() or None
        self._cfg = cfg or LLMConfig()
        self._base = (base_url or "").rstrip("/")
        self._billing = BillingMeter(billing, self._cfg.provider, api_key, self._base, self._cfg.model_dump())
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        # 官方端点收到 Authorization: Bearer <API_KEY> 会当成非法 OAuth token 直接 401，
        # 只有非官方网关（如 AstraFlow）才需要同时带 Bearer。
        if urlsplit(self._base).hostname != "generativelanguage.googleapis.com":
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx2.AsyncClient(
            headers=headers,
            timeout=self._cfg.timeout_s,
            proxy=proxy or None,
            # 配了显式代理就关掉 trust_env，避免环境变量再插一脚（与 llm.py 同因）
            trust_env=not bool(proxy),
            event_hooks={"request": [wire.on_request], "response": [wire.on_response]},
        )
        # 缓存开关在配置里；关掉时连记账文件都不碰
        self._cache = (
            GeminiCache(self, model, ttl_s=self._cfg.cache_ttl_s, store=CacheStore(cache_store))
            if self._cfg.cache
            else None
        )

    @property
    def cache(self) -> GeminiCache | None:
        return self._cache

    @property
    def model(self) -> str:
        return self._model

    @property
    def base_url_label(self) -> str:
        """端点主机名（日志只打 host：完整 URL 可能带查询串里的凭据）。"""
        return urlsplit(self._base).netloc or "default"

    @property
    def request_target(self) -> str:
        """本轮生成会打到的地址（不含查询串）：记录里要能看到「发给谁」。"""
        return f"{self._base}/models/{self._model}:generateContent" if self._base else ""

    # ---------- 显式缓存的传输层 ----------

    async def create_cache(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """``POST /cachedContents``：把稳定段建成缓存。网络失败归一成状态 0。"""
        return await self._cache_call("POST", f"{self._base}/cachedContents", payload)

    async def renew_cache(self, cache_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """``PATCH /cachedContents/{id}``：只延长有效期，不改内容。"""
        return await self._cache_call("PATCH", f"{self._base}/cachedContents/{cache_id}", payload)

    async def _cache_call(self, method: str, url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """缓存管理请求：任何异常都只降级（返回 0），不让缓存故障打断回答。"""
        try:
            response = await self._client.request(method, url, json=payload, timeout=self._cfg.timeout_s)
        except Exception as exc:
            _log.warning(f"cache call failed method={method} err={type(exc).__name__}: {exc}")
            return 0, {}
        try:
            data = response.json()
        except ValueError:
            return response.status_code, {}
        return response.status_code, data if isinstance(data, dict) else {}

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
        # 显式缓存只覆盖稳定段；平台规定带缓存就不能带函数声明，所以只在无工具时走。
        # 三步都在预算之外：建缓存失败最多多花一次网络往返，不该吃掉调用的超时。
        cache_id: str | None = None
        if self._cache is not None and not tools:
            system_text, _ = to_gemini_contents(messages)
            cache_id = await self._cache.ensure(system_text or "")
        request = build_generate_request(self._cfg, messages, tools, effort=effort, cache_id=cache_id)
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
            cached=True if cache_id else None,
        )

        budget = max(0.1, float(timeout_s))
        deadline = time.monotonic() + budget
        # 缓存降级要额外的预算：缓存过期不是请求错，不该吃掉原本的重试次数
        attempts = 1 + max(0, int(self._cfg.max_retries)) + (1 if cache_id else 0)
        last_error: Exception = LLMTimeout(f"Gemini 调用超时（timeout_s={timeout_s}）")
        wire_data, wire_token = wire.start(
            f"{self._base}/models/{model}:generateContent" if self._base else ""
        )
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
                                usage=_parse_usage(data.get("usageMetadata") if isinstance(data, dict) else None)
                            )
                        elif 400 <= response.status_code < 500 and response.status_code != 408:
                            charge.finish(status="rejected")
                except (TimeoutError, httpx2.TimeoutException):
                    last_error = LLMTimeout(f"Gemini 调用超时（timeout_s={timeout_s}）")
                    reason = "timeout"
                except httpx2.TransportError as exc:
                    last_error = LLMError(f"Gemini 连接失败：{type(exc).__name__}: {exc}")
                    reason = "connection"
                except Exception as exc:  # 兜底成统一异常类型，上层据此回话
                    failure = LLMError(f"Gemini 调用失败：{type(exc).__name__}: {exc}")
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
                            failure = LLMError(f"Gemini 响应不是 JSON：{exc}")
                            wire.close_attempt(
                                attempt,
                                ms=int((time.monotonic() - attempt_started) * 1000),
                                error="bad_json",
                            )
                            wire.attach(failure, wire_data)
                            raise failure from exc
                        parsed = parse_generate_response(payload)
                        parsed.model = model
                        parsed.endpoint = self.base_url_label
                        parsed.attempts = attempt
                        parsed.request = meta
                        wire.close_attempt(
                            attempt, ms=int((time.monotonic() - attempt_started) * 1000)
                        )
                        parsed.wire = wire_data
                        return parsed
                    if status == 429:
                        last_error = LLMError(f"Gemini 接口限流：{_error_text(response)}")
                        reason, hint = "rate_limit", _retry_after(response)
                    elif status >= 500:
                        last_error = LLMError(f"Gemini 服务端错误（HTTP {status}）：{_error_text(response)}")
                        reason = "server_error"
                    elif status == 400 and cache_id and self._cache is not None:
                        # 缓存过期/被服务端清掉是最常见的 400：清账、退回带 systemInstruction
                        # 的普通请求。这条路径不能重试同一份请求，否则永远拿同一个 400。
                        _log.info(
                            f"cache rejected, retrying without cache id={cache_id} "
                            f"err={_error_text(response)}"
                        )
                        self._cache.forget(cache_id)
                        cache_id = None
                        request = build_generate_request(self._cfg, messages, tools, effort=effort)
                        wire.close_attempt(
                            attempt,
                            ms=int((time.monotonic() - attempt_started) * 1000),
                            error="cache_rejected",
                        )
                        continue
                    else:
                        # 4xx：参数错、鉴权失败、模型不存在。重试不会改变结果。
                        failure = LLMError(f"Gemini 接口错误（HTTP {status}）：{_error_text(response)}")
                        wire.close_attempt(
                            attempt,
                            ms=int((time.monotonic() - attempt_started) * 1000),
                            error=f"http_{status}",
                        )
                        wire.attach(failure, wire_data)
                        raise failure

                wire.close_attempt(
                    attempt,
                    ms=int((time.monotonic() - attempt_started) * 1000),
                    error=reason,
                )
                if attempt >= attempts:
                    _log.error(f"gemini failed attempts={attempt}/{attempts} reason={reason}")
                    break

                backoff = backoff_seconds(
                    attempt, self._cfg.retry_base_s, deadline - time.monotonic(), hint=hint
                )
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

            wire.attach(last_error, wire_data)
            raise last_error
        finally:
            wire.finish(wire_token)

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
