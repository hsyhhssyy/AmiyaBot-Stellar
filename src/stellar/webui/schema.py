"""配置控制台的字段表：界面上的分组、标签、单位、范围与控件类型。

单一职责：**描述** ``BehaviorConfig`` 与 ``Secrets`` 的字段怎么呈现，不负责读写。
默认值、类型与约束直接取自 pydantic 模型（``model_fields`` / ``model_dump``），
说明文字取自模型字段的 ``Field(description=...)``——三者都只在 ``models.py`` 写一处。
``tests/test_webui.py`` 锁着「schema 覆盖了全部模型字段」这条。
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any

from pydantic import BaseModel

from stellar.config.models import (
    AgentConfig,
    AmbientConfig,
    BotConfig,
    ConcurrencyConfig,
    GroupKBConfig,
    ImageConfig,
    LLMConfig,
    LoggingConfig,
    MCPSection,
    MediaConfig,
    MemoryConfig,
    ReplyConfig,
    Secrets,
    ServerConfig,
    StickerConfig,
    StyleConfig,
    SystemConfig,
    TTSConfig,
    VideoConfig,
    WebSearchConfig,
    WebUIConfig,
    overridable_fields,
    overridable_sections,
)


@dataclass(frozen=True)
class Field:
    """一个可编辑字段的呈现元数据（说明文字不在这里，见 :func:`_description`）。"""

    key: str
    label: str
    # 留空表示按默认值推断：bool/int/float/tags/json/str
    kind: str = ""
    unit: str = ""
    min: float | None = None
    max: float | None = None
    step: float | None = None
    options: tuple[str, ...] = ()
    # 与 options 一一对应的显示名；缺省时原样显示值
    option_labels: tuple[str, ...] = ()
    # 选项来自运行时数据而不是配置枚举：目前只有 ``profiles``（模型配置 ID 列表）
    options_from: str = ""
    # 选项文案较长时固定用下拉，避免分段按钮撑出字段列
    dropdown: bool = False
    # 仅当同段某字段等于给定值时才显示：("provider", "deepseek")
    show_if: tuple[str, str] | None = None
    advanced: bool = False
    required: bool = False
    mono: bool = False
    # 长文本（URL / 路径 / 代理）占满整行：半列放不下，右侧还会空一大块
    wide: bool = False
    placeholder: str = ""
    # 多行文本（每行一个值）与标签编辑器的切换用 kind 表达，这里只留一个钩子
    extra: dict[str, Any] = dc_field(default_factory=dict)


@dataclass(frozen=True)
class Section:
    """一个配置段（左侧导航的一项、主区的一张卡）。"""

    id: str
    title: str
    fields: tuple[Field, ...]
    # 留空：标题已经说明这张卡是什么，副标题只在确有补充时才用
    kicker: str = ""
    # ``servers`` 表示这张卡渲染成「服务端列表」而不是普通表单
    widget: str = "form"


# ---------------------------------------------------------------------------
# 段与字段
# ---------------------------------------------------------------------------

SECRETS = Section(
    id="secrets",
    title="QQ 凭据",
    fields=(
        Field("qq_appid", "QQ AppID", kind="str", mono=True, required=True),
        Field(
            "qq_client_secret",
            "AppSecret",
            kind="secret",
            required=True,
        ),
        Field(
            "qq_token",
            "QQ Token",
            kind="secret",
            advanced=True,
        ),
        Field(
            "accounts",
            "机器人账号列表（多账号）",
            kind="json",
            wide=True,
            advanced=True,
        ),
    ),
)

WEBUI = Section(
    id="webui",
    title="控制台",
    fields=(
        Field("enabled", "启用控制台"),
        Field(
            "host",
            "监听地址",
            kind="str",
            mono=True,
        ),
        Field("port", "端口", kind="int", min=1, max=65535),
        Field(
            "token",
            "访问口令",
            kind="secret",
            advanced=True,
        ),
        Field(
            "backup_dir",
            "备份目录",
            kind="str",
            mono=True,
            advanced=True,
        ),
        Field(
            "record_capacity",
            "回复记录条数",
            kind="int",
            min=0,
            max=5000,
            advanced=True,
        ),
        Field(
            "record_file",
            "记录归档文件",
            kind="str",
            mono=True,
            advanced=True,
        ),
        Field(
            "chat_capacity",
            "聊天记录条数",
            kind="int",
            min=0,
            max=2000,
            advanced=True,
        ),
        Field(
            "chat_file",
            "聊天记录归档",
            kind="str",
            mono=True,
            advanced=True,
        ),
    ),
)

BOT = Section(
    id="bot",
    title="触发",
    fields=(
        Field("prefix", "统一前缀", kind="str", mono=True),
        Field(
            "ignore_bots",
            "忽略其它机器人",
            advanced=True,
        ),
        Field(
            "loop_guard_limit",
            "连续点名熔断",
            kind="int",
            min=0,
            unit="次",
            advanced=True,
        ),
    ),
)

AMBIENT = Section(
    id="ambient",
    title="旁听与接话",
    fields=(
        Field("enabled", "启用旁听"),
        Field(
            "observe_only",
            "只观察不发言",
        ),
        Field("observe_follow_style", "观察期跟随群风格"),
        Field("observe_min_messages", "观察期消息数", kind="int", min=0, unit="条"),
        Field("window_size", "旁听窗口", kind="int", min=2, unit="条"),
        Field(
            "persist",
            "重启后恢复",
            advanced=True,
        ),
        Field(
            "dir",
            "存储目录",
            kind="str",
            mono=True,
            advanced=True,
        ),
        Field(
            "quiet_gap_s",
            "话轮静默",
            kind="float",
            min=0,
            step=1,
            unit="秒",
        ),
        Field("min_window_messages", "最少消息数", kind="int", min=2, unit="条"),
        Field(
            "cooldown_s",
            "发言冷却",
            kind="float",
            min=0,
            step=60,
            unit="秒",
        ),
        Field(
            "quota_per_hour",
            "每小时上限",
            kind="int",
            min=0,
            unit="条",
        ),
        Field(
            "quota_per_day", "每天上限", kind="int", min=0, unit="条"
        ),
        Field(
            "quiet_hours",
            "免打扰时段",
            kind="tags",
            placeholder="HH:MM-HH:MM",
        ),
        Field(
            "silence_s",
            "静默时长",
            kind="float",
            min=0,
            step=60,
            unit="秒",
        ),
        Field(
            "join_confidence",
            "接话阈值",
            kind="float",
            min=0,
            max=1,
            step=0.01,
        ),
        Field(
            "addressed_confidence",
            "提到名字阈值",
            kind="float",
            min=0,
            max=1,
            step=0.01,
            advanced=True,
        ),
        Field(
            "max_speak_ratio",
            "参与率上限",
            kind="float",
            min=0,
            max=1,
            step=0.01,
            advanced=True,
        ),
        Field(
            "ratio_window_s",
            "参与率窗口",
            kind="float",
            min=0,
            step=60,
            unit="秒",
            advanced=True,
        ),
        Field(
            "ratio_min_messages",
            "参与率样本下限",
            kind="int",
            min=0,
            unit="条",
            advanced=True,
        ),
        Field(
            "max_reply_chain",
            "「回我」连击上限",
            kind="int",
            min=0,
            unit="句",
            advanced=True,
        ),
        Field(
            "reply_min_gap_s",
            "「回我」最小间隔",
            kind="float",
            min=0,
            step=30,
            unit="秒",
            advanced=True,
        ),
        Field(
            "reply_window_s",
            "「回我」判定窗口",
            kind="float",
            min=0,
            step=30,
            unit="秒",
            advanced=True,
        ),
        Field(
            "cold_window_s",
            "冷场观察",
            kind="float",
            min=0,
            step=30,
            unit="秒",
            advanced=True,
        ),
        Field(
            "cold_decay_ratio", "冷场衰减", kind="float", min=0, max=1, step=0.05, advanced=True
        ),
        Field(
            "willingness_floor",
            "意愿下限",
            kind="float",
            min=0,
            max=1,
            step=0.05,
            advanced=True,
        ),
        Field("max_groups", "最多旁听群数", kind="int", min=1, unit="个", advanced=True),
        Field("reply_max_chars", "接话长度上限", kind="int", min=1, unit="字"),
        Field(
            "image_window", "接话找图窗口", kind="int", min=0, unit="条", advanced=True
        ),
        Field("max_images", "接话最多带图", kind="int", min=0, unit="张", advanced=True),
        Field(
            "budget_s", "主动路径总预算", kind="float", min=1, step=5, unit="秒"
        ),
        Field(
            "context_window_s",
            "上下文回补窗口",
            kind="float",
            min=0,
            step=60,
            unit="秒",
        ),
        Field("context_chars", "上下文块上限", kind="int", min=0, unit="字"),
        Field("judge_enabled", "灰区判官"),
        Field(
            "judge_min_score",
            "灰区下界",
            kind="float",
            min=0,
            max=1,
            step=0.01,
            advanced=True,
        ),
        Field(
            "judge_max_score",
            "灰区上界",
            kind="float",
            min=0,
            max=1,
            step=0.01,
            advanced=True,
        ),
        Field(
            "judge_timeout_s",
            "判官超时",
            kind="float",
            min=0,
            step=1,
            unit="秒",
            advanced=True,
        ),
        Field("suppress_multi_party", "多人接力抑制", advanced=True),
        Field(
            "multi_party_gap_s",
            "接力间隔",
            kind="float",
            min=0,
            step=1,
            unit="秒",
            advanced=True,
        ),
        Field(
            "names",
            "隐性 @ 名字",
            kind="tags",
        ),
        Field(
            "question_bonus_scale",
            "为什么加成倍率",
            kind="float",
            min=0,
            max=1.5,
            step=0.05,
            advanced=True,
        ),
        Field(
            "join_score_overrides",
            "接话信号加分覆盖",
            kind="json",
            advanced=True,
        ),
        Field("self_tune_enabled", "允许工具调参", advanced=True),
        Field(
            "self_tune_max_step",
            "工具调参单步上限",
            kind="float",
            min=0.01,
            max=1,
            step=0.05,
            advanced=True,
        ),
        Field(
            "self_tune_cooldown_s",
            "工具调参冷却",
            kind="float",
            min=0,
            step=60,
            unit="秒",
            advanced=True,
        ),
        Field(
            "self_tune_min_reporters",
            "调参最少反馈人数",
            kind="int",
            min=1,
            unit="人",
            advanced=True,
        ),
    ),
)

# 系统配置里只留「进程级」的旁听参数；开口频率与时机按群配，见群聊管理页。
AMBIENT_GLOBAL = Section(
    id="ambient",
    title="旁听存储",
    fields=(
        Field("window_size", "旁听窗口", kind="int", min=2, unit="条"),
        Field("persist", "重启后恢复"),
        Field("dir", "存储目录", kind="str", mono=True, advanced=True),
        Field("max_groups", "最多旁听群数", kind="int", min=1, unit="个"),
    ),
)

REPLY = Section(
    id="reply",
    title="回复形态",
    fields=(
        Field("max_chars", "单条字数上限", kind="int", min=200, unit="字"),
        Field("chunk_interval_s", "分条间隔", kind="float", min=0, step=0.1, unit="秒"),
        Field("max_images", "自动转图上限", kind="int", min=0, unit="张"),
        Field("buttons_enabled", "内联按钮"),
        Field(
            "button_columns", "每行按钮数", kind="int", min=1, max=5, unit="个"
        ),
        Field("button_max", "按钮总数上限", kind="int", min=1, max=25, unit="个"),
        Field("button_owner_only", "按钮只给本人"),
        Field(
            "button_ttl_s",
            "按钮有效期",
            kind="float",
            min=0,
            step=60,
            unit="秒",
            advanced=True,
        ),
        Field(
            "proactive_followups",
            "后续分条走主动消息",
            advanced=True,
        ),
    ),
)

LLM = Section(
    id="llm",
    title="模型参数",
    fields=(
        Field(
            "provider",
            "协议",
            kind="select",
            options=("openai", "anthropic", "responses", "gemini"),
            option_labels=("OpenAI", "Anthropic", "Responses", "Gemini"),
        ),
        Field("api_key", "模型 API Key", kind="secret", required=True),
        Field(
            "base_url",
            "模型端点",
            kind="str",
            mono=True,
            placeholder="https://api.openai.com/v1",
        ),
        Field(
            "model",
            "模型名",
            kind="str",
            mono=True,
            required=True,
        ),
        Field(
            "vision_model",
            "视觉模型",
            kind="str",
            mono=True,
            advanced=True,
        ),
        Field(
            "temperature", "温度", kind="float", min=0, max=2, step=0.1
        ),
        Field(
            "max_tokens", "生成上限", kind="int", min=0, unit="token"
        ),
        Field("timeout_s", "单次超时", kind="float", min=1, step=5, unit="秒"),
        Field("max_retries", "重试次数", kind="int", min=0, unit="次"),
        Field(
            "retry_base_s",
            "退避基数",
            kind="float",
            min=0,
            step=0.1,
            unit="秒",
            advanced=True,
        ),
        Field(
            "thinking",
            "思考开关",
            kind="select",
            options=("", "enabled", "disabled"),
        ),
        Field(
            "reasoning_effort",
            "思考强度",
            kind="select",
            options=("", "low", "high", "max"),
        ),
        Field(
            "join_thinking",
            "接话思考开关",
            kind="select",
            options=("", "enabled", "disabled"),
            advanced=True,
        ),
        Field(
            "join_reasoning_effort",
            "接话思考强度",
            kind="select",
            options=("", "low", "high", "max"),
            advanced=True,
        ),
        Field(
            "stop_sequences",
            "停止序列",
            kind="lines",
            advanced=True,
        ),
        Field(
            "extra_body",
            "额外请求字段",
            kind="json",
            advanced=True,
        ),
        Field(
            "proxy_enabled",
            "启用出网代理",
            advanced=True,
        ),
        Field(
            "proxy",
            "出网代理",
            kind="str",
            mono=True,
            advanced=True,
        ),
        Field(
            "cache",
            "复用提示词缓存",
            show_if=("provider", "gemini"),
            advanced=True,
        ),
        Field(
            "cache_ttl_s",
            "缓存有效期",
            kind="float",
            min=60,
            step=600,
            unit="秒",
            show_if=("provider", "gemini"),
            advanced=True,
        ),
        Field(
            "billing_cache_hit", "缓存命中输入单价",
            kind="float", min=0, step=0.000001, advanced=True, unit="元/百万 Token",
        ),
        Field(
            "billing_cache_miss", "缓存未命中输入单价",
            kind="float", min=0, step=0.000001, advanced=True, unit="元/百万 Token",
        ),
        Field("billing_output", "输出单价", kind="float", min=0, step=0.000001, advanced=True, unit="元/百万 Token"),
        Field(
            "billing_offpeak_cache_hit", "空闲缓存命中输入单价",
            kind="float", min=0, step=0.000001, advanced=True, unit="元/百万 Token",
        ),
        Field(
            "billing_offpeak_cache_miss", "空闲缓存未命中输入单价",
            kind="float", min=0, step=0.000001, advanced=True, unit="元/百万 Token",
        ),
        Field(
            "billing_offpeak_output", "空闲输出单价",
            kind="float", min=0, step=0.000001, advanced=True, unit="元/百万 Token",
        ),
        Field("billing_peak_hours", "高峰时段（北京时间）", kind="str", advanced=True),
        Field("billing_peak_days", "高峰星期", kind="str", advanced=True),
    ),
)

# 「模型配置」编辑弹窗只放影响模型行为的字段；stop_sequences / extra_body / join_*
# 这类手写字段不在界面上出现，但保存时会原样保留（服务端按 id 合并）。
PROFILE_FIELD_KEYS: tuple[str, ...] = (
    "provider",
    "api_key",
    "base_url",
    "model",
    "vision_model",
    "temperature",
    "max_tokens",
    "thinking",
    "reasoning_effort",
    "timeout_s",
    "max_retries",
    "proxy_enabled",
    "proxy",
    "cache",
    "cache_ttl_s",
    "billing_cache_hit",
    "billing_cache_miss",
    "billing_output",
    "billing_offpeak_cache_hit",
    "billing_offpeak_cache_miss",
    "billing_offpeak_output",
    "billing_peak_hours",
    "billing_peak_days",
)

PROFILE_FIELDS: tuple[Field, ...] = tuple(item for item in LLM.fields if item.key in PROFILE_FIELD_KEYS)

MCP = Section(
    id="mcp",
    title="知识库",
    fields=(
        Field(
            "auth_token",
            "鉴权 Token",
            kind="secret",
            advanced=True,
        ),
    ),
    widget="servers",
)

WEB = Section(
    id="web",
    title="联网搜索",
    fields=(
        Field("enabled", "启用联网"),
        Field("api_key", "DeepSeek 搜索 API Key", kind="secret"),
        Field("base_url", "搜索端点", kind="str", mono=True, wide=True),
        Field("count", "单次条数", kind="int", min=1, max=50, unit="条"),
        Field("need_content", "带回网页正文"),
        Field("timeout_s", "单次预算", kind="float", min=1, step=5, unit="秒"),
        Field(
            "max_retries",
            "重试次数",
            kind="int",
            min=0,
            max=5,
            unit="次",
            advanced=True,
        ),
        Field(
            "retry_base_s",
            "退避基数",
            kind="float",
            min=0,
            step=0.1,
            unit="秒",
            advanced=True,
        ),
        Field(
            "quota_per_hour",
            "每小时上限",
            kind="int",
            min=0,
            unit="次",
        ),
        Field(
            "max_result_chars",
            "回填文本上限",
            kind="int",
            min=500,
            unit="字",
            advanced=True,
        ),
        Field(
            "max_fetch_chars", "抓取正文上限", kind="int", min=500, unit="字", advanced=True
        ),
        Field("allow_fetch", "允许抓正文"),
        Field(
            "max_searches_per_turn",
            "单轮搜索次数",
            kind="int",
            min=1,
            max=10,
            unit="次",
        ),
        Field("max_fetches_per_turn", "单轮抓取次数", kind="int", min=1, max=10, unit="次"),
        Field(
            "cache_ttl_s",
            "结果缓存",
            kind="float",
            min=0,
            step=60,
            unit="秒",
        ),
        Field(
            "cache_max_entries", "缓存条目上限", kind="int", min=0, unit="条", advanced=True
        ),
        Field("use_env_proxy", "走环境代理", advanced=True),
    ),
)

VIDEO = Section(
    id="video",
    title="视频理解",
    fields=(
        Field("enabled", "启用视频理解"),
        Field("profile", "理解模型", kind="select", options_from="profiles", dropdown=True),
        Field("max_duration_s", "视频档时长上限", kind="int", min=1, step=60, unit="秒"),
        Field(
            "inline_max_bytes",
            "视频/雪碧图字节上限",
            kind="int",
            min=100000,
            unit="字节",
            advanced=True,
        ),
        Field(
            "audio_max_bytes",
            "音频字节上限",
            kind="int",
            min=100000,
            unit="字节",
            advanced=True,
        ),
        Field("max_per_turn", "单轮视频上限", kind="int", min=1, max=5, unit="个"),
        Field("timeout_s", "单次预算", kind="float", min=1, step=5, unit="秒"),
        Field(
            "cache_ttl_s",
            "摘要缓存",
            kind="float",
            min=0,
            step=3600,
            unit="秒",
            advanced=True,
        ),
        Field(
            "cache_max_entries",
            "缓存条目上限",
            kind="int",
            min=0,
            unit="条",
            advanced=True,
        ),
        Field("use_env_proxy", "走环境代理", advanced=True),
    ),
)

STYLE = Section(
    id="style",
    title="群风格",
    fields=(
        Field("enabled", "启用风格适应"),
        Field("dir", "档案目录", kind="str", mono=True, wide=True),
        Field("min_messages", "观察期条数", kind="int", min=1, unit="条"),
        Field("full_after_messages", "完整曝光条数", kind="int", min=1, unit="条"),
        Field("distill_every", "归纳间隔", kind="int", min=1, unit="条"),
        Field(
            "min_interval_s",
            "归纳最小间隔",
            kind="float",
            min=0,
            step=300,
            unit="秒",
        ),
        Field(
            "window_size", "样本窗口", kind="int", min=20, unit="条", advanced=True
        ),
        Field(
            "sample_messages",
            "单次抽样条数",
            kind="int",
            min=5,
            unit="条",
            advanced=True,
        ),
        Field(
            "budget_chars", "语料字数预算", kind="int", min=500, unit="字", advanced=True
        ),
        Field(
            "max_chars_per_msg",
            "单条样本上限",
            kind="int",
            min=20,
            unit="字",
            advanced=True,
        ),
        Field(
            "timeout_s",
            "归纳超时",
            kind="float",
            min=1,
            step=5,
            unit="秒",
            advanced=True,
        ),
        Field(
            "decay",
            "特征衰减",
            kind="float",
            min=0,
            max=1,
            step=0.05,
            advanced=True,
        ),
        Field("min_support", "特征权重门槛", kind="float", min=0, step=0.1, advanced=True),
        Field(
            "max_traits",
            "每桶特征上限",
            kind="int",
            min=1,
            max=10,
            unit="条",
            advanced=True,
        ),
        Field(
            "block_max_chars",
            "注入块上限",
            kind="int",
            min=200,
            max=2000,
            unit="字",
            advanced=True,
        ),
        Field("max_groups", "最多档案数", kind="int", min=1, unit="个", advanced=True),
        Field(
            "blocked_words",
            "硬拦截词",
            kind="lines",
            advanced=True,
        ),
        Field("join_score_enabled", "学习接话信号加分"),
        Field(
            "join_score_min_samples",
            "信号学习最小样本",
            kind="int",
            min=3,
            unit="条",
            advanced=True,
        ),
        Field(
            "join_score_max_samples_per_distill",
            "单轮信号抽样上限",
            kind="int",
            min=1,
            max=30,
            unit="条",
            advanced=True,
        ),
    ),
)

GROUPKB = Section(
    id="groupkb",
    title="群记忆",
    fields=(
        Field("enabled", "启用群记忆"),
        Field("dir", "归档目录", kind="str", mono=True, wide=True),
        Field("min_messages", "最少消息数", kind="int", min=3, unit="条"),
        Field("distill_every", "归纳间隔", kind="int", min=3, unit="条"),
        Field("min_interval_s", "归纳最小间隔", kind="float", min=0, step=300, unit="秒"),
        Field(
            "idle_gap_s",
            "话题结束静默",
            kind="float",
            min=0,
            step=30,
            unit="秒",
        ),
        Field(
            "window_size", "样本窗口", kind="int", min=20, unit="条", advanced=True
        ),
        Field(
            "sample_messages",
            "单次抽样条数",
            kind="int",
            min=5,
            unit="条",
            advanced=True,
        ),
        Field(
            "budget_chars", "语料字数预算", kind="int", min=500, unit="字", advanced=True
        ),
        Field(
            "max_chars_per_msg",
            "单条样本上限",
            kind="int",
            min=20,
            unit="字",
            advanced=True,
        ),
        Field("timeout_s", "归纳超时", kind="float", min=1, step=5, unit="秒", advanced=True),
        Field("max_notes", "每群记忆上限", kind="int", min=1, unit="条", advanced=True),
        Field(
            "max_age_days",
            "记忆保留天数",
            kind="float",
            min=1,
            step=10,
            unit="天",
            advanced=True,
        ),
        Field("max_groups", "最多档案数", kind="int", min=1, unit="个", advanced=True),
        Field("inject_recent", "总是带最近几条", kind="int", min=0, max=5, unit="条"),
        Field(
            "inject_top_k", "相关记忆条数", kind="int", min=0, max=5, unit="条"
        ),
        Field(
            "inject_recent_hours",
            "「最近」窗口",
            kind="float",
            min=0,
            step=12,
            unit="小时",
        ),
        Field(
            "block_max_chars",
            "注入块上限",
            kind="int",
            min=200,
            max=2000,
            unit="字",
            advanced=True,
        ),
        Field(
            "recency_half_life_days",
            "新鲜度半衰期",
            kind="float",
            min=1,
            step=1,
            unit="天",
            advanced=True,
        ),
        Field(
            "min_score", "相关性门槛", kind="float", min=0, max=1, step=0.01, advanced=True
        ),
        Field("reset_admin_only", "重置仅管理员"),
        Field("blocked_words", "硬拦截词", kind="lines", advanced=True),
    ),
)

STICKERS = Section(
    id="stickers",
    title="表情包",
    # 顺序按「控件类型」排：开关成对、输入框成对。两列网格里一行两个同类型控件，
    # 才不会出现「左输入框右开关」的参差；开关之间夹一行数字会让整页看着错位。
    fields=(
        Field("enabled", "启用表情包"),
        Field("collect_enabled", "自动收集"),
        Field("collect_faces", "收集 QQ 动画表情"),
        Field("learn_enabled", "自动学习"),
        Field("send_enabled", "允许发送"),
        Field("send_allow_sticker_only", "允许仅发表情"),
        Field("send_allow_in_ambient", "主动接话可发表情"),
        Field("send_still", "发送静态首帧"),
        Field("max_items", "库存上限", min=1, unit="张"),
        Field("collect_max_per_group_hour", "每群每小时收集上限", min=0, unit="张"),
        Field("collect_max_per_day", "每天收集上限", min=0, unit="张"),
        Field("learn_max_per_hour", "每小时学习上限", min=0, unit="张"),
        Field("learn_max_per_day", "每天学习上限", min=0, unit="张"),
        Field("send_max_per_group_hour", "每群每小时发送上限", min=0, unit="张"),
        Field("send_min_gap_s", "同群发送间隔", min=0, unit="秒"),
        Field("learn_profile", "学习（打标）模型", kind="select", options_from="profiles"),
        Field("dir", "存储目录", mono=True, wide=True),
        Field("collect_exclude_groups", "不收集的群", kind="lines", wide=True),
        Field("collect_concurrency", "收集并发上限", min=1, advanced=True),
        Field("collect_affinity", "统计群内使用频率", advanced=True),
        Field("collect_affinity_max", "每群每小时频率统计上限", min=0, unit="张", advanced=True),
        Field("collect_dup_phash", "pHash 最大距离", min=0, max=256, advanced=True),
        Field("collect_dup_dhash", "dHash 最大距离", min=0, max=256, advanced=True),
        Field("collect_dup_color", "最大平均色差", min=0, max=255, advanced=True),
        Field("collect_dup_aspect", "最大相对宽高比差", min=0, max=1, step=0.01, advanced=True),
        Field("learn_timeout_s", "单张学习超时", min=1, unit="秒", advanced=True),
        Field("learn_queue_limit", "学习队列上限", min=1, unit="张", advanced=True),
        Field("learn_max_consecutive_failures", "学习暂停前连续失败次数", min=1, advanced=True),
        Field("send_inject_top_k", "候选表情上限", min=0, unit="张", advanced=True),
        Field("send_inject_ttl_s", "候选菜单缓存", min=0, unit="秒", advanced=True),
        Field("send_pin_slots", "候选置顶位数", min=0, advanced=True),
        Field("send_same_cooldown_s", "同图发送冷却", min=0, unit="秒", advanced=True),
        Field("blocked_words", "追加标签过滤词", kind="lines", advanced=True),
    ),
)

AGENT = Section(
    id="agent",
    title="推理循环",
    fields=(
        Field("max_tool_rounds", "最大工具轮数", kind="int", min=1, unit="轮"),
        Field("total_timeout_s", "整轮超时", kind="float", min=1, step=10, unit="秒"),
        Field("tool_result_max_chars", "工具结果上限", kind="int", min=200, unit="字"),
    ),
)

MEMORY = Section(
    id="memory",
    title="会话记忆",
    fields=(
        Field("max_turns", "保留轮数", kind="int", min=1, unit="轮"),
        Field("idle_ttl_s", "空闲清理", kind="float", min=0, step=300, unit="秒"),
        Field("max_sessions", "会话数上限", kind="int", min=1, unit="个"),
        Field(
            "persist",
            "重启后恢复",
        ),
        Field(
            "dir",
            "存储目录",
            kind="str",
            mono=True,
            advanced=True,
        ),
        Field(
            "max_chars_per_message",
            "单条历史上限",
            kind="int",
            min=100,
            unit="字",
            advanced=True,
        ),
    ),
)

CONCURRENCY = Section(
    id="concurrency",
    title="并发闸门",
    fields=(
        Field(
            "max_concurrent",
            "同时运行上限",
            kind="int",
            min=1,
            unit="轮",
        ),
        Field("queue_wait_s", "同会话排队", kind="float", min=1, step=5, unit="秒"),
        Field(
            "global_wait_s",
            "全局排队",
            kind="float",
            min=1,
            step=1,
            unit="秒",
        ),
    ),
)

IMAGES = Section(
    id="images",
    title="图片输入",
    fields=(
        Field("enabled", "启用读图"),
        Field("max_images", "单条最多几张", kind="int", min=0, unit="张"),
        Field(
            "max_bytes", "单张字节上限", kind="int", min=0, unit="字节"
        ),
        Field("timeout_s", "下载超时", kind="float", min=1, step=1, unit="秒"),
        Field("use_env_proxy", "走环境代理", advanced=True),
        Field("fallback_reply", "失败时提示"),
    ),
)

MEDIA = Section(
    id="media",
    title="媒体服务",
    fields=(
        Field("host", "监听地址", kind="str", mono=True),
        Field("port", "端口", kind="int", min=1, max=65535),
        Field("download_images", "框架先下载"),
        Field(
            "download_timeout",
            "下载超时",
            kind="float",
            min=1,
            step=5,
            unit="秒",
        ),
        Field("prefetch_images", "预热图片", advanced=True),
    ),
)

TTS = Section(
    id="tts",
    title="语音合成",
    fields=(
        Field("enabled", "启用语音"),
        Field(
            "provider",
            "合成方式",
            kind="select",
            options=("deepseek", "amiya", "modelverse"),
            option_labels=("DeepSeek", "Amiya-TTS", "IndexTTS-2.5"),
            dropdown=True,
        ),
        Field("api_key", "合成 Key", kind="secret", advanced=True),
        Field("base_url", "TTS 端点", kind="str", mono=True, wide=True, advanced=True),
        Field(
            "voice_id",
            "音色",
            kind="voice",
            options=("stella", "tide"),
            option_labels=("女声", "男声"),
        ),
        # 通常由「音色」下拉自动写入；只有手工填 ID 时才需要在这里改
        Field(
            "voice_source",
            "音色来源",
            kind="select",
            options=("preset", "custom"),
            option_labels=("预设音色", "自建音色"),
            show_if=("provider", "modelverse"),
            advanced=True,
        ),
        Field(
            "language",
            "合成语言",
            kind="select",
            options=("ZH", "EN", "JA", "ES", "AR"),
            show_if=("provider", "modelverse"),
        ),
        Field("speed", "语速", kind="float", min=0.5, max=2, step=0.1, show_if=("provider", "modelverse")),
        Field("ref_audio_path", "参考音", kind="str", mono=True, wide=True, show_if=("provider", "amiya")),
        Field("prompt_text", "参考文本", kind="str", show_if=("provider", "amiya")),
        Field("max_chars", "字符上限", kind="int", min=0, unit="字"),
        Field("timeout_s", "合成超时", kind="float", min=1, step=5, unit="秒"),
        Field("proactive_voice_prob", "接话语音概率", kind="float", min=0, max=1, step=0.1),
        Field(
            "billing_per_10k_chars", "语音计费单价",
            kind="float", min=0, step=0.000001, advanced=True, unit="元/万字符",
        ),
    ),
)

LOGGING = Section(
    id="logging",
    title="日志",
    fields=(
        Field(
            "level",
            "级别",
            kind="select",
            options=("DEBUG", "INFO", "WARNING", "ERROR"),
        ),
        Field("file", "落盘路径", kind="str", mono=True, wide=True),
    ),
)

# ``llm`` 段不在系统配置里出现：模型只在「模型配置」页维护。
# 它仍是配置文件的顶层默认模型（未绑定群的对话使用），保存路径单独放行。
SYSTEM = Section(
    id="system",
    title="系统能力",
    fields=(Field("allow_expense_query", "允许机器人查询费用"),),
)

SECTIONS: tuple[Section, ...] = (
    SYSTEM,
    SECRETS,
    MCP,
    WEB,
    VIDEO,
    TTS,
    BOT,
    REPLY,
    IMAGES,
    MEDIA,
    AMBIENT_GLOBAL,
    GROUPKB,
    STYLE,
    STICKERS,
    AGENT,
    MEMORY,
    CONCURRENCY,
    LOGGING,
    WEBUI,
)

# 段 id → pydantic 模型（默认值、类型、约束与说明文字都从这里取，避免两处维护）
SECTION_MODELS: dict[str, type[BaseModel]] = {
    "secrets": Secrets,
    "system": SystemConfig,
    "webui": WebUIConfig,
    "bot": BotConfig,
    "ambient": AmbientConfig,
    "reply": ReplyConfig,
    "llm": LLMConfig,
    "mcp": MCPSection,
    "web": WebSearchConfig,
    "video": VideoConfig,
    "style": StyleConfig,
    "groupkb": GroupKBConfig,
    "stickers": StickerConfig,
    "agent": AgentConfig,
    "memory": MemoryConfig,
    "concurrency": ConcurrencyConfig,
    "images": ImageConfig,
    "media": MediaConfig,
    "tts": TTSConfig,
    "logging": LoggingConfig,
}

# 凭据段没有默认值可实例化（必填字段），显式列出空默认
SECRET_DEFAULTS: dict[str, Any] = {
    "qq_appid": "",
    "qq_token": "",
    "qq_client_secret": "",
    "accounts": [],
}

SERVER_FIELDS: tuple[Field, ...] = (
    Field("name", "名称", kind="str", mono=True),
    Field("url", "地址", kind="str", mono=True, wide=True, required=True),
    Field("enabled", "启用", kind="bool"),
    Field("timeout_ms", "调用超时", kind="int", min=1000, step=1000, unit="毫秒"),
    Field("max_retry", "重连次数", kind="int", min=0, unit="次"),
    Field(
        "tools_cache_ttl_s",
        "工具缓存",
        kind="float",
        min=0,
        step=10,
        unit="秒",
        advanced=True,
    ),
    Field("use_env_proxy", "走环境代理", kind="bool", advanced=True),
    Field(
        "proxy",
        "显式代理",
        kind="str",
        mono=True,
        wide=True,
        advanced=True,
    ),
)


def _bounds(info: Any) -> tuple[float | None, float | None]:
    """从 pydantic 字段的元数据里取上下界（与模型约束保持一致）。"""
    low: float | None = None
    high: float | None = None
    for meta in getattr(info, "metadata", ()):
        if hasattr(meta, "ge"):
            low = meta.ge
        elif hasattr(meta, "gt"):
            low = meta.gt
        if hasattr(meta, "le"):
            high = meta.le
        elif hasattr(meta, "lt"):
            high = meta.lt
    return low, high


def field_defaults() -> dict[str, Any]:
    """返回扁平默认值表 ``{"ambient.cooldown_s": 600.0, ...}``。"""
    # 凭据段的默认值没有可实例化的模型，用显式表并补上段名前缀，
    # 让扁平 key 与其它段保持同一种形状（secrets.qq_appid）
    values: dict[str, Any] = {f"secrets.{key}": value for key, value in SECRET_DEFAULTS.items()}
    for section in SECTIONS:
        model = SECTION_MODELS.get(section.id)
        if model is None:
            continue
        try:
            dump = model().model_dump()
        except Exception:  # 必填字段无法实例化时退回空表
            dump = {}
        for item in section.fields:
            if item.key in dump:
                values[f"{section.id}.{item.key}"] = dump[item.key]
    return values


def resolved_kind(section_id: str, item: Field) -> str:
    """字段的控件类型：显式声明优先，否则按默认值推断。"""
    if item.kind:
        return item.kind
    model = SECTION_MODELS.get(section_id)
    default: Any = None
    if model is not None and item.key in model.model_fields:
        try:
            default = getattr(model(), item.key)
        except Exception:  # 有必填字段时用类型注解兜底
            default = None
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    if isinstance(default, list):
        return "tags"
    if isinstance(default, dict):
        return "json"
    return "str"


def _description(model: type[BaseModel] | None, key: str) -> str:
    """字段的说明文字：``models.py`` 里 ``Field(description=...)`` 的原文。"""
    info = model.model_fields.get(key) if model is not None else None
    return (getattr(info, "description", None) or "").strip()


def _field_payload(
    path: str, item: Field, kind: str, low: float | None, high: float | None, help: str
) -> dict[str, Any]:
    """单个字段的 JSON 形态（配置表单与模型配置弹窗共用）。"""
    return {
        "key": item.key,
        "path": path,
        "label": item.label,
        "help": help,
        "kind": kind,
        "unit": item.unit,
        "min": item.min if item.min is not None else low,
        "max": item.max if item.max is not None else high,
        "step": item.step,
        "options": list(item.options),
        "option_labels": list(item.option_labels),
        "options_from": item.options_from,
        "dropdown": item.dropdown,
        "show_if": (
            {"path": f"{path.rsplit('.', 1)[0]}.{item.show_if[0]}", "value": item.show_if[1]}
            if item.show_if
            else None
        ),
        "advanced": item.advanced,
        "required": item.required,
        "mono": item.mono,
        "wide": item.wide,
        "placeholder": item.placeholder,
    }


def describe() -> list[dict[str, Any]]:
    """序列化成前端可直接渲染的结构。"""
    payload: list[dict[str, Any]] = []
    for section in SECTIONS:
        model = SECTION_MODELS.get(section.id)
        fields: list[dict[str, Any]] = []
        for item in section.fields:
            low, high = (
                _bounds(model.model_fields[item.key]) if model and item.key in model.model_fields else (None, None)
            )
            kind = resolved_kind(section.id, item)
            fields.append(
                _field_payload(f"{section.id}.{item.key}", item, kind, low, high, _description(model, item.key))
            )
        payload.append(
            {
                "id": section.id,
                "title": section.title,
                "kicker": section.kicker,
                "widget": section.widget,
                "fields": fields,
            }
        )
    return payload


def _describe_group_section_fields(
    section_id: str, section: Section | None, allowed: tuple[str, ...]
) -> list[dict[str, Any]]:
    """按可覆盖字段列表生成表单字段表，未在 UI 声明的新字段自动用模型元数据兜底。"""
    model = SECTION_MODELS.get(section_id)
    if model is None:
        return []
    known = {item.key: item for item in (section.fields if section is not None else ())}
    allowed_set = set(allowed)
    ordered_keys = [item.key for item in (section.fields if section is not None else ()) if item.key in allowed_set]
    seen = set(ordered_keys)
    ordered_keys.extend(key for key in allowed if key not in seen)

    payload: list[dict[str, Any]] = []
    for key in ordered_keys:
        if key not in model.model_fields:
            continue
        item = known.get(key) or Field(key, key)
        low, high = _bounds(model.model_fields[key])
        payload.append(
            _field_payload(
                f"{section_id}.{key}",
                item,
                resolved_kind(section_id, item),
                low,
                high,
                _description(model, key),
            )
        )
    return payload


def describe_group_fields() -> list[dict[str, Any]]:
    """群聊页的接话字段表：只列**可按群覆盖**的 ``ambient`` 字段。"""
    return _describe_group_section_fields("ambient", AMBIENT, tuple(overridable_fields("ambient")))


def describe_group_sections(*, tts_provider: str = "deepseek") -> list[dict[str, Any]]:
    """群聊页的全部分群可覆盖配置段：按 ``overridable_sections()`` 自动发现并复用面板字段元数据。"""
    section_map: dict[str, Section] = {sec.id: sec for sec in SECTIONS}
    section_map["ambient"] = AMBIENT
    payload: list[dict[str, Any]] = []
    for sec_id in overridable_sections():
        allowed = overridable_fields(sec_id, tts_provider=tts_provider)
        if not allowed:
            continue
        section = section_map.get(sec_id)
        fields = _describe_group_section_fields(sec_id, section, allowed)
        payload.append(
            {
                "id": sec_id,
                "title": section.title if section is not None else sec_id,
                "kicker": section.kicker if section is not None else "",
                "fields": fields,
            }
        )
    return payload


def describe_profile_fields() -> list[dict[str, Any]]:
    """模型配置弹窗的字段表（与主配置表单同构，前端复用同一套控件）。"""
    payload: list[dict[str, Any]] = []
    for item in PROFILE_FIELDS:
        low, high = _bounds(LLMConfig.model_fields[item.key])
        kind = resolved_kind("llm", item)
        payload.append(
            _field_payload(
                f"profiles.items[].llm.{item.key}", item, kind, low, high, _description(LLMConfig, item.key)
            )
        )
    return payload


def describe_servers() -> list[dict[str, Any]]:
    """``mcp.servers[]`` 的字段表（与普通字段同构，前端复用同一套控件）。"""
    payload: list[dict[str, Any]] = []
    for item in SERVER_FIELDS:
        payload.append(
            {
                "key": item.key,
                "path": f"mcp.servers[].{item.key}",
                "label": item.label,
                "help": _description(ServerConfig, item.key),
                "kind": item.kind or "str",
                "unit": item.unit,
                "min": item.min,
                "max": item.max,
                "step": item.step,
                "options": list(item.options),
                "advanced": item.advanced,
                "required": item.required,
                "mono": item.mono,
                "placeholder": item.placeholder,
            }
        )
    return payload


__all__ = [
    "PROFILE_FIELDS",
    "SECRET_DEFAULTS",
    "SECTIONS",
    "SECTION_MODELS",
    "SERVER_FIELDS",
    "Field",
    "Section",
    "describe",
    "describe_group_fields",
    "describe_group_sections",
    "describe_profile_fields",
    "describe_servers",
    "field_defaults",
    "resolved_kind",
]
