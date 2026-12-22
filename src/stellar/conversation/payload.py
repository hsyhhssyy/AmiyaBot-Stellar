"""从框架消息 payload 里读纯数据：图片/语音附件与引用内容。

这是「平台推了什么 → 我们能读到什么」的翻译层：不依赖框架、不触网，可以离线覆盖。
``trigger.py`` 的判定只消费这里的返回值。

为什么单独成模块：引用解析的规则很密（嵌套上限、去重、聊天记录识别、分级截断），
混在触发判定里会让「一条消息该走哪条路」这件小事淹没在细节里。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterator
from typing import Any

from stellar.core.contracts import FaceEmoji, RequestContext

# 引用内容的上限：引用是「补充上下文」而不是主体，堆太多反而稀释当前问题。
# 聊天记录（message_type=102）要单独放宽：它本身是一整段多人对话，
# 截太短只能看到开头几轮，反而更容易理解错。
_QUOTED_MAX_CHARS = 400
_QUOTED_RECORD_MAX_CHARS = 1500
_QUOTED_MAX_IMAGES = 4
_QUOTED_MAX_DEPTH = 3
_QUOTED_MAX_ELEMENTS = 40

# 聊天记录的正文标记（官方示例里是「=== 消息 1 ===」这种分段）
_RECORD_MARK = "=== 消息"

# QQ 表情标记：<faceType=4,faceId="",ext="eyJ0ZXh0IjoiW+aDiuiutl0ifQ==">
_FACE_RE = re.compile(r'<faceType=(\d+),\s*faceId="([^"]*)"(?:,\s*ext="([^"]*)")?\s*>')


def extract_voice(data: Any) -> tuple[str, str]:
    """从框架消息里取出语音：``(音频 URL, 平台侧转写文本)``。

    两个字段都由适配器解包好（``MessageStructure.voice`` / ``voice_text``，
    amiyabot>=2.1.9 起），转写缺失时是空串。

    QQ 对多数语音自带转写，这条路径**零依赖、零延迟**。拿不到转写时由调用方
    决定怎么说话，不能因此把整条消息丢掉：用户确实说了话。
    """
    url = str(getattr(data, "voice", "") or "").strip()
    asr = str(getattr(data, "voice_text", "") or "").strip()
    return url, asr


_QUOTED_MAX_VIDEOS = 2


def extract_video_urls(data: Any) -> list[str]:
    """从框架消息里取出直发视频 URL（读 ``data.video`` 与顶层 ``attachments``），最多 2 条。"""
    urls: list[str] = []

    def add(raw_url: Any) -> None:
        url = str(raw_url or "").strip()
        if url and url not in urls and len(urls) < _QUOTED_MAX_VIDEOS:
            urls.append(url)

    raw = getattr(data, "video", None)
    if isinstance(raw, str):
        add(raw)
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            add(item if isinstance(item, str) else getattr(item, "url", ""))

    payload = data if isinstance(data, dict) else getattr(data, "message", None)
    if isinstance(payload, dict):
        for attachment in payload.get("attachments") or []:
            if not isinstance(attachment, dict):
                continue
            if str(attachment.get("content_type") or "").lower().startswith("video"):
                add(attachment.get("url"))

    return urls


def extract_image_urls(data: Any) -> list[str]:
    """从框架消息里取出图片 URL（只取字符串，不下载）。

    框架把附件按类型分流，图片放在 ``data.image`` 里；这里兼容「单个字符串」
    与「对象列表」两种形态，取不到就是空列表。
    """
    raw = getattr(data, "image", None) or []
    if isinstance(raw, str):
        return [raw]

    urls: list[str] = []
    for item in raw:
        url = item if isinstance(item, str) else getattr(item, "url", "")
        if url:
            urls.append(str(url))
    return urls


def extract_faces(data: Any) -> list[FaceEmoji]:
    """读取正文里的 QQ 表情标记，名字从 ``ext`` 的 base64 JSON 里取。

    官方 API 不给这类表情的图片地址，只能拿到名字；``faceType=6`` 的动画表情
    另有图片附件，走正常的图片收集，这里不重复记。
    """
    payload = data if isinstance(data, dict) else getattr(data, "message", None)
    text = getattr(data, "text", None)
    if text is None and isinstance(payload, dict):
        text = payload.get("content")
    if not isinstance(text, str) or "<faceType" not in text:
        return []

    faces: list[FaceEmoji] = []
    for match in _FACE_RE.finditer(text):
        face_type = int(match.group(1))
        face_id = match.group(2).strip()
        name = _face_name(match.group(3) or "")
        if not name and not face_id:
            continue
        faces.append(FaceEmoji(name, face_type, face_id))
    return faces


def _face_name(ext: str) -> str:
    if not ext:
        return ""
    try:
        raw = base64.b64decode(ext + "=" * (-len(ext) % 4), validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return ""
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str):
        return ""
    name = text.strip().strip("[]［］【】").strip()
    if not name or len(name) > 12 or any(char in name for char in "<>\r\n\t"):
        return ""
    return name


def _iter_msg_elements(elements: Any, depth: int = 0) -> Iterator[dict]:
    """深度优先遍历 ``msg_elements``。

    平台用它表达「一条消息里嵌了别的消息」：引用（103）、聊天记录（102）、
    并行消息（101）都是这个结构，而且可以层层嵌套。深度和条数都设上限——
    一份很长的聊天记录转发能展开出上百个元素，全读完只会拖慢判定、挤爆预算。
    """
    if not isinstance(elements, list) or depth > _QUOTED_MAX_DEPTH:
        return

    for index, item in enumerate(elements):
        if index >= _QUOTED_MAX_ELEMENTS or not isinstance(item, dict):
            continue
        yield item
        if item.get("msg_elements"):
            yield from _iter_msg_elements(item["msg_elements"], depth + 1)


def _first_text(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _ark_source_and_title(ark: dict[str, Any]) -> tuple[str, str]:
    """从 ``ark_data``（或小程序 ``meta`` JSON）提取来源与标题。"""
    fields = ark.get("fields") if isinstance(ark.get("fields"), dict) else {}
    meta = ark.get("meta") if isinstance(ark.get("meta"), dict) else {}
    detail = meta.get("detail_1") if isinstance(meta.get("detail_1"), dict) else {}
    news = meta.get("news") if isinstance(meta.get("news"), dict) else {}

    source = _first_text(
        ark.get("source"),
        fields.get("source"),
        fields.get("app"),
        detail.get("title"),
        news.get("tag"),
    )
    title = _first_text(
        fields.get("title"),
        fields.get("desc"),
        detail.get("desc"),
        news.get("title"),
        ark.get("title"),
    )
    return source, title


def _ark_text(ark: Any) -> str:
    """卡片消息（``ark_data``）的可读文本。

    同时带来源和标题时拼成 ``[卡片·来源：...] ...``，供工具定位视频或内容来源；
    只有标题或提示时保持既有优先级（``prompt`` 优先，其次标题/描述）。
    """
    if not isinstance(ark, dict):
        return ""

    source, title = _ark_source_and_title(ark)
    if source and title:
        return f"[卡片·来源：{source}] {title}"

    prompt = str(ark.get("prompt") or "").strip()
    if prompt:
        return prompt
    if title:
        return title
    if source:
        return f"[卡片·来源：{source}]"
    return ""


_CARD_NOISE_PREFIXES = ("preview:", "preview：", "source_logo:", "source_logo：")


def compact_card_text(text: str) -> str:
    """裁掉框架展开 ``[卡片消息]`` 里的冗长封面图/图标 URL，避免挤掉 ``source`` / ``title``。"""
    if "[卡片消息]" not in text:
        return text
    kept = [
        line
        for line in text.splitlines()
        if not line.strip().lower().startswith(_CARD_NOISE_PREFIXES)
    ]
    return "\n".join(kept).strip()


def extract_card_text(data: Any) -> str:
    """从消息体顶层提取独立卡片（``ark_data`` / ``ark``）的可读文本。"""
    payload = data if isinstance(data, dict) else getattr(data, "message", None)
    if isinstance(payload, dict):
        for key in ("ark_data", "ark"):
            text = _ark_text(payload.get(key))
            if text:
                return text
    for key in ("ark_data", "ark"):
        text = _ark_text(getattr(data, key, None))
        if text:
            return text
    return ""


def _is_record_element(item: dict[str, Any]) -> bool:
    """这个元素是不是「聊天记录」（合并转发）而不是单条消息。

    两个判据都认：``message_type=102`` 是官方定义；正文里的 ``=== 消息 N ===``
    是平台实际下发的分段标记。引用聊天记录时两者至少命中一个。
    """
    if item.get("message_type") == 102:
        return True
    return _RECORD_MARK in str(item.get("content") or "")


# 合并转发（「群聊的聊天记录」）的解析上限：卡片只给人看最近的一段，
# 一条记录几十条消息时，全存下来会把聊天归档撑成几十倍
_FORWARD_LIMIT = 20
_FORWARD_TEXT_LIMIT = 600
_FORWARD_IMAGES = 4
_ATTACHMENT_TYPE = re.compile(r"类型:\s*([^\s]+)")
_ATTACHMENT_URL = re.compile(r"URL:\s*(\S+)")


def _same_forward(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """两条转发条目是不是同一条消息。

    只比发信人、正文与图片**张数**：平台把同一段记录序列化两遍时，图片的签名
    ``rkey`` 会重新生成，URL 不同但内容相同，按 URL 比会漏判成「两条不同消息」。
    """
    return (
        str(left.get("name") or "") == str(right.get("name") or "")
        and str(left.get("text") or "") == str(right.get("text") or "")
        and len(left.get("images") or []) == len(right.get("images") or [])
    )


def _collapse_repeated_forward(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """去掉平台重复序列化的整段记录。

    实测平台会把同一段聊天记录在正文里连写两遍（前一半是预览、后一半是完整内容），
    于是 4 条消息变成 8 条。只处理「整段恰好重复 k 次」这一种形态，且要求每份至少
    两条：单条消息连发两次（复读、手滑）是真实存在的，不能当成重复删掉。
    """
    total = len(entries)
    for size in range(2, total // 2 + 1):
        if total % size:
            continue
        if all(_same_forward(entries[index], entries[index % size]) for index in range(total)):
            return entries[:size]
    return entries


def collapse_forward(items: Any) -> list[dict[str, Any]]:
    """已经拆好的条目去重：给归档迁移用（旧记录里存的是重复两份）。"""
    if not isinstance(items, list):
        return []
    return _collapse_repeated_forward([item for item in items if isinstance(item, dict)])


def parse_forward(text: str) -> list[dict[str, Any]]:
    """把合并转发的正文拆成 ``[{name, text, images}]``；不是聊天记录时返回空表。

    平台把「群聊的聊天记录」序列化进**正文**（不是引用块），形如::

        [群聊的聊天记录]
        === 消息 1 ===
        [消息内容] byzc有批啊
        [发送者] 小红帽
        [附件1] 类型:图片 文件名:… URL:https://…

    直接当普通文字显示就是一大坨方括号；这里只拆出「谁说了什么、有没有图」，
    卡片和弹窗都按这份结构渲染。

    平台有时把同一段记录连写两遍（4 条变 8 条），这里会先合并重复的一份。
    """
    raw = str(text or "")
    if _RECORD_MARK not in raw:
        return []
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith(_RECORD_MARK):
            if current is not None:
                entries.append(current)
            current = {"name": "", "text": "", "images": []}
            continue
        if current is None:
            continue
        if stripped.startswith("[消息内容]"):
            body = stripped[len("[消息内容]") :].strip()
            current["text"] = f"{current['text']}\n{body}" if current["text"] else body
        elif stripped.startswith("[发送者]"):
            current["name"] = stripped[len("[发送者]") :].strip()
        elif stripped.startswith("[附件"):
            kind = _ATTACHMENT_TYPE.search(stripped)
            url = _ATTACHMENT_URL.search(stripped)
            if url and (kind is None or kind.group(1) == "图片") and len(current["images"]) < _FORWARD_IMAGES:
                current["images"].append(url.group(1))
    if current is not None:
        entries.append(current)

    out: list[dict[str, Any]] = []
    for item in _collapse_repeated_forward(entries)[:_FORWARD_LIMIT]:
        name = str(item["name"] or "")[:64]
        body = str(item["text"] or "")[:_FORWARD_TEXT_LIMIT]
        if not name and not body and not item["images"]:
            continue
        out.append({"name": name, "text": body, "images": list(item["images"])})
    return out


def parse_quoted(data: Any) -> tuple[str, list[str], str, str]:
    """从群消息的 ``msg_elements`` 里取出「被引用的内容」。

    为什么需要：用户引用一张图再 @ 机器人说「看看这个」时，平台把原消息放在
    ``msg_elements``（``message_type=103``）随事件一起推过来，但 ``amiyabot`` 只解了
    顶层 ``content`` / ``attachments``，所以机器人只看得见后半句「看看这个」，
    图完全丢失——表现成「没收到图片」。

    这里不调任何接口：数据本来就在事件体里，只是没人读。

    Returns:
        ``(text, image_urls, sender_nickname, kind)``。
        ``kind`` 为 ``"message"``（单条消息）或 ``"record"``（聊天记录）；
        没有引用时四元全为空。

    Note:
        1. 与当前消息自身的内容做去重：某些推送形态会把当前消息也塞进列表，
           不去重就会把「看看这个」当成被引用的原话重复一遍。
        2. 聊天记录是**多人对话**，没有单一发送者，所以 ``sender`` 强制清空——
           否则会把记录里最后一条的发言人当成「这条引用是谁说的」。
    """
    payload = getattr(data, "message", None)
    if not isinstance(payload, dict):
        return "", [], "", ""

    elements = payload.get("msg_elements")
    if not elements:
        return "", [], "", ""

    own_text = compact_card_text(str(payload.get("content") or "").strip())
    own_images = set(extract_image_urls(data))
    own_videos = set(extract_video_urls(data))

    texts: list[str] = []
    images: list[str] = []
    videos: list[str] = []
    sender = ""
    kind = "message"

    for item in _iter_msg_elements(elements):
        if _is_record_element(item):
            kind = "record"

        body = compact_card_text(str(item.get("content") or "").strip())
        if body and body != own_text and body not in texts:
            texts.append(body)

        for attachment in item.get("attachments") or []:
            if not isinstance(attachment, dict):
                continue
            ctype = str(attachment.get("content_type") or "").lower()
            url = str(attachment.get("url") or "").strip()
            if not url:
                continue
            if ctype.startswith("image"):
                if url not in own_images and url not in images:
                    images.append(url)
            elif ctype.startswith("video"):
                if url not in own_videos and url not in videos and len(videos) < _QUOTED_MAX_VIDEOS:
                    videos.append(url)

        if not texts:
            ark = _ark_text(item.get("ark_data"))
            if ark:
                texts.append(ark)

        if not sender:
            author = item.get("author")
            if isinstance(author, dict):
                sender = str(author.get("username") or "").strip()

    if kind == "record":
        sender = ""

    body_text = "\n".join(texts).strip()
    video_lines = [f"[视频附件] {url}" for url in videos if url not in body_text]
    limit = _QUOTED_RECORD_MAX_CHARS if kind == "record" else _QUOTED_MAX_CHARS

    if not video_lines:
        text = body_text
        if len(text) > limit:
            # 明说「已截断」：只加一个省略号，模型会以为自己看到了完整对话，
            # 然后基于残缺上下文下结论——这比看不到更糟。
            text = text[:limit].rstrip() + "…（引用内容过长，已截断）"
    else:
        video_block = "\n".join(video_lines)
        if body_text:
            room = max(0, limit - len(video_block) - 16)
            if len(body_text) > room:
                body_text = (body_text[:room].rstrip() + "…（部分文字已截断）") if room > 0 else ""
        text = f"{body_text}\n{video_block}".strip() if body_text else video_block

    return text, images[:_QUOTED_MAX_IMAGES], sender, kind


def quote_shape(payload: dict[str, Any]) -> str:
    """引用解不出内容时，把结构摘要打进日志。

    只打**键名和条数**，不打具体内容：目的是核对平台字段有没有变
    （比如 ``msg_elements`` 改名、图片挪到别的字段），不是记录用户说了什么。
    """
    elements = payload.get("msg_elements")
    if not isinstance(elements, list):
        return f"message_type={payload.get('message_type')!r} no_msg_elements keys={sorted(payload)}"

    shapes = []
    for item in elements[:3]:
        if isinstance(item, dict):
            shapes.append("{" + ",".join(sorted(item)) + "}")
        else:
            shapes.append(type(item).__name__)
    return f"message_type={payload.get('message_type')!r} n={len(elements)} {' '.join(shapes)}"


def format_quoted(ctx: RequestContext) -> str:
    """把引用内容渲染成带标记的一段前缀，供拼进模型输入。

    标记不能省：模型必须分清「引用里的话」和「用户这次说的话」，
    否则会把别人的问题当成自己的任务来答。
    """
    if not ctx.has_quoted:
        return ""

    if ctx.quoted_kind == "record":
        # 聊天记录是几个人在说话，不能让模型当成「某个人说的这一句」
        head = "[引用了一段聊天记录（多人对话）]"
    elif ctx.quoted_sender:
        head = f"[引用 @{ctx.quoted_sender} 的消息]"
    else:
        head = "[引用消息]"
    parts = [head]
    if ctx.quoted_text:
        parts.append(ctx.quoted_text)
    if ctx.quoted_images:
        parts.append(f"（含 {len(ctx.quoted_images)} 张图片，见附图）")
    parts.append("[引用结束]")
    return "\n".join(parts)


__all__ = [
    "collapse_forward",
    "compact_card_text",
    "extract_card_text",
    "extract_faces",
    "extract_image_urls",
    "extract_video_urls",
    "extract_voice",
    "format_quoted",
    "parse_forward",
    "parse_quoted",
    "quote_shape",
]
