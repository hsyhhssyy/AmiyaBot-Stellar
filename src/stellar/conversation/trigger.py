"""触发判定：把一条框架消息翻译成「该走哪条路」的四态结果。

为什么单独成模块：判定本身是纯数据的，不该被框架胶水层绑住。胶水层只负责把
``Message`` 传进来（鸭子类型，全部 ``getattr``），这样四态判定就能在离线测试里覆盖，
也不会把 ``amiyabot`` 拖进核心层（分层红线见 ``tests/test_isolation.py``）。

四态：

- ``direct``  ——私聊，直接进 Agent；
- ``mention`` ——群里 @ 了机器人（含「叫名字」的隐性 @），走完整 Agent；
- ``ambient`` ——群里没 @，只是旁听到的，进旁听缓冲交由参与判定决定要不要开口；
- ``ignore``  ——空消息、关了旁听、机器人发的、或频道消息，直接丢弃。

相邻模块：payload 读取在 :mod:`stellar.conversation.payload`，
@ 归属复核在 :mod:`stellar.conversation.at`。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Literal

from stellar.config import AmbientConfig, BotConfig
from stellar.conversation.memory import build_session_key
from stellar.conversation.payload import (
    compact_card_text,
    extract_card_text,
    extract_faces,
    extract_image_urls,
    extract_video_urls,
    extract_voice,
    parse_quoted,
    quote_shape,
)
from stellar.core.contracts import (
    AT_ONLY_TEXT,
    QUOTED_SELF_TEXT,
    VOICE_ONLY_TEXT,
    ChannelKind,
    PluginMessage,
    RequestContext,
)
from stellar.core.logging import get_logger

_log = get_logger(stage="trigger")

Trigger = Literal["direct", "mention", "ambient", "ignore"]

TRIGGER_DIRECT: Trigger = "direct"
TRIGGER_MENTION: Trigger = "mention"
TRIGGER_AMBIENT: Trigger = "ambient"
TRIGGER_IGNORE: Trigger = "ignore"

# 「叫名字」判定用的呼叫词：名字之外只剩这些内容时，认为在叫它。
# 注意不要放单独的「在」——「阿米娅在岛上」会被误判成在叫她。
_SUMMON_WORDS = (
    "在吗",
    "在不在",
    "在么",
    "在嘛",
    "出来",
    "你好",
    "您好",
    "喂",
    "说话",
)

# 「名字 + 请求」：名字在句首且紧跟这些动词时，也是在跟它说话
# （「兔兔帮我查查银灰」）。
_SUMMON_PREFIXES = ("帮我", "给我", "查一下", "查查", "看看", "问一下", "讲讲", "说说")

# 去掉名字后用来判断「还剩多少实义内容」：空白、标点、省略号都算填充物
_FILLER_RE = re.compile(r"[\s\W_]+", re.UNICODE)

# 名字后面紧跟这些字符 = 呼语停顿（「阿米娅，H12-4 掉什么」）。
# 对比：「阿米娅这个干员强吗」名字后面直接接「这」，那是定语，在聊角色。
_ADDRESS_MARKS = "，,、！!？?…。.；;：:～~·"


def looks_like_summon(text: str, names: Sequence[str]) -> bool:
    """判断一条群消息是不是在「叫机器人的名字」（@ 之外的第二条点名通路）。

    为什么需要：群里 @ 是唯一显式通路，但真实用户经常直接喊名字——
    「兔兔在吗」「阿米娅……」。这类消息如果只当旁听，用户会觉得机器人装死。

    为什么必须严格：``阿米娅`` 在明日方舟群里首先是一个**角色名**。
    「阿米娅这个干员强吗」是在聊角色，不是在叫机器人。所以只在下面四种情况认定：

    1. **呼语停顿**：名字后面紧跟逗号/顿号/省略号/空格或到句尾
       （「阿米娅，H12-4 掉什么」「阿米娅……」）；
    2. 名字几乎占了整句（去掉名字只剩填充物）；
    3. 名字之外只剩呼叫词（「兔兔在吗」「阿米娅你好」）；
    4. 名字在句首且紧跟请求动词（「兔兔帮我查查银灰」）。

    第 1 条是最重要的：名字后有没有停顿，恰好区分了「喊人」和「加定语」。

    宁可漏判（退化成旁听，模型仍有机会自己接话），也不要误判——
    在群友聊角色时跳出来回答，比不回答难看得多。
    """
    stripped = (text or "").strip()
    if not stripped:
        return False

    lowered = stripped.lower()
    hit = ""
    for name in names:
        if name and name.lower() in lowered:
            hit = name.lower()
            break
    if not hit:
        return False

    # 1) 呼语停顿：名字后面是标点/空白/句尾 → 在喊人
    position = lowered.find(hit)
    tail = lowered[position + len(hit) :]
    if not tail or tail[0] in _ADDRESS_MARKS or tail[0].isspace():
        return True

    # 名字只抵扣一次：剩下的是「名字之外还说了什么」
    rest = lowered.replace(hit, "", 1)
    core = _FILLER_RE.sub("", rest)

    if not core:
        return True
    if any(core.startswith(word) for word in _SUMMON_WORDS):
        return True
    return lowered.startswith(hit) and core.startswith(_SUMMON_PREFIXES)


def channel_of(data: Any) -> ChannelKind:
    """判定消息来自私聊 / 频道 / 群（与 ``RequestContext.channel`` 取值一致）。"""
    if bool(getattr(data, "is_direct", False)):
        return "direct"
    if str(getattr(data, "guild_id", "") or ""):
        return "channel"
    return "group"


def strip_prefix(text: str, bot_cfg: BotConfig) -> tuple[bool, str]:
    """按 ``bot.prefix`` 校验并剥离前缀，返回 ``(是否满足, 剥离后的文本)``。

    前缀为空时恒满足且原样返回。
    """
    prefix = (bot_cfg.prefix or "").strip()
    if not prefix:
        return True, text
    if text.startswith(prefix):
        return True, text[len(prefix) :].strip()
    return False, text


def is_bot_author(data: Any) -> bool:
    """发送者是不是机器人（含自己以外的其它 Bot）。

    依据是官方事件体的 ``author.bot``，框架 2.1.9 起解包为 ``Message.is_bot``；
    字段缺失时按人处理——宁可少拦一条，也不能把所有消息当成机器人丢掉。

    为什么要过滤：群里的其它机器人常会定时播报、转发、甚至互相 @。
    不过滤有三重代价——污染旁听上下文、触发「叫名字」、以及最危险的
    **两个机器人互相回复形成死循环**（每一轮都是真金白银的 LLM 调用）。
    """
    return bool(getattr(data, "is_bot", False))


def classify(
    data: Any,
    bot_cfg: BotConfig,
    ambient_cfg: AmbientConfig | None = None,
    *,
    quoted_self: bool = False,
) -> Trigger:
    """判定一条消息的来路。

    规则（越靠前越优先）：

    0. 自己发的、以及**其它机器人**发的 → ``ignore``（``bot.ignore_bots``，默认开）；
    1. 私聊 → ``direct``，但配了前缀时必须以该前缀开头，否则 ``ignore``；
    2. 群里 @ 了机器人 → ``mention``（同样受前缀约束）；
    3. 群聊里没 @ 但直接叫了名字（``兔兔在吗`` / ``阿米娅……``）→ ``mention``：
       这是「隐性 @」，走完整 Agent，而不是当旁听；
    4. 群里其余非空消息 → ``ambient``（旁听）；
    5. 其它 → ``ignore``。

    第 0 条连 @ 我们的机器人消息也一并忽略：机器人互相回复会形成无限循环，
    每一轮都是真实 LLM 调用。确实需要「别的机器人来调你」时才关 ``ignore_bots``。

    说明：``ambient`` **不受前缀约束**——前缀是「怎么跟我说话」的约定，
    不该决定「能不能听见别人聊天」；而「叫名字」属于被点名，所以要受前缀约束。
    """
    text = (getattr(data, "text", "") or "").strip()
    image_urls = extract_image_urls(data)
    video_urls = extract_video_urls(data)
    voice_url, _ = extract_voice(data)
    card_text = extract_card_text(data)
    channel = channel_of(data)

    if bool(getattr(data, "is_self", False)):
        return TRIGGER_IGNORE

    # 其它机器人的消息一律不碰（连 @ 我们的也不碰）：
    # 定时播报会污染旁听上下文、触发「叫名字」，而机器人之间互相回复会无限循环烧钱。
    if bot_cfg.ignore_bots and is_bot_author(data):
        return TRIGGER_IGNORE

    if channel == "direct":
        return TRIGGER_DIRECT if strip_prefix(text, bot_cfg)[0] else TRIGGER_IGNORE

    # 引用机器人的消息 = 点着它说话（与 @ 等价）。前缀不匹配就是 ignore，不进旁听。
    if quoted_self:
        return TRIGGER_MENTION if strip_prefix(text, bot_cfg)[0] else TRIGGER_IGNORE

    if bool(getattr(data, "is_at", False)):
        if strip_prefix(text, bot_cfg)[0]:
            return TRIGGER_MENTION
        if not text and not image_urls:
            return TRIGGER_IGNORE
        return TRIGGER_IGNORE

    # 语音、直发视频与独立卡片也算「有话可说」：只发一条而不打字，同样是消息
    if not text and not image_urls and not voice_url and not card_text and not video_urls:
        return TRIGGER_IGNORE

    # 没 @ 但直接叫名字（「兔兔在吗」「阿米娅……」）= 「隐性 @」，走完整 Agent，不进旁听缓冲。
    # 这条判定在 ambient.enabled 之前：它属于「被点名」，不是「旁听」；
    # names 虽然挂在 ambient 段，但语义是「什么叫在叫我」，与旁听开关无关。
    if channel == "group" and ambient_cfg is not None and looks_like_summon(text, ambient_cfg.names):
        return TRIGGER_MENTION if strip_prefix(text, bot_cfg)[0] else TRIGGER_IGNORE

    if ambient_cfg is None or not ambient_cfg.enabled:
        return TRIGGER_IGNORE
    if channel != "group":
        # 频道（guild）暂不旁听：消息形态与群不同，先只把 QQ 群这条链路做对
        return TRIGGER_IGNORE
    return TRIGGER_AMBIENT


def plugin_message(
    data: Any,
    bot_cfg: BotConfig,
    names: Sequence[str],
    account_id: str,
    *,
    quoted_self: bool,
) -> PluginMessage | None:
    """只用本次发言匹配命令。未点名的消息只可能推进已存在的会话。"""
    if getattr(data, "is_self", False) or (bot_cfg.ignore_bots and is_bot_author(data)):
        return None
    channel = channel_of(data)
    user = str(getattr(data, "user_id", "") or "")
    target = str(getattr(data, "channel_id", "") or "")
    if not user or (channel != "direct" and not target):
        return None
    text = (getattr(data, "text", "") or "").strip()
    valid, text = strip_prefix(text, bot_cfg)
    original = text
    addressed = channel == "direct" or bool(getattr(data, "is_at", False)) or quoted_self
    if addressed and not valid:
        return None
    if valid and channel != "channel":
        for name in sorted(names, key=len, reverse=True):
            if name and text[:len(name)].casefold() == name.casefold():
                text = text[len(name):].lstrip().lstrip(_ADDRESS_MARKS).lstrip()
                addressed = True
                break
    return PluginMessage(
        text=text,
        user_id=user,
        channel=channel,
        channel_id=target,
        guild_id=str(getattr(data, "guild_id", "") or ""),
        account_id=account_id,
        message_id=str(getattr(data, "message_id", "") or ""),
        nickname=str(getattr(data, "nickname", "") or ""),
        is_admin=bool(getattr(data, "is_admin", False)),
        addressed=addressed,
        original=original,
        at_target=tuple(str(item) for item in (getattr(data, "at_target", None) or ())),
    )


def build_context(data: Any, bot_cfg: BotConfig, trigger: Trigger) -> RequestContext | None:
    """把框架消息转成纯数据 ``RequestContext``；没有可处理内容时返回 ``None``。

    ``ambient`` 分支刻意不剥离前缀：旁听到的是别人说的话，原样保留才对。

    **群里只 @ 不说话**也是有效输入：用户点了你一下本身就是一句话，
    正文用 :data:`AT_ONLY_TEXT` 顶替，交给模型结合上文回一句（而不是静默丢弃）。
    私聊不存在「空消息」，这种消息只可能是群里的 @。

    **语音**同理：平台给转写就把转写当正文，没转写就用 :data:`VOICE_ONLY_TEXT`
    顶替。语音消息不带文字，是最容易被「没内容就丢」这条规则误杀的一类。
    """
    if trigger == TRIGGER_IGNORE:
        return None

    text = (getattr(data, "text", "") or "").strip()
    image_urls = extract_image_urls(data)
    video_urls = extract_video_urls(data)
    voice_url, voice_text = extract_voice(data)
    card_text = extract_card_text(data)
    quoted_text, quoted_images, quoted_sender, quoted_kind = parse_quoted(data)

    if not quoted_text and not quoted_images:
        payload = getattr(data, "message", None)
        # 有引用痕迹却什么都没解出来：把结构打到日志，方便判断是「平台没推内容」
        # 还是「字段换了名字」。正常引用不会走到这里，所以不会刷屏。
        if isinstance(payload, dict) and (
            payload.get("msg_elements") or str(payload.get("message_type") or "") == "103"
        ):
            _log.warning(f"quote not parsed: {quote_shape(payload)}")

    if trigger != TRIGGER_AMBIENT:
        satisfied, text = strip_prefix(text, bot_cfg)
        if not satisfied:
            return None

    if "[卡片消息]" in text:
        text = compact_card_text(text)

    # 语音：平台自带转写时，转写就是用户说的话，直接当正文（标记保留，同音错字
    # 需要模型按原意理解）；只有音频没有转写时也不能丢——用户明明说了话，
    # 交给模型去请他打字，比装作没听见好。
    if voice_text:
        text = f"（语音转写）{voice_text}" if not text else f"{text}\n（语音转写）{voice_text}"
    elif voice_url and not text:
        text = VOICE_ONLY_TEXT

    if card_text and card_text not in text:
        text = card_text if not text else f"{text}\n{card_text}"

    for vurl in video_urls:
        if vurl not in text:
            line = f"[视频附件] {vurl}"
            text = line if not text else f"{text}\n{line}"

    # 引用内容也算「有话可说」：用户引用一张图只说「这个」，正文极短甚至为空，
    # 但被引用的图和文字才是他要问的东西，不能在这里丢掉。
    if not text and not image_urls and not quoted_text and not quoted_images:
        if trigger != TRIGGER_MENTION:
            return None
        text = AT_ONLY_TEXT
    elif not text and not image_urls and trigger == TRIGGER_MENTION and (quoted_text or quoted_images):
        # 只引用、没打字：引用块已经有内容，但 dispatch 会把空正文当成空消息丢掉
        text = QUOTED_SELF_TEXT

    context = RequestContext(
        text=text,
        user_id=str(getattr(data, "user_id", "") or "unknown"),
        nickname=str(getattr(data, "nickname", "") or ""),
        channel=channel_of(data),
        channel_id=str(getattr(data, "channel_id", "") or ""),
        guild_id=str(getattr(data, "guild_id", "") or ""),
        message_id=str(getattr(data, "message_id", "") or ""),
        is_admin=bool(getattr(data, "is_admin", False)),
        has_image=bool(image_urls or quoted_images),
        image_urls=image_urls,
        has_voice=bool(voice_url or voice_text),
        origin=trigger,  # type: ignore[arg-type]
        at_target=[str(item) for item in (getattr(data, "at_target", None) or [])],
        reference_message_id=str(getattr(data, "reference_message_id", "") or ""),
        quoted_text=quoted_text,
        quoted_images=quoted_images,
        quoted_sender=quoted_sender,
        quoted_kind=quoted_kind,
        raw=data,
        faces=extract_faces(data),
    )
    context.session_key = build_session_key(context)
    return context


__all__ = [
    "AT_ONLY_TEXT",
    "TRIGGER_AMBIENT",
    "TRIGGER_DIRECT",
    "TRIGGER_IGNORE",
    "TRIGGER_MENTION",
    "Trigger",
    "build_context",
    "channel_of",
    "classify",
    "is_bot_author",
    "looks_like_summon",
    "plugin_message",
    "strip_prefix",
]
