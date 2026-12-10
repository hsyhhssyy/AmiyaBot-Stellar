"""语音合成：云端 DeepSeek（``POST /v1/tools/tts``）、自建 Amiya-TTS / GPT-SoVITS（``POST /tts``）、
IndexTTS-2.5（ModelVerse 异步任务：submit → status → 下载）。

三者实现同一个 ``TTSClient`` 协议，差别只在传输形态与计费方式。

三条工程约束：

1. **只在用户明确要语音时调用**——云端按字符计费，模型不能自己决定开口；
2. **字数硬截断**：超长先截，宁可不完整也不要为一条回复付几百字；
3. **失败不抛**：失败返回 ``None``，调用方降级为「只发文字」。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2

from stellar.core.billing import BillingAttempt, BillingMeter, BillingStore
from stellar.core.contracts import TTSParams
from stellar.core.logging import get_logger

_log = get_logger(stage="tts")

# 请求侧只用到这几个成员，用 Protocol 描述即可让测试注入假响应
HttpReply = Any
Poster = Callable[[str, dict[str, str], dict[str, Any], float], Awaitable[HttpReply]]
Getter = Callable[[str, dict[str, str], float], Awaitable[HttpReply]]
Fetcher = Callable[[str, float], Awaitable[bytes]]
Sleeper = Callable[[float], Awaitable[None]]

_DEFAULT_BASE_URL = "https://api.deepseek.com"

# Amiya-TTS（GPT-SoVITS）请求体：lang 与切句方式固定，音色靠参考音 + 参考文本决定
_AMIYA_TEXT_LANG = "zh"
_AMIYA_PROMPT_LANG = "zh"
_AMIYA_SPLIT_METHOD = "cut5"

# IndexTTS-2.5：平台把合成做成异步任务，submit 只回 task_id，音频要轮询后下载。
# 平台建议 3s 一次；2s 让一条几十字的回复通常两轮就能拿到音频。
_MV_MODEL = "IndexTTS-2.5"
_MV_BASE_URL = "https://api.modelverse.cn"
_MV_POLL_INTERVAL_S = 2.0
_MV_TEXT_LIMIT = 2000
_MV_DONE = "Success"
_MV_FAILED = frozenset({"Failure", "Cancelled"})
# 音色管理（控制台上传参考音）的平台限制
_MV_FILE_PURPOSE = "tts:speech_reference:IndexTTS-2.5"
_MV_MAX_UPLOAD_BYTES = 15 * 1024 * 1024
_MV_MIN_DURATION_MS = 500
_MV_MAX_DURATION_MS = 30_000


def billing_chars(text: str) -> int:
    """按平台口径估算计费字符：汉字 2，其余 1。只用于日志与上限判断。"""
    return sum(2 if "\u4e00" <= char <= "\u9fff" else 1 for char in text)


def clamp_text(text: str, max_chars: int) -> str:
    """把待合成文本截到 ``max_chars`` 个字符（按字符，不按计费单位）。

    平台上限是 1 万计费字符，这里刻意收得更紧：一条 QQ 回复本来就不该长到
    要念几分钟，截断点也省得为一次朗读付超额的钱。
    """
    flat = (text or "").strip()
    if max_chars <= 0 or len(flat) <= max_chars:
        return flat
    return flat[:max_chars].rstrip()


async def _post_http(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> HttpReply:
    """默认投递实现：走 httpx2，返回原始响应对象。"""
    async with httpx2.AsyncClient(timeout=timeout_s) as client:
        return await client.post(url, headers=headers, json=payload)


async def _get_http(url: str, headers: dict[str, str], timeout_s: float) -> HttpReply:
    """默认查询实现：轮询任务状态时用。"""
    async with httpx2.AsyncClient(timeout=timeout_s) as client:
        return await client.get(url, headers=headers)


async def _fetch_http(url: str, timeout_s: float) -> bytes:
    """默认下载实现：音频在 CDN 上，不带 Authorization（key 不该发给第三方域名）。"""
    async with httpx2.AsyncClient(timeout=timeout_s, follow_redirects=True) as client:
        response = await client.get(url)
        if int(getattr(response, "status_code", 0) or 0) != 200:
            return b""
        return getattr(response, "content", b"") or b""


def _mv_root(base_url: str) -> str:
    """端点根：允许把 base_url 填到 ``/v1``，否则会拼出 ``/v1/v1``。"""
    base = (base_url or _MV_BASE_URL).strip().rstrip("/")
    return base[: -len("/v1")] if base.endswith("/v1") else base


def _json_body(response: HttpReply) -> dict[str, Any]:
    """把响应体解析成 dict；不是 JSON 就返回空 dict，交给调用方按失败处理。"""
    raw = getattr(response, "content", b"") or b""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class DeepSeekTTS:
    """DeepSeek TTS 客户端：``synthesize()`` 返回 wav 字节，失败返回 ``None``。"""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = _DEFAULT_BASE_URL,
        voice_id: str = "stella",
        max_chars: int = 500,
        timeout_s: float = 30.0,
        poster: Poster | None = None,
        billing: BillingStore | None = None,
        price: float | None = None,
    ) -> None:
        self._api_key = api_key
        self._url = f"{(base_url or _DEFAULT_BASE_URL).rstrip('/')}/v1/tools/tts"
        self._billing = BillingMeter(billing, "deepseek", api_key, self._url, {"billing_per_10k_chars": price})
        self._voice_id = voice_id or "stella"
        self._max_chars = max(0, int(max_chars))
        self._timeout_s = max(1.0, float(timeout_s))
        self._post = poster or _post_http

    async def synthesize(self, text: str, *, params: TTSParams | None = None) -> bytes | None:
        """把 ``text`` 合成为 wav 字节；任何失败都返回 ``None`` 并记一条日志。

        Args:
            text: 要朗读的正文（调用方已剥掉按钮/图片/语音指令行）。
            params: 本轮可覆盖的音色与字数参数（按群配置）。

        Returns:
            wav 字节；空文本、超时、平台拒绝、网络失败一律 ``None``。
        """
        max_chars = (
            max(0, int(params.max_chars))
            if params is not None and params.max_chars is not None
            else self._max_chars
        )
        voice_id = (
            (params.voice_id or "").strip() or self._voice_id
            if params is not None and params.voice_id is not None
            else self._voice_id
        )
        body = clamp_text(text, max_chars)
        if not body:
            return None

        payload: dict[str, Any] = {"text": body, "voice_id": voice_id, "format": "wav"}
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}

        try:
            with self._billing.attempt("tts", purpose="tts", unit=True) as charge:
                response = await asyncio.wait_for(
                    self._post(self._url, headers, payload, self._timeout_s),
                    timeout=self._timeout_s,
                )
                status = int(getattr(response, "status_code", 0) or 0)
                if status == 200 and getattr(response, "content", b""):
                    quantity = billing_chars(body)
                    charge.finish(quantity=quantity, usage={"characters": quantity})
                elif 400 <= status < 500 and status != 408:
                    charge.finish(status="rejected")
        except TimeoutError:
            _log.warning(f"tts timeout chars={len(body)}")
            return None
        except Exception as exc:  # 合成是锦上添花，不能拖垮整条回复
            _log.warning(f"tts request failed err={type(exc).__name__}: {str(exc)[:120]}")
            return None

        status = int(getattr(response, "status_code", 0) or 0)
        content = getattr(response, "content", b"") or b""

        if status != 200:
            # 400 是内容审核或空文本，429 是并发超限，5xx 是平台侧——都不值得重试：
            # 再等一轮只会让用户多等几秒，失败就退回文字。
            _log.warning(f"tts rejected status={status} chars={len(body)} billing={billing_chars(body)}")
            return None
        if not content:
            _log.warning(f"tts empty audio chars={len(body)}")
            return None

        _log.info(f"tts ok chars={len(body)} billing={billing_chars(body)} bytes={len(content)}")
        return content


class AmiyaTTS:
    """Amiya-TTS（GPT-SoVITS）：``POST /tts`` 传 JSON，返回 wav。

    音色由 ``ref_audio_path`` + ``prompt_text`` 决定，后者必须与参考音逐字一致。
    """

    def __init__(
        self,
        *,
        base_url: str,
        ref_audio_path: str,
        prompt_text: str,
        max_chars: int = 500,
        timeout_s: float = 60.0,
        poster: Poster | None = None,
        billing: BillingStore | None = None,
        price: float | None = None,
    ) -> None:
        self._url = f"{(base_url or _DEFAULT_BASE_URL).rstrip('/')}/tts"
        self._billing = BillingMeter(billing, "amiya", "", self._url, {"billing_per_10k_chars": price})
        self._ref = (ref_audio_path or "").strip()
        self._prompt = (prompt_text or "").strip()
        self._max_chars = max(0, int(max_chars))
        self._timeout_s = max(1.0, float(timeout_s))
        self._post = poster or _post_http

    async def synthesize(self, text: str, *, params: TTSParams | None = None) -> bytes | None:
        """返回 wav 字节；空文本、超时、服务报错、非 wav 响应一律 ``None``。"""
        max_chars = (
            max(0, int(params.max_chars))
            if params is not None and params.max_chars is not None
            else self._max_chars
        )
        body = clamp_text(text, max_chars)
        if not body or not self._ref or not self._prompt:
            return None

        payload: dict[str, Any] = {
            "text": body,
            "text_lang": _AMIYA_TEXT_LANG,
            "ref_audio_path": self._ref,
            "prompt_text": self._prompt,
            "prompt_lang": _AMIYA_PROMPT_LANG,
            "text_split_method": _AMIYA_SPLIT_METHOD,
            "media_type": "wav",
        }
        try:
            with self._billing.attempt("GPT-SoVITS", purpose="tts", unit=True) as charge:
                response = await asyncio.wait_for(
                    self._post(self._url, {"Content-Type": "application/json"}, payload, self._timeout_s),
                    timeout=self._timeout_s,
                )
                status = int(getattr(response, "status_code", 0) or 0)
                if status == 200 and (getattr(response, "content", b"") or b"").startswith(b"RIFF"):
                    charge.finish(quantity=len(body), usage={"characters": len(body)})
                elif 400 <= status < 500 and status != 408:
                    charge.finish(status="rejected")
        except TimeoutError:
            _log.warning(f"tts timeout provider=amiya chars={len(body)} budget={self._timeout_s:g}s")
            return None
        except Exception as exc:  # 合成是锦上添花，不能拖垮整条回复
            _log.warning(f"tts amiya request failed err={type(exc).__name__}: {str(exc)[:120]}")
            return None

        status = int(getattr(response, "status_code", 0) or 0)
        content = getattr(response, "content", b"") or b""

        if status != 200:
            detail = str(getattr(response, "text", "") or "")[:80]
            _log.warning(f"tts amiya rejected status={status} chars={len(body)} body={detail}")
            return None
        if not content.startswith(b"RIFF"):
            _log.warning(f"tts amiya non-wav response bytes={len(content)}")
            return None

        _log.info(f"tts ok provider=amiya chars={len(body)} bytes={len(content)}")
        return content


class ModelVerseTTS:
    """IndexTTS-2.5：``POST /v1/tasks/submit`` 拿 task_id，轮询状态后下载 wav。

    音色用 ``voice_id``（预设音色或提前用参考音登记的自建音色），
    三次请求都要各自有界——提交超时不代表任务失败，但调用方等不起第二次。
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = _MV_BASE_URL,
        voice_id: str = "",
        voice_source: str = "preset",
        language: str = "ZH",
        speed: float = 1.0,
        max_chars: int = 500,
        timeout_s: float = 60.0,
        poll_interval_s: float = _MV_POLL_INTERVAL_S,
        poster: Poster | None = None,
        billing: BillingStore | None = None,
        price: float | None = None,
        getter: Getter | None = None,
        fetcher: Fetcher | None = None,
        sleep: Sleeper | None = None,
    ) -> None:
        base = _mv_root(base_url)
        self._api_key = (api_key or "").strip()
        self._submit_url = f"{base}/v1/tasks/submit"
        self._billing = BillingMeter(billing, "modelverse", api_key, base, {"billing_per_10k_chars": price})
        self._status_url = f"{base}/v1/tasks/status"
        self._voice_id = (voice_id or "").strip()
        self._source = voice_source if voice_source in {"preset", "custom"} else "preset"
        self._language = (language or "ZH").strip().upper() or "ZH"
        self._speed = min(2.0, max(0.5, float(speed)))
        self._max_chars = max(0, int(max_chars))
        self._timeout_s = max(1.0, float(timeout_s))
        self._poll_interval_s = max(0.0, float(poll_interval_s))
        self._post = poster or _post_http
        self._get = getter or _get_http
        self._fetch = fetcher or _fetch_http
        self._sleep = sleep or asyncio.sleep

    async def synthesize(self, text: str, *, params: TTSParams | None = None) -> bytes | None:
        """返回 wav 字节；空文本、缺 key/音色、超时、任务失败一律 ``None``。"""
        max_chars = (
            max(0, int(params.max_chars))
            if params is not None and params.max_chars is not None
            else self._max_chars
        )
        voice_id = (
            (params.voice_id or "").strip() or self._voice_id
            if params is not None and params.voice_id is not None
            else self._voice_id
        )
        source = (
            params.voice_source
            if params is not None and params.voice_source in {"preset", "custom"}
            else self._source
        )
        language = (
            (params.language or "").strip().upper() or self._language
            if params is not None and params.language is not None
            else self._language
        )
        speed = (
            min(2.0, max(0.5, float(params.speed)))
            if params is not None and params.speed is not None
            else self._speed
        )
        body = clamp_text(text, max_chars)[:_MV_TEXT_LIMIT]
        if not body or not self._api_key or not voice_id:
            return None

        payload: dict[str, Any] = {
            "model": _MV_MODEL,
            "input": {"text": body},
            "parameters": {
                "voice": {"source": source, "voice_id": voice_id},
                "language": language,
                "speed": speed,
            },
        }
        try:
            with self._billing.attempt(_MV_MODEL, purpose="tts", unit=True) as charge:
                audio = await asyncio.wait_for(self._synthesize(payload, charge), timeout=self._timeout_s)
        except TimeoutError:
            _log.warning(f"tts timeout provider=modelverse chars={len(body)} budget={self._timeout_s:g}s")
            return None
        except Exception as exc:  # 合成是锦上添花，不能拖垮整条回复
            _log.warning(f"tts modelverse failed err={type(exc).__name__}: {str(exc)[:120]}")
            return None

        if audio is None:
            return None
        if not audio.startswith(b"RIFF"):
            _log.warning(f"tts modelverse non-wav response bytes={len(audio)}")
            return None
        _log.info(f"tts ok provider=modelverse chars={len(body)} bytes={len(audio)}")
        return audio

    async def _synthesize(self, payload: dict[str, Any], charge: BillingAttempt) -> bytes | None:
        """提交 → 轮询 → 下载；外层的 ``wait_for`` 只管总时长。"""
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        chars = len(payload["input"]["text"])

        response = await self._post(self._submit_url, headers, payload, self._timeout_s)
        status = int(getattr(response, "status_code", 0) or 0)
        if status != 200:
            if 400 <= status < 500 and status != 408:
                charge.finish(status="rejected")
            detail = str(getattr(response, "text", "") or "")[:120]
            _log.warning(f"tts modelverse rejected status={status} stage=submit chars={chars} body={detail}")
            return None

        task_id = str(((_json_body(response).get("output") or {}).get("task_id")) or "")
        if not task_id:
            _log.warning(f"tts modelverse no task_id chars={chars}")
            return None

        urls = await self._wait(task_id, headers, chars, charge)
        if not urls:
            return None
        return await self._fetch(urls[0], self._timeout_s)

    async def _wait(self, task_id: str, headers: dict[str, str], chars: int, charge: BillingAttempt) -> list[str]:
        """轮询到 Success 返回音频链接；失败态或状态读不到都返回空列表。"""
        while True:
            response = await self._get(f"{self._status_url}?task_id={task_id}", headers, self._timeout_s)
            status = int(getattr(response, "status_code", 0) or 0)
            data = _json_body(response)
            output = data.get("output") or {}
            state = str(output.get("task_status") or "")

            if state == _MV_DONE:
                usage = data.get("usage") or output.get("usage") or {}
                quantity = (
                    usage.get("characters", usage.get("character_count", chars)) if isinstance(usage, dict) else 0
                )
                quantity = quantity if isinstance(quantity, int) and quantity >= 0 else chars
                charge.finish(quantity=quantity, usage={"characters": quantity})
                urls = [str(url) for url in (output.get("urls") or []) if url]
                if urls:
                    return urls
                _log.warning(f"tts modelverse success without urls task={task_id}")
                return []
            if state in _MV_FAILED:
                detail = str(output.get("error_message") or "")[:120]
                _log.warning(f"tts modelverse task {state} task={task_id} chars={chars} body={detail}")
                return []
            if status != 200:
                _log.warning(f"tts modelverse status rejected status={status} task={task_id}")
                return []
            await self._sleep(self._poll_interval_s)


class ModelVerseVoiceError(RuntimeError):
    """音色管理失败：消息可直接显示在配置控制台。"""


# 控制台音色管理的同步投递器（method / url / 关键字参数），便于测试注入
Sender = Callable[..., HttpReply]


def _send_http(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    data: dict[str, str] | None = None,
    timeout_s: float = 30.0,
) -> HttpReply:
    with httpx2.Client(timeout=timeout_s) as client:
        return client.request(method, url, headers=headers, params=params, json=json_body, files=files, data=data)


class ModelVerseVoiceAdmin:
    """IndexTTS-2.5 音色管理：上传参考音登记音色、列音色、删音色。

    同步实现——调用方是配置控制台的请求线程，不是机器人事件循环。
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = _MV_BASE_URL,
        model: str = _MV_MODEL,
        timeout_s: float = 30.0,
        sender: Sender | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._base = _mv_root(base_url)
        self._model = model or _MV_MODEL
        self._timeout_s = max(1.0, float(timeout_s))
        self._send_raw = sender or _send_http

    def list(self) -> dict[str, list[dict[str, str]]]:
        """返回 ``{"preset": [...], "custom": [...]}``，每项含 ``id`` / ``name``。"""
        return {"preset": self._list("preset"), "custom": self._list("custom")}

    def create(self, name: str, audio: bytes, filename: str, duration_ms: int) -> dict[str, str]:
        """上传参考音并登记成音色，返回 ``{"id", "name"}``。"""
        label = (name or "").strip()
        if not label:
            raise ModelVerseVoiceError("音色名称不能为空")
        if len(label) > 64:
            raise ModelVerseVoiceError("音色名称最多 64 字")
        if not audio:
            raise ModelVerseVoiceError("参考音是空的")
        if len(audio) > _MV_MAX_UPLOAD_BYTES:
            raise ModelVerseVoiceError(f"参考音最大 15 MiB，当前 {len(audio) / 1024 / 1024:.1f} MiB")

        asset = self._call(
            "POST",
            "/v1/files",
            files={"file": (filename or "reference.wav", audio, _guess_mime(filename))},
            data={
                "purpose": _MV_FILE_PURPOSE,
                "duration_ms": str(min(_MV_MAX_DURATION_MS, max(_MV_MIN_DURATION_MS, int(duration_ms)))),
            },
        )
        asset_id = str(asset.get("id") or "")
        if not asset_id:
            raise ModelVerseVoiceError("平台没有返回素材 ID")

        created = self._call(
            "POST",
            "/v1/audio/voice/upload",
            json_body={"model": self._model, "name": label, "asset_id": asset_id},
        )
        voice_id = str(created.get("id") or "")
        if not voice_id:
            raise ModelVerseVoiceError("平台没有返回音色 ID")
        return {"id": voice_id, "name": label}

    def delete(self, voice_id: str) -> None:
        target = (voice_id or "").strip()
        if not target:
            raise ModelVerseVoiceError("要删除的音色 ID 是空的")
        self._call("POST", "/v1/audio/voice/delete", json_body={"model": self._model, "id": target})

    # ------------------------------------------------------------------

    def _list(self, kind: str) -> list[dict[str, str]]:
        body = self._call(
            "GET",
            "/v1/audio/voice/list",
            params={"model": self._model, "kind": kind},
        )
        items = body.get("list")
        if not isinstance(items, list):
            return []
        return [
            {"id": str(item.get("id") or ""), "name": str(item.get("name") or "")}
            for item in items
            if isinstance(item, dict) and item.get("id")
        ]

    def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if not self._api_key:
            raise ModelVerseVoiceError("没有 ModelVerse key：先在「合成 Key」里填上")
        try:
            response = self._send_raw(
                method,
                f"{self._base}{path}",
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout_s=self._timeout_s,
                **kwargs,
            )
        except Exception as exc:  # 任何传输失败都折成可读一句
            raise ModelVerseVoiceError(f"连不上 ModelVerse：{type(exc).__name__}: {str(exc)[:120]}") from exc

        status = int(getattr(response, "status_code", 0) or 0)
        body = _json_body(response)
        if 200 <= status < 300:
            return body
        detail = ""
        error = body.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or error.get("type") or "")
        suffix = f"：{detail[:160]}" if detail else ""
        raise ModelVerseVoiceError(f"ModelVerse 返回 HTTP {status}{suffix}")


def _guess_mime(filename: str) -> str:
    suffix = (filename or "").rsplit(".", 1)[-1].lower()
    return {
        "mp3": "audio/mpeg",
        "flac": "audio/flac",
        "ogg": "audio/ogg",
        "m4a": "audio/mp4",
    }.get(suffix, "audio/wav")


def tts_configured(cfg: Any) -> bool:
    """全局 TTS 服务参数是否齐全（与 ``cfg.enabled`` 独立，支持全局关、单群开）。"""
    provider = str(getattr(cfg, "provider", "") or "")
    if provider == "amiya":
        return bool(
            (getattr(cfg, "base_url", "") or "").strip()
            and (getattr(cfg, "ref_audio_path", "") or "").strip()
            and (getattr(cfg, "prompt_text", "") or "").strip()
        )
    if provider == "modelverse":
        return bool((getattr(cfg, "api_key", "") or "").strip() and (getattr(cfg, "voice_id", "") or "").strip())
    if provider == "deepseek":
        return bool((getattr(cfg, "api_key", "") or "").strip())
    return False


__all__ = [
    "AmiyaTTS",
    "DeepSeekTTS",
    "ModelVerseTTS",
    "ModelVerseVoiceAdmin",
    "ModelVerseVoiceError",
    "billing_chars",
    "clamp_text",
    "tts_configured",
]
