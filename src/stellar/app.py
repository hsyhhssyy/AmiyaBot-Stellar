"""装配与生命周期：日志 → probe → 组件装配 → ``bot.start()`` → 优雅关闭。

probe 失败**不会**终止进程：只记 error 日志，机器人仍能回「知识库暂时连不上」。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from stellar.agent.agent import Agent
from stellar.agent.pool import AgentPool
from stellar.agent.prompt import PromptBuilder
from stellar.config import (
    DEFAULT_CONFIG_PATH,
    LLM_ROLES,
    ROLE_CHAT,
    Blocklist,
    BotAccount,
    GroupConfigStore,
    LLMConfig,
    Settings,
    TTSConfig,
    apply_hot,
    block_root,
    group_config_root,
    load_settings,
    provider_profile,
)
from stellar.conversation.ambient import AmbientBuffer, AmbientStore, AmbientWatcher, ParticipationGate
from stellar.conversation.chat_channel import AccountReplyChannel, ChatLogChannel
from stellar.conversation.control import GroupControl
from stellar.conversation.groupkb import GroupKnowledge
from stellar.conversation.judge import LLMJudge
from stellar.conversation.memory import SessionMemory, SessionStore
from stellar.conversation.payload import collapse_forward, parse_forward
from stellar.conversation.pipeline import ConcurrencyLimiter, Pipeline, SessionGate
from stellar.conversation.style import StyleLearner
from stellar.conversation.tickets import ButtonTicketStore
from stellar.core.accounts import AccountGroupMap
from stellar.core.billing import BillingStore
from stellar.core.chatlog import ChatLog
from stellar.core.contracts import (
    VIDEO_TOOL_SERVER,
    WEB_TOOL_SERVER,
    ProbeReport,
    RequestContext,
    ToolCallContext,
    tool_context_now,
)
from stellar.core.errors import ConfigError
from stellar.core.journal import ReplyJournal
from stellar.core.logging import get_logger, setup_logging
from stellar.gateway import QQBotGateway
from stellar.integrations.anthropic import AnthropicClient
from stellar.integrations.billing import BillingToolSession
from stellar.integrations.composite import CompositeToolProvider
from stellar.integrations.gemini import GeminiClient
from stellar.integrations.gemini_cache import DEFAULT_CACHE_PATH
from stellar.integrations.group_tune import GroupTuningToolSession
from stellar.integrations.llm import OpenAICompatibleClient
from stellar.integrations.mcp import StreamableHTTPToolProvider, proxy_label
from stellar.integrations.mcp.resources import MCPResourceClient
from stellar.integrations.media import HttpImageFetcher, HttpImagePrefetcher
from stellar.integrations.qq.channel import AmiyaBotReplyChannel
from stellar.integrations.qq.groupinfo import AccountGroupDirectory
from stellar.integrations.responses import ResponsesClient
from stellar.integrations.sticker_render import PillowStickerRenderer
from stellar.integrations.tts import AmiyaTTS, DeepSeekTTS, ModelVerseTTS, tts_configured
from stellar.integrations.video import VideoToolSession
from stellar.integrations.websearch import WebToolSession
from stellar.plugins.runtime import PluginRuntime
from stellar.stickers import StickerService
from stellar.webui import PageSource, start_console

# 四种协议客户端：OpenAI Chat / Anthropic Messages / OpenAI Responses / Gemini 原生
ModelClient = OpenAICompatibleClient | AnthropicClient | ResponsesClient | GeminiClient


@dataclass
class AppContext:
    """一次运行所需的全部组件（便于测试单独构造与关闭）。"""

    settings: Settings
    provider: CompositeToolProvider
    # 启动期 MCP 探测结果：控制台展示「哪台服务端挂了、有几件工具」时要读
    probe: ProbeReport
    llm: ModelClient
    # 每个模型配置一个客户端（含默认）；退出时统一释放，避免连接池泄漏
    llms: list[ModelClient]
    prompt: PromptBuilder
    agent: Agent
    agents: AgentPool
    memory: SessionMemory
    gate: SessionGate
    channel: AmiyaBotReplyChannel
    pipeline: Pipeline
    ambient_buffer: AmbientBuffer
    participation: ParticipationGate
    control: GroupControl
    # 分群接话覆盖：控制台读写同一个实例，写盘即生效
    group_config: GroupConfigStore
    # 分群屏蔽名单：网关、主链路与控制台共用同一个实例
    blocklist: Blocklist
    watcher: AmbientWatcher
    style: StyleLearner
    groupkb: GroupKnowledge
    gateway: QQBotGateway
    images: HttpImageFetcher
    prefetcher: HttpImagePrefetcher
    # 多账号：每个账号一个网关与独立回复通道（gateway 保留为第一个账号兼容旧调用）
    gateways: list[QQBotGateway] = field(default_factory=list)
    channels: dict[str, AmiyaBotReplyChannel] = field(default_factory=dict)
    account_map: AccountGroupMap | None = None
    # 热重载换下来的旧客户端：可能还有在飞请求，延迟到退出时统一释放
    retired: list[ModelClient] = field(default_factory=list)
    stickers: StickerService | None = None
    sticker_llm: ModelClient | None = None
    video_llm: ModelClient | None = None
    billing: BillingStore | None = None
    plugins: PluginRuntime | None = None
    plugin_resources: MCPResourceClient | None = None

    async def aclose(self) -> None:
        """按「先停外部接入，再关内部资源」的顺序优雅释放。"""
        await self.watcher.aclose()
        # 风格档案退出时补写一次曝光量（否则重启后档位会看起来「退回观察期」）
        await self.style.aclose()
        # 群记忆也要收尾：在飞的归纳取消，档案补写一次（只写归纳结果）
        await self.groupkb.aclose()
        for gateway in self.gateways or [self.gateway]:
            await gateway.close()
        if self.plugins is not None:
            await self.plugins.aclose()
        if self.plugin_resources is not None:
            await self.plugin_resources.aclose()
        if self.stickers is not None:
            await self.stickers.aclose()
        await self.provider.aclose()
        for client in [*self.llms, *self.retired]:
            await client.aclose()
        await self.images.aclose()
        await self.prefetcher.aclose()
        if self.billing is not None:
            self.billing.close()

    async def serve(self) -> None:
        """启动机器人长驻（多账号并行启动），退出时保证资源释放。"""
        gateways = self.gateways or [self.gateway]
        try:
            if len(gateways) == 1:
                await gateways[0].run()
            else:
                await asyncio.gather(*(gateway.run() for gateway in gateways))
        finally:
            await self.aclose()


def _pick_instructions(report: ProbeReport) -> str | None:
    """从探测结果里取第一条非空 instructions（多服务端时按配置顺序取第一个可用的）。"""
    for result in report.servers.values():
        if result.ok and result.instructions:
            return result.instructions
        if result.ok:
            return None
    return None


def _build_llm(cfg: LLMConfig, billing: BillingStore | None = None) -> ModelClient:
    """按一套模型参数建客户端（``base_url`` 留空时跟随协议默认端点）。"""
    base_url = cfg.base_url or provider_profile(cfg.provider).base_url or ""
    if cfg.provider == "gemini":
        return GeminiClient(
            api_key=cfg.api_key,
            model=cfg.model,
            base_url=base_url,
            cfg=cfg,
            vision_model=cfg.vision_model,
            proxy=cfg.effective_proxy,
            # 缓存记账要跨重启复用，关掉时传 None（不碰磁盘）
            cache_store=DEFAULT_CACHE_PATH if cfg.cache else None,
            billing=billing,
        )
    if cfg.provider == "anthropic":
        return AnthropicClient(
            api_key=cfg.api_key,
            model=cfg.model,
            base_url=base_url,
            cfg=cfg,
            vision_model=cfg.vision_model,
            proxy=cfg.effective_proxy,
            billing=billing,
        )
    if cfg.provider == "responses":
        return ResponsesClient(
            api_key=cfg.api_key,
            model=cfg.model,
            base_url=base_url,
            cfg=cfg,
            vision_model=cfg.vision_model,
            proxy=cfg.effective_proxy,
            billing=billing,
        )
    return OpenAICompatibleClient(
        api_key=cfg.api_key,
        model=cfg.model,
        base_url=base_url or None,
        cfg=cfg,
        vision_model=cfg.vision_model,
        proxy=cfg.effective_proxy,
        billing=billing,
    )


def _build_sticker_llm(settings: Settings, billing: BillingStore | None = None) -> ModelClient | None:
    cfg = settings.behavior.stickers
    if not cfg.enabled or not cfg.learn_enabled:
        return None
    # 打标是全局唯一的业务配置：固定读 stickers.learn_profile，不跟组合或群走。
    profile_id = (cfg.learn_profile or "").strip()
    if profile_id and settings.profile_of(profile_id) is None:
        get_logger(stage="sticker").warning("sticker learn profile missing, learning paused")
        return None
    base = settings.resolve_llm(profile_id)
    draft = base.model_copy(update={
        "temperature": 0.0,
        "max_tokens": 300,
        "thinking": "disabled",
        "reasoning_effort": None,
        "max_retries": 0,
        "timeout_s": cfg.learn_timeout_s,
    })
    return _build_llm(draft, billing=billing) if billing is not None else _build_llm(draft)


def _build_video_llm(settings: Settings, billing: BillingStore | None = None) -> ModelClient | None:
    """视频理解模型客户端：配了 ``video.profile`` 时建独立客户端，留空则返回 ``None``（沿用会话模型）。"""
    profile_id = (settings.behavior.video.profile or "").strip()
    if not profile_id:
        return None
    if settings.profile_of(profile_id) is None:
        get_logger(stage="video").warning(f"video profile missing id={profile_id}, falling back to session model")
        return None
    cfg = settings.resolve_llm(profile_id)
    return _build_llm(cfg, billing=billing) if billing is not None else _build_llm(cfg)


def _build_tts(
    cfg: TTSConfig,
    billing: BillingStore | None = None,
    *,
    allow_disabled: bool = False,
) -> AmiyaTTS | ModelVerseTTS | DeepSeekTTS | None:
    """建合成客户端；全局凭据/端点不齐全时返回 ``None``（装配与热重载共用）。"""
    if not cfg.enabled and not (allow_disabled and tts_configured(cfg)):
        return None
    if cfg.provider == "amiya":
        return AmiyaTTS(
            base_url=cfg.effective_base_url,
            ref_audio_path=cfg.ref_audio_path,
            prompt_text=cfg.prompt_text,
            max_chars=cfg.max_chars,
            timeout_s=cfg.timeout_s,
            billing=billing,
            price=cfg.billing_per_10k_chars,
        )
    if cfg.provider == "modelverse":
        return ModelVerseTTS(
            cfg.api_key or "",
            base_url=cfg.effective_base_url,
            voice_id=cfg.voice_id,
            voice_source=cfg.voice_source,
            language=cfg.language,
            speed=cfg.speed,
            max_chars=cfg.max_chars,
            timeout_s=cfg.timeout_s,
            billing=billing,
            price=cfg.billing_per_10k_chars,
        )
    return DeepSeekTTS(
        cfg.api_key or "",
        base_url=cfg.effective_base_url,
        voice_id=cfg.voice_id,
        max_chars=cfg.max_chars,
        timeout_s=cfg.timeout_s,
        billing=billing,
        price=cfg.billing_per_10k_chars,
    )


def _server_timeouts(settings: Settings, *, web: bool, video: bool = False) -> dict[str, float]:
    """工具调用超时表：MCP 各服务端 + 内置 web / video 工具。"""
    timeouts = dict(settings.server_timeouts())
    if web:
        # 注册表超时 = Agent 外层 wait_for 的上限；比客户端自己的 deadline 多留 2s，
        # 让「客户端按预算收尾」先发生，而不是被 Agent 硬切后再报一个泛泛的超时。
        timeouts[WEB_TOOL_SERVER] = settings.behavior.web.timeout_s + 2.0
    if video:
        timeouts[VIDEO_TOOL_SERVER] = settings.behavior.video.timeout_s + 2.0
    return timeouts


async def assemble(
    settings: Settings,
    journal: ReplyJournal | None = None,
    billing: BillingStore | None = None,
    chatlog: ChatLog | None = None,
) -> AppContext:
    """按依赖方向装配全部组件（probe 先于装配执行）。"""
    behavior = settings.behavior
    mcp_provider = StreamableHTTPToolProvider(
        servers=settings.enabled_servers(),
        auth_token=behavior.mcp.auth_token,
    )

    report = await mcp_provider.probe()
    log = get_logger(stage="mcp")
    if not report.ok:
        log.error("mcp probe failed for all servers, running in kb_unavailable mode")
    for server in mcp_provider.servers:
        result = report.servers.get(server.name)
        if result is not None and result.ok:
            log.info(
                f"probe summary server={server.name} proxy={proxy_label(server)} "
                f"tools={result.tool_count} instructions={'yes' if result.instructions else 'no'}"
            )

    # 分群配置：``config.yaml`` 的各段是全局默认，data/group-config 只放显式覆盖。
    # 提前创建以便工具会话与后台组件共享按群覆盖解析。
    group_config = GroupConfigStore(group_config_root(behavior.ambient.dir), behavior)
    if group_config.groups():
        log.info(f"group config overrides={len(group_config.groups())} dir={group_config.root}")

    # 联网搜索/抓取：DeepSeek 的 /v1/tools/{search,fetch} 作为内置工具会话挂在 MCP 之后。
    # 全局有 api_key 时即常驻会话，是否对某一群暴露由该群的 web.enabled 决定（支持全局关、单群开）。
    web_session: WebToolSession | None = None
    if (behavior.web.api_key or "").strip():
        web_session = WebToolSession(
            behavior.web,
            behavior.web.api_key or "",
            billing=billing,
            cfg_of=group_config.web_for,
        )
        if not web_session.configured:
            web_session = None
    if behavior.web.enabled:
        if web_session is None:
            log.warning("web enabled but no api key, web tools disabled")
        else:
            log.info(
                f"web tools on base={behavior.web.base_url} count={behavior.web.count} "
                f"need_content={'on' if behavior.web.need_content else 'off'} "
                f"fetch={'on' if behavior.web.allow_fetch else 'off'} "
                # 0 要打成 unlimited：日志里写 "0/h" 会让人以为被限死了
                f"quota={behavior.web.quota_per_hour}/h"
                f"{'' if behavior.web.quota_per_hour else ' (unlimited)'} "
                f"timeout={behavior.web.timeout_s:g}s "
                # 这两个是「不重复搜」的两道闸，必须能从启动行一眼看到
                f"cache={behavior.web.cache_ttl_s:g}s "
                f"cap={behavior.web.max_searches_per_turn}/{behavior.web.max_fetches_per_turn}"
            )
    elif web_session is not None:
        log.info("web tools global off (ready for per-group override)")
    else:
        log.info("web tools off (web.enabled=false)")

    extras: list[Any] = [web_session] if web_session else []
    if billing is not None:
        extras.append(BillingToolSession(billing, lambda: behavior.system.allow_expense_query))
    extras.append(GroupTuningToolSession(group_config))

    # 对话模型来自「生效组合」的 chat；默认模型（llm 段）不跟着变，它是所有链的最后一档。
    default_llm_cfg = settings.default_llm()
    llm = _build_llm(default_llm_cfg, billing=billing)
    pool_holder: list[AgentPool | None] = [None]
    video_llm = _build_video_llm(settings, billing=billing) if billing is not None else _build_video_llm(settings)
    video_llm_holder: list[ModelClient | None] = [video_llm]

    def _resolve_video_llm():
        dedicated = video_llm_holder[0]
        if dedicated is not None:
            return dedicated
        pool = pool_holder[0]
        if pool is None:
            return llm
        ctx: ToolCallContext = tool_context_now()
        return pool.resolve(ctx.channel, ctx.channel_id).agent.llm

    video_session = VideoToolSession(
        behavior.video,
        _resolve_video_llm,
        cfg_of=group_config.video_for,
    )
    extras.append(video_session)
    if behavior.video.enabled:
        profile_label = settings.profile_name(behavior.video.profile) if behavior.video.profile else "session"
        log.info(
            f"video tools on profile={profile_label} max_duration={behavior.video.max_duration_s}s "
            f"inline_max={behavior.video.inline_max_bytes}B audio_max={behavior.video.audio_max_bytes}B "
            f"timeout={behavior.video.timeout_s:g}s"
        )
    else:
        log.info("video tools global off (ready for per-group override)")
    provider = CompositeToolProvider(mcp_provider, extras)
    chat_profile = settings.profile_for_role(ROLE_CHAT)
    chat_cfg = settings.resolve_llm(chat_profile)
    # 只打开关不打地址：代理 URL 里常带 user:password
    log.info(
        f"llm chat={settings.profile_name(chat_profile)} preset={settings.active_preset_name()} "
        f"provider={chat_cfg.provider} model={chat_cfg.model} "
        f"proxy={'on' if chat_cfg.effective_proxy else 'off'} default={default_llm_cfg.model}"
    )
    if behavior.images.enabled and chat_cfg.vision_model:
        log.info(f"vision model override model={chat_cfg.vision_model}")
    elif behavior.images.enabled:
        # 主模型原生支持图像，不另配视觉模型
        log.info("images enabled, main model handles vision")
    # 语音合成：全局服务参数齐全时即建客户端，支持全局默认关、特定群单独开启。
    tts_cfg = behavior.tts
    tts = (
        _build_tts(tts_cfg, billing=billing, allow_disabled=True)
        if billing is not None
        else _build_tts(tts_cfg, allow_disabled=True)
    )
    if tts_cfg.enabled and tts:
        if tts_cfg.provider == "amiya":
            voice = f"ref={tts_cfg.ref_audio_path}"
        elif tts_cfg.provider == "modelverse":
            voice = f"voice_id={tts_cfg.voice_id} source={tts_cfg.voice_source} lang={tts_cfg.language}"
        else:
            voice = f"voice_id={tts_cfg.voice_id}"
        log.info(
            f"tts on provider={tts_cfg.provider} {voice} "
            f"max_chars={tts_cfg.max_chars} host={tts_cfg.effective_base_url} "
            f"timeout={tts_cfg.timeout_s:g}s"
        )
    elif tts is not None:
        log.info(f"tts global off (ready for per-group override provider={tts_cfg.provider})")
    else:
        log.info("tts off (tts.enabled=false)")

    prompt = PromptBuilder(behavior, _pick_instructions(report), voice_ok=bool(tts_cfg.enabled and tts is not None))
    images = HttpImageFetcher(behavior.images)
    prefetcher = HttpImagePrefetcher(behavior.media)
    server_timeouts = _server_timeouts(settings, web=web_session is not None, video=True)
    agent = Agent(
        llm=llm,
        provider=provider,
        prompt=prompt,
        cfg=behavior.agent,
        llm_cfg=default_llm_cfg,
        server_timeouts=server_timeouts,
        prefetcher=prefetcher,
    )

    # 模型预设：为「被生效组合或群绑定组合引用到」的那几套建客户端——没被引用的
    # 只存在于配置里，不占连接池。默认组已经由上面的 ``llm``/``agent`` 承担。
    bindings = {
        item.group: tuple(settings.profiles.chat_chain_for_group(item.group))
        for item in settings.profiles.bindings
        if item.group
    }
    role_profiles = {role: settings.profile_for_role(role) for role in LLM_ROLES}
    wanted = set(settings.profiles.presets_in_use())
    profile_agents: dict[str, Agent] = {}
    llm_clients: list[ModelClient] = [llm]
    if video_llm is not None:
        llm_clients.append(video_llm)
    profile_names: dict[str, str] = {"": settings.profile_name("")}
    for item in settings.profiles.items:
        if item.id not in wanted:
            continue
        cfg = settings.resolve_llm(item.id)
        client = _build_llm(cfg, billing=billing) if billing is not None else _build_llm(cfg)
        llm_clients.append(client)
        profile_agents[item.id] = Agent(
            llm=client,
            provider=provider,
            prompt=prompt,
            cfg=behavior.agent,
            llm_cfg=cfg,
            server_timeouts=server_timeouts,
            prefetcher=prefetcher,
        )
        profile_names[item.id] = item.name or item.id
        log.info(
            f"llm profile={item.id} name={profile_names[item.id]} provider={cfg.provider} "
            f"model={cfg.model} base={client.base_url_label} key={'own' if item.llm.api_key else 'inherit'}"
        )
    stickers = None
    sticker_llm = _build_sticker_llm(settings, billing=billing) if billing is not None else _build_sticker_llm(settings)
    if sticker_llm is not None:
        llm_clients.append(sticker_llm)
    if behavior.stickers.enabled:
        stickers = StickerService.build(
            behavior.stickers.model_copy(deep=True),
            llm=sticker_llm,
            renderer=PillowStickerRenderer(),
            fetch=images.fetch_bytes,
            cfg_of=group_config.stickers_for,
        )
        await stickers.start()
    log.info(
        f"stickers {'on' if stickers else 'off'} "
        f"collect={behavior.stickers.collect_enabled} learn={behavior.stickers.learn_enabled} "
        f"send={behavior.stickers.send_enabled} dir={behavior.stickers.dir}"
    )
    agent_pool = AgentPool(
        default=agent,
        agents=profile_agents,
        bindings=bindings,
        names=profile_names,
        roles=role_profiles,
        # 未绑定群用生效组合的对话模型；链尾仍是上面的顶层 llm
        active=settings.profile_for_role(ROLE_CHAT),
    )
    pool_holder[0] = agent_pool
    if any(role_profiles.values()):
        log.info(
            "role models="
            + ", ".join(
                f"{role}->{profile_names.get(profile, profile)}"
                for role, profile in role_profiles.items()
                if profile
            )
        )
    if bindings:
        log.info(
            "group ai bindings="
            + ", ".join(
                f"{group}->{'/'.join(profile_names.get(profile, profile) for profile in chain)}"
                for group, chain in bindings.items()
            )
        )
    # 群风格适应（只学「怎么说」与每群接话分值）。采样与旁听共用接收通路：
    # ambient.enabled=false 时只有被点名的消息能进样本。
    style = StyleLearner(behavior.style, llm=llm, cfg_of=group_config.style_for)
    log.info(
        f"style adapt={'on' if behavior.style.enabled else 'off'} "
        f"observe={behavior.style.min_messages} full={behavior.style.full_after_messages} "
        f"every={behavior.style.distill_every} interval={behavior.style.min_interval_s:g}s "
        f"block_max={behavior.style.block_max_chars} dir={behavior.style.dir or '-'}"
    )
    # 群记忆（记「说过什么」）。与风格共用接收通路。
    groupkb = GroupKnowledge(behavior.groupkb, llm=llm, cfg_of=group_config.groupkb_for)
    log.info(
        f"groupkb {'on' if behavior.groupkb.enabled else 'off'} "
        f"observe={behavior.groupkb.min_messages} every={behavior.groupkb.distill_every} "
        f"idle={behavior.groupkb.idle_gap_s:g}s interval={behavior.groupkb.min_interval_s:g}s "
        f"inject=recent{behavior.groupkb.inject_recent}+top{behavior.groupkb.inject_top_k}"
        f"/{behavior.groupkb.block_max_chars}chars dir={behavior.groupkb.dir or '-'}"
    )
    memory = SessionMemory(
        behavior.memory,
        store=SessionStore(behavior.memory.dir) if behavior.memory.persist else None,
        cfg_of=group_config.memory_for,
    )
    log.info(
        f"session persist={'on' if behavior.memory.persist else 'off'} "
        f"dir={behavior.memory.dir if behavior.memory.persist else '-'} "
        f"turns={behavior.memory.max_turns} ttl={behavior.memory.idle_ttl_s:g}s"
    )
    gate = SessionGate()
    # 全局闸门：框架对每条消息 create_task，自身没有任何限流，这里兜住上游配额。
    limiter = ConcurrencyLimiter(
        max_concurrent=behavior.concurrency.max_concurrent,
        wait_s=behavior.concurrency.global_wait_s,
    )
    log.info(
        f"concurrency max={limiter.limit} global_wait={behavior.concurrency.global_wait_s:g}s "
        f"session_wait={behavior.concurrency.queue_wait_s:g}s"
    )
    # 按钮票据：Pipeline 签发（回复里带了按钮），网关校验（按钮被点）。
    # 必须是同一个实例——两份表各记各的，过期判定就形同虚设。
    tickets = ButtonTicketStore(behavior.reply, cfg_of=group_config.reply_for)

    def _bot_name(group_id: str) -> str:
        """该群生效的机器人显示名：聊天记录里显示成发言人的名字。"""
        return (group_config.ambient_for(group_id).names or behavior.ambient.names or [""])[0]

    accounts = settings.secrets.accounts
    if not accounts:
        # 配置校验保证至少有一个账号；这里兜底只是让直接构造 Settings 的测试能跑
        accounts = [
            BotAccount(
                id=settings.secrets.qq_appid or "default",
                name=settings.secrets.qq_appid or "default",
                qq_appid=settings.secrets.qq_appid,
                qq_client_secret=settings.secrets.qq_client_secret,
                qq_token=settings.secrets.qq_token,
            )
        ]
    raw_channels: dict[str, AmiyaBotReplyChannel] = {}
    recorded_channels: dict[str, ChatLogChannel] = {}
    for account in accounts:
        raw_channel = AmiyaBotReplyChannel(behavior.reply, account.qq_appid)
        raw_channels[account.id] = raw_channel
        # 所有出站消息都走通道（文本分片 / 图片 / 语音 / 表情四条出口），
        # 外面套一层记录，聊天窗口才不用在每个发送分支各补一行。
        recorded_channels[account.id] = ChatLogChannel(
            raw_channel,
            chatlog,
            name_of=_bot_name,
            account_id=account.id,
            account_name=account.name,
        )
    primary_account_id = accounts[0].id
    # AppContext.channel 保留为默认账号的原始通道（兼容旧调用：群目录等）
    channel = raw_channels[primary_account_id]
    pipeline_channel = (
        recorded_channels[primary_account_id]
        if len(recorded_channels) == 1
        else AccountReplyChannel(recorded_channels, primary_account_id)  # type: ignore[arg-type]
    )
    # 旁听链路：buffer 存「刚才大家在聊什么」，gate 判「这轮该不该开口」，
    # watcher 用 debounce 把判定压到每个话轮一次；observe_only 时只记 would_join。
    # buffer 必须先建：主链路（@ / 叫名字）的回复也要写进去，
    # 旁听侧才知道「机器人刚说过话」，用户下一句「打过了」才判得出是在回它。
    ambient_buffer = AmbientBuffer(
        behavior.ambient,
        store=AmbientStore(behavior.ambient.dir) if behavior.ambient.persist else None,
    )
    blocklist = Blocklist(block_root(behavior.ambient.dir))
    if blocklist.groups():
        log.info(
            "blocked groups="
            + ", ".join(f"{group[:8]}…/{len(blocklist.users(group))}" for group in blocklist.groups())
        )
    participation = ParticipationGate(
        behavior.ambient,
        cfg_of=group_config.ambient_for,
        join_scores_of=style.join_scores_for,
    )
    # 群级控制（静默期）必须与旁听链路共用同一个实例：@ 与旁听各自记一份，
    # 「闭嘴」就只关掉一半。
    control = GroupControl()
    # 灰区判官：``judge_enabled`` 可以按群覆盖，所以实例要常备——按全局开关决定建不建，
    # 会让「全局关、某个群单独开」静默失效。不用它的时候成本只是一个引用。
    judge = LLMJudge(llm, behavior.ambient, names=behavior.ambient.names, cfg_of=group_config.ambient_for)
    plugins: PluginRuntime | None = None
    resources: MCPResourceClient | None = None
    if settings.plugins.enabled:
        resources = MCPResourceClient(settings.enabled_servers(), behavior.mcp.auth_token)

        def can_reply(ctx: RequestContext) -> bool:
            # 超时回调可能发生在用户已被屏蔽或群已要求静默之后。
            return ctx.channel != "group" or not (
                control.silenced(ctx.channel_id) or blocklist.level(ctx.channel_id, ctx.user_id)
            )

        plugins = PluginRuntime(
            settings.plugins, pipeline_channel, services={"mcp": resources}, journal=journal, can_reply=can_reply,
        )
    pipeline = Pipeline(
        agent=agent,
        memory=memory,
        gate=gate,
        channel=pipeline_channel,  # type: ignore[arg-type]
        reply_cfg=behavior.reply,
        bot_cfg=behavior.bot,
        queue_wait_s=behavior.concurrency.queue_wait_s,
        image_fetcher=images,
        image_cfg=behavior.images,
        ambient_cfg=behavior.ambient,
        ambient_cfg_of=group_config.ambient_for,
        group_cfg_of=group_config.resolve,
        blocklist=blocklist,
        tickets=tickets,
        limiter=limiter,
        ambient_buffer=ambient_buffer,
        style=style,
        groupkb=groupkb,
        control=control,
        tts=tts,
        voice_prob=tts_cfg.proactive_voice_prob,
        journal=journal,
        agents=agent_pool,
        stickers=stickers,
        group_busy=plugins.dispatcher.is_exclusive if plugins is not None else None,
    )
    watcher = AmbientWatcher(
        buffer=ambient_buffer,
        gate=participation,
        cfg=behavior.ambient,
        cfg_of=group_config.ambient_for,
        seen_of=lambda gid: max(ambient_buffer.observed_count(gid), style.messages_seen(gid)),
        style_min_of=lambda gid: group_config.style_for(gid).min_messages,
        on_join=pipeline.handle_ambient,
        group_busy=pipeline.group_busy,
        # 没开口的判定也要落记录：否则「为什么没接话」只能翻日志
        on_decision=pipeline.note_ambient_skip,
        judge=judge,
        control=control,
    )
    if behavior.ambient.enabled:
        log.info(
            f"ambient mode={'observe_only' if behavior.ambient.observe_only else 'live'} "
            f"window={behavior.ambient.window_size} gap={behavior.ambient.quiet_gap_s}s "
            # 0 要打成 unlimited：否则日志里 "quota=0/h" 看着像被限死了，排查时会误判
            f"cooldown={behavior.ambient.cooldown_s}s "
            f"quota={behavior.ambient.quota_per_hour or 'unlimited'}"
            f"{'/h' if behavior.ambient.quota_per_hour else ''} "
            f"quota_day={behavior.ambient.quota_per_day or 'unlimited'} "
            f"quiet={behavior.ambient.quiet_hours or '-'} "
            # 被 @ 时补的群聊上下文
            f"context={behavior.ambient.context_window_s:g}s/{behavior.ambient.context_chars}c "
            f"silence={behavior.ambient.silence_s:g}s "
            f"judge={'on' if behavior.ambient.judge_enabled else 'off'} "
            f"multi_party={'on' if behavior.ambient.suppress_multi_party else 'off'} "
            f"join_conf={behavior.ambient.join_confidence:g} "
            f"addressed_conf={behavior.ambient.addressed_confidence:g} "
            f"share={behavior.ambient.max_speak_ratio:.0%} "
            f"chain={behavior.ambient.max_reply_chain} "
            f"reply_gap={behavior.ambient.reply_min_gap_s:g}s "
            f"names={list(behavior.ambient.names)} "
            # 旁听是否落盘（落盘写的是原始群消息）
            f"persist={'on' if behavior.ambient.persist else 'off'}"
            f"{'/' + behavior.ambient.dir if behavior.ambient.persist else ''}"
        )
    else:
        log.info("ambient disabled, only at-mention messages are handled")
    account_map = AccountGroupMap(group_config_root(behavior.ambient.dir).parent / "group-accounts.json")
    gateways: list[QQBotGateway] = []
    for account in accounts:
        gateways.append(
            QQBotGateway.build(
                settings,
                pipeline,
                watcher,
                tickets=tickets,
                style=style,
                groupkb=groupkb,
                stickers=stickers,
                ambient_cfg_of=group_config.ambient_for,
                blocklist=blocklist,
                group_cfg_of=group_config.resolve,
                chatlog=chatlog,
                account=account,
                channel=raw_channels[account.id],
                group_map=account_map,
                plugins=plugins.dispatcher if plugins is not None else None,
            )
        )
    gateway = gateways[0]
    if plugins is not None:
        await plugins.start()

    return AppContext(
        settings=settings,
        provider=provider,
        probe=report,
        llm=llm,
        llms=llm_clients,
        prompt=prompt,
        agent=agent,
        agents=agent_pool,
        memory=memory,
        gate=gate,
        channel=channel,
        pipeline=pipeline,
        ambient_buffer=ambient_buffer,
        participation=participation,
        control=control,
        group_config=group_config,
        blocklist=blocklist,
        watcher=watcher,
        style=style,
        groupkb=groupkb,
        gateway=gateway,
        gateways=gateways,
        channels=raw_channels,
        account_map=account_map,
        images=images,
        prefetcher=prefetcher,
        stickers=stickers,
        sticker_llm=sticker_llm,
        video_llm=video_llm,
        billing=billing,
        plugins=plugins,
        plugin_resources=resources,
    )


# 热重载换下来的旧客户端最多留几个：留一两个让在飞请求跑完，再多就是泄漏
_MAX_RETIRED = 3


@dataclass
class ReloadResult:
    """一次保存后的热重载结果（控制台原样回给前端）。"""

    ok: bool = True
    hot: list[str] = field(default_factory=list)
    restart: list[dict[str, Any]] = field(default_factory=list)
    rebuilt: list[str] = field(default_factory=list)
    message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": True,
            "ok": self.ok,
            "hot": self.hot,
            "restart": self.restart,
            "rebuilt": self.rebuilt,
            "message": self.message,
        }


async def hot_reload(context: AppContext, fresh: Settings) -> ReloadResult:
    """把刚保存的配置落到运行中的组件上。

    字段级热更直接原地写进 ``context.settings``——各组件持有它的子对象引用，
    写完即生效，不用重建对象图。只有把配置值捕获成实例的那几个（模型客户端、
    TTS、搜索会话、并发闸）在这里重建。
    """
    plan = apply_hot(context.settings, fresh)
    behavior = context.settings.behavior
    rebuilt: list[str] = []

    if "limiter" in plan.rebuild:
        context.pipeline.limiter.reconfigure(
            behavior.concurrency.max_concurrent,
            behavior.concurrency.global_wait_s,
        )
        rebuilt.append("limiter")
    if "llm" in plan.rebuild or "profiles" in plan.rebuild:
        await _rebuild_models(context, force_default="llm" in plan.rebuild)
        rebuilt.append("llm")
    if getattr(context, "stickers", None) is not None:
        if any(path.startswith("stickers.") for path in plan.hot):
            await asyncio.to_thread(context.stickers.set_config, behavior.stickers.model_copy(deep=True))
        if ({"llm", "profiles", "stickers"}.intersection(plan.rebuild)
                or "stickers.learn_enabled" in plan.hot):
            await _rebuild_stickers(context)
            rebuilt.append("stickers")
    if "tts" in plan.rebuild:
        await _rebuild_tts(context)
        rebuilt.append("tts")
    if "web" in plan.rebuild:
        await _rebuild_web(context)
        rebuilt.append("web")
    if {"llm", "profiles", "video"}.intersection(plan.rebuild):
        await _rebuild_video(context)
        rebuilt.append("video")
    if "logging.level" in plan.hot:
        setup_logging(behavior.logging.level, log_file=behavior.logging.file or None)

    # 装配时按值拷贝的两项，改了配置要同步过去
    context.pipeline.queue_wait_s = behavior.concurrency.queue_wait_s
    # 学习类后台归纳也用默认模型：换了客户端要跟着换，否则还在用旧 key
    if "llm" in rebuilt:
        context.style.set_llm(context.llm)
        context.groupkb.set_llm(context.llm)
    # 判官实例是装配时建的：主模型变了要重装；开关改为按群判定，实例常备不回收
    store = getattr(context, "group_config", None)
    if "llm" in rebuilt or "ambient.judge_enabled" in plan.hot:
        context.watcher.set_judge(
            LLMJudge(
                context.llm,
                behavior.ambient,
                names=behavior.ambient.names,
                cfg_of=store.ambient_for if store is not None else None,
            )
        )
    if store is not None and (plan.hot or plan.rebuild):
        revalidated = store.revalidate()
        if revalidated:
            get_logger(stage="config").info(f"group config revalidated adjusted={len(revalidated)}")

    get_logger(stage="config").info(
        f"config reloaded hot={len(plan.hot)} restart={len(plan.restart)} "
        f"rebuilt={','.join(rebuilt) or '-'}"
    )
    return ReloadResult(ok=True, hot=list(plan.hot), restart=plan.restart_items(), rebuilt=rebuilt)


def _new_client(context: AppContext, cfg: LLMConfig) -> ModelClient:
    billing = getattr(context, "billing", None)
    client = _build_llm(cfg, billing=billing) if billing is not None else _build_llm(cfg)
    context.llms.append(client)
    return client


def _swap_client(context: AppContext, agent: Agent, cfg: LLMConfig) -> None:
    """换掉某个 Agent 的模型客户端；旧的留到退出时释放（可能还有在飞请求）。"""
    context.retired.append(agent.llm)
    agent.llm = _new_client(context, cfg)
    agent.llm_cfg = cfg


async def _drain_retired(context: AppContext) -> None:
    while len(context.retired) > _MAX_RETIRED:
        client = context.retired.pop(0)
        try:
            await client.aclose()
        except Exception as exc:  # 回收失败不该影响热重载
            get_logger(stage="config").warning(
                f"retired client close failed err={type(exc).__name__}: {exc}"
            )


async def _rebuild_models(context: AppContext, *, force_default: bool) -> None:
    """按当前配置重建模型客户端与按群路由；没变化的套保持原客户端，不重开连接。

    ``force_default`` 来自 diff：顶层 ``llm`` 段是引用，热更之后 ``agent.llm_cfg``
    已经等于新值，拿它比较永远为假——只有「这一轮确实改了 llm 段」能作为依据。
    """
    settings = context.settings
    behavior = settings.behavior
    default_cfg = settings.default_llm()
    timeouts = _server_timeouts(
        settings,
        web=any(isinstance(item, WebToolSession) for item in context.provider.extras),
        video=any(isinstance(item, VideoToolSession) for item in context.provider.extras),
    )

    if force_default or context.agent.llm_cfg != default_cfg:
        _swap_client(context, context.agent, default_cfg)
        context.llm = context.agent.llm

    pool = context.agents
    bindings = {
        item.group: tuple(settings.profiles.chat_chain_for_group(item.group))
        for item in settings.profiles.bindings
        if item.group
    }
    role_profiles = {role: settings.profile_for_role(role) for role in LLM_ROLES}
    wanted = set(settings.profiles.presets_in_use())
    names = {"": settings.profile_name("")}

    # 解绑或删掉的套不再占连接：从路由表里摘掉，客户端随进程退出释放
    for profile_id in list(pool.agents):
        if profile_id not in wanted:
            pool.agents.pop(profile_id, None)

    for item in settings.profiles.items:
        if item.id not in wanted:
            continue
        cfg = settings.resolve_llm(item.id)
        agent = pool.agents.get(item.id)
        if agent is None:
            pool.agents[item.id] = Agent(
                llm=_new_client(context, cfg),
                provider=context.provider,
                prompt=context.prompt,
                cfg=behavior.agent,
                llm_cfg=cfg,
                server_timeouts=timeouts,
                prefetcher=context.prefetcher,
            )
        elif agent.llm_cfg != cfg:
            _swap_client(context, agent, cfg)
        names[item.id] = item.name or item.id

    for agent in (context.agent, *pool.agents.values()):
        agent.server_timeouts = dict(timeouts)

    pool.default = context.agent
    pool.bindings = bindings
    pool.names = names
    pool.active = settings.profile_for_role(ROLE_CHAT)
    pool.roles = {role: profile for role, profile in role_profiles.items() if profile}
    await _drain_retired(context)


async def _rebuild_stickers(context: AppContext) -> None:
    billing = getattr(context, "billing", None)
    client = (
        _build_sticker_llm(context.settings, billing=billing)
        if billing is not None else _build_sticker_llm(context.settings)
    )
    previous = context.sticker_llm
    context.sticker_llm = client
    if client is not None:
        context.llms.append(client)
    if context.stickers is not None:
        await asyncio.to_thread(context.stickers.set_llm, client)
    if previous is not None:
        if previous in context.llms:
            context.llms.remove(previous)
        context.retired.append(previous)
    await _drain_retired(context)


async def _rebuild_tts(context: AppContext) -> None:
    """替换合成客户端，并同步提示词里的 ``[[语音]]`` 开关与主动语音概率。"""
    cfg = context.settings.behavior.tts
    billing = getattr(context, "billing", None)
    tts = (
        _build_tts(cfg, billing=billing, allow_disabled=True)
        if billing is not None
        else _build_tts(cfg, allow_disabled=True)
    )
    previous = context.pipeline.tts
    context.pipeline.tts = tts
    context.pipeline.voice_prob = max(0.0, min(1.0, float(cfg.proactive_voice_prob)))
    context.prompt.set_voice_ok(bool(cfg.enabled and tts is not None))
    await _close_if_possible(previous)


async def _rebuild_web(context: AppContext) -> None:
    """替换内置搜索会话；MCP 侧不动，所以不需要重新探测。"""
    cfg = context.settings.behavior.web
    configured = bool((cfg.api_key or "").strip())
    billing = getattr(context, "billing", None)
    store = getattr(context, "group_config", None)
    session = (
        WebToolSession(
            cfg,
            cfg.api_key or "",
            billing=billing,
            cfg_of=store.web_for if store is not None else None,
        )
        if configured
        else None
    )
    kept = [item for item in context.provider.extras if not isinstance(item, WebToolSession)]
    for item in context.provider.replace_extras(([session] if session else []) + kept):
        if item not in kept:
            await _close_if_possible(item)

    timeouts = _server_timeouts(
        context.settings,
        web=session is not None,
        video=any(isinstance(item, VideoToolSession) for item in context.provider.extras),
    )
    for agent in (context.agent, *context.agents.agents.values()):
        agent.server_timeouts = dict(timeouts)


async def _rebuild_video(context: AppContext) -> None:
    """替换视频理解模型与会话；MCP 与联网会话不动。"""
    cfg = context.settings.behavior.video
    store = getattr(context, "group_config", None)
    billing = getattr(context, "billing", None)
    client = (
        _build_video_llm(context.settings, billing=billing)
        if billing is not None
        else _build_video_llm(context.settings)
    )
    previous = getattr(context, "video_llm", None)
    context.video_llm = client
    if client is not None:
        context.llms.append(client)
    if previous is not None:
        if previous in context.llms:
            context.llms.remove(previous)
        context.retired.append(previous)

    def _resolve_video_llm():
        dedicated = getattr(context, "video_llm", None)
        if dedicated is not None:
            return dedicated
        ctx = tool_context_now()
        return context.agents.resolve(ctx.channel, ctx.channel_id).agent.llm

    session = VideoToolSession(
        cfg,
        _resolve_video_llm,
        cfg_of=store.video_for if store is not None else None,
    )
    kept = [item for item in context.provider.extras if not isinstance(item, VideoToolSession)]
    for item in context.provider.replace_extras([*kept, session]):
        if item not in kept:
            await _close_if_possible(item)

    timeouts = _server_timeouts(
        context.settings,
        web=any(isinstance(item, WebToolSession) for item in context.provider.extras),
        video=True,
    )
    for agent in (context.agent, *context.agents.agents.values()):
        agent.server_timeouts = dict(timeouts)
    await _drain_retired(context)


async def _close_if_possible(target: Any) -> None:
    closer = getattr(target, "aclose", None)
    if not callable(closer):
        return
    try:
        await closer()
    except Exception as exc:  # 关旧实例失败不该影响已经生效的配置
        get_logger(stage="config").warning(
            f"old client close failed err={type(exc).__name__}: {exc}"
        )


def make_reloader(
    context: AppContext,
    config_path: str,
    loop: asyncio.AbstractEventLoop,
) -> Callable[[], dict[str, Any]]:
    """给配置控制台的回调：重读文件 → 切回事件循环热更 → 返回结果（永不抛）。

    控制台在 HTTP 线程里保存，组件活在事件循环里；跨线程改运行态必须投递回去，
    否则并发闸重建、客户端替换会撞上正在跑的任务。
    """

    def reload() -> dict[str, Any]:
        async def job() -> dict[str, Any]:
            try:
                fresh = await asyncio.to_thread(load_settings, config_path)
            except ConfigError as exc:
                return {
                    "available": True,
                    "ok": False,
                    "hot": [],
                    "restart": [],
                    "rebuilt": [],
                    "message": f"改动已写入文件，但校验没过（{exc}），补齐后再保存即生效",
                }
            return (await hot_reload(context, fresh)).as_dict()

        try:
            return asyncio.run_coroutine_threadsafe(job(), loop).result(timeout=20)
        except Exception as exc:  # 返回给界面，不让保存接口 500
            get_logger(stage="config").warning(
                f"hot reload failed err={type(exc).__name__}: {exc}"
            )
            return {
                "available": True,
                "ok": False,
                "hot": [],
                "restart": [],
                "rebuilt": [],
                "message": f"改动已写入文件，但没能即时生效（{type(exc).__name__}），重启后生效",
            }

    return reload


async def run(settings: Settings, config_path: str = DEFAULT_CONFIG_PATH) -> None:
    """程序主流程（由 ``__main__`` 在事件循环内调用）。

    配置控制台在 ``assemble`` **之前**启动：MCP 探测可能要等十几秒，
    这期间用户就能把浏览器打开；``assemble`` 失败时也仍然能改配置。
    """
    setup_logging(settings.behavior.logging.level, log_file=settings.behavior.logging.file or None)
    chat_llm = settings.llm_for_role(ROLE_CHAT)
    get_logger(stage="config").info(
        f"config loaded servers={[s.name for s in settings.enabled_servers()]} "
        f"model={chat_llm.model} profile={settings.profile_name(settings.profile_for_role(ROLE_CHAT))} "
        f"preset={settings.active_preset_name()} "
        f"prefix={settings.behavior.bot.prefix!r} "
        f"thinking={chat_llm.thinking or 'default'} "
        f"effort={chat_llm.reasoning_effort or 'default'}"
    )
    journal = _build_journal(settings)
    chatlog = _build_chatlog(settings)
    billing = BillingStore()
    console = start_console(settings, config_path, journal=journal, billing=billing)
    try:
        context = await assemble(settings, journal, billing=billing, chatlog=chatlog)
        if console is not None:
            # 实时读数与两个数据页也只能在装配完成后注入：控制台先于 MCP 探测启动，
            # 那时还没有组件可读。
            console.attach_live(lambda: _live_view(context))
            console.attach_stickers(context.stickers)
            console.attach_sources(
                {
                    "kb": PageSource(
                        snapshot=context.groupkb.snapshot,
                        reset=context.groupkb.reset,
                        detail=context.groupkb.notes_of,
                    ),
                    "style": PageSource(
                        snapshot=context.style.snapshot,
                        reset=context.style.reset,
                        drop_trait=context.style.drop_trait,
                        set_block=context.style.set_block,
                    ),
                }
            )
            # 群名解析：控制台线程 → 机器人事件循环；API 未绑定或没白名单时返回空，
            # 页面用短标识兜底，不影响任何回复链路。
            loop = asyncio.get_running_loop()
            directories = {
                account_id: raw_channel.group_directory(loop)
                for account_id, raw_channel in context.channels.items()
            }
            default_account = context.settings.secrets.accounts[0].id if context.settings.secrets.accounts else ""
            console.attach_group_names(AccountGroupDirectory(directories, default_account))
            console.attach_group_accounts(context.account_map)
            # 分群接话配置：与运行期共用同一个 store，写盘后立即影响判定
            console.attach_group_config(context.group_config)
            console.attach_observe_status(context.watcher.observe_status)
            console.attach_blocklist(context.blocklist)
            # 聊天记录：网关与回复通道写的就是这份内存
            console.attach_chatlog(chatlog)
            # 保存即生效：控制台在 HTTP 线程里写盘，热更必须投递回这个循环
            console.attach_reload(make_reloader(context, config_path, loop))
        await context.serve()
    finally:
        if console is not None:
            console.close()
        journal.close()
        chatlog.close()


def _build_journal(settings: Settings) -> ReplyJournal:
    """按 ``webui.record_*`` 创建回复记录（容量 0 = 关闭；文件留空 = 只存内存）。"""
    cfg = settings.behavior.webui
    journal = ReplyJournal(capacity=cfg.record_capacity, path=cfg.record_file or None)
    get_logger(stage="config").info(
        f"reply records {'on' if journal.enabled else 'off'} capacity={journal.capacity} "
        f"loaded={journal.count()} file={journal.path or '-'}"
    )
    return journal


def _build_chatlog(settings: Settings) -> ChatLog:
    """按 ``webui.chat_*`` 创建聊天记录（容量 0 = 关闭；文件留空 = 只存内存）。"""
    cfg = settings.behavior.webui
    chatlog = ChatLog(
        capacity=cfg.chat_capacity,
        path=cfg.chat_file or None,
        forward_parser=parse_forward,
        forward_cleaner=collapse_forward,
    )
    get_logger(stage="config").info(
        f"chat log {'on' if chatlog.enabled else 'off'} capacity={chatlog.capacity} "
        f"groups={len(chatlog.groups())} file={chatlog.path or '-'}"
    )
    return chatlog


def _live_view(context: AppContext) -> dict[str, Any]:
    """控制台首屏的实时读数：只读内存，不触发任何外部调用。"""
    limiter = context.pipeline.limiter
    report = context.probe
    return {
        "concurrency": {
            "limit": limiter.limit,
            "active": limiter.active,
            "waiting": limiter.waiting,
        },
        "sessions": context.gate.active_keys(),
        "probe": {
            name: {
                "ok": result.ok,
                "tools": result.tool_count,
                "instructions": bool(result.instructions),
                "error": result.error or "",
            }
            for name, result in report.servers.items()
        },
        "kb_ok": report.ok,
    }


__all__ = ["AppContext", "assemble", "run"]
