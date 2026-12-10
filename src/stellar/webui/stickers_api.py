"""控制台表情包与云端音色管理 State Mixin。"""

from __future__ import annotations

import base64
import binascii
import re
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from typing import Any

from stellar.config.models import TTS_DEFAULT_BASE_URLS
from stellar.core.logging import get_logger
from stellar.integrations.tts import ModelVerseVoiceAdmin, ModelVerseVoiceError
from stellar.stickers import UPDATE_EMPTY

_log = get_logger(stage="webui")
MAX_STICKER_BODY_BYTES = 64 * 1024 * 1024
MAX_STICKER_BYTES = 2 * 1024 * 1024
MAX_STICKER_FILES = 50
_STICKER_ID = re.compile(r"s_[0-9a-f]{12}\Z")
_STICKER_TYPES = {"gif": "image/gif", "png": "image/png", "webp": "image/webp", "jpg": "image/jpeg"}
MAX_VOICE_BYTES = 15 * 1024 * 1024


def _int_param(params: dict[str, list[str]], key: str, default: int, low: int, high: int) -> int:
    raw = (params.get(key) or [""])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _sticker_image(data: bytes) -> bool:
    return (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith((b"GIF87a", b"GIF89a", b"\xff\xd8\xff"))
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    )


def _sticker_uploads(content_type: str, body: bytes) -> list[bytes]:
    """完整校验 multipart 后再入库，数量超限时不产生部分写入。"""
    if len(body) > MAX_STICKER_BODY_BYTES:
        raise ValueError("请求体最大 64MB")
    if "\r" in content_type or "\n" in content_type:
        raise ValueError("上传格式无效")
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
    )
    if message.get_content_type() != "multipart/form-data" or not message.is_multipart() or message.defects:
        raise ValueError("上传格式无效")
    files = [part for part in message.iter_parts() if part.get_filename() is not None]
    if not files:
        raise ValueError("还没选文件")
    if len(files) > MAX_STICKER_FILES:
        raise ValueError("一次最多 50 个文件")
    if any(part.is_multipart() or part.defects for part in files):
        raise ValueError("上传格式无效")
    return [part.get_payload(decode=True) or b"" for part in files]


class _StickersStateMixin:
    """表情包管理与音色增删查方法集。"""

    def sticker_page(self, params: dict[str, list[str]], *, stats: bool = False) -> dict[str, Any]:
        source = self.stickers
        if source is None:
            return {
                "ok": True, "available": False,
                "reason": "没有装配这个组件（救援模式，或功能被关闭）", "items": [], "total": 0,
            }
        try:
            if stats:
                data = source.snapshot()
            else:
                data = source.page(
                    status=(params.get("status") or [""])[0],
                    q=(params.get("q") or [""])[0],
                    offset=_int_param(params, "offset", 0, 0, 1000000),
                    limit=_int_param(params, "limit", 60, 1, 200),
                )
            return {**data, "ok": True, "available": True}
        except Exception as exc:
            _log.warning(f"sticker read failed err={type(exc).__name__}: {exc}")
            return {"ok": False, "available": True, "message": f"读取失败：{type(exc).__name__}"}

    def sticker_import(self, content_type: str, body: bytes) -> tuple[int, dict[str, Any]]:
        source = self.stickers
        if source is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有装配这个组件"}
        try:
            files = _sticker_uploads(content_type, body)
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)}
        counts = dict.fromkeys(("added", "duplicate", "blocked", "invalid", "full"), 0)
        try:
            for data in files:
                outcome = (
                    source.add(data, source="import")
                    if len(data) <= MAX_STICKER_BYTES and _sticker_image(data) else "invalid"
                )
                counts[outcome if outcome in counts else "invalid"] += 1
        except Exception as exc:
            _log.warning(f"sticker import failed err={type(exc).__name__}: {exc}")
            return HTTPStatus.INTERNAL_SERVER_ERROR, {
                "ok": False, **counts, "message": f"导入失败：{type(exc).__name__}",
            }
        return HTTPStatus.OK, {"ok": True, **counts}

    def sticker_action(self, action: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        source = self.stickers
        if source is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有装配这个组件"}
        sticker_id = payload.get("id")
        # 整库操作不需要单条 id
        if action not in ("clear", "relearn-all") and (
            not isinstance(sticker_id, str) or not _STICKER_ID.fullmatch(sticker_id)
        ):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "表情 ID 无效"}
        try:
            if action == "clear":
                if payload.get("confirm") is not True:
                    return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "请确认清空"}
                return HTTPStatus.OK, {"ok": True, "removed": source.clear()}
            if action == "relearn-all":
                if payload.get("confirm") is not True:
                    return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "请确认全部重新学习"}
                return HTTPStatus.OK, {"ok": True, "queued": source.relearn_all()}
            if action == "update":
                for key in ("meaning", "tone", "text_in_image"):
                    if key in payload and not isinstance(payload[key], str):
                        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "标签格式无效"}
                for key in ("emotions", "scenes"):
                    if key in payload and (
                        not isinstance(payload[key], list) or not all(isinstance(item, str) for item in payload[key])
                    ):
                        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "标签格式无效"}
                if "pinned" in payload and not isinstance(payload["pinned"], bool):
                    return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "标签格式无效"}
                verdict = source.update_tags(sticker_id, payload)
                if verdict == UPDATE_EMPTY:
                    return HTTPStatus.BAD_REQUEST, {
                        "ok": False, "message": "含义、情绪、场景不能同时为空（全被过滤也一样）",
                    }
                changed = verdict == "ok"
            elif action == "block":
                changed = source.set_blocked(sticker_id, "人工拉黑")
            elif action in ("unblock", "delete", "relearn"):
                changed = getattr(source, action)(sticker_id)
            else:
                return HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有这个接口"}
        except Exception as exc:
            _log.warning(f"sticker action failed action={action} err={type(exc).__name__}: {exc}")
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"操作失败：{type(exc).__name__}"}
        if not changed:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "这条记录不在了"}
        return HTTPStatus.OK, {"ok": True}

    def _voice_admin(self) -> tuple[ModelVerseVoiceAdmin | None, str]:
        """按文件里当前的 ``tts`` 段造客户端——保存后不重启也能管理音色。"""
        raw = self._read_parsed()[0]
        tts = raw.get("tts")
        tts = tts if isinstance(tts, dict) else {}
        if str(tts.get("provider") or "") != "modelverse":
            return None, "只有合成方式选 IndexTTS-2.5 时才能管理音色"
        api_key = str(tts.get("api_key") or "").strip()
        if not api_key:
            return None, "先填「合成 Key」（ModelVerse 的 API Key）"
        base = str(tts.get("base_url") or "").strip() or TTS_DEFAULT_BASE_URLS["modelverse"]
        return ModelVerseVoiceAdmin(api_key, base_url=base), ""

    def tts_voices(self) -> tuple[int, dict[str, Any]]:
        """列出平台预设音色与自建音色。"""
        admin, reason = self._voice_admin()
        if admin is None:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": reason}
        try:
            voices = admin.list()
        except ModelVerseVoiceError as exc:
            return HTTPStatus.BAD_GATEWAY, {"ok": False, "message": str(exc)}
        return HTTPStatus.OK, {"ok": True, **voices}

    def create_tts_voice(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """上传参考音并登记成音色：一步完成，前端不必分两次请求。"""
        admin, reason = self._voice_admin()
        if admin is None:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": reason}

        encoded = str(payload.get("audio") or "").strip()
        if not encoded:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "还没选参考音"}
        try:
            audio = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "参考音数据不是合法的 base64"}
        if len(audio) > MAX_VOICE_BYTES:
            return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {
                "ok": False,
                "message": f"参考音最大 15 MiB，当前 {len(audio) / 1024 / 1024:.1f} MiB",
            }
        try:
            duration_ms = int(payload.get("duration_ms") or 0)
        except (TypeError, ValueError):
            duration_ms = 0
        if duration_ms <= 0:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "读不出参考音时长，换一个文件再试"}

        try:
            created = admin.create(
                str(payload.get("name") or ""),
                audio,
                str(payload.get("filename") or "reference.wav"),
                duration_ms,
            )
        except ModelVerseVoiceError as exc:
            return HTTPStatus.BAD_GATEWAY, {"ok": False, "message": str(exc)}
        _log.info(f"tts voice created id={created['id']} name={created['name']} bytes={len(audio)}")
        return HTTPStatus.OK, {"ok": True, **created}

    def delete_tts_voice(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        admin, reason = self._voice_admin()
        if admin is None:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": reason}
        voice_id = str(payload.get("id") or "").strip()
        if not voice_id:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺音色 ID"}
        try:
            admin.delete(voice_id)
        except ModelVerseVoiceError as exc:
            return HTTPStatus.BAD_GATEWAY, {"ok": False, "message": str(exc)}
        _log.info(f"tts voice deleted id={voice_id}")
        return HTTPStatus.OK, {"ok": True}
