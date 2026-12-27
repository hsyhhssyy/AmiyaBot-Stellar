"""全部跨模块契约：Protocol 与共享 dataclass。

本模块是「唯一契约来源」，不 import 任何第三方库，也不 import 任何 stellar 内部模块
（只依赖标准库），从而保证：

- 任意模块都可以只依赖契约层而不牵出重依赖；
- 测试可以用假实现替换 ``LLMClient`` / ``ToolProvider`` / ``ToolSession`` / ``ReplyChannel``。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from re import Pattern
from typing import Any, Literal, Protocol, runtime_checkable

Role = Literal["system", "user", "assistant", "tool"]
ChannelKind = Literal["group", "channel", "direct"]

# 消息的来路，决定后续走哪条链路：
# - direct  ：私聊，直接回；
# - mention ：群里 @ 了机器人或被引用，属于「被点名」，走完整 Agent；
# - ambient ：群里没 @，只是旁听到的，先入缓冲、交给参与判定，默认不发言。
Origin = Literal["direct", "mention", "ambient"]

# 群里只 @ 不说话时，用它顶替正文交给 Agent。
# 用户点了你一下却什么都没打，本身就是一句话（「在吗」「接着说」），
# 这个标记让模型知道该结合上文接一句，而不是拿到空字符串后不知所措。
# 提示词里的「只 @ 不说话」规则也引用这个常量，改文案只改这里。
AT_ONLY_TEXT = "（只 @ 了你一下，没说话）"

# 只发了语音、平台又没给转写时用它顶替正文。
# 和 ``AT_ONLY_TEXT`` 同一个道理：丢掉整条消息等于装作没听见，而用户明明说了话；
# 交给模型，它会请对方打字。语音有转写时不用这个标记，转写文本直接当正文。
VOICE_ONLY_TEXT = "（只发了一条语音，没有文字）"

STICKER_ONLY_TEXT = "〔表情〕"

# 只引用了机器人自己的一条消息、没写别的：引用内容在 quoted_* 里，正文用这个顶替。
QUOTED_SELF_TEXT = "（引用了你上一条消息）"

# 以上都是**给模型看的**占位标记，不是用户真的打了这些字。
# 控制台的聊天窗口按 @ / 语音 / 表情 / 引用块各自渲染，原样显示这串括号反而像乱码。
PLACEHOLDER_TEXTS = frozenset({AT_ONLY_TEXT, VOICE_ONLY_TEXT, STICKER_ONLY_TEXT, QUOTED_SELF_TEXT})

# 内置 web 工具（搜索/抓取）在工具注册表里的「服务端」名。
#
# 它们不走 MCP，但工具链把「服务端 + 工具名」当作唯一标识（命名去重、超时表、
# 日志维度），所以给它们一个固定的伪服务端名，和真 MCP 服务并列。
# 判定「知识库是否可用」时必须把它排除——搜索能用不代表干员数据能查到。
WEB_TOOL_SERVER = "web"
VIDEO_TOOL_SERVER = "video"
SYSTEM_TOOL_SERVER = "stellar_system"
GROUP_TUNE_TOOL_SERVER = "stellar_group"
BUILTIN_TOOL_SERVERS: frozenset[str] = frozenset(
    {WEB_TOOL_SERVER, VIDEO_TOOL_SERVER, SYSTEM_TOOL_SERVER, GROUP_TUNE_TOOL_SERVER}
)


@dataclass(frozen=True)
class ToolCallContext:
    """一次工具调用期间的当前会话上下文（禁止由模型参数越权指定群）。"""

    channel: str = "public"
    channel_id: str = ""
    user_id: str = ""
    is_admin: bool = False


_TOOL_CTX: ContextVar[ToolCallContext | None] = ContextVar("tool_call_context", default=None)


def tool_context_now() -> ToolCallContext:
    """读取当前协程的工具调用上下文。"""
    return _TOOL_CTX.get() or ToolCallContext()


@contextmanager
def tool_call_scope(
    channel: str,
    channel_id: str,
    *,
    user_id: str = "",
    is_admin: bool = False,
) -> Iterator[None]:
    """在 Agent 单次运行期间绑定会话上下文。"""
    token = _TOOL_CTX.set(
        ToolCallContext(
            channel=str(channel or "public"),
            channel_id=str(channel_id or ""),
            user_id=str(user_id or ""),
            is_admin=bool(is_admin),
        )
    )
    try:
        yield
    finally:
        _TOOL_CTX.reset(token)


@dataclass(frozen=True)
class TTSParams:
    """单次语音合成的可覆盖参数（留空表示使用客户端默认值）。"""

    voice_id: str | None = None
    voice_source: str | None = None
    language: str | None = None
    speed: float | None = None
    max_chars: int | None = None


@dataclass
class ToolCall:
    """模型请求的一次工具调用。``name`` 为 LLM 侧工具名（可能带服务端前缀）。"""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    # 供应商塞在 tool_call 上的不透明字段，必须原样回传，丢了会被拒。
    # 例：Gemini 3 的 ``extra_content.google.thought_signature``——不回传直接 400。
    extra_content: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatMessage:
    """一条对话消息（同时服务于 OpenAI 请求结构与内部记忆）。

    ``images`` 存放**本轮**用户发来的图片，元素是可直接放进 OpenAI
    ``image_url`` 的 data URL 或公网 URL。图片不进记忆（见 ``memory.append``），
    否则每轮都会把 base64 重新塞进上下文，token 会迅速膨胀。
    """

    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)  # 仅 assistant 使用
    tool_call_id: str | None = None  # 仅 tool 使用
    name: str | None = None  # 仅 tool 使用（回填时的 LLM 工具名）
    images: list[str] = field(default_factory=list)  # 仅 user 使用；data URL 或公网 URL
    # 仅 assistant：思考模式下的 reasoning_content。带 tools 的请求必须把它原样回传，
    # 否则 DeepSeek 会直接返回 400（详见 llm.to_openai_messages）。
    reasoning: str | None = None


@dataclass(frozen=True)
class EffortProfile:
    """一次 LLM 调用使用的思考档位。

    为什么允许按调用覆盖而不只放全局配置：同一台机器人里，不同场景对**延迟和成本**
    的容忍度差一个数量级。主动接话有 25s 预算、说错一句就出戏，适合关掉思考快速决策；
    而被点名的问答要查数据、算材料，值得等它想清楚。全局一个档位必然要在两者之间妥协。

    ``None`` 表示「不传这个字段」，即跟随服务端默认——与 ``LLMConfig`` 里
    「留空 = 不传」的约定一致，不要用空串或字面量 "none" 表达（服务端不认）。
    """

    thinking: str | None = None  # enabled / disabled
    reasoning_effort: str | None = None  # low / high / max


@dataclass
class LLMResponse:
    """一次 LLM 调用的结果。

    ``usage`` 是服务端回报的 token 用量（``prompt_tokens`` / ``completion_tokens`` /
    ``total_tokens``，以及归一后的 ``cache_hit_tokens`` / ``cache_miss_tokens``）。
    它只用于控制台的回复记录与成本核对，缺字段时留空即可——
    不是所有兼容端点都返回它，缺了不能算失败。

    ``model`` / ``endpoint`` / ``attempts`` / ``request`` 描述这次**接口调用本身**，
    同样只服务于回复记录：带图时会切到视觉模型、重试过几次、实际发出去的采样参数
    是什么，光看配置答不了。客户端不填时一律留默认值，不影响调用。
    """

    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    reasoning: str | None = None  # 思考内容（reasoning_content），需要回传时不落日志
    usage: dict[str, int] = field(default_factory=dict)  # 服务端回报的 token 用量
    model: str = ""  # 实际使用的模型（带图时可能是视觉模型）
    endpoint: str = ""  # 端点主机名：完整 URL 可能带查询串里的凭据
    attempts: int = 0  # 实际发出的请求次数，>1 表示重试过
    request: dict[str, Any] = field(default_factory=dict)  # 请求参数摘要（不含消息正文）
    # 原始 HTTP 报文（URL / 状态码 / 头 / 体，凭据已打码）。只有采到才填：
    # 排障时「发给谁、返回了 401 还是 200、体里写了什么」是解析后的字段答不了的。
    wire: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolSpec:
    """交给 LLM 的函数定义（parameters 已是 JSON Schema，且保证 type == "object"）。"""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class MCPToolInfo:
    """MCP 服务端暴露的一个工具（服务端原始名，未加前缀）。"""

    server: str
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolResult:
    """工具调用结果（text 已归一化为纯文本）。

    ``wire`` 是这次调用的原始报文：MCP 走官方 SDK，能拿到的是 JSON-RPC 级信息
    （服务端地址、方法、参数、结果、耗时），不是 HTTP 头——不要为了「看起来完整」
    去编造层里拿不到的东西。
    """

    text: str
    is_error: bool = False
    raw: Any = None
    wire: dict[str, Any] = field(default_factory=dict)


@dataclass
class ServerProbe:
    """单个 MCP 服务端的探测结果。"""

    ok: bool
    instructions: str | None = None
    tool_names: tuple[str, ...] = ()
    tool_count: int = 0
    error: str | None = None


@dataclass
class ProbeReport:
    """启动期探测汇总（``ok`` 为「至少一个服务端可用」）。"""

    ok: bool
    servers: dict[str, ServerProbe] = field(default_factory=dict)


@dataclass(frozen=True)
class FaceEmoji:
    """正文里的 QQ 表情标记（``<faceType=4,...ext="...">``）。"""

    name: str
    face_type: int = 0
    face_id: str = ""


@dataclass(frozen=True)
class StickerFingerprint:
    phash: int  # 256 位
    dhash: int  # 256 位
    color: bytes  # 4×4 RGB，共 48 字节
    aspect: float
    width: int
    height: int
    frames: int


@runtime_checkable
class StickerRenderer(Protocol):
    def fingerprint(self, data: bytes) -> StickerFingerprint | None: ...

    def still_png(self, data: bytes, *, max_side: int = 480) -> bytes | None: ...


@dataclass
class RequestContext:
    """一条待处理消息的纯数据视图（不携带任何框架对象语义，``raw`` 仅透传）。"""

    text: str
    user_id: str
    nickname: str = ""
    channel: ChannelKind = "group"
    channel_id: str = ""
    guild_id: str = ""
    message_id: str = ""
    # 收到这条消息的机器人账号（多账号时区分回复通道、聊天记录归属与记录筛选）
    account_id: str = ""
    account_name: str = ""
    is_admin: bool = False
    has_image: bool = False
    image_urls: list[str] = field(default_factory=list)  # 平台侧原图 URL（尚未下载）
    # 这条消息带语音。``text`` 里已经有了转写文本（或 ``VOICE_ONLY_TEXT``），
    # 这个标记只用于日志与统计——「语音占比」是判断要不要接真正的 ASR 的依据。
    has_voice: bool = False
    session_key: str = ""  # 由 memory.build_session_key() 填充
    # 本次处理对应的回复记录 id（控制台「聊天记录」点机器人消息时按它开详情）。
    # 记录关闭时为空字符串——没有记录可看，聊天窗口里那条气泡也就不该可点。
    reply_record_id: str = ""
    origin: Origin = "mention"  # 来路：direct / mention / ambient
    at_target: list[str] = field(default_factory=list)  # 这条消息 @ 了哪些人（不含机器人）
    reference_message_id: str = ""  # 引用的消息 id（引用机器人时是「被点名」的强信号）
    # 被引用消息的内容。平台上「引用」是把原消息塞进 msg_elements 一起推过来的，
    # 所以这些字段是唯一来源，拿不到就只能看到「看看这个」。
    # 刻意与 ``text`` 分开：引用别人的话 ≠ 用户自己说了这句话，混在一起模型会答错对象。
    quoted_text: str = ""
    quoted_images: list[str] = field(default_factory=list)  # 被引用消息里的图片 URL
    quoted_sender: str = ""  # 被引用消息的发送者昵称（取不到时为空）
    # 引用类型："message"（单条消息）/ "record"（聊天记录，多人对话）。
    # 必须区分：聊天记录里是几个人在说话，当成单人发言会让模型理解错主体。
    quoted_kind: str = ""
    raw: Any = None  # 框架 Message / 交互回调响应器；非框架层只做透传，不解释
    faces: list[FaceEmoji] = field(default_factory=list)

    @property
    def has_quoted(self) -> bool:
        """这条消息是否真的引用到了内容（只有「引用」标记但内容为空时不算）。"""
        return bool(self.quoted_text or self.quoted_images)


@dataclass(frozen=True)
class Button:
    """回复末尾附带的一个可选按钮。

    ``label`` 是按钮上的文字（QQ 限制 10 个字符），``data`` 是点击后回传给机器人的文本。
    点击产生的文本会当作「用户又说了这句话」进入 Agent，所以两者通常相同：
    label 是这句话的按钮化缩写，data 是完整的一句人话。
    """

    label: str
    data: str


PLUGIN_API_VERSION = 1


@dataclass(frozen=True, slots=True)
class PluginMessage:
    """仅含本次发言，不向插件透传平台对象、凭据或被引用的正文。"""

    text: str
    user_id: str
    channel: ChannelKind
    channel_id: str
    account_id: str
    message_id: str
    guild_id: str = ""
    nickname: str = ""
    is_admin: bool = False
    addressed: bool = True
    # 称呼也可能是答案，保留去前缀后、剥称呼前的正文。
    original: str = ""
    at_target: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PluginReply:
    text: str = ""
    images: tuple[str, ...] = ()
    local_image: str | bytes = ""
    voice: str = ""
    at: bool = False


PluginResult = str | PluginReply | None
PluginHandler = Callable[["PluginTurn"], Awaitable[PluginResult]]
PluginTimeout = Callable[[], Awaitable[PluginResult]]
PluginPattern = str | Pattern[str]


class PluginTurn(Protocol):
    message: PluginMessage

    def wait_user(
        self, handler: PluginHandler, *, timeout: float, match: PluginPattern | None = None,
        on_timeout: PluginTimeout | None = None,
    ) -> None:
        """只等本人的下一次匹配。"""
        ...

    def exclusive(
        self, handler: PluginHandler, *, timeout: float, on_timeout: PluginTimeout | None = None,
    ) -> None:
        """接管本群的下一轮，继续接管需在新回合再次声明。"""
        ...


class PluginContext(Protocol):
    name: str
    options: Mapping[str, Any]
    data_dir: Path

    def provide(self, name: str, service: object) -> None: ...
    def require(self, name: str) -> Any: ...
    def command(self, pattern: PluginPattern, handler: PluginHandler) -> None: ...
    def on(self, event: str, listener: Callable[[Any], Awaitable[None]]) -> None: ...
    async def emit(self, event: str, payload: Any = None) -> None: ...
    def effect(self, cleanup: Callable[[], Awaitable[None] | None]) -> None: ...
    def later(self, seconds: float, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]: ...
    def interval(self, seconds: float, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]: ...


@dataclass(frozen=True, slots=True)
class PluginSpec:
    """stellar.plugins 入口导出的声明，apply 成功返回后发布全部注册。"""

    name: str
    apply: Callable[[PluginContext], Awaitable[None]]
    inject: tuple[str, ...] = ()
    priority: int = 0
    version: str = "0"
    api_version: int = PLUGIN_API_VERSION


class PluginDispatcher(Protocol):
    def matches(self, message: PluginMessage) -> bool: ...
    async def dispatch(self, message: PluginMessage, ctx: RequestContext) -> bool: ...
    def is_exclusive(self, ctx: RequestContext) -> bool: ...


class MCPResources(Protocol):
    """按已配置的服务名称访问同源的只读 HTTP 数据和素材。"""

    async def get_json(self, server: str, path: str) -> Any: ...
    async def get_bytes(self, server: str, path: str) -> bytes: ...
    async def get_asset(self, server: str, url: str) -> bytes:
        """只取数据接口返回的素材路径，始终从具名服务加载。"""
        ...


@runtime_checkable
class LLMClient(Protocol):
    """LLM 客户端契约（OpenAI 兼容实现见 ``stellar.integrations.llm``）。"""

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec],
        *,
        timeout_s: float,
        effort: EffortProfile | None = None,
    ) -> LLMResponse:
        """执行一次 Chat Completions 调用。

        ``effort`` 为 ``None`` 时使用客户端的全局配置；给了就覆盖本次调用
        （见 :class:`EffortProfile` 的说明）。
        """
        ...

    async def aclose(self) -> None:
        """释放底层连接。"""
        ...


@runtime_checkable
class ToolSession(Protocol):
    """单个 MCP 服务端上的会话（run-scoped，一次 Agent 运行内有效）。"""

    server: str

    async def list_tools(self) -> list[MCPToolInfo]:
        """拉取当前服务端的最新工具清单。"""
        ...

    async def call(self, name: str, arguments: dict[str, Any], *, timeout_s: float) -> ToolResult:
        """按服务端**原始**工具名调用工具。"""
        ...


@runtime_checkable
class ToolProvider(Protocol):
    """工具提供方契约（MCP 实现见 ``stellar.integrations.mcp``）。"""

    def open_sessions(self) -> AbstractAsyncContextManager[list[ToolSession]]:
        """建立本次运行所需的一组会话；单个服务端失败不影响其它。"""
        ...

    async def probe(self) -> ProbeReport:
        """探测所有已启用服务端，取回 instructions 与工具名后立即断开。"""
        ...

    async def aclose(self) -> None:
        """释放提供方持有的所有资源。"""
        ...


@runtime_checkable
class ReplyChannel(Protocol):
    """回复通道契约（实现见 ``stellar.integrations.qq.channel`` / ``stellar.conversation.reply``）。"""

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
        """发送一条消息：``text`` 可以为空（此时只发 ``images`` / ``voice`` / ``sticker``）。

        ``images`` 是公网可访问的图片 URL；具体怎么变成富媒体（上传、``msg_type=7``）
        由通道实现决定，本项目不碰协议细节。

        ``voice`` 是要发送的语音文件路径（本地 wav），空串表示不发。语音消息不带文字，
        所以调用方通常先发正文、再单独发一条语音。
        ``sticker`` 是本地图片路径或图片字节，空串表示不发。

        ``buttons`` 是按行分好的按钮（内层每个元素是一行）。
        平台侧按钮只能挂在 markdown 消息上，通道实现负责换消息类型；
        不支持按钮的通道（如测试用 ``ListReplyChannel``）忽略即可。

        ``at=True`` 表示这是「对某个人说的话」的**第一条**消息，群聊里通道应该 @ 他；
        同一条回复拆出来的后续分片一律 ``at=False``（每条都 @ 就是刷屏）。

        ``proactive=True`` 表示这一条希望发成「普通消息」而不是「回复某条消息」。
        QQ 里后者由 payload 的 ``msg_id`` 决定：带锚点=被动回复，客户端显示「回复 你」。
        通道可以在群未开通主动发言时忽略该标记（退回被动），**但绝不允许因此丢消息**。
        私聊没有 @ 的概念，通道直接忽略该标记。
        """
        ...


@runtime_checkable
class TTSClient(Protocol):
    """语音合成契约（实现见 ``stellar.integrations.tts``）。"""

    async def synthesize(self, text: str, *, params: TTSParams | None = None) -> bytes | None:
        """把一段文字合成为 wav 字节。

        失败（超时、平台拒绝、网络错误）返回 ``None`` 而不是抛异常：调用方
        据此降级为「只发文字」，不该因为锦上添花的语音拖垮整条回复。
        """
        ...


@runtime_checkable
class InteractionResponder(Protocol):
    """交互回调（按钮点击）的回复器：消息锚在 ``INTERACTION_CREATE`` 的事件 id 上。

    与 ``ReplyChannel`` 的区别：
    - 按钮点击没有新的平台消息，只能发「被动消息」，锚点是事件 id 而不是消息 id；
    - 一条事件最多回 5 条、5 分钟内有效，序号与上限由框架维护。

    方法名刻意不同于 ``Message.send``，避免 ``isinstance`` 误判框架对象。
    """

    async def send_interaction(
        self,
        text: str,
        images: Sequence[str] = (),
        buttons: Sequence[Sequence[Button]] = (),
        at: bool = False,
        sticker: str | bytes = "",
    ) -> None:
        """把一条回复发到这次交互的会话里。

        ``at=True`` 时 @ 点击按钮的那个人（只有本次事件的第一条该这么做）。
        ``sticker`` 是本地图片路径或图片字节，空串表示不发。
        """
        ...


@runtime_checkable
class ImageFetcher(Protocol):
    """把平台侧的图片 URL 取成可直接喂给模型的 data URL。"""

    async def fetch(self, url: str) -> str | None:
        """下载并编码为 ``data:image/...;base64,...``；失败返回 ``None``（不抛异常）。"""
        ...

    async def aclose(self) -> None:
        """释放底层连接池。"""
        ...


class ImagePrefetcher(Protocol):
    """在工具结果回填时预热图片（只暖服务端缓存，不参与发送）。

    MCP 的卡片图是**按需渲染**的，冷缓存首张要十几秒，而框架在发图时才下载，
    这段时间只能串行等。工具结果一到就后台拉一次，渲染就能和最后一次 LLM 生成重叠。
    实现必须**同步返回、绝不抛异常**。
    """

    def prefetch_text(self, text: str) -> None:
        """从文本里认出图片链接并后台预热；调用方不等待、不关心结果。"""
        ...


@runtime_checkable
class TraceSink(Protocol):
    """一次运行的事件出口（控制台的回复记录）。

    为什么用回调而不是直接传 ``ReplyJournal``：Agent 属于推理层，不该知道记录
    存在哪儿、怎么落盘。实现必须**同步、绝不抛异常**——打点失败不能影响一次回复。
    """

    def __call__(
        self,
        stage: str,
        name: str,
        *,
        summary: str = "",
        level: str = "info",
        data: dict[str, Any] | None = None,
    ) -> None:
        """记一个事件；``name`` 是机器可读的事件名，``summary`` 是一行说明。"""
        ...


__all__ = [
    "AT_ONLY_TEXT",
    "BUILTIN_TOOL_SERVERS",
    "Button",
    "ChannelKind",
    "ChatMessage",
    "EffortProfile",
    "FaceEmoji",
    "GROUP_TUNE_TOOL_SERVER",
    "ImageFetcher",
    "ImagePrefetcher",
    "InteractionResponder",
    "LLMClient",
    "LLMResponse",
    "MCPToolInfo",
    "Origin",
    "PLUGIN_API_VERSION",
    "MCPResources",
    "PluginContext",
    "PluginDispatcher",
    "PluginHandler",
    "PluginMessage",
    "PluginPattern",
    "PluginReply",
    "PluginResult",
    "PluginSpec",
    "PluginTimeout",
    "PluginTurn",
    "ProbeReport",
    "ReplyChannel",
    "RequestContext",
    "Role",
    "STICKER_ONLY_TEXT",
    "SYSTEM_TOOL_SERVER",
    "ServerProbe",
    "StickerFingerprint",
    "StickerRenderer",
    "TTSClient",
    "TTSParams",
    "ToolCall",
    "ToolCallContext",
    "ToolProvider",
    "ToolResult",
    "ToolSession",
    "ToolSpec",
    "TraceSink",
    "VIDEO_TOOL_SERVER",
    "VOICE_ONLY_TEXT",
    "WEB_TOOL_SERVER",
    "tool_call_scope",
    "tool_context_now",
]
