"""QQ 侧装配根：创建 ``AmiyaBot``、注册消息与交互处理器、管理启停。

为什么不放在 ``integrations/qq/`` 里：它必须同时拿到会话层（Pipeline / 旁听 / 票据）
和适配器（通道 / 键盘），是整个仓库里唯一「向上知道业务、向下知道框架」的地方。
放在集成层会让 ``integrations -> conversation`` 成为反向依赖，
所以它和 ``app.py`` 一样属于装配层，只是粒度更小（一个平台一份）。

分层红线的准确表述：允许 ``import amiyabot`` 的是本文件、``integrations/qq/`` 下的
适配器、``app.py`` 与 ``__main__.py``。
"""

from __future__ import annotations

import time
from collections.abc import Callable

from amiyabot import AmiyaBot
from amiyabot.adapters.tencent.qqGlobal import qq_global
from amiyabot.adapters.tencent.qqGroup.builder import QQGroupChainBuilderOptions
from amiyabot.builtin.message import Message

from stellar.config import AmbientConfig, BehaviorConfig, Blocklist, BotAccount, Settings
from stellar.conversation.ambient import AmbientWatcher
from stellar.conversation.at import downgrade_at_other_bot, has_unmatched_at_mark, mentions_other_bot
from stellar.conversation.chat_channel import ChatLogChannel
from stellar.conversation.control import detect_silence_command
from stellar.conversation.groupkb import GroupKnowledge
from stellar.conversation.interaction import (
    BUTTON_EXPIRED_REPLY,
    interaction_session_key,
    parse_interaction,
)
from stellar.conversation.loopguard import LoopGuard
from stellar.conversation.payload import parse_forward, parse_quoted
from stellar.conversation.pipeline import Pipeline
from stellar.conversation.pipeline_helpers import CMD_HELP, CMD_MEMORY, CMD_RESET, CMD_STYLE
from stellar.conversation.style import StyleLearner
from stellar.conversation.tickets import (
    TICKET_EXPIRED,
    TICKET_OTHER_USER,
    ButtonTicketStore,
)
from stellar.conversation.trigger import (
    TRIGGER_AMBIENT,
    TRIGGER_IGNORE,
    TRIGGER_MENTION,
    Trigger,
    build_context,
    classify,
    plugin_message,
)
from stellar.core.accounts import AccountGroupMap
from stellar.core.chatlog import ROLE_USER, ChatLog
from stellar.core.contracts import PLACEHOLDER_TEXTS, PluginDispatcher, PluginMessage, RequestContext
from stellar.core.errors import StellarError
from stellar.core.logging import get_logger
from stellar.integrations.qq.chain import KEYBOARD_SUPPORTED
from stellar.integrations.qq.channel import AmiyaBotReplyChannel, InteractionReplyResponder
from stellar.stickers import StickerService

_log = get_logger(stage="gateway")

# 互动事件回应码：4 = 没有权限（客户端会提示，比我们发消息更安静）
ACK_OK = 0
ACK_NO_PERMISSION = 4


class QQBotGateway:
    """封装 ``AmiyaBot`` 的创建、消息注册与启停。

    ``watcher`` 为空时退化为「只响应 @」的老行为：非 @ 的群消息仍会被
    ``classify`` 判成 ambient，但没有缓冲可放，于是直接丢弃。
    """

    def __init__(
        self,
        settings: Settings,
        pipeline: Pipeline,
        watcher: AmbientWatcher | None = None,
        tickets: ButtonTicketStore | None = None,
        style: StyleLearner | None = None,
        groupkb: GroupKnowledge | None = None,
        stickers: StickerService | None = None,
        ambient_cfg_of: Callable[[str], AmbientConfig] | None = None,
        blocklist: Blocklist | None = None,
        group_cfg_of: Callable[[str], BehaviorConfig] | None = None,
        chatlog: ChatLog | None = None,
        account: BotAccount | None = None,
        channel: object | None = None,
        group_map: AccountGroupMap | None = None,
        plugins: PluginDispatcher | None = None,
    ) -> None:
        self._settings = settings
        # 一个 gateway 只服务一个账号：连接凭据、键盘 appid、引用账本与群归属都按它隔离
        accounts = settings.secrets.accounts
        self._account = account or (accounts[0] if accounts else BotAccount(
            id=settings.secrets.qq_appid,
            name=settings.secrets.qq_appid,
            qq_appid=settings.secrets.qq_appid,
            qq_client_secret=settings.secrets.qq_client_secret,
            qq_token=settings.secrets.qq_token,
        ))
        self._channel = channel
        self._group_map = group_map
        self._pipeline = pipeline
        self._plugins = plugins
        self._watcher = watcher
        # 与 Pipeline 共用同一份票据表（装配根传入）；单独构造只用于测试
        self._tickets = tickets
        # 群风格采样器：与旁听**相互独立**——旁听可以关，风格照样能学
        self._style = style
        # 群知识库：与风格共用「接收群消息」这条通路，但存的是「说过什么」而不是「怎么说」
        self._groupkb = groupkb
        self._stickers = stickers
        # 分群配置：触发判定前按群解析一次快照，并覆盖名称/前缀/熔断/按钮权限
        self._ambient_cfg_of = ambient_cfg_of
        self._group_cfg_of = group_cfg_of
        # 分群屏蔽名单：drop 在网关直接丢弃，ignore 只进上下文、不进回复
        self._blocklist = blocklist
        # 聊天记录：控制台「群聊管理 → 聊天记录」读的就是这份内存
        self._chatlog = chatlog
        # 机器人互刷熔断：平台标不出所有机器人，只能靠「同一人连续点名」认
        self._loop_guard = LoopGuard(settings.behavior.bot.loop_guard_limit)
        self._bot: AmiyaBot | None = None

    @classmethod
    def build(
        cls,
        settings: Settings,
        pipeline: Pipeline,
        watcher: AmbientWatcher | None = None,
        tickets: ButtonTicketStore | None = None,
        style: StyleLearner | None = None,
        groupkb: GroupKnowledge | None = None,
        stickers: StickerService | None = None,
        ambient_cfg_of: Callable[[str], AmbientConfig] | None = None,
        blocklist: Blocklist | None = None,
        group_cfg_of: Callable[[str], BehaviorConfig] | None = None,
        chatlog: ChatLog | None = None,
        account: BotAccount | None = None,
        channel: object | None = None,
        group_map: AccountGroupMap | None = None,
        plugins: PluginDispatcher | None = None,
    ) -> QQBotGateway:
        """装配 ``qq_global`` 适配器并注册消息处理器（多账号时每个账号各建一个）。"""
        gateway = cls(
            settings,
            pipeline,
            watcher,
            tickets,
            style,
            groupkb,
            stickers,
            ambient_cfg_of,
            blocklist,
            group_cfg_of=group_cfg_of,
            chatlog=chatlog,
            account=account,
            channel=channel,
            group_map=group_map,
            plugins=plugins,
        )
        gateway._create_bot()
        return gateway

    @property
    def account(self) -> BotAccount:
        """这个网关服务的机器人账号。"""
        return self._account

    def _bind_group(self, group_id: str) -> None:
        """把群记到当前账号名下（控制台按账号切换群聊列表用）。"""
        if self._group_map is not None and group_id:
            try:
                self._group_map.bind(self._account.id, group_id)
            except Exception as exc:  # 展示归属失败不能挡住消息处理
                _log.debug(f"account group bind failed err={type(exc).__name__}: {exc}")

    def _snap_for(self, group_id: str) -> BehaviorConfig | None:
        if self._group_cfg_of is None or not group_id:
            return None
        try:
            return self._group_cfg_of(group_id)
        except Exception as exc:  # 覆盖文件异常时不阻断消息处理
            _log.debug(f"group behavior cfg failed err={type(exc).__name__}: {exc}")
            return None

    def _bot_at_name(self, group_id: str) -> str:
        """该群生效的机器人显示名（与 ChatLogChannel 写发言名用的是同一份配置）。"""
        cfg = None
        if self._ambient_cfg_of is not None and group_id:
            try:
                cfg = self._ambient_cfg_of(group_id)
            except Exception as exc:  # 覆盖读失败退回全局值，聊天记录不能因此没有名字
                _log.debug(f"bot at name cfg failed err={type(exc).__name__}: {exc}")
        names = getattr(cfg or self._settings.behavior.ambient, "names", None) or []
        return str(names[0]).strip() if names else ""

    def _record_chat(self, ctx: RequestContext, *, at_bot: bool = False) -> None:
        """把收到的群消息抄进聊天记录（旁路：记录坏了不能影响这一条消息）。

        ``at_bot`` 表示这条消息 @ 了机器人自己：平台按官方行为把机器人从
        ``mentions`` 里排除，框架的 ``at_target`` 因此永远不含它——不单独补一个
        名字，聊天窗口里就会出现「@别人显示、@机器人不显示」。
        """
        log = self._chatlog
        if log is None or ctx.channel != "group" or not ctx.channel_id:
            return
        try:
            # 占位标记（只 @ 不说话 / 纯语音 / 纯表情）是写给模型看的，不是用户打的字：
            # 聊天窗口用 @ chip、语音与表情标签表达，原样铺出来只会像一串括号乱码。
            body = "" if ctx.text in PLACEHOLDER_TEXTS else ctx.text
            # 合并转发在平台侧是**正文里的一段序列化**：直接铺出来就是一坨方括号，
            # 拆成条目后前端画卡片 + 弹窗
            forward = parse_forward(body)
            log.append(
                ctx.channel_id,
                ROLE_USER,
                text="" if forward else body,
                forward=forward,
                name=ctx.nickname or "",
                user_id=ctx.user_id,
                images=ctx.image_urls,
                voice=ctx.has_voice,
                admin=ctx.is_admin,
                at=ctx.at_target,
                at_bot=self._bot_at_name(ctx.channel_id) if at_bot else "",
                account_id=self._account.id,
                account_name=self._account.name,
                # 引用块与 @ 是正文之外的独立字段，不带上聊天窗口就只剩一句裸话
                quoted={
                    "sender": ctx.quoted_sender,
                    "text": ctx.quoted_text,
                    "images": len(ctx.quoted_images),
                    "kind": ctx.quoted_kind,
                }
                if ctx.has_quoted
                else None,
            )
        except Exception as exc:  # 记录是旁路
            _log.debug(f"chat record failed err={type(exc).__name__}: {exc}")

    @property
    def bot(self) -> AmiyaBot | None:
        return self._bot

    def _create_bot(self) -> None:
        account = self._account
        media = self._settings.behavior.media
        bot_cfg = self._settings.behavior.bot
        reply_cfg = self._settings.behavior.reply

        # 非 0.0.0.0 可避免启动期 get_public_ip() 的网络调用
        # download_media：内网媒体由框架自己下载再上传（amiyabot>=2.1.5）。
        # download_media_types 必须带 3：容器里 media.host 是 127.0.0.1，平台回连不到，
        # 语音交给平台下载只会得到 40093010。
        options = QQGroupChainBuilderOptions(
            host=media.host,
            port=media.port,
            download_media=media.download_images,
            download_media_types=(1, 3),
            media_download_timeout=media.download_timeout,
        )
        adapter = qq_global(account.qq_client_secret, default_chain_builder_options=options)
        _log.info(
            f"media download={'on' if media.download_images else 'off'} "
            f"types=(1,3) timeout={media.download_timeout}s (intranet media needs it, otherwise 850026/40093010)"
        )
        _log.info(
            f"buttons {'on' if reply_cfg.buttons_enabled else 'off'} "
            f"keyboard_support={'yes' if KEYBOARD_SUPPORTED else 'no'} "
            f"owner_only={'on' if reply_cfg.button_owner_only else 'off'} "
            f"ttl={reply_cfg.button_ttl_s:g}s"
        )
        self._bot = AmiyaBot(account.qq_appid, account.qq_token, adapter=adapter)
        bot = self._bot
        pipeline = self._pipeline
        # 把适配器的 api 交给回复通道：群配置（能否主动发言）只有拿到它才查得到。
        # 注意 ``qq_global()`` 返回的是**工厂函数**，真正的实例在 ``bot.instance`` 上，
        # 直接取 ``adapter.api`` 会拿到 function 而不是 api 对象（启动期直接 AttributeError）。
        # 用 getattr 取 channel：测试里的桩 Pipeline 可能只实现了 handle()。
        channel = self._channel if self._channel is not None else getattr(pipeline, "channel", None)
        if isinstance(channel, ChatLogChannel):
            # 记录装饰器只包发送；绑 api 与「引用自己」的判定要拿到真正的通道
            channel = channel.inner
        api = getattr(getattr(bot, "instance", None), "api", None)
        if isinstance(channel, AmiyaBotReplyChannel) and api is not None:
            channel.bind_api(api)
        self._reply_channel = channel
        # 交互回复不走「通道 → Chain」这条普通发送路径，账本要手动回填，
        # 否则「点按钮拿到的回答」被引用时不算点名
        own_sent = channel.remember_sent if isinstance(channel, AmiyaBotReplyChannel) else None
        watcher = self._watcher
        style = self._style
        groupkb = self._groupkb
        stickers = self._stickers
        tickets = self._tickets or ButtonTicketStore(reply_cfg)
        ambient_cfg = self._settings.behavior.ambient
        appid = account.qq_appid

        def _group_of_msg(data: Message) -> str:
            if bool(getattr(data, "is_direct", False)) or str(getattr(data, "guild_id", "") or ""):
                return ""
            return str(getattr(data, "channel_openid", "") or getattr(data, "channel_id", "") or "")

        def _msg_cfgs(data: Message):
            group = _group_of_msg(data)
            snap = self._snap_for(group) if group else None
            if snap is not None:
                return snap.bot, snap.ambient
            trigger_cfg = ambient_cfg
            if self._ambient_cfg_of is not None and group:
                try:
                    trigger_cfg = self._ambient_cfg_of(group)
                except Exception as exc:  # 覆盖读失败按全局值判，判定不能停
                    _log.debug(f"group ambient cfg failed err={type(exc).__name__}: {exc}")
            return bot_cfg, trigger_cfg

        plugins = self._plugins

        async def _trig(data: Message) -> tuple[Trigger, PluginMessage | None]:
            """判定触发方式，并复核「@ 的到底是不是这个机器人」。

            ``amiyabot`` 的 ``remove_at_mark`` 会把 mentions 里**任意一个** bot 条目
            当成机器人自己。群里有第二个机器人时，``@那个机器人`` 会被判成 ``@我``，
            于是它跑出来回答本该由别人回答的问题。

            这里用 ``/bot_state`` 里的 ``member_openid`` 精确复核一次：不是自己就退回 ambient
            （保留旁听上下文，但不当作被点名）。拿不到 openid 时保持原判，宁可偶尔多答，
            也不要因为探测失败就漏掉真的 @。

            不做结果缓存：``_verify`` 与 ``_on_message`` 各调一次，但第二次走的是
            ``GroupStateCache`` 的内存命中，成本可忽略；往 ``Message`` 上挂临时属性
            反而要赌框架没有 ``__slots__``，不值。
            """
            quoted_self = False
            if isinstance(channel, AmiyaBotReplyChannel):
                ref_id = str(getattr(data, "reference_message_id", "") or "")
                # 没有 ref_msg_idx 的消息不可能「引用到我」，别白解析一遍引用块
                if ref_id:
                    quoted_self = channel.knows_quote(ref_id, parse_quoted(data)[0])
            msg_bot_cfg, trigger_cfg = _msg_cfgs(data)
            trigger = classify(data, msg_bot_cfg, trigger_cfg, quoted_self=quoted_self)
            other_bot = False
            # 只在「有歧义」时才去查自己的 openid：
            #   A) mentions 里有别的机器人 → 框架拿它当自己
            #   B) content 里的 @ 标记比 mentions 多 → 有对象不在 mentions 里
            # 正常 @ 消息（标记数 == mentions 数）不触发，零额外开销。
            # 引用自己的消息不参与复核：引用块里带的是**被引用那条**的 @ 标记，
            # 用它把「引用我」降级成旁听，正是漏答的来源。
            if (
                trigger == TRIGGER_MENTION
                and not quoted_self
                and (mentions_other_bot(data) or has_unmatched_at_mark(data))
            ):
                group = str(getattr(data, "channel_openid", "") or "")
                bot_id = await channel.bot_openid(group) if isinstance(channel, AmiyaBotReplyChannel) else ""
                resolved = downgrade_at_other_bot(trigger, data, bot_id)
                if resolved != trigger:
                    other_bot = True
                    _log.info(
                        f"at other bot, downgraded to ambient channel={group or '-'} "
                        f"user={getattr(data, 'user_id', '')} msg={getattr(data, 'message_id', '')}"
                    )
                trigger = resolved

            matched = None
            if plugins is not None and not other_bot:
                candidate = plugin_message(data, msg_bot_cfg, trigger_cfg.names, account.id, quoted_self=quoted_self)
                if candidate is not None and plugins.matches(candidate):
                    # 管理指令和静默始终由宿主处理，避免被宽匹配或群独占吞掉。
                    reserved = candidate.text.lower().partition(" ")[0] in (CMD_HELP, CMD_RESET, CMD_MEMORY, CMD_STYLE)
                    silence = candidate.channel == "group" and detect_silence_command(candidate.text)
                    if not (candidate.addressed and (reserved or silence)):
                        matched = candidate

            # 机器人互刷熔断：另一个 AI 机器人每轮都用「引用你」说话，`author.bot`
            # 却可能根本没被平台标上，只能靠「同一人连续点名且无人插话」认出来。
            # 自己的消息不参与：否则每次回复都会把计数重置掉，熔断等于没有。
            if not bool(getattr(data, "is_self", False)):
                blocked = self._loop_guard.check(
                    str(getattr(data, "channel_id", "") or ""),
                    str(getattr(data, "user_id", "") or ""),
                    str(getattr(data, "message_id", "") or ""),
                    addressed=trigger == TRIGGER_MENTION or bool(
                        matched and matched.channel == "group" and matched.addressed
                    ),
                    now=time.monotonic(),
                    limit=msg_bot_cfg.loop_guard_limit,
                )
                if blocked:
                    _log.warning(
                        f"loop guard tripped, staying silent channel={getattr(data, 'channel_id', '') or '-'} "
                        f"user={getattr(data, 'user_id', '')} msg={getattr(data, 'message_id', '')}"
                    )
                    return TRIGGER_IGNORE, None

            return trigger, matched

        async def _verify(data: Message) -> bool:
            trigger, matched = await _trig(data)
            if trigger == TRIGGER_IGNORE and matched is None:
                _log.debug(
                    f"drop message: trigger=ignore user={getattr(data, 'user_id', '')} "
                    f"msg={getattr(data, 'message_id', '')} chars={len(getattr(data, 'text', '') or '')}"
                )
                return False
            if trigger != TRIGGER_AMBIENT:
                _log.info(
                    f"trigger={trigger} channel={getattr(data, 'channel_id', '') or '-'} "
                    f"user={getattr(data, 'user_id', '')} chars={len(getattr(data, 'text', '') or '')}"
                )
            return True

        # check_prefix=False：完全跳过框架的 @/前缀判定，触发策略 100% 自实现
        # allow_direct=True：必须显式开启，否则私信会在 custom_verify 之前被丢弃
        @bot.on_message(check_prefix=False, allow_direct=True, verify=_verify)
        async def _on_message(data: Message):  # 框架回调，返回 None 即可
            trigger, matched = await _trig(data)
            msg_bot_cfg, _ = _msg_cfgs(data)
            # 旁听关闭时也能收到无 @ 的开局和答题，未命中仍保持 ignore。
            incoming = TRIGGER_AMBIENT if matched and trigger == TRIGGER_IGNORE else trigger
            context = build_context(data, msg_bot_cfg, incoming)
            if context is None:
                return None
            context.account_id = account.id
            context.account_name = account.name
            self._bind_group(context.channel_id)

            # 屏蔽用户：drop 连上下文都不留；ignore 只记上下文，不学、不评、不回。
            # 放在采样之前，否则被屏蔽的人照样能塑造群风格与群记忆。
            blocked_level = ""
            if self._blocklist is not None and context.channel == "group" and context.channel_id:
                try:
                    blocked_level = self._blocklist.level(context.channel_id, context.user_id)
                except Exception as exc:  # 名单读失败按没屏蔽处理，别把人全静音
                    _log.warning(f"blocklist lookup failed err={type(exc).__name__}: {exc}")
            if blocked_level:
                _log.info(
                    f"blocked user level={blocked_level} channel={context.channel_id} "
                    f"user={context.user_id} trigger={trigger}"
                )
                if blocked_level == "drop":
                    return None
                if watcher is not None:
                    watcher.observe(context.channel_id, context, blocked=True)
                return None

            # 聊天记录：drop 档已在上面返回，ignore 档（接收但不回应）照记——
            # 那句话确实出现在群里，聊天窗口不该缺一段。
            # @ 机器人时补上它自己的名字：框架的 at_target 按设计不含机器人。
            self._record_chat(
                context,
                at_bot=trigger == TRIGGER_MENTION and bool(getattr(data, "is_at", False)),
            )

            if matched is not None and plugins is not None:
                control = getattr(pipeline, "control", None)
                if control is not None and context.channel == "group" and control.silenced(context.channel_id):
                    if not matched.addressed:
                        return None
                    control.resume(context.channel_id)
                await plugins.dispatch(matched, context)
                return None

            # 群风格采样搭的是「接收群消息」这条通路：ambient.enabled=false 时
            # 非 @ 消息在 classify 就判 ignore，只剩 @ 与叫名字的能进样本。
            # observe 只做内存操作，异常不能影响消息处理。
            if style is not None:
                try:
                    style.observe(context)
                except Exception as exc:  # 采样失败绝不能挡住回复
                    _log.warning(f"style observe failed err={type(exc).__name__}: {exc}")
            # 群知识库采样：同一条接收通路，记的是「说过什么」。它只碰内存，
            # 归纳在后台跑；任何异常都不能影响这一条消息的处理。
            if groupkb is not None:
                try:
                    groupkb.observe(context)
                except Exception as exc:  # 采样失败绝不能挡住回复
                    _log.warning(f"groupkb observe failed err={type(exc).__name__}: {exc}")
            if stickers is not None:
                try:
                    stickers.observe(context)
                except Exception as exc:  # 收集失败不能挡住回复
                    _log.warning(f"sticker observe failed err={type(exc).__name__}: {exc}")
            if trigger == TRIGGER_AMBIENT:
                # 旁听：只入缓冲 + 重置该群的评估计时器，不产生任何 LLM 调用
                if watcher is not None:
                    watcher.observe(context.channel_id, context)
                return None
            # 被点名的消息也要进缓冲：否则下一次别人问「那刚才那个呢」，
            # 记录里只剩机器人的回答，没有引发回答的那个问题，上下文是断的。
            # 用 remember 而不是 observe——它不重置 debounce，也不进参与率分母。
            if watcher is not None:
                watcher.remember(context.channel_id, context)
            await pipeline.handle(context)
            return None

        # 按钮点击 → INTERACTION_CREATE。它不是一条消息，而是一条「互动事件」：
        # 必须先 PUT 回应（否则用户端一直转圈），再用事件 id 当锚点发被动消息。
        @bot.on_event("INTERACTION_CREATE")
        async def _on_interaction(data, instance):  # 框架回调
            click = parse_interaction(getattr(data, "data", None))
            if click is None:
                # 反馈 / 清空会话 / 授权等其它互动：不需要回应，也不该回话
                return None

            async def _ack(code: int) -> None:
                """回应互动事件（``4`` = 没有权限，客户端自己会提示）。

                协议细节（``PUT /interactions/{id}`` 的 JSON body、3 秒窗口）交给框架
                （amiyabot>=2.1.8）。这里只补一件框架不做的：框架对非 2xx 只记
                ``log.debug``，线上等于静默，所以自己看一眼状态码并升成 WARNING。
                """
                try:
                    response = await data.ack_interaction(code)
                except Exception as exc:  # 回应失败仍要尝试回消息
                    _log.warning(
                        f"interaction ack failed id={click.event_id} code={code} err={type(exc).__name__}: {exc}"
                    )
                    return

                status = getattr(getattr(response, "response", None), "status", None)
                error = getattr(response, "error", None)
                if error is not None or (status is not None and status not in (200, 204)):
                    _log.warning(
                        f"interaction ack rejected id={click.event_id} code={code} "
                        f"status={status or '-'} err={error or '-'}"
                    )

            session_key = interaction_session_key(click)
            snap = self._snap_for(click.channel_id) if click.channel == "group" and click.channel_id else None
            eff_reply = snap.reply if snap is not None else reply_cfg
            # 第二道闸：平台按 permission 拦人，这里再按票据拦「别人点的」和「过期的」。
            # 判定是纯同步的，放在 ack 之前不会拖慢 3 秒窗口。
            verdict = tickets.check(session_key, click.user_id)
            if verdict == TICKET_OTHER_USER:
                await _ack(ACK_NO_PERMISSION)
                _log.info(
                    f"interaction rejected reason=other_user session={session_key} "
                    f"interaction_id={click.event_id}"
                )
                return None

            if verdict == TICKET_EXPIRED:
                await _ack(ACK_OK)
                _log.info(
                    f"interaction rejected reason=expired session={session_key} "
                    f"ttl={eff_reply.button_ttl_s:g}s interaction_id={click.event_id}"
                )
                # 不跑 Agent：脱离上下文的选项只会答非所问；但要让用户知道发生了什么
                responder = InteractionReplyResponder(
                    data,
                    appid,
                    owner_id=click.user_id,
                    owner_only=eff_reply.button_owner_only,
                    at_id=click.user_id if click.channel == "group" else "",
                    on_sent=own_sent,
                )
                try:
                    await responder.send_interaction(BUTTON_EXPIRED_REPLY, at=True)
                except Exception as exc:  # 提示失败不影响后续
                    _log.warning(
                        f"interaction expired notice failed id={click.event_id} err={type(exc).__name__}: {exc}"
                    )
                return None

            await _ack(ACK_OK)

            context = RequestContext(
                text=click.text,
                user_id=click.user_id or "unknown",
                channel=click.channel,
                channel_id=click.channel_id,
                origin="mention",  # 点按钮 = 明确在跟机器人说话
                raw=InteractionReplyResponder(
                    data,
                    appid,
                    owner_id=click.user_id,
                    owner_only=eff_reply.button_owner_only,
                    at_id=click.user_id if click.channel == "group" else "",
                    on_sent=own_sent,
                ),
            )
            context.session_key = session_key
            context.account_id = account.id
            context.account_name = account.name
            self._bind_group(context.channel_id)
            _log.info(
                f"interaction click session={context.session_key} scene={click.channel} "
                f"chars={len(click.text)} ticket={verdict} interaction_id={click.event_id} "
                f"event_id={getattr(data, 'event_id', '') or '-'}"
            )
            if plugins is None or not plugins.is_exclusive(context):
                await pipeline.handle(context)
            return None

    async def run(self) -> None:
        """启动长驻进程（收到 SIGINT 时由框架/上层触发关闭）。"""
        if self._bot is None:
            raise StellarError("Bot 尚未创建，请先调用 build()")
        _log.info(f"bot starting account={self._account.id} name={self._account.name}")
        await self._bot.start()

    async def close(self) -> None:
        """优雅关闭（重复调用安全）。"""
        if self._bot is None:
            return
        try:
            await self._bot.close()
            _log.info(f"bot closed account={self._account.id}")
        except Exception as exc:  # 关闭失败不应阻塞退出
            _log.warning(f"bot close failed err={type(exc).__name__}: {exc}")


__all__ = ["ACK_NO_PERMISSION", "ACK_OK", "QQBotGateway"]
