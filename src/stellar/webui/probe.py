"""模型连通性探测：控制台「测试连接」按下去之后真正跑的那一段。

刻意不借用 :mod:`stellar.integrations.llm`：那里是给对话链路用的（异步、带重试与
退避预算），而这里只需要「发一次最小请求、把失败原因翻译成人话」。用标准库
``urllib`` 发（与控制台「零新依赖」一致），并且**显式关掉环境代理**——
只有 ``llm.proxy_enabled`` 打开时才走 ``llm.proxy``，否则与线上行为不一致。
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from stellar.config import LLMConfig, provider_profile
from stellar.core.billing import BillingMeter, BillingStore, billing_scope, json_usage

# 界面上的测试不该被 60s 的对话超时拖住；给一个够用的上限
PROBE_MAX_S = 20.0
PROBE_MIN_S = 3.0
# 线程 join 的宽限：urllib 的 timeout 管不到 DNS 解析，外层再兜一层
_JOIN_GRACE_S = 1.0

# OpenAI SDK 不传 base_url 时的默认端点，留空即落到这里
_OPENAI_DEFAULT = "https://api.openai.com/v1"
_ANTHROPIC_VERSION = "2023-06-01"

_STATUS_HINTS: dict[int, str] = {
    400: "请求被拒绝：多半是模型名不对，或该模型不支持 Chat Completions。",
    401: "密钥无效或已过期。",
    403: "密钥没有这个模型的权限，或该地区不可用。",
    404: "端点下没有这个路径：检查 base_url 是否多了或少了 /v1。",
    408: "服务端等待超时，稍后重试。",
    429: "被限流或余额不足，稍后重试。",
}

# 原生协议的错误含义不同：400 不是「不支持 Chat Completions」，404 要看 /v1beta
_GEMINI_STATUS_HINTS: dict[int, str] = {
    **_STATUS_HINTS,
    400: "请求被拒绝：多半是模型名不对，或该模型不是 Gemini 协议模型。",
    404: "端点下没有这个路径：检查 base_url 是否写到 /v1beta，模型名是否存在。",
}

_ANTHROPIC_STATUS_HINTS: dict[int, str] = {
    **_STATUS_HINTS,
    400: "请求被拒绝：多半是模型名不对，或该模型不支持 Anthropic Messages。",
    404: "端点下没有这个路径：检查 base_url 是否多了或少了 /v1。",
}

_RESPONSES_STATUS_HINTS: dict[int, str] = {
    **_STATUS_HINTS,
    400: "请求被拒绝：多半是模型名不对，或该模型不支持 Responses API。",
    404: "端点下没有这个路径：检查 base_url 是否多了或少了 /v1。",
}


def resolve_endpoint(llm: LLMConfig) -> str:
    """拼出发请求的完整地址（留空 base_url 用协议默认端点）。"""
    base = (llm.base_url or provider_profile(llm.provider).base_url or _OPENAI_DEFAULT).strip().rstrip("/")
    if llm.provider == "gemini":
        return f"{base}/models/{llm.model}:generateContent"
    if llm.provider == "anthropic":
        if base.endswith("/messages"):
            return base
        return f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
    if llm.provider == "responses":
        return base if base.endswith("/responses") else f"{base}/responses"
    return base if base.endswith("/chat/completions") else f"{base}/chat/completions"


def _hints(llm: LLMConfig) -> dict[int, str]:
    """错误提示随协议走：不同协议的 400 / 404 含义不一样。"""
    return {
        "gemini": _GEMINI_STATUS_HINTS,
        "anthropic": _ANTHROPIC_STATUS_HINTS,
        "responses": _RESPONSES_STATUS_HINTS,
    }.get(llm.provider, _STATUS_HINTS)


def _headers(llm: LLMConfig, api_key: str, endpoint: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if llm.provider == "anthropic":
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = _ANTHROPIC_VERSION
        return headers
    if llm.provider == "gemini":
        headers["x-goog-api-key"] = api_key
        if urlsplit(endpoint).hostname != "generativelanguage.googleapis.com":
            headers["Authorization"] = f"Bearer {api_key}"
        return headers
    headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _request_body(llm: LLMConfig) -> dict[str, Any]:
    """最小补全请求：各协议各自的结构。"""
    if llm.provider == "gemini":
        return {
            "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
            "generationConfig": {"maxOutputTokens": 16},
        }
    if llm.provider == "anthropic":
        return {
            "model": llm.model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 16,
        }
    if llm.provider == "responses":
        return {
            "model": llm.model,
            "input": "ping",
            "max_output_tokens": 16,
        }
    return {
        "model": llm.model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 16,
        "stream": False,
    }


def _reply_of(parsed: Any) -> str | None:
    """成功响应的判据：Gemini `candidates`、Responses `output`、Anthropic `content`、OpenAI `choices`。"""
    if not isinstance(parsed, dict):
        return None
    if parsed.get("candidates"):
        return str(parsed.get("modelVersion") or "")
    if isinstance(parsed.get("output"), list):
        return str(parsed.get("model") or "")
    if isinstance(parsed.get("content"), list):
        return str(parsed.get("model") or "")
    if parsed.get("choices"):
        return str(parsed.get("model") or "")
    return None


def display_endpoint(url: str) -> str:
    """去掉查询串再展示：base_url 可能把凭据写在 query 里。"""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _opener(proxy: str | None) -> urllib.request.OpenerDirector:
    """代理为空时显式禁用环境代理，与线上 ``trust_env=False`` 保持一致。"""
    handlers: list[Any] = [urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})]
    return urllib.request.build_opener(*handlers)


def _perform(request: urllib.request.Request, client: Any, budget: float) -> tuple[int, bytes]:
    """发请求并读出响应体；网络层的异常原样抛出，由 :func:`_failure` 翻译。"""
    with client.open(request, timeout=budget) as response:
        return int(getattr(response, "status", 0) or 0), response.read()


def _api_error_text(body: bytes) -> str:
    """从错误响应里抠出 ``error.message``；抠不到就退回原文截断。"""
    text = body.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        return text[:200]
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(error, dict):
        message = error.get("message") or error.get("msg") or ""
        return str(message)[:200] or text[:200]
    if isinstance(error, str):
        return error[:200]
    return text[:200]


def _connection_hint(exc: BaseException) -> str:
    """连接层失败的落点：代理填错、base_url 写错、DNS 不通都会走到这里。"""
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "连接超时：检查端点是否可达，代理是否需要打开。"
    return f"连不上端点：{type(reason).__name__}: {reason}"


def _failure(exc: BaseException, hints: dict[int, str] | None = None) -> tuple[int, str, str]:
    """``(status, message, hint)``；message 尽量保留服务端原话。"""
    table = hints or _STATUS_HINTS
    if isinstance(exc, urllib.error.HTTPError):
        body = exc.read() if hasattr(exc, "read") else b""
        status = int(exc.code or 0)
        message = _api_error_text(body) or f"HTTP {status}"
        return status, message, table.get(status, "服务端返回错误，稍后重试或换端点。")
    if isinstance(exc, urllib.error.URLError):
        return 0, str(getattr(exc, "reason", exc)), _connection_hint(exc)
    if isinstance(exc, TimeoutError):
        return 0, "请求超时", _connection_hint(TimeoutError())
    if isinstance(exc, OSError):
        return 0, f"{type(exc).__name__}: {exc}", _connection_hint(exc)
    return 0, f"{type(exc).__name__}: {exc}", "测试没能完成，详情看进程日志。"


def chat_probe(
    llm: LLMConfig,
    api_key: str,
    *,
    timeout_s: float | None = None,
    opener: Any = None,
    billing: BillingStore | None = None,
) -> dict[str, Any]:
    """发一次 ``max_tokens`` 极小的补全请求，返回可直出的结果。

    走真实调用路径而不是 ``GET /models``：有些兼容端点没有模型列表接口，
    而「能不能完成一次补全」才是这个机器人真正依赖的能力。

    Args:
        llm: 待测的模型参数（端点、模型名、代理都在里面）。
        api_key: 明文密钥（由调用方从提交值或配置文件解析，绝不进响应）。
        timeout_s: 覆盖超时；缺省用 ``llm.timeout_s`` 并夹在 [3, 20] 秒内。
        opener: 仅测试注入，缺省按代理开关现建。

    Returns:
        ``{"ok", "message", "hint", "status", "latency_ms", "model", "endpoint", "proxy"}``。
    """
    endpoint = resolve_endpoint(llm)
    budget = timeout_s if timeout_s is not None else llm.timeout_s
    budget = max(PROBE_MIN_S, min(PROBE_MAX_S, float(budget or PROBE_MAX_S)))
    proxy = llm.effective_proxy
    result: dict[str, Any] = {
        "ok": False,
        "message": "",
        "hint": "",
        "status": 0,
        "latency_ms": 0,
        "model": llm.model,
        "endpoint": display_endpoint(endpoint),
        "proxy": proxy or "",
    }

    payload = json.dumps(_request_body(llm)).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers=_headers(llm, api_key, endpoint),
    )

    started = time.monotonic()
    try:
        client = opener or _opener(proxy)
    except Exception as exc:  # 代理地址写坏时也要给出一句话
        status, message, hint = _failure(exc, _hints(llm))
        return {**result, "status": status, "message": message, "hint": hint}

    # urllib 的 timeout 只管 socket，DNS 解析可能挂很久；用守护线程兜一层硬上限。
    box: dict[str, Any] = {}

    def _work() -> None:
        try:
            box["response"] = _perform(request, client, budget)
        except Exception as exc:  # 交给主线程统一翻译
            box["error"] = exc

    worker = threading.Thread(target=_work, name="stellar-probe", daemon=True)
    with billing_scope("public", "", "probe"):
        meter = BillingMeter(billing, llm.provider, api_key, endpoint, llm.model_dump())
        charge = meter.attempt(llm.model)
    worker.start()
    worker.join(budget + _JOIN_GRACE_S)
    result["latency_ms"] = int((time.monotonic() - started) * 1000)

    if worker.is_alive():
        charge.finish(status="unknown")
        result.update(message="请求超时", hint="端点没有在预算内响应：检查代理、DNS 与端点地址。")
        return result
    if "error" in box:
        status, message, hint = _failure(box["error"], _hints(llm))
        charge.finish(status="rejected" if 400 <= status < 500 and status != 408 else "unknown")
        result.update(status=status, message=message, hint=hint)
        return result

    status, body = box["response"]
    result["status"] = status
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and 200 <= status < 300:
        charge.finish(usage=json_usage(parsed, protocol=llm.provider))
    else:
        charge.finish(status="rejected" if 400 <= status < 500 and status != 408 else "unknown")
    reply = _reply_of(parsed)
    if reply is not None:
        result.update(ok=True, message="连接正常")
        result["model"] = reply or llm.model
    else:
        fallback_hints = {
            "gemini": "端点可能不是 Gemini v1beta 接口，或 base_url 少写了 /v1beta。",
            "anthropic": "端点可能不是 Anthropic Messages 接口，或 base_url 路径不对。",
            "responses": "端点可能不是 OpenAI Responses 接口，或 base_url 少写了 /v1。",
        }
        result.update(
            message="返回内容不是补全结果",
            hint=fallback_hints.get(llm.provider, "端点可能不是 OpenAI 兼容接口，或 base_url 少写了 /v1。"),
        )
    return result


__all__ = ["PROBE_MAX_S", "chat_probe", "display_endpoint", "resolve_endpoint"]
