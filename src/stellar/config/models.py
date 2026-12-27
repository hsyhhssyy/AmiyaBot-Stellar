"""配置数据模型：凭据、行为参数与组合后的 :class:`Settings`。

约束：
- 唯一配置源是 ``config.yaml``，不读 ``.env``、不读进程环境变量；
- 缺失项与非法项一次性全抛（``ConfigError``），不做 fail-fast；
- ``config.yaml`` 允许缺失，缺失时用内置默认值并 warn；唯一例外是
  ``mcp.servers[].url``——必填、无默认值，缺了启动即失败；
- 空字符串视为「未填写」；
- 凭据跟着所属段落走：``llm.api_key`` / ``mcp.auth_token`` / ``web.api_key``，
  ``secrets`` 只留 QQ 三项——配一件事只翻一处；
- 因此 ``config.yaml`` 含密钥、不入库，仓库里只留空模板 ``config.yaml.example``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from stellar.core.billing import valid_schedule
from stellar.core.contracts import EffortProfile

DEFAULT_CONFIG_PATH = "config.yaml"
EXAMPLE_CONFIG_PATH = "config.yaml.example"
DEFAULT_MCP_NAME = "amiya"

# 必填凭据的 YAML 路径 → 中文说明（用于「缺失项清单」的可读呈现）。
# 路径即归属：配模型只看 llm 段、配 QQ 只看 secrets 段，不必跨段对照。
REQUIRED_FIELD_HINTS: dict[str, str] = {
    "secrets.qq_appid": "QQ 机器人 AppID",
    "secrets.qq_client_secret": "QQ 机器人 AppSecret（qq_global client_secret）",
    "llm.api_key": "大模型 API Key",
    "llm.model": "支持 function calling 的模型名",
}

OPTIONAL_FIELD_HINTS: dict[str, str] = {
    "secrets.qq_token": "QQ 机器人 Token（群机器人 v2 不需要，仅频道老协议使用，可留空）",
    "llm.base_url": "模型端点地址（可留空，留空则用 llm.provider 对应协议的默认地址）",
    "llm.vision_model": "带图时使用的视觉模型（可留空，留空复用 llm.model）",
    "mcp.auth_token": "MCP 鉴权 Token（可留空，留空表示不带 Authorization 头）",
    "web.api_key": "联网搜索专用的 DeepSeek key（开启 web.enabled 时必填，不复用 llm.api_key）",
}

FIELD_HINTS: dict[str, str] = {**REQUIRED_FIELD_HINTS, **OPTIONAL_FIELD_HINTS}

# 模型预设的消费角色：配置、装配、控制台都从这里取，新增角色只改这一处。
# ``chat`` 是用户看得见的对话（可被群绑定覆盖）；``join_prefilter`` 是后台调用，
# 可以单独指到便宜模型而不影响回复质量。
# 表情包打标不进这里：它是全局唯一的业务配置（``stickers.learn_profile``），
# 不跟着组合或群换模型。
ROLE_CHAT = "chat"
ROLE_JOIN_PREFILTER = "join_prefilter"
# 只登记**已经接线**的角色：配置里能填的每一个都必须真的改变行为，
# 否则用户改了配置、系统没反应，比没有这个字段更糟。
LLM_ROLES: tuple[str, ...] = (ROLE_CHAT, ROLE_JOIN_PREFILTER)
ROLE_LABELS: dict[str, str] = {
    ROLE_CHAT: "对话",
    ROLE_JOIN_PREFILTER: "接话预筛",
}

# 思考强度：官方 OpenAI 格式只接受 low / high / max。
# minimal / medium / xhigh / ultra 是文档列出的兼容别名，服务端会映射到这三档——
# 我们提前映射，让发出去的请求体始终是合法值。
# 注意 ``none`` 不在表里：它是 Anthropic 格式里「关闭思考」的写法，
# 塞进 OpenAI 的 reasoning_effort 会被静默忽略（想关思考用 thinking: disabled）。
_EFFORT_ALIASES: dict[str, str] = {
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
    "max": "max",
    "ultra": "max",
}

_THINKING_VALUES = frozenset({"enabled", "disabled"})


@dataclass(frozen=True)
class ProviderProfile:
    """单个模型协议的默认端点与思考档位差异（只放必须分叉的事实，不建类继承树）。

    放在配置层而不是集成层：配置校验要按协议判断 ``reasoning_effort`` 是否合法，
    而依赖方向是 ``config ← integrations``，config 不能反过来 import llm。
    """

    label: str
    base_url: str | None
    # ``reasoning_effort`` 的合法取值（别名会先归一到 low/high/max 再校验）
    effort_values: frozenset[str]


PROVIDERS: dict[str, ProviderProfile] = {
    "openai": ProviderProfile(
        label="OpenAI",
        base_url="https://api.openai.com/v1",
        effort_values=frozenset({"low", "high", "max"}),
    ),
    "anthropic": ProviderProfile(
        label="Anthropic",
        base_url="https://api.anthropic.com/v1",
        effort_values=frozenset({"low", "high", "max"}),
    ),
    "responses": ProviderProfile(
        label="Responses",
        base_url="https://api.openai.com/v1",
        effort_values=frozenset({"low", "high", "max"}),
    ),
    "gemini": ProviderProfile(
        label="Gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        effort_values=frozenset({"low", "high", "max"}),
    ),
}

# 旧厂商写法 → (目标协议, 对应厂商默认端点)：兼容升级前的 config.yaml。
_LEGACY_PROVIDERS: dict[str, tuple[str, str]] = {
    "deepseek": ("openai", "https://api.deepseek.com/v1"),
    "doubao": ("openai", "https://ark.cn-beijing.volces.com/api/v3"),
    "astraflow_gemini": ("gemini", "https://api.modelverse.cn/v1beta"),
}


def normalize_legacy_provider(provider: str, base_url: str | None = None) -> tuple[str, str | None]:
    """把旧厂商名折成四协议之一，并在 ``base_url`` 留空时补回原厂商默认端点。"""
    raw_provider = (provider or "").strip().lower()
    raw_base = (base_url or "").strip() or None
    mapped = _LEGACY_PROVIDERS.get(raw_provider)
    if mapped is not None:
        protocol, default_base = mapped
        return protocol, raw_base or default_base
    return raw_provider or "openai", raw_base


def provider_profile(name: str) -> ProviderProfile:
    """按配置名取协议画像（名字由 :class:`LLMConfig` 的 ``Literal`` 锁死）。"""
    return PROVIDERS[name]


class BotAccount(BaseModel):
    """一个 QQ 机器人账号（``secrets.accounts[]`` 的一项）。

    ``id`` 是内部稳定标识（记录、群归属与接口参数都用它），留空取 ``qq_appid``；
    ``name`` 只用于界面展示，留空同 ``id``。一个账号对应一个独立的 ``AmiyaBot`` 连接。
    """

    model_config = ConfigDict(extra="ignore")

    id: str = Field("", description="账号标识（留空用 QQ AppID）；记录与控制台切换账号都按它区分。")
    name: str = Field("", description="界面显示名，留空显示账号标识。")
    qq_appid: str = Field("", description="开放平台 → 机器人 → 开发设置。")
    qq_token: str = Field("", description="仅频道老协议使用；群机器人留空即可。")
    qq_client_secret: str = Field("", description="群机器人 v2 用它换 access_token。")

    @field_validator("*", mode="before")
    @classmethod
    def _blank_to_empty(cls, value: Any) -> Any:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @model_validator(mode="after")
    def _fill_defaults(self) -> BotAccount:
        if not self.id:
            object.__setattr__(self, "id", self.qq_appid)
        if not self.name:
            object.__setattr__(self, "name", self.id)
        return self


class Secrets(BaseModel):
    """QQ 开放平台凭据（``config.yaml`` 的 ``secrets`` 段）。

    两种写法等价，``accounts`` 优先：

    - 单账号（向后兼容）：直接写 ``qq_appid`` / ``qq_client_secret`` / ``qq_token``；
    - 多账号：写 ``accounts: [{id, name, qq_appid, qq_client_secret, qq_token}, ...]``。
      留空时自动折叠成单账号列表，运行期只读 :attr:`accounts`。

    ``config.yaml`` 仍然**不入库**：``secrets`` 不是唯一原因，整份文件都含凭据，
    仓库里只提交空模板 ``config.yaml.example``。
    老配置把 ``llm_*`` / ``mcp_auth_token`` / ``web_api_key`` 写在这一段里也能启动，
    :func:`stellar.config.loader.load_settings` 会把它们抬到新位置并 warn 一次。
    """

    model_config = ConfigDict(extra="ignore")

    qq_appid: str = Field("", description="开放平台 → 机器人 → 开发设置（单账号简写）。")
    qq_token: str = Field("", description="仅频道老协议使用；群机器人留空即可。")
    qq_client_secret: str = Field("", description="群机器人 v2 用它换 access_token。")
    accounts: list[BotAccount] = Field(
        default_factory=list,
        description="多机器人账号列表；每项含 id / name / qq_appid / qq_client_secret / qq_token。"
        "控制台编辑 JSON 时留空密钥表示沿用原值。",
    )
    # 是否由单账号简写折叠而来：热重载比对时不把推导出的 accounts 另报一遍
    _legacy_single: bool = PrivateAttr(default=False)

    @field_validator("qq_appid", "qq_token", "qq_client_secret", mode="before")
    @classmethod
    def _blank_to_empty(cls, value: Any) -> Any:
        """``key:`` 留空是 YAML 的 null，归一化为空串（这样才会被判「未填」而不是「类型错」）。"""
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @model_validator(mode="after")
    def _normalize_accounts(self) -> Secrets:
        if self.accounts:
            first = self.accounts[0]
            # 单值字段始终镜像第一个账号：老调用点读 secrets.qq_appid 时不会拿到空串
            object.__setattr__(self, "qq_appid", first.qq_appid)
            object.__setattr__(self, "qq_token", first.qq_token)
            object.__setattr__(self, "qq_client_secret", first.qq_client_secret)
        elif self.qq_appid or self.qq_client_secret or self.qq_token:
            object.__setattr__(self, "_legacy_single", True)
            account = BotAccount(
                id=self.qq_appid,
                name=self.qq_appid,
                qq_appid=self.qq_appid,
                qq_token=self.qq_token,
                qq_client_secret=self.qq_client_secret,
            )
            object.__setattr__(self, "accounts", [account])
        return self

    @property
    def primary(self) -> BotAccount:
        """默认账号（单账号配置也永远有一个）；未配置凭据时返回空账号占位。"""
        if self.accounts:
            return self.accounts[0]
        return BotAccount()


class ServerConfig(BaseModel):
    """单个 MCP 服务端配置。

    ``url`` **必填、无默认值**：部署环境各不相同，猜一个内置地址只会在连不上时误导排障。
    唯一来源是 ``config.yaml``；空值由 :func:`stellar.config.loader._cross_validate`
    判为「必填缺失」，启动期直接拦下。
    """

    name: str = Field(DEFAULT_MCP_NAME, description="工具名冲突时作为前缀来源，同仓内不能重名。")
    url: str = Field("", description="必填。必须 http(s)://host:port/path。")
    transport: Literal["streamable_http"] = "streamable_http"
    enabled: bool = Field(True, description="全部停用等于没有知识库，启动会报错。")
    timeout_ms: int = Field(15000, description="单次工具调用，同时用于会话读超时。")
    max_retry: int = Field(3, description="建链失败 / 断线重连（0 = 不重试）。")
    # 0 表示不缓存；服务端改了工具，最迟 TTL 后生效。
    tools_cache_ttl_s: float = Field(60.0, description="排查「工具消失」时先设 0。")
    use_env_proxy: bool = Field(False, description="默认直连：内网地址被代理劫持会 502。")
    proxy: str | None = Field(None, description="如 http://127.0.0.1:7890，优先于环境变量。")


def _default_servers() -> list[ServerConfig]:
    """``config.yaml`` 缺失时的骨架：一个「地址待填」的服务端。

    不提供任何内置地址——缺 ``url`` 会被校验拦下（见 ``ServerConfig`` 的说明）。
    """
    return [ServerConfig()]


class MCPSection(BaseModel):
    """``mcp`` 段：服务端列表与鉴权。

    鉴权放在这里而不是 ``secrets``：填地址时顺手就能填 token，不用翻到文件另一头。
    """

    servers: list[ServerConfig] = Field(default_factory=_default_servers)
    auth_token: str | None = Field(
        None,
        description="服务端启用 Bearer 鉴权时填；留空表示不带 Authorization 头。所有服务端共用一个。",
    )

    @field_validator("auth_token", mode="after")
    @classmethod
    def _blank_token_to_none(cls, value: str | None) -> str | None:
        """空串归一为 ``None``（yaml 里留空等价于未配置）。"""
        return (value or "").strip() or None


class PluginConfig(BaseModel):
    """只允许由启动配置显式授权的入口，空白名单不匹配任何消息。"""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    accounts: list[str] | None = None
    groups: list[str] | None = None
    options: dict[str, Any] = Field(default_factory=dict)


class PluginsSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    dir: str = Field("data/plugins", min_length=1)
    timeout_s: float = Field(30, gt=0, allow_inf_nan=False)
    items: dict[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,79}$")], PluginConfig] = Field(
        default_factory=dict
    )


class LLMConfig(BaseModel):
    """模型调用参数（``llm`` 段）：**配模型只看这一段**。

    账号（``api_key`` / ``base_url`` / ``model`` / ``vision_model``）与行为参数
    （发散度、思考档位、超时、重试、代理）放在一起，换厂商时连着改完就走，
    不用在文件里跨段对照。

    思考模式有**两个**入口，别混：

    - ``thinking``：开关（``enabled`` / ``disabled``），留空 = 不传，跟随服务端
      （DeepSeek 的默认是「开」）；
    - ``reasoning_effort``：强度（``low`` / ``high`` / ``max``），留空 = 不传
      （服务端默认 ``high``）。

    ``join_*`` 两项只对主动接话生效，留空即继承上面的主配置——接话有 25s 预算，
    跟问答用同一个强度通常会超时后静默放弃。
    """

    # 决定接口协议与默认端点（openai / anthropic / responses / gemini）；差异见 docs/CONFIGURATION.md。
    provider: Literal["openai", "anthropic", "responses", "gemini"] = "openai"

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_provider(cls, value: Any) -> Any:
        """把旧厂商名（deepseek / doubao / astraflow_gemini）折成对应协议与默认端点。"""
        if not isinstance(value, dict):
            return value
        raw_provider = str(value.get("provider") or "").strip().lower()
        if raw_provider not in _LEGACY_PROVIDERS:
            return value
        protocol, default_base = normalize_legacy_provider(raw_provider, value.get("base_url"))
        migrated = dict(value)
        migrated["provider"] = protocol
        if not str(value.get("base_url") or "").strip():
            migrated["base_url"] = default_base
        return migrated

    # —— 账号与模型（必填项缺失会进「缺失项清单」，不是类型错误）——
    api_key: str = ""
    # 留空 = 用 provider 的默认端点；只有自建网关 / 私有化部署才填
    base_url: str | None = None
    model: str = Field("", description="必须支持 function calling（tools / tool_calls）。")
    vision_model: str | None = Field(None, description="带图时改用这个模型；留空即复用主模型。")

    temperature: float = Field(0.3, description="越低越稳、越贴事实。开思考时服务端会忽略它。")
    max_tokens: int = Field(0, ge=0, description="含思考内容。0 = 跟随服务端默认，不要写 1024。")
    timeout_s: float = Field(60.0, description="必须小于整轮超时，否则先被整轮掐断。")
    # 0 = 不重试。参数与鉴权错误（4xx）永远不重试：重试只会把同一份错误再花一次钱。
    max_retries: int = Field(2, description="只重试 429 / 5xx / 超时；鉴权失败永远不重试。")
    retry_base_s: float = Field(0.5, description="第 n 次重试等 base × 2ⁿ⁻¹，再乘抖动。")
    # 发不发思考字段由具体协议客户端决定。
    thinking: str | None = Field(None, description="留空跟随服务端；disabled 才能真正关掉。")
    reasoning_effort: str | None = Field(None, description="官方只认 low / high / max；别名会自动归一。")
    join_thinking: str | None = Field(None, description="留空继承上面；接话预算只有 25 秒。")
    join_reasoning_effort: str | None = Field(None, description="留空继承上面。")
    # 空列表 = 不传 stop；超过 4 个只取前 4（OpenAI 兼容实现的上限）。
    stop_sequences: list[str] = Field(
        default_factory=lambda: ["\n\nAssistant:", "\n\nUser:", "\nAssistant:", "\nUser:"],
        description="生成到这些串就截断，防止它续写下一轮对话。最多取前 4 条。",
    )
    extra_body: dict[str, Any] = Field(
        default_factory=dict,
        description="原样合并进请求体；不要覆盖 model / messages / tools。",
    )
    # 留空 = 直连，也不读 HTTP_PROXY / HTTPS_PROXY。
    proxy: str | None = Field(
        None,
        description="只作用于 LLM。容器里要用 host.docker.internal，127.0.0.1 指向容器自己。",
    )
    proxy_enabled: bool = Field(
        False,
        description="默认关闭；填了地址也要打开它才走代理。换厂商只翻这个开关，不用删地址。",
    )
    # 只有 gemini 认它：把稳定段建成显式缓存，之后按 cache_id 复用。
    # 缓存与 tools 互斥（带缓存就不能带函数声明），所以只在无工具调用时生效。
    cache: bool = Field(
        False,
        description="Gemini 显式缓存：复用稳定提示词前缀。只对 gemini 生效。",
    )
    cache_ttl_s: float = Field(
        3600.0,
        ge=60.0,
        le=604800.0,
        description="缓存有效期（秒），60 秒起、最长 7 天；到期前会自动续期。",
    )

    billing_cache_hit: float | None = Field(
        None, ge=0, allow_inf_nan=False, description="缓存命中输入单价（元/百万 Token），留空回落到价格表。",
    )
    billing_cache_miss: float | None = Field(
        None, ge=0, allow_inf_nan=False, description="缓存未命中输入单价（元/百万 Token），留空回落到价格表。",
    )
    billing_output: float | None = Field(
        None, ge=0, allow_inf_nan=False, description="输出单价（元/百万 Token），留空回落到价格表。",
    )
    billing_offpeak_cache_hit: float | None = Field(
        None, ge=0, allow_inf_nan=False, description="空闲缓存命中输入单价（元/百万 Token），留空回落到价格表。",
    )
    billing_offpeak_cache_miss: float | None = Field(
        None, ge=0, allow_inf_nan=False, description="空闲缓存未命中输入单价（元/百万 Token），留空回落到价格表。",
    )
    billing_offpeak_output: float | None = Field(
        None, ge=0, allow_inf_nan=False, description="空闲输出单价（元/百万 Token），留空回落到价格表。",
    )
    billing_peak_hours: str = Field("", description="北京时间高峰时段，如 09:00-12:00,14:00-18:00；留空使用内置规则。")
    billing_peak_days: str = Field("", description="高峰星期（1=周一，7=周日），逗号分隔；留空使用默认规则。")

    @model_validator(mode="after")
    def _check_billing_schedule(self) -> LLMConfig:
        if not valid_schedule(self.billing_peak_hours, self.billing_peak_days):
            raise ValueError("计费高峰时段或星期格式错误")
        return self

    @property
    def effective_proxy(self) -> str | None:
        """真正生效的代理地址（开关关掉时为 ``None``）。"""
        return self.proxy if self.proxy_enabled else None

    @field_validator("api_key", "model", mode="before")
    @classmethod
    def _blank_text(cls, value: Any) -> str:
        """``key:`` 留空是 YAML 的 null，归一为空串（判「没填」而不是「类型错」）。"""
        return "" if value is None else str(value).strip()

    @field_validator("base_url", "vision_model", "proxy", mode="after")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        """空串归一为 ``None``（yaml 里留空等价于未配置）。"""
        return (value or "").strip() or None

    @field_validator("thinking", "join_thinking", mode="after")
    @classmethod
    def _normalise_thinking(cls, value: str | None) -> str | None:
        """只认 ``enabled`` / ``disabled``；留空归一为 ``None``（不传）。"""
        text = (value or "").strip().lower()
        if not text:
            return None
        if text not in _THINKING_VALUES:
            raise ValueError(f"只接受 enabled / disabled（留空表示不传），收到 {value!r}")
        return text

    @field_validator("reasoning_effort", "join_reasoning_effort", mode="after")
    @classmethod
    def _normalise_effort(cls, value: str | None) -> str | None:
        """归一化到 ``low`` / ``high`` / ``max``。

        官方 OpenAI 格式只接受这三个值，别名（minimal/medium/xhigh/ultra）由服务端
        映射——我们提前映射掉，让发出去的请求体始终合法。
        ``none`` 会被拒绝：它是 Anthropic 格式里「关闭思考」的写法，
        放进 ``reasoning_effort`` 只会被静默忽略（想关思考请用 ``thinking: disabled``）。
        """
        text = (value or "").strip().lower()
        if not text:
            return None
        mapped = _EFFORT_ALIASES.get(text)
        if mapped is None:
            raise ValueError(
                "只接受 low / high / max（兼容别名 minimal / medium / xhigh / ultra）；"
                f"关闭思考请用 thinking: disabled，收到 {value!r}"
            )
        return mapped

    def effort_for(self, mode: str = "answer") -> EffortProfile:
        """返回某个场景应使用的思考档位。

        Args:
            mode: ``answer``（被点名/私聊）或 ``join``（主动接话）。

        Returns:
            :class:`EffortProfile`；关闭思考时 ``reasoning_effort`` 一并置空
            （强度在思考关闭时没有意义，传了服务端也会忽略）。
        """
        if mode == "join":
            thinking = self.join_thinking if self.join_thinking is not None else self.thinking
            effort = self.join_reasoning_effort if self.join_reasoning_effort is not None else self.reasoning_effort
        else:
            thinking, effort = self.thinking, self.reasoning_effort

        if thinking == "disabled":
            effort = None
        return EffortProfile(thinking=thinking, reasoning_effort=effort)


def _profile_id(value: Any, what: str) -> str:
    """id 会写进绑定关系：不能带空白，也不该长到塞不进界面。"""
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    if any(char.isspace() for char in text):
        raise ValueError(f"{what} id 不能包含空白")
    if len(text) > 32:
        raise ValueError(f"{what} id 最多 32 个字符")
    return text


class LLMProfile(BaseModel):
    """一套模型参数（界面上的「模型预设」）。

    ``llm`` 是**完整**的 :class:`LLMConfig`，但 ``api_key`` 留空表示复用顶层
    ``llm.api_key``：同一家厂商换模型时只需要改 ``model``。端点跟着 ``provider``
    走，不从顶层继承——把 DeepSeek 的 base_url 带到一个 OpenAI 模型配置里只会得到 404。
    """

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    # 显示名；留空时界面与日志都用 id
    name: str = ""
    llm: LLMConfig = Field(default_factory=LLMConfig)

    @field_validator("id", mode="before")
    @classmethod
    def _check_id(cls, value: Any) -> str:
        return _profile_id(value, "模型预设")

    @field_validator("name", mode="before")
    @classmethod
    def _blank_name(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()


class RoleBindings(BaseModel):
    """角色 → 模型预设 id：一套组合里每个角色用哪套模型。

    留空表示「沿用上一层」：群绑定的组合 → 生效组合 → 顶层 ``llm``。
    所以一套组合可以只写 ``chat``，后台角色自动跟着生效组合走。
    """

    model_config = ConfigDict(extra="ignore")

    chat: str = ""
    join_prefilter: str = ""

    @field_validator("*", mode="before")
    @classmethod
    def _blank_text(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()

    def get(self, role: str) -> str:
        """按角色取模型预设 id；未知角色返回空串（不抛，配置写错不该拦住启动）。"""
        return str(getattr(self, role, "") or "")

    def bound(self) -> list[tuple[str, str]]:
        """已绑定的 ``(角色, 模型预设 id)``，按 :data:`LLM_ROLES` 的顺序。"""
        return [(role, self.get(role)) for role in LLM_ROLES if self.get(role)]

    def values(self) -> set[str]:
        """这套组合里所有非空的模型预设 id。"""
        return {profile_id for _, profile_id in self.bound()}

    def merged_over(self, fallback: RoleBindings) -> RoleBindings:
        """自己没填的角色沿用 ``fallback``；填了的覆盖它。"""
        return RoleBindings(**{role: self.get(role) or fallback.get(role) for role in LLM_ROLES})


class RolePreset(BaseModel):
    """一套「角色配置预设」：模型组合，例如 Gemini 对话 + DeepSeek 打标。

    群绑定的是它，不是单个模型：换一套组合就能整体换掉一个群的模型搭配。
    """

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    name: str = ""
    roles: RoleBindings = Field(default_factory=RoleBindings)

    @field_validator("id", mode="before")
    @classmethod
    def _check_id(cls, value: Any) -> str:
        return _profile_id(value, "角色预设")

    @field_validator("name", mode="before")
    @classmethod
    def _blank_name(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()


class GroupBinding(BaseModel):
    """一个群绑一套角色配置预设；调用失败由链尾的默认模型接手。

    不做「多套组合依次兜底」：那需要用户预判模型先后，而真正的失败回落
    交给默认模型这一档就够了。旧配置里的多档链在读进来时只保留第一档。
    """

    model_config = ConfigDict(extra="ignore")

    # QQ 群号（框架事件里的 group_openid / channel_id）
    group: str = ""
    # 这套群用哪套角色组合；留空 = 默认组合
    preset: str = ""

    @field_validator("group", "preset", mode="before")
    @classmethod
    def _blank_text(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()


class ProfilesSection(BaseModel):
    """``profiles`` 段：模型预设表 + 角色组合表 + 群级绑定。

    三层各管一件事：``items`` 只有参数，``role_presets`` 说谁用哪套参数，
    ``bindings`` 说哪个群用哪套组合。任何一项坏掉都不会让「未绑定群」失去模型：
    解析层永远有顶层 ``llm`` 兜底。
    """

    model_config = ConfigDict(extra="ignore")

    items: list[LLMProfile] = Field(default_factory=list)
    role_presets: list[RolePreset] = Field(default_factory=list)
    # 进程级生效的组合：未绑定群、后台调用都用它；留空 = 顶层 llm
    active: str = ""
    bindings: list[GroupBinding] = Field(default_factory=list)

    @field_validator("active", mode="before")
    @classmethod
    def _blank_active(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()

    # ---------------------------------------------------------------- 查询

    def find(self, profile_id: str) -> LLMProfile | None:
        """按 id 找模型预设；空 id 或找不到都返回 ``None``。"""
        target = (profile_id or "").strip()
        if not target:
            return None
        return next((item for item in self.items if item.id == target), None)

    def find_preset(self, preset_id: str) -> RolePreset | None:
        """按 id 找角色预设；空 id 或找不到都返回 ``None``。"""
        target = (preset_id or "").strip()
        if not target:
            return None
        return next((item for item in self.role_presets if item.id == target), None)

    def preset_name(self, preset_id: str) -> str:
        """角色预设显示名；空 id 是「默认模型」，找不到时原样回显。"""
        if not preset_id:
            return "默认模型"
        preset = self.find_preset(preset_id)
        return (preset.name or preset.id) if preset else preset_id

    def active_preset(self) -> RolePreset | None:
        """生效中的那套组合；没配或指向不存在的 id 都返回 ``None``。"""
        return self.find_preset(self.active)

    # ---------------------------------------------------------------- 解析

    def base_roles(self) -> RoleBindings:
        """进程级角色派发：生效组合说了算，没有组合就是顶层 ``llm``。"""
        preset = self.active_preset()
        return preset.roles if preset is not None else RoleBindings()

    def preset_of_group(self, group_id: str) -> RolePreset | None:
        """群绑的那套组合；没绑定或指向不存在的 id 返回 ``None``。"""
        target = (group_id or "").strip()
        if not target:
            return None
        binding = next((item for item in self.bindings if item.group == target), None)
        return self.find_preset(binding.preset) if binding is not None else None

    def roles_for_group(self, group_id: str) -> RoleBindings:
        """群真正生效的角色派发：群绑的组合覆盖全局，空角色沿用全局。"""
        preset = self.preset_of_group(group_id)
        if preset is None:
            return self.base_roles()
        return preset.roles.merged_over(self.base_roles())

    def chat_chain_for_group(self, group_id: str) -> list[str]:
        """群的对话候选链：绑的那套组合的 chat，之后由 ``AgentPool`` 补默认模型。"""
        preset = self.preset_of_group(group_id)
        base = self.base_roles().get(ROLE_CHAT)
        model_id = (preset.roles.get(ROLE_CHAT) if preset is not None else "") or base
        return [model_id] if model_id else []

    def chat_profile(self, group_id: str = "") -> str:
        """群的对话模型预设 id；空串表示用默认模型。"""
        chain = self.chat_chain_for_group(group_id)
        return chain[0] if chain else self.base_roles().get(ROLE_CHAT)

    def groups_of_preset(self, preset_id: str) -> list[str]:
        """绑了这套组合的群号（保持配置顺序）。"""
        return [binding.group for binding in self.bindings if binding.preset == preset_id]

    def presets_in_use(self) -> set[str]:
        """生效组合与群绑定组合引用到的模型预设 id（装配时只为这些建客户端）。"""
        used = set(self.base_roles().values())
        for preset in self.role_presets:
            if preset.id == self.active or self.groups_of_preset(preset.id):
                used |= preset.roles.values()
        return used


# 旧配置折叠出来的组合 id：固定值，保证每次读取得到同一个名字
LEGACY_PRESET_ID = "legacy"


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _role_map(value: Any) -> dict[str, str]:
    roles = value if isinstance(value, dict) else {}
    return {role: str(roles.get(role) or "").strip() for role in LLM_ROLES}


def _chain(value: Any) -> list[str]:
    """把 ``"x"`` / ``["x", "y"]`` 归一成去空白的 id 列表。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _chat_preset(model_id: str, presets: list[dict[str, Any]], names: dict[str, str]) -> str:
    """给一个模型预设造（或复用）只含 ``chat`` 的组合，供旧绑定迁移使用。"""
    for preset in presets:
        roles = preset["roles"]
        if roles.get(ROLE_CHAT) == model_id and not any(value for role, value in roles.items() if role != ROLE_CHAT):
            return str(preset["id"])
    label = names.get(model_id) or model_id
    base = f"chat-{model_id}"
    preset_id = base[:32]
    index = 2
    while any(item["id"] == preset_id for item in presets):
        suffix = f"-{index}"
        preset_id = base[: 32 - len(suffix)] + suffix
        index += 1
    presets.append({"id": preset_id, "name": f"对话 {label}", "roles": {**_role_map({}), ROLE_CHAT: model_id}})
    return preset_id


def fold_profiles(block: Any) -> dict[str, Any]:
    """把旧写法折成 ``items`` / ``role_presets`` / ``active`` / ``bindings[].preset``。

    只在读取时做一次：旧配置（``default`` / ``roles`` / 群绑模型预设链）直接启动就能跑，
    控制台保存一次即完成迁移。折叠是确定的：同一个模型预设永远映射到同一套组合。
    旧的多档链只保留第一档——现在每个群只绑一套组合，失败由默认模型接手。
    """
    if not isinstance(block, dict):
        return {}

    items = _dicts(block.get("items"))
    names = {str(item.get("id") or "").strip(): str(item.get("name") or "").strip() for item in items}
    presets = [
        {
            "id": str(item.get("id") or "").strip(),
            "name": str(item.get("name") or "").strip(),
            "roles": _role_map(item.get("roles")),
        }
        for item in _dicts(block.get("role_presets"))
    ]
    active = str(block.get("active") or "").strip()

    # 旧的角色分配（含 default 指定的对话模型）→ 一套「原有配置」组合
    legacy_roles = _role_map(block.get("roles"))
    legacy_chat = str(block.get("default") or "").strip()
    if legacy_chat and not legacy_roles[ROLE_CHAT]:
        legacy_roles[ROLE_CHAT] = legacy_chat
    if not presets and any(legacy_roles.values()):
        presets.append({"id": LEGACY_PRESET_ID, "name": "原有配置", "roles": legacy_roles})
        active = active or LEGACY_PRESET_ID

    # 旧的群绑定写的是模型预设链 → 第一档换成只含 chat 的组合
    bindings: list[dict[str, Any]] = []
    for item in _dicts(block.get("bindings")):
        chain = _chain(item.get("presets")) or _chain(item.get("preset"))
        if chain:
            preset_id = chain[0]
        else:
            legacy = _chain(item.get("profiles")) or _chain(item.get("profile")) or _chain(item.get("preset"))
            preset_id = _chat_preset(legacy[0], presets, names) if legacy else ""
        bindings.append({"group": str(item.get("group") or "").strip(), "preset": preset_id})

    return {"items": items, "role_presets": presets, "active": active, "bindings": bindings}


class AgentConfig(BaseModel):
    max_tool_rounds: int = Field(6, description="用尽后强制要求模型用已有信息汇总。")
    total_timeout_s: float = Field(120.0, description="必须大于单次模型超时。")
    tool_result_max_chars: int = Field(4000, description="超出按 70% 头 + 30% 尾截断。")


# 可按群覆盖边界：只有标记为 ``global_only`` 的段或字段仅限全局配置，
# 其余在模型里声明的字段自动支持按群覆盖与表单识别。
GLOBAL_ONLY_SECTIONS: frozenset[str] = frozenset(
    {"secrets", "llm", "mcp", "plugins", "logging", "webui", "system", "profiles"}
)
KNOWN_JOIN_SIGNALS: tuple[str, ...] = ("why_question",)
_TTS_PROVIDER_SPECIFIC_FIELDS: frozenset[str] = frozenset({"voice_id", "voice_source", "language", "speed"})
_TTS_PROVIDER_SUPPORTED: dict[str, frozenset[str]] = {
    "deepseek": frozenset({"voice_id"}),
    "modelverse": frozenset({"voice_id", "voice_source", "language", "speed"}),
    "amiya": frozenset(),
}


class MemoryConfig(BaseModel):
    max_turns: int = Field(10, description="1 轮 = 用户 + 助手。")
    idle_ttl_s: float = Field(1800.0, description="会话空闲这么久后释放。")
    max_sessions: int = Field(200, description="超出按最久未用淘汰。", json_schema_extra={"global_only": True})
    max_chars_per_message: int = Field(2000, description="超出取前 60% + 后 40%。")
    persist: bool = Field(
        True,
        description="每会话一个 JSON，只存 user / assistant 文本；关掉 = 纯内存，重启即忘。",
        json_schema_extra={"global_only": True},
    )
    dir: str = Field(
        "data/session",
        description="容器里需挂在 data 卷下，否则重建镜像就丢。",
        json_schema_extra={"global_only": True},
    )


class ConcurrencyConfig(BaseModel):
    """并发控制。

    两层闸门保护的东西不同，不要合并：

    - ``max_concurrent`` 保护**上游**（LLM 配额、MCP 连接数）。amiyabot 对每条消息
      ``asyncio.create_task``，框架本身没有任何上限，突发消息会等量放大成并发的
      MCP 连接与 LLM 请求；
    - ``queue_wait_s`` 保护**上下文顺序**（同一会话的消息必须按序处理，否则模型会
      看到交错的问答）。
    """

    # 按上游配额设：LLM 端点通常有并发限制，MCP 服务端也扛不住几十条长连接。
    max_concurrent: int = Field(
        8,
        description="框架对每条消息 create_task，这里兜住上游配额。",
        json_schema_extra={"global_only": True},
    )
    queue_wait_s: float = Field(30.0, description="超时回「我还在忙上一个问题」。")
    global_wait_s: float = Field(
        3.0,
        description="比同会话短得多：站在门外的人，早说比晚说好。",
        json_schema_extra={"global_only": True},
    )


class ReplyConfig(BaseModel):
    max_chars: int = Field(1500, description="超长会拆成多条；被服务端拒绝时降到 800。")
    chunk_interval_s: float = Field(0.3, description="避免触发风控。")
    # 默认 1：每张图是一条独立消息，多图加正文读起来就是刷屏。
    # 超出上限的图片链接会连同正文一起剔除，不会以裸 URL 发出去。
    max_images: int = Field(1, description="回复里的图片链接最多转几张。0 = 关闭出图。")
    # 平台限制：按钮只能挂在 markdown 消息上，一行最多 5 个、最多 5 行、label 最多 10 字。
    buttons_enabled: bool = Field(True, description="需要用户选一下才能继续时，在末尾挂键盘。")
    button_columns: int = Field(3, description="手机上 3 个一行最好点，平台上限 5。")
    button_max: int = Field(6, description="平台最多 5 行 × 5 个。")
    # 实现为 permission.type=0 + specify_user_ids。
    button_owner_only: bool = Field(True, description="别人点了由客户端拦下，不会替他查。")
    # 平台侧同样会过期（过期点击不再推 INTERACTION_CREATE）；0 表示不判过期。
    button_ttl_s: float = Field(300.0, description="超时点击不跑 Agent，只回一句「过期了」。0 = 不判过期。")
    # 第一条永远是带锚点的被动回复；群未开通 / 探测失败 / 额度耗尽时自动退回被动，不会丢消息。
    proactive_followups: bool = Field(True, description="第 2 条起不带「回复你」锚点，观感更干净；失败会自动退回被动。")


class BotConfig(BaseModel):
    prefix: str = Field("", description="非空时群/频道/私聊都必须以它开头，前缀会被剥离。")
    ignore_bots: bool = Field(True, description="防止播报机器人污染旁听，也防止两个机器人互相回复烧钱。")
    loop_guard_limit: int = Field(
        4,
        ge=0,
        description="同一人连续点名几次后静默，0 = 关闭。平台标不出所有机器人，靠对话形状兜。",
    )


def _is_hhmm(value: str) -> bool:
    """``HH:MM`` 是否合法（00:00–23:59）。"""
    hour, sep, minute = value.partition(":")
    if not sep or len(hour) != 2 or len(minute) != 2:
        return False
    if not (hour.isdigit() and minute.isdigit()):
        return False
    return 0 <= int(hour) <= 23 and 0 <= int(minute) <= 59


class AmbientConfig(BaseModel):
    """群聊旁听与参与决策（``ambient`` 段）。

    默认 ``observe_only=True``：判定通过也只记 ``would_join`` 日志，不发言。
    这里的字段全是**抑制**参数：选择性（该沉默时沉默）、时机（等别人说完）、
    一致性（同一套人设与群记忆）。
    """

    enabled: bool = Field(True, description="关掉退回「只回 @」的老行为。")
    observe_only: bool = Field(True, description="判定通过也只记一条 would_join 日志。灰度第一档，先跑一周看频率。")
    observe_follow_style: bool = Field(
        False,
        description="开启后新群沿用 style.min_messages 度过观察期，期间暂停主动接话，被点名照常回复。",
    )
    observe_min_messages: int = Field(
        0,
        ge=0,
        description=(
            "按群观察期消息门槛；大于 0 时优先生效，达标后自动恢复主动接话；"
            "0 = 关闭（除非开启 observe_follow_style）。"
        ),
    )
    window_size: int = Field(30, description="每群保留多少条消息。", json_schema_extra={"global_only": True})
    quiet_gap_s: float = Field(4.0, description="群静默这么久才评估一次。设 0 会退化成逐条判断。")
    min_window_messages: int = Field(2, description="窗口里少于这么多条就不评估。")
    cooldown_s: float = Field(600.0, description="同群两次主动开口的最小间隔。")
    quota_per_hour: int = Field(4, description="按群计，所有主动开口都计数，被点名不计。0 = 不限。")
    quota_per_day: int = Field(30, description="按群计，挡住「一小时 4 条攒一天」。0 = 不限。")
    quiet_hours: list[str] = Field(
        default_factory=list,
        description="形如 23:00-07:00，可跨午夜。只拦主动开口，被点名照常答。",
    )
    silence_s: float = Field(900.0, description="被 @ 说「闭嘴」后的静默秒数；有人再叫它即解除。")
    join_confidence: float = Field(
        0.15,
        description="判「这一刻有没有可接的东西」。频率交给冷却与配额，阈值不负责限流。",
    )
    addressed_confidence: float = Field(0.12, description="必须低于接话阈值，否则「提到阿米娅」反而更难接。")
    cold_window_s: float = Field(180.0, description="主动说完后观察这么久，没人接话就衰减意愿。")
    cold_decay_ratio: float = Field(0.7, description="冷场一次意愿乘多少。")
    willingness_floor: float = Field(0.2, description="别把自己缩到永不开口。")
    question_bonus_scale: float = Field(
        1.0,
        ge=0.0,
        le=1.5,
        description="主动接话问句加分倍率（0 = 忽略问句加分，1 = 默认，1.5 = 更敏感）。",
    )
    join_score_overrides: dict[str, float] = Field(
        default_factory=dict,
        description="按信号名手动覆盖主动接话加分（如 {\"why_question\": 0.10}），优先于群观察学习值。",
    )
    self_tune_enabled: bool = Field(
        False,
        description="允许机器人在本群通过内置工具按群反馈调节发言倾向（0–1 抽象档位）。",
    )
    self_tune_max_step: float = Field(
        0.25,
        gt=0.0,
        le=1.0,
        description="单次自动调节每个维度的最大变化幅度。",
    )
    self_tune_cooldown_s: float = Field(
        1800.0,
        ge=0.0,
        description="同群两次自动调节之间的最小冷却秒数。",
    )
    self_tune_min_reporters: int = Field(
        2,
        ge=1,
        description="非管理员反馈触发自动调节所需的最少不同群成员人数；群主/管理员直接生效。",
    )
    max_groups: int = Field(20, description="超出按最久未活跃淘汰。", json_schema_extra={"global_only": True})
    reply_max_chars: int = Field(120, description="接话不是播报，一两句就够。")
    image_window: int = Field(12, description="最近多少条消息里找可附的图。")
    max_images: int = Field(3, description="主动接话附带的图片张数。")
    budget_s: float = Field(25.0, description="超时直接放弃，绝不往群里发错误文案。")
    reply_window_s: float = Field(120.0, description="它说完话后，第一个接话的人被视为在回它。")
    max_reply_chain: int = Field(2, description="连续被当成在回它几句后，退回普通闸门。")
    reply_min_gap_s: float = Field(180.0, description="对话在继续不代表每句都要接。")
    # 唯一跟随群活跃度自动缩放的闸：群越热闹，它的发言越稀。
    max_speak_ratio: float = Field(0.03, description="窗口内「它说了几句 / 群里说了几句」超过它就闭嘴。0 = 关闭。")
    ratio_window_s: float = Field(600.0, description="统计参与率的时间窗。")
    ratio_min_messages: int = Field(30, description="窗口内消息太少时不判比例。")
    judge_enabled: bool = Field(False, description="分数落在灰区时多花一次小模型调用判「接/不接」。")
    judge_min_score: float = Field(0.15, description="低于它直接接，不进判官。")
    judge_max_score: float = Field(0.45, description="高于它直接接，不进判官。")
    judge_timeout_s: float = Field(3.0, description="超时按「放行」处理，判官挂了不能变哑巴。")
    suppress_multi_party: bool = Field(False, description="几个人正快速互相接话时不插嘴。")
    multi_party_gap_s: float = Field(20.0, description="相邻消息多密算「在接力」。")
    # 窗口只有几分钟：更早的话题放进提示词是噪声，不是上下文。
    context_window_s: float = Field(600.0, description="被 @ 时补多久以内的群聊记录。")
    context_chars: int = Field(1200, description="超出从最旧的丢。")
    # 挂在 ambient 段，但与旁听开关无关：``classify`` 用它识别「隐性 @」，命中的消息直接走完整 Agent。
    names: list[str] = Field(
        default_factory=lambda: ["阿米娅", "amiya", "兔兔"],
        description="群里不 @ 但喊这些名字时，直接走完整问答。",
    )
    persist: bool = Field(
        True,
        description="每群一个 JSON，存的是原始群消息（隐私面最大）；只恢复 context_window_s 以内的。",
        json_schema_extra={"global_only": True},
    )
    dir: str = Field(
        "data/ambient",
        description="容器里需挂在 data 卷下，否则重建镜像就丢。",
        json_schema_extra={"global_only": True},
    )

    @field_validator("quiet_hours")
    @classmethod
    def _check_quiet_hours(cls, value: list[str]) -> list[str]:
        """校验 ``HH:MM-HH:MM``：写错要在启动时报，而不是等到半夜静默失效。"""
        cleaned: list[str] = []
        for raw in value:
            text = str(raw).strip()
            if not text:
                continue
            start, sep, end = text.partition("-")
            if not sep or not (_is_hhmm(start.strip()) and _is_hhmm(end.strip())):
                raise ValueError(f"quiet_hours 每项应为 HH:MM-HH:MM：{text!r}")
            cleaned.append(f"{start.strip()}-{end.strip()}")
        return cleaned


# 风格归纳的硬拦截词：命中即整条丢弃（入库前、注入前各查一次）。
# 用子串表而不是让模型判断：这是模型之外的确定性闸门，误判成本不对称——
# 误杀一个中性词只少学一句，放过一句脏话会挂到下次归纳且由机器人说出口。
DEFAULT_STYLE_BLOCKED_WORDS: tuple[str, ...] = (
    # 脏话 / 人身攻击
    "傻逼",
    "煞笔",
    "沙比",
    "妈的",
    "他妈",
    "你妈",
    "尼玛",
    "操你",
    "草你",
    "狗日",
    "日你",
    "去死",
    "死全家",
    "废物",
    "垃圾人",
    "滚出",
    # 地域 / 性别 / 民族 / 残障歧视
    "支那",
    "黑鬼",
    "阿三",
    "女拳",
    "田园女",
    "死基",
    "残疾",
    "智障",
    "脑残",
    # 政治与性相关（这类内容不进群聊人设，一律不学）
    "台独",
    "港独",
    "藏独",
    "疆独",
    "法轮",
    "游行",
    "示威",
    "约炮",
    "裸聊",
    "色情",
    "黄图",
)


class StyleConfig(BaseModel):
    """群风格适应（``style`` 段）：在一个群里待久了，说话方式慢慢贴近这个群。

    这里的字段全是**抑制**参数，默认值刻意保守：风格漂移很难靠一次调参挽回，所以宁可慢。

    三档曝光（``messages_seen``）：
    ``< min_messages`` 观察期不注入；``< full_after_messages`` 只注入**表层**
    （句长/表情/分条习惯，来自本地统计）；之后才允许用上称呼、口头语、语气词。
    """

    enabled: bool = Field(True, description="整段关掉 = 不采样、不调用，成本归零。")
    dir: str = Field(
        "data/style",
        description="每群一个 JSON，只存归纳结果，不存原始消息。",
        json_schema_extra={"global_only": True},
    )
    min_messages: int = Field(200, ge=1, description="低于它完全不注入：先看，别急着学。")
    full_after_messages: int = Field(800, ge=1, description="到这个量级才允许写入称呼与口癖。")
    # 同时受 min_interval_s 约束。
    distill_every: int = Field(150, ge=1, description="每再收这么多条归纳一次。")
    # 同群两次归纳的最小间隔（秒）：唯一的成本闸，刷屏也烧不出第二次调用。
    min_interval_s: float = Field(1800.0, ge=0.0)
    window_size: int = Field(400, ge=20, description="每群内存里留多少条待归纳样本。")
    sample_messages: int = Field(60, ge=5, description="从窗口里等距抽样，覆盖整段时间。")
    budget_chars: int = Field(6000, ge=500, description="单次归纳请求的语料上限。")
    max_chars_per_msg: int = Field(120, ge=20, description="长文与转发不是说话风格。")
    decay: float = Field(0.8, gt=0.0, le=1.0, description="0.8 = 连续两轮出现才进得来，停两轮就淡出。")
    min_support: float = Field(1.5, ge=0.0, description="1.5 = 至少连续出现两轮。")
    max_traits: int = Field(6, ge=1, le=10, description="称呼 / 口头语 / 语气 / 话题各最多几条。")
    # 下界 200 是给「标题 + 边界说明」留位置：预算不够时宁可不注入。
    block_max_chars: int = Field(520, ge=200, le=2000, description="连标题与边界都放不下时宁可不注入。")
    # 失败就保留旧档案，不在这里重试。
    timeout_s: float = Field(40.0, gt=0.0, description="失败保留旧档案，不会把学到的洗白。")
    max_groups: int = Field(50, ge=1, description="超出按最久未更新淘汰。", json_schema_extra={"global_only": True})
    join_score_enabled: bool = Field(
        True,
        description="在群风格定期归纳中同时学习每群的主动接话信号分值（如「为什么」）。",
    )
    join_score_min_samples: int = Field(
        12,
        ge=3,
        description="某接话信号累计样本少于此值时沿用默认分。",
    )
    join_score_max_samples_per_distill: int = Field(
        12,
        ge=1,
        le=30,
        description="单次归纳最多附带多少条接话信号样本供语境分类。",
    )
    blocked_words: list[str] = Field(
        default_factory=lambda: list(DEFAULT_STYLE_BLOCKED_WORDS),
        description="命中即整条丢弃。删空 = 用内置表；要补充请写全表（不再合并内置值）。",
    )


class GroupKBConfig(BaseModel):
    """群知识库（``groupkb`` 段）：把群聊里「值得记住的事」按时间段整理成记忆条目。

    与 ``style`` 的分工：风格学的是**怎么说**（不进事实），群记忆记的是**说过什么**
    （带时间、主题、要点）。两者的共同约束是不存原始消息、不学机器人自己。

    默认值偏保守：一段话至少要 ``min_messages`` 条才归纳，同群两次归纳至少隔
    ``min_interval_s``，回复时只在**问句像在回忆**或命中关键词时才注入。
    """

    enabled: bool = Field(True, description="整段关掉 = 不采样、不调用、不注入。")
    dir: str = Field(
        "data/groupkb",
        description="每群一个 JSON，只存归纳结果。",
        json_schema_extra={"global_only": True},
    )
    min_messages: int = Field(8, ge=3, description="少于这个数只能看出寒暄，不值得记。")
    # 同时受 min_interval_s 与群静默约束。
    distill_every: int = Field(60, ge=3, description="攒够这么多条触发一次。")
    # 同群两次归纳的最小间隔（秒）：唯一的成本闸。
    min_interval_s: float = Field(900.0, ge=0.0)
    idle_gap_s: float = Field(240.0, ge=0.0, description="群静默这么久视为一段话题结束，先归纳再等下一句。")
    window_size: int = Field(200, ge=20, description="每群内存里留多少条待归纳样本。")
    sample_messages: int = Field(60, ge=5, description="从最旧的开始取，剩下留给下一轮。")
    budget_chars: int = Field(4000, ge=500, description="单次归纳请求的语料上限。")
    max_chars_per_msg: int = Field(120, ge=20, description="长文与转发不是「聊了什么」。")
    timeout_s: float = Field(40.0, gt=0.0, description="失败保留样本与旧记忆。")
    max_notes: int = Field(200, ge=1, description="超出按时间淘汰最旧的。")
    max_age_days: float = Field(90.0, ge=1.0, description="超过的在写盘时清掉。")
    max_groups: int = Field(50, ge=1, description="内存与磁盘同时收敛。", json_schema_extra={"global_only": True})

    # —— 注入 ——
    # 0 = 不带。
    inject_recent: int = Field(2, ge=0, le=5, description="问句像在回忆时无条件带上。")
    inject_top_k: int = Field(3, ge=0, le=5, description="与当前问题相关的记忆最多注入几条。")
    inject_recent_hours: float = Field(72.0, ge=0.0, description="更旧的记忆只在关键词命中时出现。")
    block_max_chars: int = Field(700, ge=200, le=2000, description="连标题与边界都放不下就不注入。")
    recency_half_life_days: float = Field(7.0, gt=0.0, description="只影响排序，不影响过期。")
    min_score: float = Field(0.15, ge=0.0, le=1.0, description="低于它的记忆不进提示词。")

    # —— 命令 ——
    reset_admin_only: bool = Field(True, description="群共享记忆，不能谁都能一键抹掉。")
    blocked_words: list[str] = Field(
        default_factory=lambda: list(DEFAULT_STYLE_BLOCKED_WORDS),
        description="命中即整条丢弃。删空 = 用内置表。",
    )


class StickerConfig(BaseModel):
    """表情包库的收集、学习与发送开关和配额。"""

    enabled: bool = Field(True, description="更改后需重启。", json_schema_extra={"global_only": True})
    dir: str = Field(
        "data/stickers",
        min_length=1,
        description="更改后需重启。",
        json_schema_extra={"global_only": True},
    )
    max_items: int = Field(2000, ge=1, json_schema_extra={"global_only": True})

    collect_enabled: bool = True
    collect_faces: bool = True
    collect_concurrency: int = Field(1, ge=1, json_schema_extra={"global_only": True})
    collect_max_per_group_hour: int = Field(8, ge=0)
    collect_max_per_day: int = Field(100, ge=0, json_schema_extra={"global_only": True})
    collect_affinity: bool = True
    collect_affinity_max: int = Field(60, ge=0)
    collect_exclude_groups: list[str] = Field(default_factory=list, json_schema_extra={"global_only": True})
    collect_dup_phash: int = Field(16, ge=0, le=256, json_schema_extra={"global_only": True})
    collect_dup_dhash: int = Field(12, ge=0, le=256, json_schema_extra={"global_only": True})
    collect_dup_color: float = Field(8.0, ge=0.0, le=255.0, json_schema_extra={"global_only": True})
    collect_dup_aspect: float = Field(0.05, ge=0.0, le=1.0, json_schema_extra={"global_only": True})

    learn_enabled: bool = Field(True, json_schema_extra={"global_only": True})
    learn_profile: str = Field(
        "",
        description="打标用哪套模型预设；全局唯一，不跟群或组合走。",
        json_schema_extra={"global_only": True},
    )
    learn_timeout_s: float = Field(40.0, gt=0.0, json_schema_extra={"global_only": True})
    learn_queue_limit: int = Field(200, ge=1, json_schema_extra={"global_only": True})
    learn_max_per_hour: int = Field(30, ge=0, json_schema_extra={"global_only": True})
    learn_max_per_day: int = Field(100, ge=0, json_schema_extra={"global_only": True})
    learn_max_consecutive_failures: int = Field(5, ge=1, json_schema_extra={"global_only": True})

    send_enabled: bool = True
    send_inject_top_k: int = Field(12, ge=0)
    send_inject_ttl_s: float = Field(600.0, ge=0.0)
    send_pin_slots: int = Field(2, ge=0)
    send_max_per_group_hour: int = Field(6, ge=0)
    send_min_gap_s: float = Field(90.0, ge=0.0)
    send_same_cooldown_s: float = Field(86400.0, ge=0.0)
    send_allow_sticker_only: bool = True
    send_allow_in_ambient: bool = True
    send_still: bool = False
    blocked_words: list[str] = Field(default_factory=list, json_schema_extra={"global_only": True})

    @field_validator("learn_profile", mode="before")
    @classmethod
    def _blank_profile(cls, value: Any) -> Any:
        if value is None:
            return ""
        return value.strip() if isinstance(value, str) else value


class WebSearchConfig(BaseModel):
    """联网搜索与抓取（``web`` 段）：DeepSeek 的 ``/v1/tools/search`` 与 ``/v1/tools/fetch``。

    这两个接口**按成功请求计费**（各 5 元 / 1000 次），所以默认值全部偏向「少花钱」：
    默认关闭、只回摘要不带正文、每小时有总量闸。要打开就显式写 ``enabled: true``
    并填 ``api_key``（DeepSeek 官方 key；**不回落**到 ``llm.api_key``——主模型不一定
    是 DeepSeek，两者没有关系）。

    它不是「让模型随便上网」：工具的回填文本整体包在「外部不可信资料」标记里，
    ``agent/prompt.py::_WEB_BLOCK`` 另有使用规则（何时该搜、用户贴了链接怎么读）。
    """

    enabled: bool = Field(False, description="打开前确认搜索 key 是 DeepSeek 官方的。")
    api_key: str | None = Field(
        None,
        description="搜索专用 DeepSeek key，开启联网时必填。与模型 key 无关，不共用。",
        json_schema_extra={"global_only": True},
    )
    base_url: str = Field(
        "https://api.deepseek.com",
        description="只换域名用（自建代理）；路径固定 /v1/tools。",
        json_schema_extra={"global_only": True},
    )
    # 单次搜索返回几条（1–50，接口上限）
    count: int = Field(5, ge=1, le=50)
    need_content: bool = Field(False, description="更贵更慢，摘要明显不够时才开。")
    timeout_s: float = Field(
        20.0,
        gt=0.0,
        description="含重试，应小于整轮超时。",
        json_schema_extra={"global_only": True},
    )
    max_retries: int = Field(
        2,
        ge=0,
        le=5,
        description="只重试 408 / 429 / 5xx / 超时。",
        json_schema_extra={"global_only": True},
    )
    retry_base_s: float = Field(
        0.6,
        ge=0.0,
        description="指数退避基数，带 0.5–1.5 抖动。",
        json_schema_extra={"global_only": True},
    )
    # 按成功请求 5 元 / 1000 次计费，60 次/小时约 0.3 元/小时。
    quota_per_hour: int = Field(
        60,
        ge=0,
        description="search + fetch 合计，按发起计。0 = 不限，成本会失控。",
        json_schema_extra={"global_only": True},
    )
    max_result_chars: int = Field(6000, ge=500, description="超出按条截断，并告诉模型还剩几条。")
    max_fetch_chars: int = Field(8000, ge=500, description="单次 fetch 的正文长度。")
    allow_fetch: bool = Field(True, description="关掉只留搜索——正文是提示注入风险最高的一路。")
    max_searches_per_turn: int = Field(
        2,
        ge=1,
        le=10,
        description="同一话题换关键词连搜是最大浪费，这道闸比提示词可靠。",
    )
    max_fetches_per_turn: int = Field(2, ge=1, le=10, description="同上。")
    # 窗口别调太大：搜索的价值在于「新」。
    cache_ttl_s: float = Field(
        600.0,
        ge=0.0,
        description="窗口内同一 query 直接复用，不联网不计费。0 = 关。",
        json_schema_extra={"global_only": True},
    )
    cache_max_entries: int = Field(
        32,
        ge=0,
        description="LRU，一条结果约 1–2KB。",
        json_schema_extra={"global_only": True},
    )
    use_env_proxy: bool = Field(
        False,
        description="默认直连；内网地址被代理劫持会 502。",
        json_schema_extra={"global_only": True},
    )

    @field_validator("api_key", mode="after")
    @classmethod
    def _blank_key_to_none(cls, value: str | None) -> str | None:
        """空串归一为 ``None``（未配置）。"""
        return (value or "").strip() or None


class VideoConfig(BaseModel):
    """视频理解（``video`` 段）：只放行为参数与模型预设指向。"""

    enabled: bool = Field(True, description="关掉后不暴露视频理解工具。")
    profile: str = Field(
        "",
        description="视频理解使用的模型预设 id（需支持音视频）；留空则沿用当前会话模型。",
        json_schema_extra={"global_only": True},
    )
    max_duration_s: int = Field(600, ge=1, description="视频档时长上限（秒），超出退回音频档。")
    inline_max_bytes: int = Field(
        14_000_000,
        ge=100_000,
        description="视频/雪碧图原始字节上限（约 14MB，base64 后留余量在 20MB 内）。",
        json_schema_extra={"global_only": True},
    )
    audio_max_bytes: int = Field(
        8_000_000,
        ge=100_000,
        description="音频档原始字节上限，超出退回抽帧档。",
        json_schema_extra={"global_only": True},
    )
    max_per_turn: int = Field(1, ge=1, le=5, description="每轮最多解析几个视频，防止反复重跑。")
    timeout_s: float = Field(
        60.0,
        gt=0.0,
        description="下载与内部模型调用的共享预算（秒），应小于整轮超时。",
        json_schema_extra={"global_only": True},
    )
    cache_ttl_s: float = Field(
        604800.0,
        ge=0.0,
        description="视频摘要缓存有效期（秒，0 = 关闭缓存）。",
        json_schema_extra={"global_only": True},
    )
    cache_max_entries: int = Field(
        50,
        ge=0,
        description="磁盘缓存最大条目数（按最近命中 LRU 淘汰）。",
        json_schema_extra={"global_only": True},
    )
    use_env_proxy: bool = Field(
        False,
        description="默认直连，与 MCP / 联网搜索一致。",
        json_schema_extra={"global_only": True},
    )

    @field_validator("profile", mode="before")
    @classmethod
    def _blank_profile(cls, value: Any) -> Any:
        if value is None:
            return ""
        return value.strip() if isinstance(value, str) else value


class MediaConfig(BaseModel):
    host: str = Field(
        "127.0.0.1",
        description="非 0.0.0.0 可避免启动期的公网 IP 探测。",
        json_schema_extra={"global_only": True},
    )
    port: int = Field(8086, description="框架媒体服务端口。", json_schema_extra={"global_only": True})
    # 由框架下载后再上传（amiyabot>=2.1.5）。
    download_images: bool = Field(
        True,
        description="关掉会退回平台侧下载，内网图只会得到 850026。",
        json_schema_extra={"global_only": True},
    )
    download_timeout: float = Field(
        30.0,
        description="卡片图按需渲染，冷缓存可能超过 10 秒。",
        json_schema_extra={"global_only": True},
    )
    prefetch_images: bool = Field(True, description="工具结果出图链接时先拉一次，与最后一次生成重叠。")


class ImageConfig(BaseModel):
    """用户图片（多模态输入）相关限制。

    图片不进记忆，只在当轮送给模型；这里的上限用于挡住异常大图与滥用。
    """

    enabled: bool = Field(True, description="关掉后收到图片只回一句「看不了图」。")
    max_images: int = Field(4, description="多余的丢弃。")  # 单条消息最多处理几张（多余丢弃）
    max_bytes: int = Field(  # 单张上限 5MB，超过跳过
        5_000_000,
        description="超过直接跳过，不截断（截断的图模型会读错）。",
        json_schema_extra={"global_only": True},
    )
    timeout_s: float = Field(10.0, description="单张图片的下载预算。", json_schema_extra={"global_only": True})
    use_env_proxy: bool = Field(
        False,
        description="默认直连，与 MCP 一致。",
        json_schema_extra={"global_only": True},
    )  # 与 MCP 一致：默认不走环境代理
    fallback_reply: bool = Field(  # 取图失败/关闭时是否回一句「看不了图」
        True,
        description="取图失败或功能关闭时回一句可读的话。",
    )


class LoggingConfig(BaseModel):
    level: str = Field("INFO", description="DEBUG 会打印每条消息的判定细节。")
    # 与框架自己的 logs/running.log 分开写，免得混在一起难 grep。
    file: str = Field("logs/stellar.log", description="留空只打 stdout。")


class WebUIConfig(BaseModel):
    """配置控制台（``webui`` 段）：进程启动后监听一个只读/可写 ``config.yaml`` 的 HTTP 界面。

    默认只绑环回地址：这份界面能手改全部凭据，等于一个「无密码的配置后台」。
    要放到容器外访问就把 ``host`` 改成 ``0.0.0.0``，此时**必须**同时设 ``token``
    （见 ``loader._cross_validate``），否则启动即报错。
    """

    enabled: bool = Field(True, description="关掉后进程不再监听这个页面。")
    host: str = Field("127.0.0.1", description="只给本机用就留 127.0.0.1；容器外访问写 0.0.0.0，并必须设口令。")
    port: int = Field(8787, ge=1, le=65535, description="打开 http://<地址>:<端口> 进入本页。")
    token: str = Field("", description="非空时进页面要输一次；绑定 0.0.0.0 时必填。")
    backup_dir: str = Field(
        "",
        description=(
            "保存前留一份 config.yaml.bak。"
            "留空 = 与配置文件同目录；容器里单文件挂载时同目录不持久化，建议指向挂载卷。"
        ),
    )
    record_capacity: int = Field(
        500,
        ge=0,
        le=5000,
        description="内存里保留最近多少条回复记录；0 = 不记录。条数越多，翻得越久，内存占用也越高。",
    )
    # 记录里有完整的提示词与工具入参，别指向会被公开读到的目录。
    record_file: str = Field(
        "data/reply-log.jsonl",
        description="JSONL 追加写，按大小轮转；留空 = 只存内存，重启即丢。容器里请指向挂载卷。",
    )
    chat_capacity: int = Field(
        300,
        ge=0,
        le=2000,
        description="每个群在内存里保留最近多少条聊天记录；0 = 不记录（「聊天记录」页签显示已关闭）。",
    )
    # 记的是群里的原话（包括 bot 没参与的那些），同样只给本机看。
    chat_file: str = Field(
        "data/chat-log.jsonl",
        description="聊天记录归档（JSONL 追加写，按大小轮转）；留空 = 只存内存，重启即丢。",
    )


# 云端两个 provider 的默认端点；空 base_url 时按 provider 取。
# amiya 是部署方自建的服务，没有可内置的公共地址，base_url 必填。
TTS_DEFAULT_BASE_URLS: dict[str, str] = {
    "deepseek": "https://api.deepseek.com",
    "modelverse": "https://api.modelverse.cn",
}


class TTSConfig(BaseModel):
    """语音合成（``tts`` 段）：云端 DeepSeek、自建 Amiya-TTS（GPT-SoVITS）、IndexTTS-2.5。

    只有用户明确要听时合成，不是回复格式。``max_chars`` 是硬闸：
    超长先截，不为一条回复付几百字朗读费。
    """

    # 默认关：云端按字符计费，自建服务按算力，都不该在没人确认成本时自动打开
    enabled: bool = False
    # deepseek：云端 /v1/tools/tts；amiya：自建 GPT-SoVITS 服务（POST /tts）；
    # modelverse：IndexTTS-2.5 异步任务（submit → status → 下载）
    provider: Literal["deepseek", "amiya", "modelverse"] = Field(
        "deepseek", json_schema_extra={"global_only": True}
    )
    # 云端必填（loader 会拦）；自建服务不鉴权，留空即可
    api_key: str | None = Field(None, json_schema_extra={"global_only": True})
    # 云端 provider 留空取默认端点（见 ``effective_base_url``）；amiya 必填
    base_url: str = Field("", json_schema_extra={"global_only": True})
    # deepseek: stella / tide；modelverse: 预设或自建音色 ID（amiya 不用这两个字段）
    voice_id: str = "stella"
    # modelverse 的音色来源：preset 平台预设，custom 用参考音登记的自建音色
    voice_source: Literal["preset", "custom"] = "preset"
    # modelverse：ZH / EN / JA / ES / AR；语速 0.5–2
    language: str = "ZH"
    speed: float = Field(1.0, ge=0.5, le=2.0)
    # provider=amiya 的参考音（相对服务端工作目录）与它的逐字文本
    ref_audio_path: str = Field("", json_schema_extra={"global_only": True})
    prompt_text: str = Field("", json_schema_extra={"global_only": True})
    billing_per_10k_chars: float | None = Field(
        None,
        ge=0,
        allow_inf_nan=False,
        description="元/万计费字符，留空回落到内置价格表。",
        json_schema_extra={"global_only": True},
    )
    # 单次合成的字符上限（DeepSeek 侧上限是 1 万计费字符，汉字算 2 个）
    max_chars: int = Field(500, ge=0)
    # 主动接话改用语音（替代文字）的概率；0 = 关闭
    proactive_voice_prob: float = Field(0.3, ge=0.0, le=1.0)
    timeout_s: float = Field(30.0, gt=0, json_schema_extra={"global_only": True})

    @property
    def effective_base_url(self) -> str:
        """实际端点：显式填了就用它，否则按 provider 取默认（amiya 没有默认）。"""
        if (self.base_url or "").strip():
            return self.base_url.strip()
        return TTS_DEFAULT_BASE_URLS.get(self.provider, "")

    @field_validator("api_key", mode="after")
    @classmethod
    def _blank_key_to_none(cls, value: str | None) -> str | None:
        """空串归一为 ``None``（未配置）。"""
        return (value or "").strip() or None


class SystemConfig(BaseModel):
    allow_expense_query: bool = Field(
        False, description="允许机器人查询当前群或当前私聊的累计费用，不暴露 Key 或调用用途。",
    )


class BehaviorConfig(BaseModel):
    """``config.yaml`` 的全部行为参数（缺字段自动取默认值）。"""

    system: SystemConfig = Field(default_factory=SystemConfig)
    bot: BotConfig = Field(default_factory=BotConfig)
    ambient: AmbientConfig = Field(default_factory=AmbientConfig)
    style: StyleConfig = Field(default_factory=StyleConfig)
    groupkb: GroupKBConfig = Field(default_factory=GroupKBConfig)
    stickers: StickerConfig = Field(default_factory=StickerConfig)
    web: WebSearchConfig = Field(default_factory=WebSearchConfig)
    video: VideoConfig = Field(default_factory=VideoConfig)
    mcp: MCPSection = Field(default_factory=MCPSection)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    concurrency: ConcurrencyConfig = Field(default_factory=ConcurrencyConfig)
    reply: ReplyConfig = Field(default_factory=ReplyConfig)
    images: ImageConfig = Field(default_factory=ImageConfig)
    media: MediaConfig = Field(default_factory=MediaConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    webui: WebUIConfig = Field(default_factory=WebUIConfig)


@dataclass(frozen=True)
class Settings:
    """组合后的全局配置：其余模块只依赖它（凭据 + 行为 + 模型配置）。"""

    secrets: Secrets
    behavior: BehaviorConfig
    # 没有 ``profiles`` 段时为空表：默认模型就是顶层 ``llm``
    profiles: ProfilesSection = field(default_factory=ProfilesSection)
    # 插件入口决定哪些 Python 代码能在进程内执行，只从启动清单加载。
    plugins: PluginsSection = field(default_factory=PluginsSection)

    @property
    def accounts(self) -> list[BotAccount]:
        """运行期读取的账号列表（兼容单账号写法，永远按 ``secrets.accounts`` 遍历）。"""
        return self.secrets.accounts

    def account_of(self, account_id: str) -> BotAccount | None:
        """按 id 取账号；空 id 或找不到返回 ``None``。"""
        target = (account_id or "").strip()
        if not target:
            return None
        for account in self.secrets.accounts:
            if account.id == target:
                return account
        return None

    def profile_of(self, profile_id: str) -> LLMProfile | None:
        """按 id 取模型配置。"""
        return self.profiles.find(profile_id)

    def resolve_llm(self, profile_id: str = "") -> LLMConfig:
        """把模型预设解析成**可直接建客户端**的模型参数。

        ``profile_id`` 留空表示顶层 ``llm``——它是所有路由的最后一道网，
        不跟着「生效组合」变。模型预设没填 ``api_key`` 时复用顶层 key。
        """
        item = self.profile_of(profile_id)
        if item is None:
            return self.behavior.llm
        if (item.llm.api_key or "").strip():
            return item.llm
        return item.llm.model_copy(update={"api_key": self.behavior.llm.api_key})

    def default_llm(self) -> LLMConfig:
        """默认模型（``llm`` 段）：所有路由的最后一道网，只能在这一处配置。"""
        return self.behavior.llm

    def llm_for_group(self, group_id: str) -> tuple[str, LLMConfig]:
        """返回 ``(模型预设 id, 模型参数)``；未绑定返回生效组合的 chat。"""
        profile_id = self.profiles.chat_profile(group_id)
        return profile_id, self.resolve_llm(profile_id)

    def profile_for_role(self, role: str) -> str:
        """角色对应的模型预设 id；未绑定返回空串。

        角色值来自**默认组合**（``profiles.active``）；组合没写这个角色就直接用
        默认模型——后台任务不该因为换了一套对话组合就被顺带换走。
        表情包打标不是角色：它固定在 ``stickers.learn_profile``。
        """
        return self.profiles.base_roles().get(role)

    def llm_for_role(self, role: str) -> LLMConfig:
        """角色对应模型参数；未绑定或指向不存在的 id 都退回默认模型。"""
        profile_id = self.profile_for_role(role)
        return self.resolve_llm(profile_id) if profile_id else self.behavior.llm

    def active_preset_name(self) -> str:
        """默认组合的显示名；没配时说明用的是默认模型。"""
        return self.profiles.preset_name(self.profiles.active)

    def presets_in_use(self) -> set[str]:
        """被角色或群绑定引用到的预设 id（装配时只为这些建客户端）。"""
        return self.profiles.presets_in_use()

    def profile_name(self, profile_id: str) -> str:
        """模型预设显示名；空 id 是「默认模型」，找不到 id 时原样回显。"""
        if not profile_id:
            return "默认模型"
        item = self.profile_of(profile_id)
        if item is None:
            return profile_id
        return item.name or item.id

    def enabled_servers(self) -> list[ServerConfig]:
        """返回已启用的服务端列表（保持 YAML 顺序）。"""
        return [server for server in self.behavior.mcp.servers if server.enabled]

    def server_timeouts(self) -> dict[str, float]:
        """返回 ``{server_name: 单次工具调用超时（秒）}``。"""
        return {server.name: server.timeout_ms / 1000.0 for server in self.behavior.mcp.servers}


def section_model(section: str) -> type[BaseModel] | None:
    """按段名取对应的 pydantic 配置模型（未知段返回 ``None``）。"""
    info = BehaviorConfig.model_fields.get(section)
    annotation = info.annotation if info is not None else None
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def is_global_only_field(model: type[BaseModel], key: str) -> bool:
    """该字段是否被定义为仅全局配置（不允许按群覆盖）。"""
    info = model.model_fields.get(key)
    if info is None:
        return True
    extra = info.json_schema_extra
    return isinstance(extra, dict) and bool(extra.get("global_only"))


def overridable_sections() -> tuple[str, ...]:
    """从 ``BehaviorConfig`` 自动枚举可按群覆盖的配置段。"""
    return tuple(
        name
        for name in BehaviorConfig.model_fields
        if name not in GLOBAL_ONLY_SECTIONS and section_model(name) is not None
    )


def tts_provider_overridable_fields(provider: str) -> frozenset[str]:
    """给定 TTS 服务商时，该服务商允许按群覆盖的字段名集合。"""
    supported = _TTS_PROVIDER_SUPPORTED.get(provider, frozenset())
    model = TTSConfig
    return frozenset(
        key
        for key in model.model_fields
        if not is_global_only_field(model, key)
        and (key not in _TTS_PROVIDER_SPECIFIC_FIELDS or key in supported)
    )


def overridable_fields(section: str, *, tts_provider: str | None = None) -> tuple[str, ...]:
    """从配置模型自动枚举某段可按群覆盖的字段（与校验、控制台共用边界）。"""
    if section in GLOBAL_ONLY_SECTIONS:
        return ()
    model = section_model(section)
    if model is None:
        return ()
    if section == "tts" and tts_provider is not None:
        allowed = tts_provider_overridable_fields(tts_provider)
        return tuple(key for key in model.model_fields if key in allowed)
    return tuple(key for key in model.model_fields if not is_global_only_field(model, key))
