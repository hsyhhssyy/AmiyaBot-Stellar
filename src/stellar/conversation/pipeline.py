"""单条消息编排：命令 → 排队 → 记忆 → Agent → 分片 → 发送 → 落记忆 → 记异常。

这是**唯一** catch-all 的位置：任何异常都只落一条带 ``session_key`` / ``stage`` 的日志，
**不向群里回任何兜底文案**——兜底句会被另一个机器人接话，也可能让用户以为问题已解决。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random as random
import tempfile
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from stellar.agent.agent import Agent, AgentResult
from stellar.agent.pool import AgentPool, AgentRoute
from stellar.config import AmbientConfig, BehaviorConfig, Blocklist, BotConfig, ImageConfig, ReplyConfig
from stellar.conversation.ambient import AmbientBuffer
from stellar.conversation.control import GroupControl, detect_silence_command
from stellar.conversation.groupkb import GroupKnowledge
from stellar.conversation.memory import SessionMemory, build_session_key
from stellar.conversation.payload import format_quoted
from stellar.conversation.pipeline_ambient import _PipelineAmbientMixin
from stellar.conversation.pipeline_helpers import (
    _RESET_ARGS,
    CMD_HELP,
    CMD_MEMORY,
    CMD_RESET,
    CMD_STYLE,
    HELP_REPLY,
    IMAGE_MEMORY_MARK,
    IMAGE_REPLY,
    MEMORY_ADMIN_REPLY,
    MEMORY_DISABLED_REPLY,
    MEMORY_PRIVATE_REPLY,
    MEMORY_RESET_REPLY,
    RESET_REPLY,
    STYLE_PRIVATE_REPLY,
    STYLE_RESET_REPLY,
    ConcurrencyLimiter,
    SessionGate,
    _agent_model,
    _finish,
    _inbound_payload,
    _memory_text,
    _note_step,
    _preview,
    _send_listener,
    _speech_text,
    _strip_leading_narration,
    _trace_sink,
)
from stellar.conversation.pipeline_helpers import (
    _repeat_of_self as _repeat_of_self,
)
from stellar.conversation.reply import (
    CHOICES_PROMPT,
    build_button_rows,
    clean_text,
    extract_choices,
    extract_images,
    extract_sticker,
    extract_voice_flag,
    send_chunks,
    split_paragraphs,
    strip_image_urls,
)
from stellar.conversation.style import StyleLearner
from stellar.conversation.tickets import ButtonTicketStore
from stellar.core import wire
from stellar.core.billing import billing_scope, session_scope
from stellar.core.contracts import (
    STICKER_ONLY_TEXT,
    ImageFetcher,
    ReplyChannel,
    RequestContext,
    TTSClient,
    TTSParams,
    tool_call_scope,
)
from stellar.core.errors import (
    AgentTimeout,
    LLMError,
    LLMTimeout,
    MCPUnavailable,
    ServiceBusy,
    SessionBusy,
)
from stellar.core.journal import (
    ANSWER_LIMIT,
    ARGS_LIMIT,
    BLOCK_LIMIT,
    LEVEL_DEBUG,
    LEVEL_ERROR,
    LEVEL_INFO,
    LEVEL_WARN,
    MODE_ANSWER,
    MODE_COMMAND,
    MODE_SKIP,
    REASONING_LIMIT,
    STATUS_DEGRADED,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_SKIPPED,
    SYSTEM_LIMIT,
    TEXT_LIMIT,
    ReplyJournal,
    clip,
    event,
    short_urls,
)
from stellar.core.logging import get_logger

if TYPE_CHECKING:
    from stellar.stickers import StickerService

class Pipeline(_PipelineAmbientMixin):
    """一条消息的完整处理链路。"""

    def __init__(
        self,
        agent: Agent,
        memory: SessionMemory,
        gate: SessionGate,
        channel: ReplyChannel,
        reply_cfg: ReplyConfig,
        bot_cfg: BotConfig,
        queue_wait_s: float = 30.0,
        image_fetcher: ImageFetcher | None = None,
        image_cfg: ImageConfig | None = None,
        ambient_cfg: AmbientConfig | None = None,
        ambient_cfg_of: Callable[[str], AmbientConfig] | None = None,
        group_cfg_of: Callable[[str], BehaviorConfig] | None = None,
        blocklist: Blocklist | None = None,
        tickets: ButtonTicketStore | None = None,
        limiter: ConcurrencyLimiter | None = None,
        ambient_buffer: AmbientBuffer | None = None,
        style: StyleLearner | None = None,
        groupkb: GroupKnowledge | None = None,
        control: GroupControl | None = None,
        tts: TTSClient | None = None,
        voice_prob: float = 0.0,
        journal: ReplyJournal | None = None,
        agents: AgentPool | None = None,
        stickers: StickerService | None = None,
        group_busy: Callable[[RequestContext], bool] | None = None,
    ) -> None:
        self.agent = agent
        # 模型配置：None = 这个部署只有一套模型；有它时按群解析 Agent，默认副本仍是上面那个 ``agent``。
        self.agents = agents
        self.memory = memory
        self.gate = gate
        self.channel = channel
        self.reply_cfg = reply_cfg
        self.bot_cfg = bot_cfg
        self.queue_wait_s = queue_wait_s
        self.image_fetcher = image_fetcher
        self.image_cfg = image_cfg or ImageConfig()
        self.ambient_cfg = ambient_cfg or AmbientConfig()
        # 分群覆盖：有的群更安静、有的群允许它叫别的名字，按群解析一次再取字段
        self._ambient_cfg_of = ambient_cfg_of
        self._group_cfg_of = group_cfg_of
        # 屏蔽名单：网关已经挡过一刀，这里是主链路自己的兜底（引用、按钮、命令都可能绕过网关）
        self.blocklist = blocklist
        # 旁听缓冲：主链路（@ / 叫名字）的回复也要写进去，否则旁听侧不知道机器人说过什么。
        self.ambient_buffer = ambient_buffer
        # 群风格档案：回复路径只读内存，归纳由网关侧的 observe 触发。
        self.style = style
        # 主动接话改用语音的概率；0 = 永远只发文字
        self.voice_prob = max(0.0, min(1.0, float(voice_prob)))
        # 群记忆：回复路径只读内存，采样与归纳由网关侧的 observe 触发；
        # None 时注入块与 /memory 命令一起关闭。
        self.groupkb = groupkb
        # 语音合成：None = 没开 TTS（模型也不会看到 [[语音]] 的写法）。
        self.tts = tts
        # 回复记录：只读不写流程；装配根把同一个实例也交给控制台。
        self.journal = journal
        # 群级控制（静默期）：与旁听链路共用同一个实例，
        # 否则「@ 也不回」和「旁听不插嘴」会各判各的。
        self.control = control
        self.group_busy = group_busy
        # 全局闸门：未注入时按默认值自建
        self.limiter = limiter or ConcurrencyLimiter()
        # 按钮票据：网关（gateway.py）判「该不该让这次点击进 Agent」时要读同一份表，
        # 所以装配根把同一个实例同时交给 Pipeline 和 QQBotGateway。
        self.tickets = tickets or ButtonTicketStore(reply_cfg)
        self.stickers = stickers
        # 持有或等待锁的协程保留强引用，最后一个离开后自动回收群键。
        self._sticker_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def handle(self, ctx: RequestContext) -> None:
        """处理一条消息；本方法永不向上抛异常。

        记录（``journal``）在这里统一开合：``_dispatch`` 里的每条 return 都算一次
        完整处理，收尾时把入向、轨迹、出向一起入库——分支散落在十几个 return 上，
        各自补一句 ``commit`` 迟早会漏。
        """
        key = ctx.session_key or build_session_key(ctx)
        ctx.session_key = key
        started = time.monotonic()
        rec = self.journal.begin(ctx, mode=MODE_ANSWER) if self.journal is not None else None
        if rec is not None:
            # 出站消息要带着记录 id 进聊天记录：控制台点机器人气泡时按它开详情
            ctx.reply_record_id = str(rec.get("id") or "")
        try:
            await self._dispatch(ctx, key, rec)
        finally:
            if self.journal is not None:
                ms = int((time.monotonic() - started) * 1000)
                _finish(rec, mode=MODE_ANSWER, ms=ms)
                self.journal.commit(rec, ms=ms)

    def _route(self, ctx: RequestContext) -> AgentRoute:
        """这条消息的首选模型：群绑定第一档，未绑定/私聊走默认。"""
        return self._routes(ctx)[0]

    def _routes(self, ctx: RequestContext) -> list[AgentRoute]:
        """候选链：群绑定的兜底顺序在前，默认模型兜底在最后。"""
        if self.agents is None:
            return [AgentRoute("", "默认", self.agent)]
        if ctx.channel != "group":
            return [self.agents.default_route]
        return self.agents.chain_for_group(ctx.channel_id)

    async def _run_agent(
        self,
        routes: Sequence[AgentRoute],
        *,
        billing_ctx: RequestContext | None = None,
        sticker_group: str = "",
        sticker_menu: tuple[str, tuple[str, ...]] | None = None,
        **kwargs: Any,
    ) -> tuple[AgentResult, AgentRoute]:
        """按候选链跑一轮：模型侧失败就换下一档，全失败才返回最后那次降级结果。

        ``Agent.run`` 把 LLM 故障转成降级结果（不抛异常），所以判断依据是
        ``degraded + reason``。只兜 ``llm_*``：工具不可用、整轮超时换模型也救不了，
        重跑一遍只会让用户多等一个完整预算。
        """
        session_key = str(kwargs.get("session_key") or "")
        if sticker_menu is not None and self.stickers is not None:
            kwargs["sticker_block"] = sticker_menu[0]
            # 一次注入只记一次；兜底换模型时菜单没变，不能重复计 offered。
            await asyncio.to_thread(self.stickers.mark_offered, sticker_group, sticker_menu[1])
        channel, channel_id = session_scope(session_key)
        if billing_ctx is not None:
            channel = billing_ctx.channel
            channel_id = billing_ctx.user_id if channel == "direct" else billing_ctx.channel_id
            if channel == "channel" and channel_id:
                channel_id = f"{billing_ctx.guild_id}:{channel_id}"
            if not channel_id or (channel == "direct" and channel_id == "unknown"):
                channel, channel_id = "public", ""
        for index, route in enumerate(routes):
            purpose = "join" if kwargs.get("mode") == "join" else "answer"
            scope_channel = billing_ctx.channel if billing_ctx is not None else channel
            scope_id = (
                billing_ctx.channel_id
                if billing_ctx is not None and billing_ctx.channel == "group"
                else channel_id
            )
            with billing_scope(channel, channel_id, purpose, route.profile):
                with tool_call_scope(
                    scope_channel,
                    scope_id,
                    user_id=billing_ctx.user_id if billing_ctx is not None else "",
                    is_admin=bool(billing_ctx.is_admin) if billing_ctx is not None else False,
                ):
                    result = await route.agent.run(**kwargs)
            reason = str(result.reason or "")
            if not reason.startswith("llm_") or index == len(routes) - 1:
                return result, route
            get_logger(session_key, stage="llm").warning(
                f"fallback from profile={route.name} reason={reason} "
                f"next={routes[index + 1].name} attempt={index + 2}/{len(routes)}"
            )
        return result, route

    async def _dispatch(self, ctx: RequestContext, key: str, rec: dict[str, Any] | None) -> None:
        """一条消息的实际处理流程（``rec`` 为空表示这个部署没开记录）。"""
        log = get_logger(key, stage="recv")
        snap = self._group_snap(ctx)
        reply_cfg = snap.reply if snap is not None else self.reply_cfg
        image_cfg = snap.images if snap is not None else self.image_cfg
        ambient_cfg = snap.ambient if snap is not None else self._ambient_for(ctx)
        queue_wait_s = snap.concurrency.queue_wait_s if snap is not None else self.queue_wait_s
        tts_on = (snap.tts.enabled and self.tts is not None) if snap is not None else (self.tts is not None)
        tts_params = self._tts_params(snap)
        text = (ctx.text or "").strip()
        event(
            rec,
            "recv",
            "inbound",
            summary=f"{ctx.channel} · {ctx.origin} · {len(text)} 字 · 用户 {ctx.nickname or ctx.user_id}",
            data=_inbound_payload(ctx),
        )
        # 用户发语音就必定回语音：他在用语音，多半不方便看屏，回一段文字等于没回。
        # TTS 没开时不做这个承诺——没能力就别假装。模型写 ``[[语音]]`` 是另一条触发路径。
        speak = bool(ctx.has_voice and tts_on)
        want_voice = speak
        # 语音只记长度和预览：转写质量只有看日志才知道该不该接真正的 ASR
        if ctx.has_voice:
            log.info(f"voice chars={len(text)} preview={_preview(text)}")
        # 引用内容拼在**用户这次说的话之前**：先给背景，再给诉求。
        # 标记必须留着，否则模型会把「引用里的话」当成用户自己的问题来答。
        quoted = format_quoted(ctx)
        if quoted:
            text = f"{quoted}\n{text}" if text else quoted
            log.info(
                f"quoted kind={ctx.quoted_kind or 'message'} text_chars={len(ctx.quoted_text)} "
                f"images={len(ctx.quoted_images)} sender={ctx.quoted_sender or '-'} "
                f"preview={_preview(ctx.quoted_text)}"
            )
        if rec is not None:
            # 模型实际看到的用户侧文本（引用块拼在原文之前），与 ctx.text 分开记
            rec["inbound"]["prompt"] = clip(text, TEXT_LIMIT)
            event(
                rec,
                "recv",
                "merged",
                summary=f"模型看到的用户文本 {len(text)} 字" + (f"（引用 {len(quoted)} 字已前置）" if quoted else ""),
                data={
                    "chars": len(text),
                    "quoted_chars": len(quoted),
                    "text": clip(text, TEXT_LIMIT),
                },
            )

        if not text and not ctx.has_image:
            log.info("empty text, skipped")
            self._mark(rec, MODE_SKIP, STATUS_SKIPPED, "空消息：没有文字也没有图片")
            return

        # 屏蔽用户兜底：正常路径网关已经把它降级成上下文，这里防的是引用/按钮/命令等旁路。
        if self.blocklist is not None and ctx.channel == "group" and ctx.channel_id:
            level = self.blocklist.level(ctx.channel_id, ctx.user_id)
            if level:
                log.info(f"blocked user level={level} user={ctx.user_id}")
                self._mark(
                    rec,
                    MODE_SKIP,
                    STATUS_SKIPPED,
                    "屏蔽用户：" + ("不接收消息" if level == "drop" else "接收但不回应"),
                )
                return

        # 群级静默：命中「闭嘴」就写静默期，且**一个字都不回**——
        # 「好的我闭嘴」本身就是又一次开口。反过来，静默期内任何一条
        # 被点名都解除静默：叫到名字必须答，比保持安静更重要。
        if self.control is not None and ctx.channel == "group":
            group_id = ctx.channel_id
            if detect_silence_command(ctx.text):
                seconds = float(ambient_cfg.silence_s)
                self.control.silence(group_id, seconds)
                log.info(f"silenced group={group_id} user={ctx.user_id} for={seconds:g}s")
                self._mark(rec, MODE_COMMAND, STATUS_SKIPPED, f"静默指令：{seconds:g}s 内不再开口")
                return
            if self.control.silenced(group_id):
                lifted = self.control.resume(group_id)
                log.info(f"silence lifted group={group_id} by_mention={lifted}")
                if rec is not None:
                    rec["notes"].append("静默期被点名，已自动解除")
                    event(
                        rec,
                        "gate",
                        "silence_lifted",
                        summary="静默期内被点名，已自动解除",
                        data={"group": group_id, "lifted": bool(lifted)},
                    )

        self.memory.prune()

        command = text.lower()
        if command == CMD_RESET:
            reset = self.memory.reset(key)
            # 会话清了，之前那条按钮也就不该再能点（否则会拿着一句旧选项重新开局）
            dropped = self.tickets.drop(key)
            log.info(f"command=reset hit={reset} ticket_dropped={dropped}")
            self._mark(rec, MODE_COMMAND, STATUS_OK, "命令 /reset：清空会话记忆")
            await self._send_text_reply(ctx, RESET_REPLY, stage="reply", at=True)
            self._out(rec, RESET_REPLY, at=True)
            return
        if command == CMD_HELP:
            log.info("command=help")
            self._mark(rec, MODE_COMMAND, STATUS_OK, "命令 /help")
            await self._send_text_reply(ctx, HELP_REPLY, stage="reply", at=True)
            self._out(rec, HELP_REPLY, at=True)
            return
        if command == CMD_STYLE or command.startswith(f"{CMD_STYLE} "):
            await self._handle_style(ctx, text, log, rec)
            return
        if command == CMD_MEMORY or command.startswith(f"{CMD_MEMORY} "):
            await self._handle_memory(ctx, text, log, rec)
            return

        images_started = time.monotonic()
        images = await self._prepare_images(ctx, log, rec, image_cfg=image_cfg)
        self._stage(rec, "图片", images_started)
        if rec is not None:
            # 实际喂进模型的张数：与平台侧 URL 数不同（抓取会失败、配置会关闭）
            rec["inbound"]["image_count"] = len(images)
        if not text and not images:
            # 有图但一张都没取到（或功能关闭）：给一句可读的回执，不进入 Agent
            if image_cfg.fallback_reply:
                self._mark(rec, MODE_COMMAND, STATUS_OK, "图片取不到：回了占位文案")
                await self._send_text_reply(ctx, IMAGE_REPLY, stage="reply", at=True)
                self._out(rec, IMAGE_REPLY, at=True)
            else:
                log.info("image unavailable, skipped")
                self._mark(rec, MODE_SKIP, STATUS_SKIPPED, "图片取不到且未开 fallback_reply")
            return

        started = time.monotonic()
        reply_images: list[str] = []
        try:
            gate_started = time.monotonic()
            # 会话锁在外、全局闸门在内（顺序理由见 ConcurrencyLimiter 的类文档）：
            # 拿着会话锁等槽位只影响同一个人的后续消息；反过来会让一个用户
            # 连发几条就占满全局槽位，把其他所有人挡在门外。
            async with self.gate.enter(key, queue_wait_s):
                session_wait = int((time.monotonic() - gate_started) * 1000)
                limiter_wait_started = time.monotonic()
                async with self.limiter.enter():
                    limiter_wait = int((time.monotonic() - limiter_wait_started) * 1000)
                    self._stage(rec, "排队", gate_started)
                    event(
                        rec,
                        "queue",
                        "enter",
                        summary=(
                            f"拿到槽位 · 会话锁 {session_wait}ms · 全局 {limiter_wait}ms · "
                            f"占用 {self.limiter.active}/{self.limiter.limit}"
                        ),
                        data={
                            "session_wait_ms": session_wait,
                            "limiter_wait_ms": limiter_wait,
                            "active": self.limiter.active,
                            "waiting": self.limiter.waiting,
                            "limit": self.limiter.limit,
                            "queue_wait_s": float(queue_wait_s),
                        },
                    )
                    history = self.memory.snapshot(key)
                    # 这个群说话的方式：None = 还没学够（或不是群聊）。
                    # 只读内存，不为了拼提示词去读盘。
                    style_block = (
                        self.style.block(ctx.channel_id) if self.style and ctx.channel == "group" else None
                    )
                    # 这个群之前聊过什么：只在「问句像在回忆」或命中关键词时才非空。
                    # 私聊不注入——群记忆不能出现在一对一对话里。
                    memory_block = (
                        self.groupkb.block(ctx.channel_id, text)
                        if self.groupkb and ctx.channel == "group"
                        else None
                    )
                    # 群聊近况：不补的话，被点名时它不知道群里刚才在聊什么。
                    # 只在群聊、只取最近几分钟——几小时前的是噪声。
                    context_block = self._group_context(ctx, ambient_cfg=ambient_cfg)
                    self._fill_context(rec, history, style_block, memory_block, context_block)
                    routes = self._routes(ctx)
                    route = routes[0]
                    log.info(
                        f"agent start profile={route.name} model={_agent_model(route.agent)} "
                        f"chain={'/'.join(item.name for item in routes)} "
                        f"history_messages={len(history)} text_chars={len(text)} "
                        f"images={len(images)} slot={self.limiter.active}/{self.limiter.limit} "
                        f"style_chars={len(style_block or '')} memory_chars={len(memory_block or '')} "
                        f"context_chars={len(context_block or '')}"
                    )
                    event(
                        rec,
                        "agent",
                        "start",
                        summary=(
                            f"进入 Agent · profile={route.name} · 候选 {'/'.join(item.name for item in routes)} · "
                            f"历史 {len(history)} 条"
                        ),
                        data={
                            "profile": route.name,
                            "chain": [item.name for item in routes],
                            "model": _agent_model(route.agent),
                            "history": len(history),
                            "text_chars": len(text),
                            "images": len(images),
                            "slot": f"{self.limiter.active}/{self.limiter.limit}",
                            "style_chars": len(style_block or ""),
                            "memory_chars": len(memory_block or ""),
                            "context_chars": len(context_block or ""),
                            "speak": speak,
                            "mode": "answer",
                        },
                    )
                    sticker_menu = await self._sticker_menu(ctx, snap=snap) if not speak else None
                    agent_started = time.monotonic()
                    result, route = await self._run_agent(
                        routes,
                        billing_ctx=ctx,
                        sticker_group=ctx.channel_id,
                        sticker_menu=sticker_menu,
                        session_key=key,
                        user_text=text,
                        history=history,
                        images=images,
                        style=style_block,
                        group_memory=memory_block,
                        group_context=context_block,
                        speak=speak,
                        behavior_cfg=snap,
                        voice_ok=tts_on if snap is not None else None,
                        trace=_trace_sink(rec),
                    )
                    self._stage(rec, "Agent", agent_started)
                    self._fill_agent(rec, result)

                    raw_answer = (result.text or "").strip()
                    if rec is not None:
                        rec["outbound"]["raw"] = clip(raw_answer, ANSWER_LIMIT)
                    event(
                        rec,
                        "post",
                        "raw",
                        summary=f"模型原文 {len(raw_answer)} 字",
                        data={"chars": len(raw_answer), "text": clip(raw_answer, ANSWER_LIMIT)},
                    )

                    # 回复里的插图（MCP 常直接返回图片链接）：文字走文本分片，图走富媒体
                    before = raw_answer
                    if reply_cfg.max_images > 0:
                        answer, reply_images = extract_images(raw_answer, reply_cfg.max_images)
                    else:
                        # 关闭出图也要剥链接：裸 URL 发进群谁也点不开
                        answer, reply_images = strip_image_urls(raw_answer), []
                    _note_step(
                        rec, "剥图片链接", before, answer, images=len(reply_images), urls=short_urls(reply_images)
                    )
                    # 尾部标记按输出顺序的反向剥离，避免外层标记遮住内层。
                    before = answer
                    answer, sticker_token = extract_sticker(answer)
                    if sticker_token:
                        _note_step(rec, "剥表情标记", before, answer, note=f"token={sticker_token}")
                    before = answer
                    answer, model_asked = extract_voice_flag(answer)
                    want_voice = (want_voice or model_asked) and tts_on
                    if model_asked:
                        _note_step(rec, "剥语音标记", before, answer, note="模型要求语音")
                    before = answer
                    answer, buttons = extract_choices(answer, reply_cfg.button_max)
                    if buttons:
                        _note_step(rec, "剥按钮", before, answer, buttons=len(buttons))
                    before = answer
                    answer = _strip_leading_narration(answer)
                    if before != answer:
                        _note_step(rec, "剥开头旁白", before, answer)
                    if buttons and not reply_cfg.buttons_enabled:
                        log.info(f"buttons disabled by config, dropped count={len(buttons)}")
                        event(
                            rec,
                            "post",
                            "buttons_dropped",
                            summary=f"按钮被配置关闭，丢弃 {len(buttons)} 个",
                            level=LEVEL_WARN,
                            data={"count": len(buttons)},
                        )
                        buttons = []
                    if not answer and buttons:
                        # 按钮必须挂在一条有内容的 markdown 消息上
                        answer = CHOICES_PROMPT
                        event(
                            rec,
                            "post",
                            "choices_prompt",
                            summary="正文为空但有按钮，补默认提示句",
                            level=LEVEL_DEBUG,
                            data={"text": CHOICES_PROMPT},
                        )
                    button_rows = build_button_rows(buttons, reply_cfg.button_columns)
                    # 空行即消息边界：首个空行前一条、其余一条（段内再按长度限额）
                    chunks = split_paragraphs(answer, reply_cfg.max_chars)
                    event(
                        rec,
                        "post",
                        "split",
                        summary=f"分 {len(chunks)} 条 · 共 {sum(len(chunk) for chunk in chunks)} 字",
                        data={
                            "chunks": [{"chars": len(chunk), "preview": clip(chunk, 200)} for chunk in chunks],
                            "max_chars": int(reply_cfg.max_chars),
                            "interval_s": float(reply_cfg.chunk_interval_s),
                        },
                    )
                    can_sticker = bool(sticker_menu and sticker_token and not reply_images and not want_voice)
                    sticker: dict[str, Any] | None = None
                    send_started = time.monotonic()
                    # 没内容就不发：模型空回复、清洗后为空都直接沉默，不补一句"我不知道"
                    if not chunks and not reply_images and can_sticker:
                        sticker = await self._send_sticker(ctx, sticker_token, result, only=True, rec=rec, snap=snap)
                    # 诊断用：清洗后仍以空白/控制字符开头的分片，会在 QQ 里表现成「开头多一行」
                    for chunk in chunks:
                        if chunk and (chunk[0].isspace() or ord(chunk[0]) < 0x20):
                            log.warning(f"chunk starts with control char {chunk[0]!r} chars={len(chunk)}")
                    # 图片与按钮挂不到语音消息上，有它们时仍发文字。
                    voice_only = False
                    if want_voice and answer and not reply_images and not buttons and sticker is None:
                        voice_only = await self._send_voice(ctx, answer, log, rec, params=tts_params, tts_on=tts_on)
                    if voice_only:
                        sent = 0
                    else:
                        sent = await send_chunks(
                            self.channel,
                            ctx,
                            chunks,
                            reply_cfg.chunk_interval_s,
                            buttons=button_rows,
                            at=True,  # 拆成多条时只有第一条 @ 提问者
                            # 第 2 条及之后尝试发成普通消息（群开了主动发言时生效）
                            proactive_followups=reply_cfg.proactive_followups,
                            on_sent=_send_listener(rec, reply_cfg.proactive_followups),
                        )
                    if can_sticker and chunks and answer and sent == len(chunks):
                        sticker = await self._send_sticker(ctx, sticker_token, result, only=False, rec=rec, snap=snap)
                    # 以整轮回复为单位更新连发状态，正文分片不能提前清零。
                    if voice_only or (sent and sticker is None):
                        await self._mark_sticker_text(ctx)
                    self._stage(rec, "发送", send_started)
                    # 按钮发出去了才记票据：按钮挂在最后一条分片上，只有全部分片发完才算送达。
                    # 票据同时钉住「发给谁」和「到什么时候有效」，点击时由网关校验。
                    ticketed = bool(buttons and button_rows and sent == len(chunks))
                    if ticketed:
                        self.tickets.issue(key, ctx.user_id)
                    if voice_only:
                        if rec is not None:
                            rec["outbound"]["voice_only"] = True
                    else:
                        self._out(
                            rec,
                            answer or (chunks[0] if chunks else ""),
                            at=bool(chunks),
                            chunks=chunks,
                            sent=sent,
                            images=reply_images,
                            buttons=[{"label": item.label, "data": item.data} for item in buttons],
                            ticket="issued" if ticketed else "",
                            model_voice=model_asked,
                            sticker=sticker,
                        )
                    if sticker and sticker["only"]:
                        remembered = STICKER_ONLY_TEXT
                    elif sticker_token and not answer:
                        remembered = chunks[0] if chunks else IMAGE_MEMORY_MARK
                    else:
                        remembered = answer or raw_answer
                    self.memory.append(key, _memory_text(text, len(images)), remembered)
                    self._remember_own_speech(ctx, remembered, ambient_cfg=ambient_cfg)
                    memory_user = _memory_text(text, len(images))
                    event(
                        rec,
                        "memory",
                        "write",
                        summary=f"写入会话记忆 · 用户 {len(memory_user)} 字 · 助手 {len(remembered)} 字",
                        data={
                            "session": key,
                            "user": clip(memory_user, TEXT_LIMIT),
                            "assistant": clip(remembered, TEXT_LIMIT),
                            "images": len(images),
                        },
                    )
                    log.info(
                        f"handled rounds={result.rounds} degraded={result.degraded} "
                        f"profile={route.name} reason={result.reason or '-'} chunks={sent}/{len(chunks)} "
                        f"previews={','.join(_preview(chunk, 16) for chunk in chunks)} "
                        f"images_out={len(reply_images)} buttons={len(buttons)} "
                        f"voice_only={voice_only} "
                        f"ticket={'issued' if ticketed else '-'} "
                        f"ms={int((time.monotonic() - started) * 1000)}"
                    )

            # 文字已发、但语音还没发（有图片/按钮，或合成失败过）：这里再补一条。
            if want_voice and not voice_only:
                await self._send_voice(ctx, answer, log, rec, params=tts_params, tts_on=tts_on)

            # 出图放在**两道闸之外**：卡片图由服务端按需渲染、耗时可达十几秒，
            # 占着会话锁会堵住同会话的下一条消息。此刻文字已发、记忆已落盘，只差图。
            if reply_images:
                image_started = time.monotonic()
                sent_images = await self._send(ctx, "", stage="reply", images=reply_images)
                self._stage(rec, "出图", image_started)
                event(
                    rec,
                    "send",
                    "images",
                    summary=f"出图 {len(reply_images)} 张 · {'成功' if sent_images else '失败'}",
                    level=LEVEL_INFO if sent_images else LEVEL_ERROR,
                    data={
                        "count": len(reply_images),
                        "urls": short_urls(list(reply_images)),
                        "ok": bool(sent_images),
                    },
                )
                log.info(
                    f"images done count={len(reply_images)} ms={int((time.monotonic() - image_started) * 1000)}"
                )
        except ServiceBusy as exc:
            get_logger(key, stage="queue").warning(
                f"service busy active={self.limiter.active}/{self.limiter.limit} "
                f"waiting={self.limiter.waiting} wait_s={exc.wait_s:g}"
            )
            await self._reply_error(ctx, exc, stage="queue", rec=rec)
        except SessionBusy as exc:
            get_logger(key, stage="queue").warning(f"session busy: {exc}")
            await self._reply_error(ctx, exc, stage="queue", rec=rec)
        except (AgentTimeout, LLMTimeout) as exc:
            get_logger(key, stage="llm").error(f"timeout: {type(exc).__name__}: {exc}")
            await self._reply_error(ctx, exc, stage="llm", rec=rec)
        except MCPUnavailable as exc:
            get_logger(key, stage="mcp").error(f"mcp unavailable: {exc}")
            await self._reply_error(ctx, exc, stage="mcp", rec=rec)
        except LLMError as exc:
            get_logger(key, stage="llm").error(f"llm error: {exc}")
            await self._reply_error(ctx, exc, stage="llm", rec=rec)
        except asyncio.CancelledError:
            get_logger(key, stage="reply").warning("task cancelled")
            self._mark(rec, MODE_ANSWER, STATUS_SKIPPED, "任务被取消（进程退出或连接重建）")
            raise
        except Exception as exc:  # 唯一 catch-all
            get_logger(key, stage="reply").exception(f"unhandled error: {type(exc).__name__}: {exc}")
            await self._reply_error(ctx, exc, stage="reply", rec=rec)

    # ---------- 主动接话 ----------


    def _group_snap(self, ctx: RequestContext) -> BehaviorConfig | None:
        """一次处理开始时读取该群完整配置快照；非群聊或未启用分群配置返回 ``None``。"""
        if self._group_cfg_of is None or ctx.channel != "group" or not ctx.channel_id:
            return None
        try:
            return self._group_cfg_of(ctx.channel_id)
        except Exception:  # 覆盖文件损坏、并发写盘等
            return None

    @staticmethod
    def _tts_params(snap: BehaviorConfig | None) -> TTSParams | None:
        if snap is None:
            return None
        tts = snap.tts
        return TTSParams(
            voice_id=tts.voice_id,
            voice_source=tts.voice_source,
            language=tts.language,
            speed=tts.speed,
            max_chars=tts.max_chars,
        )


    async def _handle_style(
        self,
        ctx: RequestContext,
        text: str,
        log: logging.LoggerAdapter,
        rec: dict[str, Any] | None = None,
    ) -> None:
        """``/style`` 看当前群学到了什么，``/style reset`` 忘掉重学。全程不烧 token。

        为什么不放进 Agent：查一段 JSON 摘要不需要推理，走 Agent 反而会让
        「看一眼学到了什么」变成一次付费调用。
        """
        self._mark(rec, MODE_COMMAND, STATUS_OK, "命令 /style")
        if self.style is None:
            log.info("command=style hit=disabled")
            await self._send_text_reply(
                ctx, "群风格适应是关着的（config.yaml 的 style.enabled）。", stage="reply", at=True
            )
            self._out(rec, "群风格适应是关着的（config.yaml 的 style.enabled）。", at=True)
            return

        arg = text.strip()[len(CMD_STYLE) :].strip().lower()
        if ctx.channel != "group" or not ctx.channel_id:
            # 私聊没有「群」可学：说清楚，别让用户以为功能坏了
            await self._send_text_reply(ctx, STYLE_PRIVATE_REPLY, stage="reply", at=True)
            self._out(rec, STYLE_PRIVATE_REPLY, at=True)
            return

        if arg in _RESET_ARGS:
            removed = self.style.reset(ctx.channel_id)
            log.info(f"command=style reset group={ctx.channel_id} removed={removed}")
            await self._send_text_reply(ctx, STYLE_RESET_REPLY, stage="reply", at=True)
            self._out(rec, STYLE_RESET_REPLY, at=True)
            return

        # 未知参数当「查看」处理：报错文案对群友没有任何价值
        log.info(
            f"command=style group={ctx.channel_id} "
            f"seen={self.style.messages_seen(ctx.channel_id)} arg={arg!r}"
        )
        summary = self.style.summary(ctx.channel_id)
        await self._send_text_reply(ctx, summary, stage="reply", at=True)
        self._out(rec, summary, at=True)

    # ---------- 群记忆 ----------

    async def _handle_memory(
        self,
        ctx: RequestContext,
        text: str,
        log: logging.LoggerAdapter,
        rec: dict[str, Any] | None = None,
    ) -> None:
        """``/memory`` 看这个群记住了什么，``/memory reset`` 忘掉。全程不烧 token。

        为什么 reset 要管理员：这是**群共享**的记忆，不是某个人的会话记忆。
        任何群成员都能一键抹掉，等于给了一个零成本的破坏手段；查看则对所有人开放，
        「它到底记了我什么」必须能被问。
        """
        self._mark(rec, MODE_COMMAND, STATUS_OK, "命令 /memory")
        if self.groupkb is None:
            log.info("command=memory hit=disabled")
            await self._send_text_reply(ctx, MEMORY_DISABLED_REPLY, stage="reply", at=True)
            self._out(rec, MEMORY_DISABLED_REPLY, at=True)
            return
        if ctx.channel != "group" or not ctx.channel_id:
            await self._send_text_reply(ctx, MEMORY_PRIVATE_REPLY, stage="reply", at=True)
            self._out(rec, MEMORY_PRIVATE_REPLY, at=True)
            return

        arg = text.strip()[len(CMD_MEMORY) :].strip().lower()
        if arg in _RESET_ARGS:
            snap = self._group_snap(ctx)
            admin_only = (
                snap.groupkb.reset_admin_only
                if snap is not None
                else (
                    self.groupkb.reset_admin_only_for(ctx.channel_id)
                    if hasattr(self.groupkb, "reset_admin_only_for")
                    else self.groupkb.reset_admin_only
                )
            )
            if admin_only and not ctx.is_admin:
                log.info(f"command=memory reset denied group={ctx.channel_id} user={ctx.user_id}")
                await self._send_text_reply(ctx, MEMORY_ADMIN_REPLY, stage="reply", at=True)
                self._out(rec, MEMORY_ADMIN_REPLY, at=True)
                return
            removed = self.groupkb.reset(ctx.channel_id)
            log.info(f"command=memory reset group={ctx.channel_id} removed={removed}")
            await self._send_text_reply(ctx, MEMORY_RESET_REPLY, stage="reply", at=True)
            self._out(rec, MEMORY_RESET_REPLY, at=True)
            return

        # 未知参数当「查看」处理：报错文案对群友没有任何价值
        log.info(
            f"command=memory group={ctx.channel_id} "
            f"seen={self.groupkb.messages_seen(ctx.channel_id)} "
            f"notes={self.groupkb.note_count(ctx.channel_id)} arg={arg!r}"
        )
        summary = self.groupkb.summary(ctx.channel_id)
        await self._send_text_reply(ctx, summary, stage="reply", at=True)
        self._out(rec, summary, at=True)

    # ---------- 内部 ----------

    async def _sticker_menu(
        self, ctx: RequestContext, *, ambient: bool = False, snap: BehaviorConfig | None = None
    ) -> tuple[str, tuple[str, ...]] | None:
        stickers = self.stickers
        if stickers is None or ctx.channel != "group" or not ctx.channel_id:
            return None
        allow_in_ambient = (
            snap.stickers.send_allow_in_ambient if snap is not None else stickers.cfg.send_allow_in_ambient
        )
        if ambient and not allow_in_ambient:
            return None
        return await asyncio.to_thread(stickers.block, ctx.channel_id)

    async def _mark_sticker_text(self, ctx: RequestContext) -> None:
        if self.stickers is not None and ctx.channel == "group" and ctx.channel_id:
            await asyncio.to_thread(self.stickers.mark_text, ctx.channel_id)

    async def _send_sticker(
        self,
        ctx: RequestContext,
        token: str,
        result: AgentResult,
        *,
        only: bool,
        ambient: bool = False,
        rec: dict[str, Any] | None = None,
        snap: BehaviorConfig | None = None,
    ) -> dict[str, Any] | None:
        stickers = self.stickers
        group = ctx.channel_id
        event(
            rec,
            "send",
            "sticker_try",
            summary=f"尝试发表情 token={token} only={only}" + ("（接话）" if ambient else ""),
            level=LEVEL_DEBUG,
            data={"token": token, "only": only, "ambient": ambient, "group": group},
        )

        def skip(reason: str, *, level: str = LEVEL_DEBUG) -> None:
            event(
                rec,
                "send",
                "sticker_skip",
                summary=f"表情未发：{reason}",
                level=level,
                data={"token": token, "only": only, "ambient": ambient, "reason": reason},
            )

        if stickers is None or result.degraded or (not ambient and not result.kb_ok):
            skip(f"sticker={'off' if stickers is None else 'on'} degraded={result.degraded} kb_ok={result.kb_ok}")
            return None
        if any(call.error == "mcp_unavailable" for call in result.tool_calls):
            skip("本轮有工具连接中断")
            return None
        if only and result.tool_calls:
            skip("只有表情的回复不能带工具调用")
            return None

        # 配额和冷却必须覆盖发送本身。同群的不同会话和接话路径共用这把锁。
        lock = self._sticker_locks.get(group)
        if lock is None:
            self._sticker_locks[group] = lock = asyncio.Lock()
        log = get_logger(ctx.session_key, stage="sticker.send")
        def sticker_flags() -> tuple[bool, bool]:
            if snap is not None:
                return snap.stickers.send_allow_sticker_only, snap.stickers.send_allow_in_ambient
            return stickers.cfg.send_allow_sticker_only, stickers.cfg.send_allow_in_ambient

        async with lock:
            allow_only, allow_in_ambient = sticker_flags()
            if only and not allow_only:
                skip("配置禁止只发表情")
                return None
            if ambient and not allow_in_ambient:
                skip("配置禁止接话发表情")
                return None
            if not await asyncio.to_thread(stickers.allow, group):
                skip("群配额或冷却未放行")
                return None
            sticker = await asyncio.to_thread(stickers.resolve, token, group)
            if sticker is None:
                skip("token 解析不到表情（可能未学习或已拉黑）")
                return None
            try:
                path = await asyncio.to_thread(stickers.send_path, sticker, group_id=group)
            except Exception as exc:  # 表情失败不影响正文
                log.warning(f"sticker path unavailable id={sticker.id} err={type(exc).__name__}")
                skip(f"生成发送路径失败 {type(exc).__name__}", level=LEVEL_WARN)
                return None
            if not path:
                skip("发送路径为空（文件不在了）", level=LEVEL_WARN)
                return None
            # 生成路径期间可能热更配置或拉黑表情，最后重查配额和这张图的状态。
            def still_allowed(sticker_id: str) -> bool:
                return stickers.allow(group) and stickers.resolve(sticker_id, group) is not None

            if not await asyncio.to_thread(still_allowed, sticker.id):
                skip("发送前复核未通过（配额/冷却/已拉黑）")
                return None
            if only and not allow_only:
                skip("发送前复核：配置禁止只发表情")
                return None
            if ambient and not allow_in_ambient:
                skip("发送前复核：配置禁止接话发表情")
                return None
            if not await self._send(ctx, "", stage="sticker.send", sticker=path):
                skip("通道发送失败", level=LEVEL_ERROR)
                return None
            # 平台已经确认成功，取消时也要等配额记账完成才能释放群锁。
            accounting = asyncio.create_task(asyncio.to_thread(stickers.mark_sent, group, sticker))
            try:
                await asyncio.shield(accounting)
            except asyncio.CancelledError:
                await accounting
                raise
        match = "id" if token == sticker.id else "intent"
        log.info(f"sticker send group={group} id={sticker.id} only={only} match={match}")
        event(
            rec,
            "send",
            "sticker",
            summary=f"表情已发 {sticker.id}（{match}）only={only} · {sticker.meaning or '无释义'}",
            data={"id": sticker.id, "meaning": sticker.meaning, "only": only, "match": match},
        )
        return {"id": sticker.id, "meaning": sticker.meaning, "only": only}

    async def _reply_error(
        self,
        ctx: RequestContext,
        exc: BaseException,
        *,
        stage: str,
        rec: dict[str, Any] | None = None,
    ) -> None:
        """记下异常就结束，不向群里回任何兜底文案。

        为什么连「我出错了」都不说：这类兜底句本身就是死循环的燃料——
        另一个机器人会引用它继续接话，两条自动流水线能刷一整天；
        而真人看到「稍后再试」也拿不到任何有效信息，日志里有完整原因就够。
        """
        if rec is not None:
            rec["status"] = STATUS_ERROR
            rec["error"] = {
                "type": type(exc).__name__,
                "stage": stage,
                "message": clip(str(exc), 1000),
                "user_text": "",
                # 失败的那次外部调用也要能看到请求与响应（401/超时最需要）
                "wire": wire.wire_of(exc),
            }
            event(
                rec,
                "error",
                "raised",
                summary=f"{stage} 阶段异常 {type(exc).__name__}：{clip(str(exc), 200)}",
                level=LEVEL_ERROR,
                data={
                    "type": type(exc).__name__,
                    "stage": stage,
                    "message": clip(str(exc), 1000),
                    "http": wire.wire_of(exc),
                },
            )
        get_logger(ctx.session_key, stage=stage).warning(
            f"error reply suppressed err={type(exc).__name__}: {clip(str(exc), 200)}"
        )

    async def _prepare_images(
        self,
        ctx: RequestContext,
        log,
        rec: dict[str, Any] | None = None,
        *,
        image_cfg: ImageConfig | None = None,
    ) -> list[str]:
        """按配置抓取本轮图片；任何失败都退化为「没有图片」。

        引用图排在前面：用户说「看看这个」时，指的是被引用的那张，
        而 ``ImageConfig.max_images`` 是从头截断的，排在后面会被优先丢掉。
        """
        active_img = image_cfg or self.image_cfg
        urls = list(ctx.quoted_images) + list(ctx.image_urls)
        if not urls:
            return []
        if not active_img.enabled:
            log.info("images disabled by config, ignored")
            event(
                rec,
                "media",
                "images",
                summary=f"收到 {len(urls)} 张图但配置关闭（images.enabled=false）",
                level=LEVEL_WARN,
                data={"urls": short_urls(urls), "fetched": 0},
            )
            return []
        if self.image_fetcher is None:
            log.warning("image received but no fetcher configured")
            event(
                rec,
                "media",
                "images",
                summary=f"收到 {len(urls)} 张图但没有下载器",
                level=LEVEL_WARN,
                data={"urls": short_urls(urls), "fetched": 0},
            )
            return []

        limited_urls = urls[: max(0, int(active_img.max_images))]
        images = await self.image_fetcher.fetch_many(limited_urls) if limited_urls else []
        if images:
            log.info(f"images ready count={len(images)} quoted={len(ctx.quoted_images)}")
        else:
            log.warning(f"image fetch failed count_urls={len(urls)}")
        event(
            rec,
            "media",
            "images",
            summary=f"取到 {len(images)}/{len(urls)} 张图"
            + ("（含引用图）" if ctx.quoted_images else ""),
            level=LEVEL_INFO if images else LEVEL_WARN,
            data={
                "urls": short_urls(urls),
                "fetched": len(images),
                "quoted": len(ctx.quoted_images),
                "max_images": int(active_img.max_images),
            },
        )
        return images


    async def _send_voice(
        self,
        ctx: RequestContext,
        text: str,
        log: logging.LoggerAdapter,
        rec: dict[str, Any] | None = None,
        *,
        params: TTSParams | None = None,
        tts_on: bool = True,
    ) -> bool:
        """把正文合成为语音补发一条；返回是否真的发出去。

        正文在调用这里之前已经发出去了，所以语音是**附加项**：合成失败、平台拒绝、
        发送异常都不该让用户觉得「这条回复失败了」。
        """
        if self.tts is None or not tts_on:
            event(rec, "send", "voice_skip", summary="语音未发：未配置或已关闭 TTS", level=LEVEL_DEBUG)
            return False

        spoken = _speech_text(text)
        if not spoken:
            event(rec, "send", "voice_skip", summary="语音未发：清理后没有可朗读的内容", level=LEVEL_DEBUG)
            return False

        started = time.monotonic()
        channel_id = ctx.user_id if ctx.channel == "direct" else ctx.channel_id
        if ctx.channel == "channel":
            channel_id = f"{ctx.guild_id}:{ctx.channel_id}"
        channel = ctx.channel if channel_id and channel_id != "unknown" else "public"
        with billing_scope(channel, channel_id if channel != "public" else "", "tts"):
            if params is not None:
                audio = await self.tts.synthesize(spoken, params=params)
            else:
                audio = await self.tts.synthesize(spoken)
        if not audio:
            log.info(f"voice skipped reason=tts_empty chars={len(spoken)}")
            if rec is not None:
                rec["outbound"]["voice"] = {"status": "empty", "chars": len(spoken)}
            event(
                rec,
                "send",
                "voice",
                summary=f"语音合成返回空（{len(spoken)} 字），未发",
                level=LEVEL_WARN,
                data={"status": "empty", "chars": len(spoken)},
            )
            return False

        path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fp:
                fp.write(audio)
                path = fp.name
            await self.channel.send(ctx, "", voice=path)
            elapsed = int((time.monotonic() - started) * 1000)
            log.info(f"voice done chars={len(spoken)} bytes={len(audio)} ms={elapsed}")
            if rec is not None:
                rec["outbound"]["voice"] = {
                    "status": "sent",
                    "chars": len(spoken),
                    "bytes": len(audio),
                    "ms": elapsed,
                    "text": clip(spoken, TEXT_LIMIT),
                }
            event(
                rec,
                "send",
                "voice",
                summary=f"语音已发 · {len(spoken)} 字 · {len(audio)} 字节 · {elapsed}ms",
                data={
                    "status": "sent",
                    "chars": len(spoken),
                    "bytes": len(audio),
                    "ms": elapsed,
                    "text": clip(spoken, TEXT_LIMIT),
                },
            )
            return True
        except Exception as exc:  # 语音是附加项，不能影响已经发出去的正文
            log.warning(f"voice failed err={type(exc).__name__}: {str(exc)[:120]}")
            if rec is not None:
                rec["outbound"]["voice"] = {
                    "status": "failed",
                    "chars": len(spoken),
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                }
            event(
                rec,
                "send",
                "voice",
                summary=f"语音发送失败 {type(exc).__name__}",
                level=LEVEL_ERROR,
                data={"status": "failed", "chars": len(spoken), "error": f"{type(exc).__name__}: {str(exc)[:300]}"},
            )
            return False
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    async def _send_text_reply(self, ctx: RequestContext, text: str, *, stage: str, at: bool = False) -> bool:
        """发送一轮只有一条文字的回复，成功后清除上一轮的表情连发状态。"""
        if not await self._send(ctx, text, stage=stage, at=at):
            return False
        if clean_text(text):
            await self._mark_sticker_text(ctx)
        return True

    async def _send(
        self,
        ctx: RequestContext,
        text: str,
        *,
        stage: str,
        images: Sequence[str] = (),
        at: bool = False,
        sticker: str = "",
    ) -> bool:
        """发送单条消息并返回是否成功（内部吞掉异常，避免二次崩溃）。

        ``at=True`` 只给「被点名后的第一条回复」用；主动接话（ambient）必须保持 ``False``，
        插话还 @ 人最出戏。
        """
        try:
            # 统一去掉 \r 与零宽字符：否则 QQ 会把它们渲染成空行或方块
            text = clean_text(text)
            if sticker:
                await self.channel.send(ctx, text, images, at=at, sticker=sticker)
            else:
                await self.channel.send(ctx, text, images, at=at)
            return True
        except Exception as exc:  # 发送失败只记日志
            get_logger(ctx.session_key, stage=stage).error(
                f"send failed err={type(exc).__name__}: {exc} images={len(images)}"
            )
            return False

    # ---------- 回复记录 ----------

    def _mark(self, rec: dict[str, Any] | None, mode: str, status: str, note: str = "") -> None:
        """给记录定模式与状态；``rec`` 为空（没开记录）时什么也不做。"""
        if rec is None:
            return
        rec["mode"] = mode
        rec["status"] = status
        if note:
            rec["notes"].append(note)
        level = LEVEL_ERROR if status == STATUS_ERROR else LEVEL_WARN if status == STATUS_DEGRADED else LEVEL_INFO
        event(
            rec,
            "gate",
            "mark",
            summary=f"{mode} · {status}" + (f" · {note}" if note else ""),
            level=level,
            data={"mode": mode, "status": status, "note": note},
        )

    def _stage(self, rec: dict[str, Any] | None, name: str, since: float) -> float:
        """记一段耗时，返回当前时间（便于把下一段接上）。"""
        now = time.monotonic()
        if rec is not None:
            ms = int((now - since) * 1000)
            rec["stages"].append({"name": name, "ms": ms})
            event(
                rec,
                "timing",
                "stage",
                summary=f"{name} {ms}ms",
                level=LEVEL_DEBUG,
                data={"stage": name, "ms": ms},
            )
        return now

    def _out(
        self,
        rec: dict[str, Any] | None,
        text: str,
        *,
        at: bool = False,
        chunks: Sequence[str] = (),
        sent: int | None = None,
        images: Sequence[str] = (),
        buttons: Sequence[dict[str, str]] = (),
        ticket: str = "",
        model_voice: bool = False,
        sticker: dict[str, Any] | None = None,
    ) -> None:
        """记下实际发出去的内容（分片、按钮、图片、票据都是「用户看到了什么」的一部分）。"""
        if rec is None:
            return
        out = rec["outbound"]
        out["text"] = clip(text, ANSWER_LIMIT)
        out["chars"] = len(text or "")
        out["chunks"] = [clip(chunk, ANSWER_LIMIT) for chunk in chunks] if chunks else ([text] if text else [])
        if sent is not None:
            out["sent"] = int(sent)
        if images:
            out["images"] = list(images)
        if buttons:
            out["buttons"] = list(buttons)
        if ticket:
            out["ticket"] = ticket
        if at:
            out["at"] = True
        if model_voice:
            out["model_voice"] = True
        if sticker is not None:
            out["sticker"] = sticker

    def _fill_context(
        self,
        rec: dict[str, Any] | None,
        history: Sequence[Any],
        style: str | None,
        memory: str | None,
        group: str | None,
    ) -> None:
        """记下这次注入的全部上下文块（回答「它凭什么这么说」）。"""
        if rec is None:
            return
        chars = {
            "history": sum(len(item.content or "") for item in history),
            "style": len(style or ""),
            "memory": len(memory or ""),
            "group": len(group or ""),
        }
        rec["context"].update(
            {
                "history": len(history),
                "history_chars": chars["history"],
                "history_tail": [
                    {"role": item.role, "chars": len(item.content or ""), "preview": clip(item.content or "", 160)}
                    for item in list(history)[-4:]
                ],
                "style": clip(style or "", BLOCK_LIMIT),
                "memory": clip(memory or "", BLOCK_LIMIT),
                "group": clip(group or "", BLOCK_LIMIT),
                "chars": chars,
            }
        )
        event(
            rec,
            "context",
            "history",
            summary=f"历史 {len(history)} 条 · 共 {chars['history']} 字",
            level=LEVEL_INFO if history else LEVEL_DEBUG,
            data={
                "count": len(history),
                "chars": chars["history"],
                # 全量进出：条数对不上、某一轮被裁掉，只有逐条列出来才看得见
                "messages": [
                    {"role": item.role, "chars": len(item.content or ""), "content": clip(item.content or "", 1500)}
                    for item in list(history)[:40]
                ],
            },
        )
        for name, label, block in (
            ("style", "群风格块", style),
            ("memory", "群记忆块", memory),
            ("group", "群近况块", group),
        ):
            event(
                rec,
                "context",
                name,
                summary=f"{label} {'注入' if block else '未注入'} · {len(block or '')} 字",
                level=LEVEL_INFO if block else LEVEL_DEBUG,
                data={"chars": len(block or ""), "text": clip(block or "", BLOCK_LIMIT)},
            )

    def _fill_agent(self, rec: dict[str, Any] | None, result: Any) -> None:
        """把 Agent 的轨迹（轮次、LLM 调用、工具调用、系统提示词）写进记录。"""
        if rec is None:
            return
        calls = [
            {
                "round": item.round,
                "stage": item.stage,
                "ms": item.ms,
                "finish_reason": item.finish_reason,
                "text_chars": item.text_chars,
                "reasoning_chars": item.reasoning_chars,
                "tool_calls": item.tool_calls,
                "prompt_tokens": item.prompt_tokens,
                "completion_tokens": item.completion_tokens,
                "total_tokens": item.total_tokens,
                "cache_hit_tokens": item.cache_hit_tokens,
                "cache_miss_tokens": item.cache_miss_tokens,
                "model": item.model,
                "endpoint": item.endpoint,
                "attempts": item.attempts,
                "request": item.request,
                "wire": item.wire,
                "text": clip(item.text, ANSWER_LIMIT),
                "reasoning": clip(item.reasoning, REASONING_LIMIT),
                "requested_tools": list(item.requested_tools),
            }
            for item in result.llm_calls
        ]
        tools = [
            {
                "round": item.round,
                "tool": item.llm_name,
                "server": item.server,
                "original": item.original_name,
                "ok": item.ok,
                "ms": item.ms,
                "chars": item.chars,
                "error": item.error or "",
                "args": clip(json.dumps(item.arguments, ensure_ascii=False, default=str), ARGS_LIMIT),
                "preview": item.preview,
                "wire": item.wire,
            }
            for item in result.tool_calls
        ]
        rec["agent"] = {
            "rounds": result.rounds,
            "degraded": bool(result.degraded),
            "reason": result.reason or "",
            "mode": result.mode,
            "kb_ok": bool(result.kb_ok),
            "web_ok": bool(result.web_ok),
            "tools_available": result.tools,
            "servers": list(result.servers),
            "total_ms": result.total_ms,
            "tokens": sum(item["total_tokens"] for item in calls),
            "llm_calls": calls,
            "tool_calls": tools,
        }
        rec["context"]["system"] = clip(result.system_prompt, SYSTEM_LIMIT)
        rec["context"]["chars"]["system"] = len(result.system_prompt or "")
        # 最后一次请求实际发出去的消息（含工具回填）：前端「消息」视图直接读这里
        rec["context"]["messages"] = list(getattr(result, "messages", None) or [])
        rec["status"] = STATUS_DEGRADED if result.degraded else STATUS_OK
        if result.degraded and result.reason:
            rec["notes"].append(f"Agent 降级：{result.reason}")
        messages = rec["context"]["messages"]
        event(
            rec,
            "context",
            "messages",
            summary=f"最后一次请求 {len(messages)} 条消息 · {sum(int(item.get('chars') or 0) for item in messages)} 字",
            data={
                "count": len(messages),
                "roles": [item.get("role") for item in messages],
                "chars": [item.get("chars") for item in messages],
                "truncated": [
                    len(str(item.get("content") or "")) < int(item.get("chars") or 0) for item in messages
                ],
            },
        )
        event(
            rec,
            "agent",
            "done",
            summary=(
                f"Agent 结束 · {result.rounds} 轮 · {result.total_ms}ms · "
                f"{'降级 ' + str(result.reason or '') if result.degraded else '正常'} · "
                f"tokens {sum(int(item.total_tokens or 0) for item in result.llm_calls)}"
            ),
            level=LEVEL_WARN if result.degraded else LEVEL_INFO,
            data={
                "rounds": result.rounds,
                "degraded": bool(result.degraded),
                "reason": result.reason or "",
                "total_ms": result.total_ms,
                "kb_ok": bool(result.kb_ok),
                "web_ok": bool(result.web_ok),
                "tools_available": result.tools,
                "servers": list(result.servers),
                "tokens": sum(int(item.total_tokens or 0) for item in result.llm_calls),
                "llm_calls": len(result.llm_calls),
                "tool_calls": len(result.tool_calls),
            },
        )


__all__ = [
    "CMD_HELP",
    "CMD_MEMORY",
    "CMD_RESET",
    "CMD_STYLE",
    "HELP_REPLY",
    "IMAGE_REPLY",
    "MEMORY_ADMIN_REPLY",
    "MEMORY_DISABLED_REPLY",
    "MEMORY_PRIVATE_REPLY",
    "MEMORY_RESET_REPLY",
    "RESET_REPLY",
    "STYLE_PRIVATE_REPLY",
    "STYLE_RESET_REPLY",
    "ConcurrencyLimiter",
    "Pipeline",
    "SessionGate",
]
