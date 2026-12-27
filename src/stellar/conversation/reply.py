"""长文本分片、按钮解析与回复通道辅助实现。

分片顺序：段落（空行）→ 行（``\\n``）→ 句（。！？；!?;…）→ 硬切；
切分后做贪心合并，保证每块长度不超 ``limit``、不产生空块、不拆断句子标点。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Iterator, Sequence

from stellar.core.contracts import Button, ReplyChannel, RequestContext
from stellar.core.logging import get_logger

_log = get_logger(stage="reply")

_SENTENCE_RE = re.compile(r"[^。！？；!?;…]*[。！？；!?;…]+|[^。！？；!?;…]+")
_PARAGRAPH_RE = re.compile(r"\n[ \t]*\n")

# 回复里的图片：``![alt](url)`` 与「以图片扩展名结尾的裸 URL」两种形态。
# 只认公网 http(s) 链接——本地路径没法交给平台下载。
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(\s*(https?://[^)\s]+)\s*\)")
_BARE_IMAGE_RE = re.compile(
    r"https?://[^\s<>\"'()\[\]{}，。；：、！？（）]+?\.(?:png|jpe?g|gif|webp|bmp)"
    r"(?:\?[^\s<>\"'()\[\]{}，。；：、！？（）]*)?",
    re.IGNORECASE,
)

# 按钮指令：模型在回复末尾单独写一行 ``[[选项: A | B | C]]``。
# 中文冒号、全角竖线、单层方括号（模型偶尔少写一层）、行尾多一个句号，都要认——
# 解析不到的代价是把 ``[[选项: ...]]`` 原样发进群里，比少几个按钮难看得多。
_CHOICE_RE = re.compile(
    r"\[{1,2}\s*(?:选项|choices?|options?)\s*[:：]\s*([^\[\]]*?)\s*\]{1,2}[。．.！!]?",
    re.IGNORECASE,
)
_CHOICE_SPLIT_RE = re.compile(r"[|｜]")

_STICKER_RE = re.compile(
    r"[\[［]{1,2}[^\S\r\n]*(?:表情|sticker)[^\S\r\n]*[:：]([^\[\]［］\r\n]*)[\]］]{1,2}[。．.！!？?]?",
    re.IGNORECASE,
)

# 语音指令：单独一行 ``[[语音]]``。只有用户明确要听时才由模型写出，
# 解析不到会把标记原样发进群（用户看到四个方括号），所以写法要放宽。
_VOICE_RE = re.compile(r"\[{1,2}\s*(?:语音|voice)\s*\]{1,2}[。．.！!]?", re.IGNORECASE)
# 删除时要把整行一起吃掉：标记独占一行时前后各有一个换行，只删标记会留下空行，
# 而空行是分条符——正文会被拆成两条消息发出去。
_VOICE_LINE_RE = re.compile(
    r"\n?[ \t]*\[{1,2}\s*(?:语音|voice)\s*\]{1,2}[。．.！!]?[ \t]*\n?",
    re.IGNORECASE,
)

# 按钮文字的平台上限（QQ 官方：render_data.label 最多 10 字符）
BUTTON_LABEL_LIMIT = 10
# 一行最多 5 个按钮（平台上限），整条消息最多 5 行
MAX_BUTTON_COLUMNS = 5
MAX_BUTTON_ROWS = 5

# 模型只给了按钮、没给正文时的引导语（按钮必须挂在一条有内容的 markdown 消息上）
CHOICES_PROMPT = "博士，你想看哪一个？"

# 回车：模型偶尔吐 ``\r\n`` 或单独的 ``\r``（老 Mac 换行），QQ 侧要么渲染成方块，
# 要么把整行吞掉；markdown 消息里还会多出一个空行。统一按 ``\n`` 处理。
_CR_RE = re.compile(r"\r\n?")

# 看不见但会占位的字符：零宽空格/连接符、BOM、词连接符、NBSP、全角空格。
# ``str.strip()`` 只认后两个里的空白类，前几个会让 markdown 消息**开头多一个空行**。
_ZERO_WIDTH_RE = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")
_SPACE_ALIASES_RE = re.compile("[\u00a0\u3000]")

# 模型偶尔会把 chat 格式一起吐出来（形如 ``-\n\nAssistant: -``）。这是协议噪声不是内容：
# 既会伪装成「发言」躲过静默判定，也会在群里露出「Assistant:」这种一眼假的标记。
# 只剥行首、只剥协议角色名——「银灰精二：需要 4 个近卫双芯片」这种正常冒号要保留。
_ROLE_PREFIX_RE = re.compile(
    r"^[ \t]*(?:assistant|user|human|system|bot|助手)[ \t]*[:：][ \t]*",
    re.IGNORECASE,
)


def strip_role_prefixes(text: str) -> str:
    """剥掉每行开头的对话角色标记（``Assistant:`` / ``User:`` / ``System:``）。

    只动行首，不动正文里的冒号；也只认协议角色名，不认「我 / 你」这类人称——
    那些在正常接话里出现得太频繁，剥了会把内容改坏。
    """
    return "\n".join(_ROLE_PREFIX_RE.sub("", line) for line in (text or "").splitlines())


def normalize_newlines(text: str) -> str:
    """把 ``\\r\\n`` / ``\\r`` 统一成 ``\\n``（只动回车，不删换行）。"""
    return _CR_RE.sub("\n", text or "")


def clean_text(text: str) -> str:
    """回车归一 + 清掉零宽字符 + 收拾每行行尾与整体首尾空白。

    为什么要专门处理零宽字符：模型常在段落之间塞 ``\u200b``，``strip()`` 不认它，
    于是 QQ 的 markdown 会把它当一行内容渲染——表现就是「第二条消息开头多一个空行」。
    """
    value = normalize_newlines(text)
    # 先剥角色标记再收拾空白：剥完可能多出空行，交给下面的逐行 rstrip 处理
    value = strip_role_prefixes(value)
    value = _ZERO_WIDTH_RE.sub("", value)
    value = _SPACE_ALIASES_RE.sub(" ", value)
    return "\n".join(line.rstrip() for line in value.split("\n")).strip()


def _tidy(text: str) -> str:
    """剔除 URL 后收拾残局：去行尾空白、合并多余空行。"""
    return re.sub(r"\n{3,}", "\n\n", clean_text(text))


def _expand_line_span(text: str, start: int, end: int) -> tuple[int, int]:
    """区间独占一行时把它连同行尾换行一起删掉。

    为什么必须这样：空行现在等于消息分条。只删 URL 字符串会留下一个空行，
    把同一段话凭空拆成两条消息（"上\\nURL\\n下" 会变成 "上\\n\\n下"）。
    """
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    if text[line_start:start].strip() or text[end:line_end].strip():
        return start, end
    return line_start, line_end + 1 if line_end < len(text) else line_end


def _cut_spans(text: str, spans: Sequence[tuple[int, int]]) -> str:
    """删除若干区间（自动合并重叠部分）。"""
    if not spans:
        return text

    expanded = sorted(
        (_expand_line_span(text, start, end) for start, end in spans),
        key=lambda span: span[0],
    )
    pieces: list[str] = []
    cursor = 0
    for start, end in expanded:
        if start < cursor:  # 与前一个区间重叠（例如 Markdown 图片里的裸 URL）
            cursor = max(cursor, end)
            continue
        pieces.append(text[cursor:start])
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def strip_image_urls(text: str) -> str:
    """剥掉正文里的所有图片链接，**不返回图片**。

    给主动接话用：它只该说一句话。工具返回的图片链接既不该发图（插一句还配图很出戏），
    也不该以裸 URL 的形式留在正文里——`http://…/artifact.png` 用户点不开、读不懂，
    还占满屏幕。剥完如果什么都不剩，调用方会按「这轮不说话」处理。
    """
    raw = clean_text(text or "")
    spans = [match.span() for match in _MD_IMAGE_RE.finditer(raw)]
    spans += [match.span() for match in _BARE_IMAGE_RE.finditer(raw)]
    if not spans:
        return raw
    return _tidy(_cut_spans(raw, spans))


def extract_images(text: str, limit: int = 3) -> tuple[str, list[str]]:
    """从回复文本里剥离图片链接，返回 ``(剩余文本, 图片 URL 列表)``。

    只做「认出哪些是图」这件事：怎么上传、怎么发 ``msg_type=7`` 属于框架职责
    （``amiyabot`` 的 ``Chain.image()`` 已经实现），本项目不碰协议细节。

    规则：

    - 支持 Markdown 图片 ``![alt](url)`` 与裸链接两种形态，按出现顺序去重；
    - 最多取 ``limit`` 张，**超出的图片链接同样从正文里剔除**：一串裸 URL 发进群，
      用户看到的是满屏 `http://…`，既点不开也读不懂。剔除数量记 INFO 日志；
    - 仅识别 ``http(s)`` 且以 png/jpg/jpeg/gif/webp/bmp 结尾的链接，避免误伤普通网页。

    Args:
        text: 模型回复原文。
        limit: 最多提取几张，``<= 0`` 时一张都不取（正文原样返回）。

    Returns:
        ``(清理后的文本, 图片 URL 列表)``。
    """
    raw = clean_text(text or "")
    if limit <= 0:
        return raw, []

    found: list[str] = []
    spans: list[tuple[int, int]] = []
    # 超出上限的**唯一** URL 数：它们同样从正文剔除，只记一条日志。
    # 不剔的话，一次返回 24 张皮肤图的工具会把回复撑成一串裸链接。
    overflow = 0

    for match in _MD_IMAGE_RE.finditer(raw):
        url = match.group(1)
        spans.append(match.span())
        if url in found:
            continue
        if len(found) < limit:
            found.append(url)
        else:
            overflow += 1

    for match in _BARE_IMAGE_RE.finditer(raw):
        url = match.group(0)
        # 重复出现的链接同样要删干净（只发一张图，但正文里不留裸 URL）
        spans.append(match.span())
        if url in found:
            continue
        if len(found) < limit:
            found.append(url)
        else:
            overflow += 1

    if overflow:
        _log.info(f"image links dropped over_limit={overflow} limit={limit}")

    return _tidy(_cut_spans(raw, spans)), found


def extract_sticker(text: str) -> tuple[str, str]:
    """剥掉所有表情标记，仅返回最后一个标记里的 id 或意图。"""
    raw = clean_text(text)
    matches = list(_STICKER_RE.finditer(raw))
    if not matches:
        return raw, ""
    cleaned = _tidy(_cut_spans(raw, [match.span() for match in matches]))
    token = matches[-1].group(1).strip().strip("。．.！!？?，,；;、 ")
    return cleaned, token


def extract_voice_flag(text: str) -> tuple[str, bool]:
    """剥离 ``[[语音]]`` 指令，返回 ``(剩余文本, 是否需要念出来)``。

    模型用单独一行 ``[[语音]]`` 表示「用户这次要听语音」。与按钮指令同构：
    标记本身不能发给用户（会被当成乱码），这里把它连同整行一起删掉。

    规则：

    - 出现多次只算一次——一条回复只会合成一次，不需要计数；
    - 删完收拢多余空行：空行是分条符，留着它会把正文拆成两条消息；
    - 括号层数、全角/半角方括号、``voice`` 写法都认（模型偶尔少写一层）。
    """
    raw = text or ""
    if not _VOICE_RE.search(raw):
        return raw, False

    cleaned = _VOICE_LINE_RE.sub("\n", raw)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, True


def extract_choices(text: str, limit: int = 6) -> tuple[str, list[Button]]:
    """从回复里剥离按钮指令，返回 ``(剩余文本, 按钮列表)``。

    模型用一行 ``[[选项: 看皮肤A | 看皮肤B | 换一批]]`` 表示「这条回复需要用户选一下」。
    指令行本身不能发给用户（会被当成乱码），这里把它连同整行一起删掉。

    规则：

    - 支持中英文冒号、半角/全角竖线；``选项`` / ``choice`` / ``option`` 都认；
    - 出现多次时**只保留最后一组**（一条消息只能挂一个键盘，取最后 = 模型最终想给的）；
    - 选项按竖线切分，空项丢弃，按 ``data`` 去重；
    - ``label`` 截到平台上限 :data:`BUTTON_LABEL_LIMIT`，``data`` 保留完整句子；
    - 最多 ``limit`` 个（``<= 0`` 时一个都不取，指令行照样删掉）。

    Args:
        text: 模型回复原文。
        limit: 最多保留几个按钮。

    Returns:
        ``(清理后的文本, 按钮列表)``；没有指令时原样返回、按钮为空。
    """
    raw = clean_text(text or "")
    matches = list(_CHOICE_RE.finditer(raw))
    if not matches:
        return raw, []

    buttons: list[Button] = []
    if limit > 0:
        for payload in reversed([match.group(1) for match in matches]):
            parsed: list[Button] = []
            seen = set()
            for piece in _CHOICE_SPLIT_RE.split(payload):
                option = piece.strip().strip("「」\"'")
                if not option or option in seen:
                    continue
                seen.add(option)
                parsed.append(Button(label=option[:BUTTON_LABEL_LIMIT], data=option))
            if parsed:
                buttons = parsed[:limit]
                break

    cleaner = _tidy(_cut_spans(raw, [match.span() for match in matches]))
    return cleaner, buttons


def build_button_rows(
    buttons: Sequence[Button],
    columns: int = 3,
    max_rows: int = MAX_BUTTON_ROWS,
) -> list[list[Button]]:
    """把按钮按 ``columns`` 一行排布；行列数都夹在平台上限内。"""
    if not buttons:
        return []
    cols = min(max(1, int(columns)), MAX_BUTTON_COLUMNS)
    rows: list[list[Button]] = []
    for start in range(0, len(buttons), cols):
        rows.append(list(buttons[start : start + cols]))
        if len(rows) >= max_rows:
            break
    return rows


def _iter_sentences(line: str) -> Iterator[str]:
    """按中英文句末标点切句，标点跟随前一句（不丢标点）。"""
    for match in _SENTENCE_RE.finditer(line):
        piece = match.group(0).strip()
        if piece:
            yield piece


def _hard_cut(text: str, limit: int) -> Iterator[str]:
    """兜底硬切：超长且切不出更小单元时按 ``limit`` 均分。"""
    for start in range(0, len(text), limit):
        piece = text[start : start + limit]
        if piece:
            yield piece


def _iter_units(text: str, limit: int) -> Iterator[tuple[str, str]]:
    """产出 ``(sep, piece)``：``sep`` 为该块前需要补的分隔符（``""`` 或 ``"\\n"``）。"""
    first = True
    for paragraph in _PARAGRAPH_RE.split(text):
        if not paragraph.strip():
            continue
        for line in paragraph.split("\n"):
            stripped_line = line.strip()
            if not stripped_line:
                continue

            line_needs_break = not first
            if len(stripped_line) <= limit:
                yield ("\n" if line_needs_break else "", stripped_line)
                first = False
                continue

            sub_first = True
            for sentence in _iter_sentences(stripped_line):
                if len(sentence) <= limit:
                    yield ("\n" if (line_needs_break and sub_first) else "", sentence)
                    first = False
                    sub_first = False
                    continue
                for index, piece in enumerate(_hard_cut(sentence, limit)):
                    need_break = line_needs_break and sub_first and index == 0
                    yield ("\n" if need_break else "", piece)
                    first = False
                    sub_first = False


def split_text(text: str, limit: int) -> list[str]:
    """把长文本切分为若干块，每块长度 ≤ ``limit``。

    Args:
        text: 原文（可以含空行、换行）。
        limit: 单块最大字符数，必须 > 0。

    Returns:
        分片列表；空文本返回 ``[]``，不产生空字符串块。

    Raises:
        ValueError: ``limit <= 0``。
    """
    if limit <= 0:
        raise ValueError("limit 必须大于 0")

    stripped = clean_text(text or "")
    if not stripped:
        return []
    if len(stripped) <= limit:
        return [stripped]

    chunks: list[str] = []
    current = ""
    for sep, piece in _iter_units(stripped, limit):
        if not current:
            current = piece
            continue
        candidate = f"{current}{sep}{piece}"
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks


def split_paragraphs(text: str, limit: int) -> list[str]:
    """按空行切段：每个空行都是一条消息的边界。

    与 :func:`split_text` 的区别：``split_text`` 只按长度切，短回复永远是一条；
    这里把「空行」当作**消息分条符**（提示词里已向模型说明），每段单独发一条。
    段内仍按 ``limit`` 限额切分，因此超长段落会被继续拆开。

    Args:
        text: 原文（空行分隔段落）。
        limit: 单块最大字符数，必须 > 0。

    Returns:
        分片列表；空文本返回 ``[]``，不产生空字符串块。

    Raises:
        ValueError: ``limit <= 0``。
    """
    if limit <= 0:
        raise ValueError("limit 必须大于 0")

    stripped = clean_text(text or "")
    if not stripped:
        return []

    chunks: list[str] = []
    for piece in _PARAGRAPH_RE.split(stripped):
        paragraph = piece.strip()
        if paragraph:
            chunks.extend(split_text(paragraph, limit))
    return chunks


async def send_chunks(
    channel: ReplyChannel,
    ctx: RequestContext,
    chunks: Sequence[str],
    interval_s: float = 0.0,
    buttons: Sequence[Sequence[Button]] = (),
    at: bool = False,
    proactive_followups: bool = False,
    on_sent: Callable[[int, int, str, bool, int], None] | None = None,
) -> int:
    """逐条发送分片，返回成功条数；任一条失败即停止（不做重试轰炸）。

    ``buttons`` 只挂在**最后一条非空分片**上：按钮是给「说完之后再问你一句」用的，
    挂在中间那条会让人以为后面还有内容，也拿不到最终答案的上下文。

    ``at`` 只作用于**第一条**发出去的分片：@ 一次就够了，每条都 @ 是刷屏。

    ``proactive_followups`` 只作用于**第二条及之后**的分片：希望它们发成普通消息，
    别在客户端显示成一连串「回复 你」。第一条必须是带锚点的被动回复（那是这次对话的
    入口），所以这个标记永远不给第一条。通道不支持时忽略即可，不能因此丢消息。

    ``on_sent`` 是逐条的观测回调 ``(序号, 总数, 正文, 是否成功, 毫秒)``，
    序号从 0 开始；失败的那一条也会回调。它只服务于回复记录，异常一律吞掉。
    """
    sent = 0
    total = len(chunks)
    last_index = max((index for index, chunk in enumerate(chunks) if chunk), default=-1)
    for index, chunk in enumerate(chunks):
        chunk = clean_text(chunk)
        if not chunk:
            continue
        started = time.monotonic()
        try:
            await channel.send(
                ctx,
                chunk,
                buttons=buttons if index == last_index else (),
                at=at and sent == 0,
                proactive=proactive_followups and sent > 0,
            )
        except Exception as exc:  # 发送失败只记日志
            _log.error(
                f"reply send failed index={index + 1}/{total} err={type(exc).__name__}: {exc}",
                extra={"session_key": ctx.session_key or "-", "stage": "reply"},
            )
            _notify_sent(on_sent, index, total, chunk, False, int((time.monotonic() - started) * 1000))
            return sent
        _notify_sent(on_sent, index, total, chunk, True, int((time.monotonic() - started) * 1000))
        sent += 1
        if interval_s > 0 and index < total - 1:
            await asyncio.sleep(interval_s)
    return sent


def _notify_sent(
    callback: Callable[[int, int, str, bool, int], None] | None,
    index: int,
    total: int,
    chunk: str,
    ok: bool,
    ms: int,
) -> None:
    """把「发出去一条」交给回调；回调是旁路，不能影响发送结果。"""
    if callback is None:
        return
    try:
        callback(index, total, chunk, ok, ms)
    except Exception as exc:  # 记录坏掉不该改变「发了几条」
        _log.debug(f"send callback skipped err={type(exc).__name__}: {exc}")


class ListReplyChannel:
    """测试用 ``ReplyChannel``：把每条消息追加进 ``sent``（不触网、不依赖框架）。"""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.images: list[list[str]] = []
        self.contexts: list[RequestContext] = []
        self.buttons: list[list[list[Button]]] = []
        self.at_flags: list[bool] = []
        self.proactive_flags: list[bool] = []
        self.voices: list[str] = []
        self.stickers: list[str | bytes] = []

    async def send(
        self,
        ctx: RequestContext,
        text: str,
        images: Sequence[str] = (),
        buttons: Sequence[Sequence[Button]] = (),
        at: bool = False,
        proactive: bool = False,
        voice: str = "",
        sticker: str | bytes = "",
    ) -> None:
        self.sent.append(text)
        self.images.append(list(images))
        self.contexts.append(ctx)
        self.buttons.append([list(row) for row in buttons])
        self.at_flags.append(at)
        self.proactive_flags.append(proactive)
        if voice:
            self.voices.append(voice)
        if sticker:
            self.stickers.append(sticker)

    def clear(self) -> None:
        """清空已记录内容（便于一个用例内复用）。"""
        self.sent.clear()
        self.images.clear()
        self.contexts.clear()
        self.buttons.clear()
        self.at_flags.clear()
        self.proactive_flags.clear()
        self.voices.clear()
        self.stickers.clear()

    @property
    def joined(self) -> str:
        """把已发送内容拼回一条字符串（断言用）。"""
        return "\n".join(self.sent)

    @property
    def sent_images(self) -> list[str]:
        """所有已发送图片 URL（拍平，断言用）。"""
        return [url for batch in self.images for url in batch]

    @property
    def sent_buttons(self) -> list[Button]:
        """所有已发送按钮（拍平，断言用）。"""
        return [button for batch in self.buttons for row in batch for button in row]


__all__ = [
    "BUTTON_LABEL_LIMIT",
    "clean_text",
    "normalize_newlines",
    "CHOICES_PROMPT",
    "MAX_BUTTON_COLUMNS",
    "MAX_BUTTON_ROWS",
    "ListReplyChannel",
    "build_button_rows",
    "extract_choices",
    "extract_images",
    "extract_sticker",
    "extract_voice_flag",
    "send_chunks",
    "split_paragraphs",
    "strip_role_prefixes",
    "split_text",
]
