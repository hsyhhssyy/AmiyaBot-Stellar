"""OpenAI 兼容 Chat Completions 客户端（支持 ``tools`` / ``tool_calls``）。

本模块是 LLM 的唯一出入口，负责：
- 把内部 ``ChatMessage`` / ``ToolSpec`` 序列化为 OpenAI 请求结构；
- 把响应解析回 ``LLMResponse``（``arguments`` 非法 JSON 时降级为 ``{}`` 并 warn）；
- 对**可重试**错误（429 / 5xx / 连接失败 / 超时）做带预算约束的重试；
- 把最终失败转成 ``LLMTimeout`` / ``LLMError``（不让裸异常逃到上层）。
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx2
import openai
from openai import AsyncOpenAI

from stellar.config import LLMConfig, provider_profile
from stellar.core import wire
from stellar.core.billing import BillingMeter, BillingStore
from stellar.core.contracts import ChatMessage, EffortProfile, LLMResponse, ToolCall, ToolSpec
from stellar.core.errors import LLMError, LLMTimeout
from stellar.core.logging import get_logger

_log = get_logger(stage="llm")

# 请求侧也统一去掉回车：用户输入/旁听记录可能带 \r\n，模型看到的是干净的 \n
_CR_RE = re.compile(r"\r\n?")

# 可重试：429 / 5xx / 连接失败（含超时）；4xx 的参数错误、鉴权失败、模型不存在
# 永不重试——同一份错误再花一次钱，结果只会一样。
# 判定顺序写在 ``complete()`` 的 except 链里：子类必须先判，否则会被父类吞掉。

# 退避至少留这么多秒给真正的调用：退避吃光预算等于「重试了但请求没发出去」
_MIN_CALL_S = 0.05


def _retry_after_seconds(exc: BaseException) -> float | None:
    """读 429 响应里的 ``Retry-After``（秒）；缺失或格式不认识返回 ``None``。

    只认纯数字形式：HTTP 日期格式在 429 里极少出现，解析它的成本大于收益，
    交给指数退避兜底即可。
    """
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after")
    except Exception:  # 读头失败不该影响重试决策
        return None
    if not raw:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def backoff_seconds(
    attempt: int,
    base_s: float,
    remaining_s: float,
    *,
    hint: float | None = None,
) -> float:
    """第 ``attempt`` 次重试前该等多久；返回 ``0`` 表示**不要重试**。

    抖动是必须的：多个会话同时被 429 时，固定退避会让它们在同一个时刻再次涌向
    服务端，把一次限流变成长时间的振荡。

    Args:
        attempt: 第几次重试（从 1 开始）。
        base_s: 指数退避基数；``<= 0`` 表示不重试。
        remaining_s: 当前调用还剩多少预算。
        hint: 服务端给的 ``Retry-After``；给了就优先用它（但超出预算时放弃重试）。
    """
    if remaining_s <= _MIN_CALL_S:
        return 0.0

    if hint is not None:
        # 服务端明确要求等的时间比我们的预算还长：等完也发不出去，直接失败
        return 0.0 if hint >= remaining_s - _MIN_CALL_S else hint

    base = max(0.0, float(base_s))
    if base <= 0:
        return 0.0
    delay = base * (2 ** max(0, attempt - 1)) * random.uniform(0.5, 1.5)
    return max(0.0, min(delay, remaining_s - _MIN_CALL_S))


def _clean(text: str) -> str:
    """把 \\r\\n / \\r 归一成 \\n（对话内容里的回车没有语义）。"""
    return _CR_RE.sub("\n", text or "")


def to_openai_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    """把 ``ToolSpec`` 转成 OpenAI ``tools`` 数组（保持不变顺序）。"""
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
        }
        for spec in tools
    ]


def request_meta(model: str, messages: Sequence[ChatMessage], **params: Any) -> dict[str, Any]:
    """一次请求的形状：消息规模 + 实际发出去的采样参数（给回复记录看）。

    ``params`` 里的空值（None / 空串 / 空容器）直接丢掉，记录里只留真正约束了这次
    调用的字段；数字一律保留——未传要用 None 表达，不要用 0 顶替。
    图片只计数：data URL 放进去会把一条记录撑成几 MB。
    """
    meta: dict[str, Any] = {
        "model": model,
        "messages": len(messages),
        "chars": sum(len(message.content or "") for message in messages),
        "images": sum(len(message.images) for message in messages),
    }
    for key, value in params.items():
        if value is None or value == "":
            continue
        if isinstance(value, (list, dict)) and not value:
            continue
        meta[key] = value
    return meta


def to_openai_messages(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    """把内部消息结构转成 OpenAI ``messages`` 数组。

    ``assistant`` 的 ``reasoning_content``（思考内容）必须原样回传：DeepSeek 的
    思考模式 + tools 要求把历史各轮的 reasoning 全带上，缺了直接 400。
    """
    payload: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "tool":
            item: dict[str, Any] = {
                "role": "tool",
                "content": _clean(message.content),
                "tool_call_id": message.tool_call_id or "",
            }
            if message.name:
                item["name"] = message.name
            payload.append(item)
            continue

        if message.role == "assistant" and message.tool_calls:
            item = {
                "role": "assistant",
                "content": _clean(message.content) or None,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.arguments, ensure_ascii=False),
                        },
                        # Gemini 3 的 thought_signature 必须原样带回，少了 400；
                        # 其它厂商解析时该字段为空，不会出现在请求里。
                        **({"extra_content": call.extra_content} if call.extra_content else {}),
                    }
                    for call in message.tool_calls
                ],
            }
            if message.reasoning:
                item["reasoning_content"] = message.reasoning
            payload.append(item)
            continue

        if message.images:
            # 多模态：content 变成片段数组。纯图无文字时不发空 text 段，
            # 部分兼容端点会因此返回 400。
            parts: list[dict[str, Any]] = []
            if message.content:
                parts.append({"type": "text", "text": _clean(message.content)})
            parts.extend({"type": "image_url", "image_url": {"url": url}} for url in message.images)
            payload.append({"role": message.role, "content": parts})
            continue

        item = {"role": message.role, "content": _clean(message.content)}
        if message.role == "assistant" and message.reasoning:
            item["reasoning_content"] = message.reasoning
        payload.append(item)
    return payload


def build_chat_request(
    model: str,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolSpec],
    cfg: LLMConfig,
    *,
    effort: EffortProfile | None = None,
) -> dict[str, Any]:
    """组装 ``/chat/completions`` 请求体（纯函数，便于离线测试）。

    思考相关的四个入口：

    - ``effort``：本次调用的档位（按场景覆盖，见 :class:`EffortProfile`）；
    - ``cfg.thinking`` → ``extra_body.thinking = {"type": enabled|disabled}``
      （DeepSeek / 豆包在 OpenAI SDK 里必须走 extra_body；``llm.provider`` 不认该字段
      或显式 ``thinking_field: false`` 时不发）；
    - ``cfg.reasoning_effort`` → 顶层 ``reasoning_effort``；
    - ``cfg.extra_body`` → 原样合并，兜住其它网关的私有字段。

    ``effort`` 不为 ``None`` 时**完全接管**这两项（哪怕它的字段是 ``None``，
    也按「本次不传」处理，不会回落到 cfg）。

    ``max_tokens == 0`` 表示不写入请求体，跟随服务端默认——思考开关不同，
    服务端给的默认值差好几倍，硬编码一个数字反而容易截断答案。
    """
    thinking = effort.thinking if effort is not None else cfg.thinking
    reasoning_effort = effort.reasoning_effort if effort is not None else cfg.reasoning_effort
    profile = provider_profile(cfg.provider)
    # 豆包只在 thinking=enabled 时才接受 reasoning_effort（不给会被判成 disabled 直接 400），
    # 没配就替它补上，否则换厂商还要记一条厂商私有的组合规则。
    if thinking is None and reasoning_effort and profile.needs_thinking:
        thinking = "enabled"

    request: dict[str, Any] = {
        "model": model,
        "messages": to_openai_messages(messages),
        "temperature": cfg.temperature,
    }
    if cfg.max_tokens > 0:
        request["max_tokens"] = cfg.max_tokens

    if tools:
        request["tools"] = to_openai_tools(tools)
        request["tool_choice"] = "auto"

    if reasoning_effort:
        request["reasoning_effort"] = reasoning_effort

    # 截断「续写下一轮对话」：模型偶尔回完 `-` 又自动生成 `\n\nAssistant: -`。
    # 只取前 4 个：OpenAI 兼容实现（含 DeepSeek）对 stop 条数有上限，超了会 400
    if cfg.stop_sequences:
        request["stop"] = list(cfg.stop_sequences)[:4]

    extra_body: dict[str, Any] = dict(cfg.extra_body or {})
    # thinking 是 DeepSeek / 豆包的私有字段：不认它的厂商会因为未知字段直接 400，
    # 所以由 provider 画像决定发不发，调用级的 disabled 也不绕过。
    if thinking and profile.thinking_field:
        # 调用级覆盖优先于 extra_body 里的同名字段
        extra_body["thinking"] = {"type": thinking}
    if extra_body:
        request["extra_body"] = extra_body

    return request


def parse_chat_response(response: Any) -> LLMResponse:
    """把 SDK 响应解析成 :class:`LLMResponse`（纯函数，便于离线测试）。"""
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise LLMError("LLM 返回结果缺少 choices")

    choice = choices[0]
    message = getattr(choice, "message", None)
    if message is None:
        raise LLMError("LLM 返回结果缺少 message")

    text = getattr(message, "content", None)
    if isinstance(text, list):  # 少数兼容端点返回分段内容
        text = "".join(
            str(getattr(part, "text", "") or "") for part in text if getattr(part, "text", None) is not None
        )
    if text is not None and not isinstance(text, str):
        text = str(text)

    reasoning = getattr(message, "reasoning_content", None)
    if reasoning is None:
        reasoning = (getattr(message, "model_extra", None) or {}).get("reasoning_content")
    if reasoning is not None and not isinstance(reasoning, str):
        reasoning = str(reasoning)

    return LLMResponse(
        text=text,
        tool_calls=_parse_tool_calls(getattr(message, "tool_calls", None)),
        finish_reason=getattr(choice, "finish_reason", None),
        reasoning=reasoning,
        usage=_parse_usage(getattr(response, "usage", None)),
    )


def _int_field(raw: Any, key: str) -> int | None:
    """读 usage 里的整数字段；SDK 未声明的字段落在 ``model_extra`` 里。"""
    value = getattr(raw, key, None)
    if value is None:
        value = (getattr(raw, "model_extra", None) or {}).get(key)
    return value if isinstance(value, int) else None


def _parse_usage(raw: Any) -> dict[str, int]:
    """解析 token 用量；端点不返回 usage 时给空 dict（不是错误）。

    缓存命中各厂商叫法不同（DeepSeek 是 ``prompt_cache_hit_tokens``，OpenAI 兼容
    端点放在 ``prompt_tokens_details.cached_tokens``），统一归一成
    ``cache_hit_tokens`` / ``cache_miss_tokens``，上层不必认厂商。
    """
    if raw is None:
        return {}
    usage: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = _int_field(raw, key)
        if value is not None:
            usage[key] = value

    hit = _int_field(raw, "prompt_cache_hit_tokens")
    if hit is None:
        details = getattr(raw, "prompt_tokens_details", None)
        if details is not None:
            hit = _int_field(details, "cached_tokens")
    if hit is not None:
        usage["cache_hit_tokens"] = hit
        miss = _int_field(raw, "prompt_cache_miss_tokens")
        if miss is None and "prompt_tokens" in usage:
            miss = max(0, usage["prompt_tokens"] - hit)
        if miss is not None:
            usage["cache_miss_tokens"] = miss
    reasoning = _int_field(getattr(raw, "completion_tokens_details", None), "reasoning_tokens")
    if reasoning is not None:
        usage["reasoning_tokens"] = reasoning
    return usage


def _parse_arguments(raw_arguments: Any, tool_name: str) -> dict[str, Any]:
    """解析工具调用参数；非法 JSON 或非对象时返回空 dict 并 warn。"""
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if not raw_arguments:
        return {}
    if not isinstance(raw_arguments, str):
        _log.warning(f"tool_call arguments 类型异常 tool={tool_name} type={type(raw_arguments).__name__}")
        return {}
    try:
        parsed = json.loads(raw_arguments)
    except (TypeError, ValueError) as exc:
        _log.warning(f"tool_call arguments 非法 JSON tool={tool_name} err={exc} raw={raw_arguments[:200]}")
        return {}
    if not isinstance(parsed, dict):
        _log.warning(f"tool_call arguments 不是对象 tool={tool_name} type={type(parsed).__name__}")
        return {}
    return parsed


def _parse_tool_calls(raw_tool_calls: Any) -> list[ToolCall]:
    """解析响应的 ``tool_calls`` 列表（含供应商附加的 ``extra_content``）。"""
    calls: list[ToolCall] = []
    for index, raw_call in enumerate(raw_tool_calls or []):
        function = getattr(raw_call, "function", None)
        name = getattr(function, "name", "") or ""
        call_id = getattr(raw_call, "id", "") or f"call_{index}"
        arguments = _parse_arguments(getattr(function, "arguments", None), name)
        # SDK 未声明的字段落在 model_extra 里；Gemini 的 thought_signature 就在这
        extra = getattr(raw_call, "extra_content", None)
        if extra is None:
            extra = (getattr(raw_call, "model_extra", None) or {}).get("extra_content")
        calls.append(
            ToolCall(
                id=call_id,
                name=name,
                arguments=arguments,
                extra_content=extra if isinstance(extra, dict) else {},
            )
        )
    return calls


class OpenAICompatibleClient:
    """基于 ``openai`` SDK 的 Chat Completions 客户端。"""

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
        # 带图的消息优先用视觉模型；未配置则沿用主模型
        self._vision_model = (vision_model or "").strip() or None
        self._cfg = cfg or LLMConfig()
        # 记录端点用构造参数：测试会替换 _client，读 SDK 的 base_url 会当场炸
        self._base_url = str(base_url or "")
        self._billing = BillingMeter(
            billing, self._cfg.provider, api_key, self._base_url or "https://api.openai.com", self._cfg.model_dump(),
        )
        # 自建 HTTP 客户端并挂报文钩子：SDK 自己建的那份拿不到原始请求/响应，
        # 而排障时「发给谁、返回了什么」比解析后的字段有用。
        http_client = httpx2.AsyncClient(
            proxy=proxy or None,
            timeout=self._cfg.timeout_s,
            # 配了显式代理就关掉 trust_env，不让进程里的 HTTP_PROXY/HTTPS_PROXY 再插一脚
            trust_env=not bool(proxy),
            # 与 SDK 自建客户端的默认值保持一致：有些网关会先 302 到真实端点
            follow_redirects=True,
            event_hooks={"request": [wire.on_request], "response": [wire.on_response]},
        )
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url or None,
            timeout=self._cfg.timeout_s,
            # SDK 自带的重试会与本模块的重试**叠加**（延迟相乘），
            # 所以关掉它，重试策略统一由 complete() 里的循环控制。
            max_retries=0,
            http_client=http_client,
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def base_url_label(self) -> str:
        """端点主机名（日志只打 host：完整 URL 可能带查询串里的凭据）。"""
        raw = self._base_url or str(getattr(self._client, "base_url", ""))
        return urlsplit(raw).netloc or "default"

    @property
    def request_target(self) -> str:
        """本轮补全会打到的地址（不含查询串）：记录里要能看到「发给谁」。"""
        raw = self._base_url or str(getattr(self._client, "base_url", ""))
        base = raw.rstrip("/")
        return f"{base}/chat/completions" if base else ""

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec],
        *,
        timeout_s: float,
        effort: EffortProfile | None = None,
    ) -> LLMResponse:
        """执行一次补全调用（内部含带预算约束的重试）。

        Args:
            messages: 完整对话上下文（含 system / history / tool 回填）。
            tools: 本轮可用的工具定义；为空表示不给模型工具。
            timeout_s: **本次调用的总预算**（秒）。重试也在这份预算内，
                由调用方给出（Agent 会把它压到整轮剩余时间里）。
            effort: 本次调用的思考档位；``None`` 表示用客户端配置。

        Raises:
            LLMTimeout: 预算耗尽仍未拿到结果。
            LLMError: 不可重试的失败（4xx 参数/鉴权），或重试次数用尽。

        Note:
            重试**绝不会**突破 ``timeout_s``：每次尝试的超时都重算为「剩余预算」，
            退避时间也受剩余预算夹取。否则 Agent 层的 ``total_timeout_s`` 会被
            「重试 3 次 × 每次 60s」冲破，整轮兜底形同虚设。
        """
        has_image = any(message.images for message in messages)
        model = self._vision_model if (has_image and self._vision_model) else self._model
        request = build_chat_request(model, messages, tools, self._cfg, effort=effort)
        extra_body = request.get("extra_body") or {}
        meta = request_meta(
            model,
            messages,
            temperature=request.get("temperature"),
            max_tokens=request.get("max_tokens"),
            tool_choice=request.get("tool_choice"),
            tools=len(request.get("tools") or []),
            thinking=(extra_body.get("thinking") or {}).get("type"),
            reasoning_effort=request.get("reasoning_effort"),
            stop=len(request.get("stop") or []) or None,
        )

        if has_image:
            _log.info(f"multimodal request model={model} images={sum(len(m.images) for m in messages)}")

        budget = max(0.1, float(timeout_s))
        deadline = time.monotonic() + budget
        attempts = 1 + max(0, int(self._cfg.max_retries))
        last_error: Exception = LLMTimeout(f"LLM 调用超时（timeout_s={timeout_s}）")
        wire_data, wire_token = wire.start(self.request_target)
        try:
            for attempt in range(1, attempts + 1):
                remaining = deadline - time.monotonic()
                if remaining <= _MIN_CALL_S:
                    break

                wire.begin_attempt()
                attempt_started = time.monotonic()
                try:
                    with self._billing.attempt(model, attempt, vision=has_image) as charge:
                        try:
                            response = await asyncio.wait_for(
                                self._client.chat.completions.create(**request), timeout=remaining
                            )
                        except openai.APIStatusError as exc:
                            if 400 <= exc.status_code < 500 and exc.status_code != 408:
                                charge.finish(status="rejected")
                            raise
                        charge.finish(usage=_parse_usage(getattr(response, "usage", None)))
                    parsed = parse_chat_response(response)
                    parsed.model = model
                    parsed.endpoint = self.base_url_label
                    parsed.attempts = attempt
                    parsed.request = meta
                    wire.close_attempt(
                        attempt, ms=int((time.monotonic() - attempt_started) * 1000)
                    )
                    parsed.wire = wire_data
                    return parsed
                except (TimeoutError, openai.APITimeoutError):
                    last_error = LLMTimeout(f"LLM 调用超时（timeout_s={timeout_s}）")
                    reason: str = "timeout"
                    hint: float | None = None
                except openai.RateLimitError as exc:
                    last_error = LLMError(f"LLM 接口限流：{exc}")
                    reason, hint = "rate_limit", _retry_after_seconds(exc)
                except openai.InternalServerError as exc:
                    last_error = LLMError(f"LLM 服务端错误：{exc}")
                    reason, hint = "server_error", None
                except openai.APIConnectionError as exc:
                    last_error = LLMError(f"LLM 连接失败：{type(exc).__name__}: {exc}")
                    reason, hint = "connection", None
                except LLMError as exc:
                    # 响应解析失败（如缺 choices）：重试同一个响应没有意义
                    wire.close_attempt(
                        attempt,
                        ms=int((time.monotonic() - attempt_started) * 1000),
                        error=type(exc).__name__,
                    )
                    wire.attach(exc, wire_data)
                    raise
                except openai.APIStatusError as exc:
                    # 4xx：参数错、鉴权失败、模型不存在。重试不会改变结果。
                    failure = LLMError(f"LLM 接口错误：{type(exc).__name__}: {exc}")
                    wire.close_attempt(
                        attempt,
                        ms=int((time.monotonic() - attempt_started) * 1000),
                        error=type(exc).__name__,
                    )
                    wire.attach(failure, wire_data)
                    raise failure from exc
                except openai.APIError as exc:
                    failure = LLMError(f"LLM 接口错误：{type(exc).__name__}: {exc}")
                    wire.close_attempt(
                        attempt,
                        ms=int((time.monotonic() - attempt_started) * 1000),
                        error=type(exc).__name__,
                    )
                    wire.attach(failure, wire_data)
                    raise failure from exc
                except Exception as exc:  # 兜底为统一异常类型，上层据此回话
                    failure = LLMError(f"LLM 调用失败：{type(exc).__name__}: {exc}")
                    wire.close_attempt(
                        attempt,
                        ms=int((time.monotonic() - attempt_started) * 1000),
                        error=type(exc).__name__,
                    )
                    wire.attach(failure, wire_data)
                    raise failure from exc

                wire.close_attempt(
                    attempt,
                    ms=int((time.monotonic() - attempt_started) * 1000),
                    error=reason,
                )
                if attempt >= attempts:
                    _log.error(f"llm failed attempts={attempt}/{attempts} reason={reason}")
                    break

                backoff = backoff_seconds(
                    attempt,
                    self._cfg.retry_base_s,
                    deadline - time.monotonic(),
                    hint=hint,
                )
                if backoff <= 0:
                    _log.warning(
                        f"llm retry skipped reason={reason} attempt={attempt}/{attempts} "
                        f"budget_left={deadline - time.monotonic():.2f}s"
                    )
                    break

                _log.warning(
                    f"llm retry attempt={attempt}/{attempts} reason={reason} "
                    f"backoff={backoff:.2f}s budget_left={deadline - time.monotonic():.2f}s"
                )
                await asyncio.sleep(backoff)

            wire.attach(last_error, wire_data)
            raise last_error
        finally:
            wire.finish(wire_token)

    async def aclose(self) -> None:
        """关闭底层 HTTP 连接池（吞掉关闭期异常）。"""
        try:
            await self._client.close()
        except Exception as exc:  # 关闭失败不应影响退出流程
            _log.warning(f"关闭 LLM 客户端时出错：{type(exc).__name__}: {exc}")


__all__ = [
    "OpenAICompatibleClient",
    "backoff_seconds",
    "build_chat_request",
    "parse_chat_response",
    "request_meta",
    "to_openai_messages",
    "to_openai_tools",
]
