"""回复通道：把「正文 + 图片 + 按钮」交给框架发出去。

本模块只做「纯数据 → 框架动作」，不做任何决策（分片、剥离、@ 目标由 Pipeline 决定）。
三条实现约束：

- 文字与图片**分两条消息**发，避免拼出「content + media」的混排 payload；
- 带 @ 或按钮的那条走 markdown，正文、@、按钮必须同一条消息；
- 后续分片尽量走主动消息（去掉客户端「回复 你」的标记），失败立刻退回被动重发。
"""

from __future__ import annotations

import copy
import re
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any

from amiyabot.builtin.messageChain import Chain

from stellar.config import ReplyConfig
from stellar.core.contracts import Button, InteractionResponder, RequestContext
from stellar.core.errors import StellarError
from stellar.core.logging import get_logger
from stellar.integrations.qq.chain import build_inline_keyboard, put_text
from stellar.integrations.qq.groupinfo import GroupInfoCache, GroupNameDirectory
from stellar.integrations.qq.state import GroupStateCache

# 自己发出消息的账本上限（标识与原文各一份）：群里活跃时半小时能刷过 200 条
_OWN_MAX = 200

# 文本兜底的最短长度。太短的话（「好」「在呢」）群友之间会互相复读，
# 拿它当「引用的是我」等于把闲聊变成点名。
_OWN_TEXT_MIN = 6

# 比对引用原文前要抹掉的噪声：@ 标签、旧文本协议 @、QQ 表情标记
_OWN_NOISE_RE = re.compile(r"<qqbot-at-user[^>]*>|<@!?[^>\s]+>|<faceType=[^>]*>")


def _sent_marks(callback: Any) -> list[tuple[str, str]]:
    """从框架 callback 里取成功发送的 ``(消息 id, 引用索引)``。

    为什么要引用索引：平台表达「引用了哪条消息」用的是 ``ref_idx``（收消息时以
    ``message_scene.ext.ref_msg_idx`` 回来），只有发送响应里的 ``ext_info.ref_idx``
    与它同一套；``id`` 是 ``ROBOT1.0_`` 形态的消息 id，引用事件里根本不出现。
    """
    items = callback if isinstance(callback, list) else [callback]
    marks: list[tuple[str, str]] = []
    for item in items:
        body = getattr(getattr(item, "response", None), "json", None)
        if not isinstance(body, dict):
            continue
        ext = body.get("ext_info")
        message_id = str(body.get("id") or "")
        ref_idx = str(ext.get("ref_idx") or "") if isinstance(ext, dict) else ""
        # 平台拒绝时响应体里只有错误码：一个标识都没有 = 这条没发出去
        if message_id or ref_idx:
            marks.append((message_id, ref_idx))
    return marks


def _chain_text(chain: Any) -> str:
    """把 Chain 里的文本元素拼起来：记的是实际发出去的字，不是拼装前的入参。"""
    parts: list[str] = []
    for item in getattr(chain, "chain", None) or []:
        content = getattr(item, "content", "")
        if isinstance(content, str) and content:
            parts.append(content)
    return "\n".join(parts)


def quote_key(text: str) -> str:
    """引用原文的比对键：抹掉 @ / 表情标记与全部空白后的样子。"""
    return "".join(_OWN_NOISE_RE.sub("", text or "").split())


class InteractionReplyResponder:
    """按钮点击后的回复器：把回复交给框架的事件锚点（``Event.reply``）。

    2.1.7 起框架用**信封事件 id**（``Event.event_id``）当锚点，本项目不碰 payload：
    这里只负责把「正文 + 键盘 + 图片」组装成 ``Chain``，锚点、``msg_seq`` 递增、
    错误码映射全交给框架。

    平台限制由框架兜底：同一事件 5 分钟内最多 5 条，超限抛 ``QQGroupMessageError``。
    """

    def __init__(
        self,
        event: Any,
        appid: str,
        *,
        owner_id: str = "",
        owner_only: bool = True,
        at_id: str = "",
        on_sent: Callable[[Any, str], None] | None = None,
    ) -> None:
        self._event = event
        self._appid = appid
        self._keyboard_warned = False
        # 点完按钮后接着挂的按钮，也只能给点击者本人：入向校验过的身份要一路带下去，
        # 否则「第一层锁住了、第二层又放开」，多轮选择等于没锁。
        self._owner_id = owner_id if (owner_only and owner_id) else ""
        # 这次点击的 @ 目标（群聊 member openid；私聊为空）。只用于本次事件的第一条回复。
        self._at_id = at_id
        # 发出后回填账本：按钮回复也是「我的消息」，用户引用它同样是点名
        self._on_sent = on_sent

    def _remember(self, callback: Any, text: str) -> None:
        if self._on_sent is not None:
            self._on_sent(callback, text)

    async def send_interaction(
        self,
        text: str,
        images: Sequence[str] = (),
        buttons: Sequence[Sequence[Button]] = (),
        at: bool = False,
        sticker: str | bytes = "",
    ) -> None:
        """发事件锚定的消息（有 @ 或按钮时走 markdown）。"""
        chain = Chain(at=False)

        keyboard = build_inline_keyboard(self._appid, buttons, owner_id=self._owner_id) if buttons else None
        if text.strip():
            kept = put_text(chain, text, keyboard, self._at_id if at else "")
            if not kept and buttons and not self._keyboard_warned:
                self._keyboard_warned = True
                get_logger(stage="reply").warning(
                    f"interaction reply: framework has no keyboard support, buttons dropped count={len(buttons)}"
                )

        for url in images:
            chain.image(url=url)

        if chain.chain:
            self._remember(await self._event.reply(chain), text)

        if sticker:
            chain = Chain(at=False)
            chain.image(target=sticker)
            sent = await self._event.reply(chain) if chain.chain else None
            self._remember(sent, "")
            if not chain.chain or not _sent_marks(sent):
                raise StellarError("sticker not sent")


class AmiyaBotReplyChannel:
    """把文本/图片/按钮通过框架发出（``auto_convert=False``，避免长文本被渲成图片）。

    图片只做一件事：把 URL 交给 ``Chain.image(url=...)``；语音只把本地 wav 交给
    ``Chain.voice(path)``。下载、silk 转码与上传都在框架里（``download_media=True`` +
    ``download_media_types=(1, 3)`` → 框架下载 → ``file_data`` 直传 / 分片上传 → ``msg_type=7``），
    这样内网图片和语音都能发出去；本项目不保留任何富媒体协议代码。

    带 @ 或按钮时走 ``markdown_content``：平台只允许在 markdown 消息（``msg_type=2``）上挂键盘，
    且群聊的 @ 也只在 markdown 里生效，所以正文、@、按钮必须是**同一条**消息。
    键盘的 ``permission`` 锁到 ``ctx.user_id``：按钮是「问某一个人」的，不是投票器。
    """

    def __init__(self, reply_cfg: ReplyConfig | None = None, appid: str = "") -> None:
        self._cfg = reply_cfg or ReplyConfig()
        self._appid = appid
        self._keyboard_warned = False
        self._owner_warned = False
        # 群配置探测：决定「同一段回复的后续分片」能不能走主动消息
        self._states = GroupStateCache()
        # 群名称：只给控制台看（群消息里只有 openid，没有名字）
        self._groups = GroupInfoCache()
        # 自己发出消息的标识（引用索引 + 消息 id）：用户引用我的话 = 被点名
        self._own_ids: OrderedDict[str, None] = OrderedDict()
        # 自己发出消息的原文：跨重启后引用索引会变，只能靠「这句就是我说的」认回来
        self._own_texts: OrderedDict[str, None] = OrderedDict()

    def bind_api(self, api: Any) -> None:
        """适配器就绪后绑定 api（见 ``GroupStateCache.bind`` 的说明）。"""
        self._states.bind(api)
        self._groups.bind(api)

    def group_directory(self, loop: Any) -> GroupNameDirectory:
        """给控制台用的同步群名入口（控制台在独立线程，不能直接 await）。"""
        return GroupNameDirectory(self._groups, loop)

    async def bot_openid(self, group_openid: str) -> str:
        """机器人在该群的成员 openid（拿不到时为空串）。

        用途只有一个：判断一条消息 @ 的到底是不是自己。群里有第二个机器人时，
        ``amiyabot`` 会把 mentions 里任意一个 ``bot: true`` 的条目当成自己，
        导致「@ 别的机器人」被当成「@ 我」，然后它就跑出来答话。

        走 ``GroupStateCache``，与「能不能发主动消息」共用同一次探测
        （按群缓存 10 分钟），所以正常路径上不会有额外请求。
        """
        if not group_openid:
            return ""
        state = await self._states.get(group_openid)
        return state.member_openid

    def _button_owner(self, ctx: RequestContext) -> str:
        """按钮该锁给谁：``reply.button_owner_only`` 关掉时返回空（= 所有人可点）。

        群聊里 ``ctx.user_id`` 是**群成员 openid**（与 ``INTERACTION_CREATE`` 的
        ``group_member_openid`` 同一套 id），因此平台侧能直接比对。
        拿不到 id 时退回「所有人可点」并告警一次：宁可按钮宽一点，也不要发一条没人能点的键盘。
        """
        if not self._cfg.button_owner_only:
            return ""
        user_id = (ctx.user_id or "").strip()
        if user_id and user_id != "unknown":
            return user_id
        if not self._owner_warned:
            self._owner_warned = True
            get_logger(ctx.session_key, stage="reply").warning(
                "buttons need an owner but user_id is missing, falling back to permission=all"
            )
        return ""

    @staticmethod
    def _at_target(ctx: RequestContext) -> str:
        """群聊里该 @ 的人；私聊没有 @ 概念，拿不到 id 也不发。

        群聊的 @ 用 ``member_openid``（与按钮权限、会话键同一套 id）。
        """
        if ctx.channel != "group":
            return ""
        user_id = (ctx.user_id or "").strip()
        return "" if user_id in ("", "unknown") else user_id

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
        data = ctx.raw
        if data is None:
            raise StellarError("ReplyChannel 缺少框架 Message 对象，无法发送")

        if buttons and not self._cfg.buttons_enabled:
            # 双保险：Pipeline 已经按配置剥过一次，这里再挡一次，避免别处直接调通道
            buttons = ()

        if isinstance(data, InteractionResponder):
            await self._send_interaction(ctx, data, text, images, buttons, at, sticker)
            return

        if text.strip():
            # 第一片永远是「回复」（带锚点）；只有后续分片才尝试主动消息，
            # 目的是让跟句在客户端不再显示「回复 你」。能不能发由群的配置决定。
            if proactive and await self._can_proactive(ctx):
                await self._send_proactive(ctx, text, buttons, at)
            else:
                await self._send_chain(ctx, self._text_chain(data, ctx, text, buttons, at))

        if images:
            chain = Chain(data, at=False)
            for url in images:
                chain.image(url=url)
            if not chain.chain:
                get_logger(ctx.session_key, stage="reply").warning(f"image chain empty, urls={list(images)}")
                return
            await self._send_chain(ctx, chain)

        if voice:
            if not await self._send_voice(ctx, voice):
                raise StellarError("语音未发出，正文已发送")

        if sticker:
            chain = Chain(data, at=False)
            chain.image(target=sticker)
            if not chain.chain or not _sent_marks(await self._send_chain(ctx, chain)):
                raise StellarError("sticker not sent")

    async def _send_voice(self, ctx: RequestContext, path: str) -> bool:
        """发一条语音：本地 wav 交给 ``Chain.voice``，由框架转 silk 并直传。

        amiyabot 2.2.0 起语音也能走「框架下载直传」（``download_media_types`` 里加 ``3``，
        见 ``gateway.py``），所以不用再自己拼 ``file_data`` 上传了。

        返回值只用于记录：框架在上传失败时不抛异常、也不生成语音 payload，
        ``send`` 会返回 ``None``——这是「什么都没发出去」的唯一信号。
        """
        log = get_logger(ctx.session_key, stage="reply")
        try:
            chain = Chain(ctx.raw, at=False)
            chain.voice(path)
            callback = await self._send_chain(ctx, chain)
        except Exception as exc:  # 语音是附加项，失败不能影响已发的正文
            log.warning(f"voice send failed err={type(exc).__name__}: {str(exc)[:120]}")
            return False

        if callback is None:
            log.warning("voice not sent (platform rejected or media upload failed)")
            return False

        log.info(f"voice sent path={path}")
        return True

    def _text_chain(
        self,
        data: Any,
        ctx: RequestContext,
        text: str,
        buttons: Sequence[Sequence[Button]],
        at: bool,
    ) -> Chain:
        """构造一条「正文（+@ / 按钮）」的 Chain。"""
        chain = Chain(data, at=False)
        keyboard = (
            build_inline_keyboard(self._appid, buttons, owner_id=self._button_owner(ctx)) if buttons else None
        )
        at_id = self._at_target(ctx) if at else ""
        kept = put_text(chain, text, keyboard, at_id)
        if not kept and buttons and not self._keyboard_warned:
            self._keyboard_warned = True
            get_logger(ctx.session_key, stage="reply").warning(
                "framework has no keyboard support, buttons dropped "
                f"count={len(buttons)}（升级 amiyabot 补丁版 2.1.5 才会生效）"
            )
        return chain

    async def _can_proactive(self, ctx: RequestContext) -> bool:
        """这个群现在能不能发主动消息（探测失败一律当「不能」）。"""
        if not self._cfg.proactive_followups or ctx.channel != "group" or not ctx.channel_id:
            return False
        state = await self._states.get(ctx.channel_id)
        return state.allow_proactive_msg

    async def _send_proactive(
        self,
        ctx: RequestContext,
        text: str,
        buttons: Sequence[Sequence[Button]],
        at: bool,
    ) -> None:
        """不带锚点发送一条主动消息；失败立刻退回被动重发。

        降级的理由很实在：主动消息有额度（超了直接失败、不排队），而这段话是用户
        正在等的回答。宁可多一个「回复」标记，也不能让它消失。
        """
        log = get_logger(ctx.session_key, stage="reply")
        original = ctx.raw
        detached = copy.copy(original)
        # 锚点二选一：event_id 优先于 msg_id，两个都要清，否则仍然是被动消息
        detached.message_id = None
        detached.event_id = None
        try:
            await self._send_chain(ctx, self._text_chain(detached, ctx, text, buttons, at))
            log.info("proactive sent")
        except Exception as exc:  # 主动是锦上添花，失败必须保底
            log.warning(f"proactive failed, fallback to passive err={type(exc).__name__}: {str(exc)[:120]}")
            await self._send_chain(ctx, self._text_chain(original, ctx, text, buttons, at))

    async def _send_interaction(
        self,
        ctx: RequestContext,
        responder: InteractionResponder,
        text: str,
        images: Sequence[str],
        buttons: Sequence[Sequence[Button]],
        at: bool = False,
        sticker: str | bytes = "",
    ) -> None:
        """正文、按钮及媒体共用一个事件锚点。"""
        if not text.strip() and not images and not sticker:
            return
        try:
            await responder.send_interaction(text, images, buttons, at=at, sticker=sticker)
        except Exception as exc:  # 发送失败只记日志并由上层停止重试
            get_logger(ctx.session_key, stage="reply").error(
                f"interaction reply failed err={type(exc).__name__}: {exc}"
            )
            raise StellarError(f"交互回复失败：{type(exc).__name__}: {exc}") from exc

    def knows_own(self, message_id: str) -> bool:
        """这条标识是不是自己最近发出的（引用自己的消息 = 被点名）。

        标识可能是 ``REFIDX_…`` 引用索引，也可能是 ``ROBOT1.0_…`` 消息 id，
        两者都在账本里。
        """
        return bool(message_id) and message_id in self._own_ids

    def knows_quote(self, reference_id: str, quoted_text: str = "") -> bool:
        """这条消息是不是「引用了我说的话」。

        主判据是引用索引：发送响应的 ``ext_info.ref_idx`` 与收消息时的
        ``message_scene.ext.ref_msg_idx`` 是同一套编号。拿 ``ROBOT1.0_`` 形态的
        message id 去比对永远对不上——引用事件里只给索引，不给消息 id。

        兜底是原文：索引在同一进程内可靠，重启后同一条消息的索引会变，
        这时只能靠被引用的内容认出自己说过的话。
        """
        if self.knows_own(reference_id):
            return True
        key = quote_key(quoted_text)
        return len(key) >= _OWN_TEXT_MIN and key in self._own_texts

    def remember_sent(self, callback: Any, text: str = "") -> None:
        """记下刚发出去的消息：引用索引、消息 id 与原文。

        交互回复（按钮点击）不走 ``_send_chain``，由 gateway 把这个方法挂到
        responder 上回填，否则「点按钮得到的回答」被引用时认不出来。
        """
        for message_id, ref_idx in _sent_marks(callback):
            for mark in (ref_idx, message_id):
                if mark:
                    self._own_ids[mark] = None
        while len(self._own_ids) > _OWN_MAX:
            self._own_ids.popitem(last=False)

        key = quote_key(text)
        if len(key) >= _OWN_TEXT_MIN:
            self._own_texts[key] = None
            while len(self._own_texts) > _OWN_MAX:
                self._own_texts.popitem(last=False)

    async def _send_chain(self, ctx: RequestContext, chain: Chain) -> Any:
        """发送一条 Chain，返回框架的 callback（``None`` 表示一条都没发出去）。

        失败只记日志并抛 ``StellarError``（由上层停止重试）。
        """
        try:
            callback = await ctx.raw.send(chain)  # type: ignore[union-attr]
        except Exception as exc:  # 发送失败只记日志并由上层停止重试
            get_logger(ctx.session_key, stage="reply").error(
                f"chain send failed err={type(exc).__name__}: {exc}"
            )
            raise StellarError(f"发送失败：{type(exc).__name__}: {exc}") from exc

        self.remember_sent(callback, _chain_text(chain))
        return callback


__all__ = ["AmiyaBotReplyChannel", "InteractionReplyResponder"]
