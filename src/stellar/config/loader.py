"""配置加载与校验：只读 ``config.yaml``，一次性汇总缺失项/非法项。

没有 ``.env``，也没有环境变量覆盖：同一个值只有一个来源（``config.yaml``），
部署机上那份文件含密钥、不入库；仓库里只提交空模板 ``config.yaml.example``。
"""

from __future__ import annotations

import copy
import os
import re
from typing import Any

import yaml
from pydantic import ValidationError

from stellar.config.models import (
    DEFAULT_CONFIG_PATH,
    EXAMPLE_CONFIG_PATH,
    FIELD_HINTS,
    KNOWN_JOIN_SIGNALS,
    REQUIRED_FIELD_HINTS,
    AmbientConfig,
    BehaviorConfig,
    LLMConfig,
    PluginsSection,
    ProfilesSection,
    Secrets,
    ServerConfig,
    Settings,
    fold_profiles,
    provider_profile,
)
from stellar.core.errors import ConfigError
from stellar.core.logging import get_logger

_log = get_logger(stage="config")

_URL_PATTERN = re.compile(r"^https?://")

# 视为「只有本机能访问」的绑定地址；其余地址（含 0.0.0.0）一律要求访问口令
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

# 这些错误类型视为「没填」而不是「填错」
_MISSING_ERROR_TYPES = frozenset({"missing", "string_too_short", "none_required", "value_error"})

# 思考模式开关（DeepSeek / 豆包）
_THINKING_VALUES = frozenset({"enabled", "disabled"})

# 老配置里挤在 ``secrets`` 段的键 → 它现在所属的段。
# 凭据跟着所属段落走之后，这些位置必须还能读：升级不该让一份能跑的配置起不来。
_LEGACY_KEYS: dict[str, tuple[str, str]] = {
    "llm_api_key": ("llm", "api_key"),
    "llm_base_url": ("llm", "base_url"),
    "llm_model": ("llm", "model"),
    "llm_vision_model": ("llm", "vision_model"),
    "mcp_auth_token": ("mcp", "auth_token"),
    "web_api_key": ("web", "api_key"),
}


def _filled(value: Any) -> bool:
    """非空即视为「填了」（YAML 的 null 与空串都算没填）。"""
    return value is not None and not (isinstance(value, str) and not value.strip())


def _hoist_legacy(raw: dict[str, Any], *, quiet: bool = False) -> dict[str, Any]:
    """把 ``secrets`` 段里的老位置字段抬到它所属的段，返回**副本**。

    新位置优先：两边都写了就用新的，老值只提示不覆盖——配置项不能被悄悄改写。
    没有 ``secrets`` 段时直接返回原对象，常规路径不付拷贝成本。
    """
    if not isinstance(raw.get("secrets"), dict):
        return raw

    hoisted = copy.deepcopy(raw)
    secrets: dict[str, Any] = hoisted["secrets"]
    moved: list[str] = []
    for old_key, (section, new_key) in _LEGACY_KEYS.items():
        value = secrets.pop(old_key, None)
        if not _filled(value):
            continue
        block = hoisted.get(section)
        if not isinstance(block, dict):
            block = {}
            hoisted[section] = block
        if _filled(block.get(new_key)):
            moved.append(f"{section}.{new_key} 已生效，secrets.{old_key} 被忽略")
            continue
        block[new_key] = value
        moved.append(f"secrets.{old_key} → {section}.{new_key}")

    if moved and not quiet:
        _log.warning(
            "配置项已按新位置生效（凭据跟着所属段落走）："
            + "；".join(moved)
            + "。请把这几项从 secrets 段删掉，挪到它所属的段里（见 config.yaml.example）"
        )
    return hoisted


def _collect_required(behavior: BehaviorConfig, missing: list[str]) -> None:
    """``llm`` 段的两项必填：空值算「没填」，归入 missing 而不是「类型错」。"""
    for name, value in (("llm.api_key", behavior.llm.api_key), ("llm.model", behavior.llm.model)):
        if _filled(value):
            continue
        item = _label(name)
        if item not in missing:
            missing.append(item)


def _label(field_name: str) -> str:
    """把字段名渲染成「字段：中文说明」。"""
    hint = FIELD_HINTS.get(field_name)
    return f"{field_name}：{hint}" if hint else field_name


def _collect_secrets(
    raw: Any,
    missing: list[str],
    invalid: list[str],
) -> Secrets | None:
    """校验 ``secrets`` 段（单账号简写或多账号 ``accounts[]``），错误分流到 missing / invalid。"""
    if raw is not None and not isinstance(raw, dict):
        invalid.append("secrets：必须是映射（key: value）结构")
        return None
    block: dict[str, Any] = raw if isinstance(raw, dict) else {}
    accounts_raw = block.get("accounts")
    if accounts_raw is not None and not isinstance(accounts_raw, list):
        invalid.append("secrets.accounts：必须是列表（每个账号一项）")
        return None
    has_accounts = isinstance(accounts_raw, list) and bool(accounts_raw)
    missing_before = len(missing)

    if has_accounts:
        for index, entry in enumerate(accounts_raw):
            if not isinstance(entry, dict):
                invalid.append(f"secrets.accounts[{index}]：必须是映射（id / name / qq_appid / ...）")
                continue
            for key, desc in (
                ("qq_appid", "QQ 机器人 AppID"),
                ("qq_client_secret", "QQ 机器人 AppSecret（qq_global client_secret）"),
            ):
                if not _filled(entry.get(key)):
                    missing.append(f"secrets.accounts[{index}].{key}：{desc}")
    else:
        for key in ("qq_appid", "qq_client_secret"):
            if not _filled(block.get(key)):
                item = _label(f"secrets.{key}")
                if item not in missing:
                    missing.append(item)

    try:
        secrets = Secrets.model_validate(block)
    except ValidationError as exc:
        for error in exc.errors():
            location = [str(part) for part in (error.get("loc") or ())]
            if location and location[0] == "accounts":
                # 列表下标在 pydantic 里是数字段：显示成 accounts[i].field 便于对照 YAML
                parts: list[str] = ["accounts"]
                for part in location[1:]:
                    if part.isdigit() and parts == ["accounts"]:
                        parts[-1] += f"[{part}]"
                    else:
                        parts.append(part)
                name = "secrets." + ".".join(parts)
            else:
                name = f"secrets.{'.'.join(location) or 'all'}"
            error_type = str(error.get("type", ""))
            if name in REQUIRED_FIELD_HINTS and error_type in _MISSING_ERROR_TYPES:
                item = _label(name)
                if item not in missing:
                    missing.append(item)
            else:
                invalid.append(f"{_label(name)}：{error.get('msg', '取值非法')}")
        return None

    seen_ids: dict[str, int] = {}
    for index, account in enumerate(secrets.accounts):
        if account.id in seen_ids:
            invalid.append(
                f"secrets.accounts[{index}].id：与第 {seen_ids[account.id]} 项重复"
                "（账号 id 必须唯一；留空默认取 qq_appid）"
            )
        else:
            seen_ids[account.id] = index

    if len(missing) > missing_before:
        # 必填缺失已经收集进 missing；不返回半成品，交给启动/保存校验报错
        return None
    return secrets


def _read_config(
    config_path: str,
    invalid: list[str],
) -> dict[str, Any]:
    """读出 ``config.yaml`` 的顶层映射；文件缺失时返回空映射并 warn。"""
    if not os.path.exists(config_path):
        _log.warning(f"未找到 {config_path}，使用内置默认值（请先 cp config.yaml.example config.yaml 并填写）")
        return {}

    try:
        with open(config_path, encoding="utf-8") as config_file:
            raw = yaml.safe_load(config_file)
    except (yaml.YAMLError, OSError) as exc:
        invalid.append(f"{config_path}：无法解析（{type(exc).__name__}: {exc}）")
        return {}

    if raw is None:
        return {}
    if not isinstance(raw, dict):
        invalid.append(f"{config_path}：顶层必须是映射（key: value）结构")
        return {}
    return raw


def _load_behavior(
    raw: dict[str, Any],
    config_path: str,
    invalid: list[str],
) -> BehaviorConfig:
    """把顶层映射解析成 ``BehaviorConfig``（``secrets`` 段在此被忽略）。"""
    try:
        return BehaviorConfig.model_validate(raw)
    except ValidationError as exc:
        for error in exc.errors():
            location = ".".join(str(part) for part in (error.get("loc") or ()))
            invalid.append(f"{location or config_path}：{error.get('msg', '取值非法')}")
        return BehaviorConfig()


def _load_plugins(raw: dict[str, Any], invalid: list[str]) -> PluginsSection:
    try:
        return PluginsSection.model_validate(raw.get("plugins", {}))
    except ValidationError as exc:
        for error in exc.errors():
            location = ".".join(str(part) for part in error["loc"])
            invalid.append(f"plugins.{location or 'all'}：{error['msg']}")
        return PluginsSection()


def _load_profiles(raw: dict[str, Any], invalid: list[str]) -> ProfilesSection:
    """解析 ``profiles`` 段；坏掉时返回空表（默认仍走顶层 ``llm``，不影响启动）。"""
    block = raw.get("profiles")
    if block is None:
        return ProfilesSection()
    if not isinstance(block, dict):
        invalid.append("profiles：必须是映射（items / role_presets / active / bindings）")
        return ProfilesSection()
    try:
        return ProfilesSection.model_validate(fold_profiles(block))
    except ValidationError as exc:
        for error in exc.errors():
            location = ".".join(str(part) for part in (error.get("loc") or ()))
            invalid.append(f"profiles.{location or 'all'}：{error.get('msg', '取值非法')}")
        return ProfilesSection()


def check_profiles(profiles: ProfilesSection, base: LLMConfig) -> list[str]:
    """模型配置自己的语义校验（界面保存前与启动期共用同一份规则）。

    返回 ``invalid`` 文案列表，路径形如 ``profiles.items[0].llm.model``，
    方便控制台把它挂回对应模型配置。
    """
    invalid: list[str] = []
    models: dict[str, int] = {}

    for index, item in enumerate(profiles.items):
        label = f"profiles.items[{index}]"
        if not item.id:
            invalid.append(f"{label}.id：必填（角色组合与群绑定都靠它）")
        elif item.id in models:
            invalid.append(f"{label}.id：与第 {models[item.id]} 项重复（组合会指向不确定的一套）")
        else:
            models[item.id] = index

        if not (item.llm.model or "").strip():
            invalid.append(f"{label}.llm.model：必填（必须支持 function calling）")
        if not ((item.llm.api_key or "").strip() or (base.api_key or "").strip()):
            invalid.append(f"{label}.llm.api_key：必填（或先填顶层 llm.api_key，让模型预设复用它）")

        profile = provider_profile(item.llm.provider)
        if item.llm.reasoning_effort and item.llm.reasoning_effort not in profile.effort_values:
            allowed = " / ".join(sorted(profile.effort_values))
            invalid.append(
                f"{label}.llm.reasoning_effort：{profile.label} 不接受 {item.llm.reasoning_effort!r}，可选 {allowed}"
            )
        reserved = {"model", "messages", "tools", "tool_choice", "stream"} & set(item.llm.extra_body)
        if reserved:
            invalid.append(f"{label}.llm.extra_body：不要覆盖核心字段 {sorted(reserved)}")
        if item.llm.proxy and not _URL_PATTERN.match(item.llm.proxy):
            invalid.append(f"{label}.llm.proxy：必须带协议头（http://host:port），留空表示直连")

    combos: dict[str, int] = {}
    for index, preset in enumerate(profiles.role_presets):
        label = f"profiles.role_presets[{index}]"
        if not preset.id:
            invalid.append(f"{label}.id：必填（群绑定与生效组合都靠它）")
        elif preset.id in combos:
            invalid.append(f"{label}.id：与第 {combos[preset.id]} 项重复（群绑定会指向不确定的一套）")
        else:
            combos[preset.id] = index

        for role, profile_id in preset.roles.bound():
            if profile_id not in models:
                invalid.append(
                    f"{label}.roles.{role}：没有 id 为 {profile_id!r} 的模型预设（留空表示沿用生效组合）"
                )

    if profiles.active and profiles.active not in combos:
        invalid.append(f"profiles.active：没有 id 为 {profiles.active!r} 的角色预设（留空表示用顶层 llm）")

    bound: dict[str, int] = {}
    for index, binding in enumerate(profiles.bindings):
        label = f"profiles.bindings[{index}]"
        if not binding.group:
            invalid.append(f"{label}.group：必填（填 QQ 群号）")
        elif binding.group in bound:
            invalid.append(
                f"{label}.group：与第 {bound[binding.group]} 项重复"
                f"（同一个群只写一条）"
            )
        else:
            bound[binding.group] = index

        if not binding.preset:
            invalid.append(f"{label}.preset：必填（想用默认组合就别写这条绑定）")
        elif binding.preset not in combos:
            invalid.append(f"{label}.preset：没有 id 为 {binding.preset!r} 的角色预设")

    return invalid


def check_ambient(ambient: AmbientConfig) -> list[str]:
    """``ambient`` 段的取值校验（启动期与「分群覆盖」共用同一套规则）。

    分群覆盖最终会合并成一份 ``AmbientConfig`` 交给运行时，值域必须和全局一致；
    规则只写在这里，别在控制台再抄一遍。
    """
    invalid: list[str] = []
    if ambient.window_size < 2:
        invalid.append("ambient.window_size：必须 >= 2（少于 2 条无法判断话轮）")
    if ambient.quiet_gap_s < 0:
        invalid.append("ambient.quiet_gap_s：不能为负数")
    if ambient.cooldown_s < 0:
        invalid.append("ambient.cooldown_s：不能为负数")
    if ambient.quota_per_hour < 0:
        invalid.append("ambient.quota_per_hour：不能为负数（0 表示不限制）")
    if not 0 < ambient.join_confidence <= 1:
        invalid.append("ambient.join_confidence：需要落在 (0, 1]")
    if not 0 < ambient.addressed_confidence <= 1:
        invalid.append("ambient.addressed_confidence：需要落在 (0, 1]")
    if not 0 < ambient.cold_decay_ratio <= 1:
        invalid.append("ambient.cold_decay_ratio：需要落在 (0, 1]")
    if not 0 <= ambient.willingness_floor <= 1:
        invalid.append("ambient.willingness_floor：需要落在 [0, 1]")
    if ambient.budget_s <= 0:
        invalid.append("ambient.budget_s：必须 > 0")
    if ambient.observe_min_messages < 0:
        invalid.append("ambient.observe_min_messages：不能为负数")
    if not 0.0 <= ambient.question_bonus_scale <= 1.5:
        invalid.append("ambient.question_bonus_scale：需要落在 [0, 1.5]")
    if not 0.0 < ambient.self_tune_max_step <= 1.0:
        invalid.append("ambient.self_tune_max_step：需要落在 (0, 1]")
    if ambient.self_tune_cooldown_s < 0:
        invalid.append("ambient.self_tune_cooldown_s：不能为负数")
    if ambient.self_tune_min_reporters < 1:
        invalid.append("ambient.self_tune_min_reporters：必须 >= 1")
    known = set(KNOWN_JOIN_SIGNALS)
    for signal, bonus in (ambient.join_score_overrides or {}).items():
        if signal not in known:
            invalid.append(f"ambient.join_score_overrides：未知接话信号 {signal!r}")
            break
        if not 0.0 <= float(bonus) <= 0.5:
            invalid.append(f"ambient.join_score_overrides.{signal}：需要落在 [0, 0.5]")
            break
    return invalid


def check_group_behavior(behavior: BehaviorConfig, *, quiet: bool = True) -> list[str]:
    """校验可按群覆盖的行为段落（启动期与分群配置保存共用同一套语义规则）。"""
    invalid: list[str] = []

    def warn(message: str) -> None:
        if not quiet:
            _log.warning(message)

    if behavior.agent.max_tool_rounds < 1:
        invalid.append("agent.max_tool_rounds：必须 >= 1")
    if behavior.agent.total_timeout_s <= 0:
        invalid.append("agent.total_timeout_s：必须 > 0")
    if behavior.agent.tool_result_max_chars < 200:
        invalid.append("agent.tool_result_max_chars：必须 >= 200")
    if behavior.memory.max_turns < 1:
        invalid.append("memory.max_turns：必须 >= 1")
    if behavior.memory.max_sessions < 1:
        invalid.append("memory.max_sessions：必须 >= 1")
    if behavior.reply.max_chars < 200:
        invalid.append("reply.max_chars：必须 >= 200")
    if not 1 <= behavior.reply.button_columns <= 5:
        invalid.append("reply.button_columns：需要落在 1–5（平台一行最多 5 个按钮）")
    if not 1 <= behavior.reply.button_max <= 25:
        invalid.append("reply.button_max：需要落在 1–25（平台最多 5 行 × 5 个）")
    if behavior.reply.button_ttl_s < 0:
        invalid.append("reply.button_ttl_s：不能为负数（0 表示不判过期）")
    if behavior.concurrency.queue_wait_s <= 0:
        invalid.append("concurrency.queue_wait_s：必须 > 0")

    ambient = behavior.ambient
    invalid.extend(check_ambient(ambient))
    if ambient.join_confidence < ambient.addressed_confidence:
        warn(
            f"ambient.join_confidence={ambient.join_confidence} 低于 "
            f"addressed_confidence={ambient.addressed_confidence}，主动插话会比被问时更积极"
        )

    style = behavior.style
    if style.full_after_messages < style.min_messages:
        invalid.append(
            "style.full_after_messages：必须 >= style.min_messages"
            f"（当前 {style.full_after_messages} < {style.min_messages}，没有观察期就会直接学口癖）"
        )
    if style.sample_messages > style.window_size:
        invalid.append(
            f"style.sample_messages：不能大于 style.window_size"
            f"（当前 {style.sample_messages} > {style.window_size}，样本取不出来）"
        )
    if style.distill_every > style.min_messages:
        warn(
            f"style.distill_every={style.distill_every} 大于 style.min_messages={style.min_messages}，"
            f"开始注入时可能还没有归纳结果（表现为「该学了却没动静」）"
        )
    if style.enabled and not (style.dir or "").strip():
        invalid.append("style.dir：留给空时必须给一个可写目录（或整体关掉 style.enabled）")
    if style.enabled and not style.blocked_words:
        warn("style.blocked_words 为空：脏话与歧视词将不再被拦截。除非你确定这个群不需要，否则删掉这一行用内置表")

    groupkb = behavior.groupkb
    if groupkb.enabled and not (groupkb.dir or "").strip():
        invalid.append("groupkb.dir：留给空时必须给一个可写目录（或整体关掉 groupkb.enabled）")
    if groupkb.sample_messages > groupkb.window_size:
        invalid.append(
            f"groupkb.sample_messages：不能大于 groupkb.window_size"
            f"（当前 {groupkb.sample_messages} > {groupkb.window_size}，样本取不出来）"
        )
    if groupkb.distill_every < groupkb.min_messages:
        warn(
            f"groupkb.distill_every={groupkb.distill_every} 小于 groupkb.min_messages="
            f"{groupkb.min_messages}，会长期等群静默（idle_gap_s）才归纳"
        )
    if groupkb.distill_every > groupkb.window_size:
        invalid.append(
            f"groupkb.distill_every：不能大于 groupkb.window_size"
            f"（当前 {groupkb.distill_every} > {groupkb.window_size}，窗口永远攒不满）"
        )
    if groupkb.enabled and not groupkb.blocked_words:
        warn("groupkb.blocked_words 为空：脏话与歧视词会被写进群记忆。除非你确定这个群不需要，否则删掉这一行用内置表")

    web = behavior.web
    if web.enabled:
        if not (web.api_key or "").strip():
            invalid.append(
                "web.api_key：web.enabled=true 时必须单独填 DeepSeek key"
                "（搜索不复用 llm.api_key，主模型不是 DeepSeek 时更不可能通用）"
            )
        if not _URL_PATTERN.match(web.base_url or ""):
            invalid.append(f"web.base_url：需要 http(s)://host[:port]，当前值 {web.base_url!r}")
        if web.timeout_s > behavior.agent.total_timeout_s:
            warn(
                f"web.timeout_s={web.timeout_s} 大于 agent.total_timeout_s="
                f"{behavior.agent.total_timeout_s}，整轮超时会先掐断搜索"
            )
        if web.quota_per_hour == 0:
            warn(
                "web.quota_per_hour=0：搜索不再有本地小时配额。"
                "该接口按成功请求计费（5 元/1000 次），确认成本可控再这样用"
            )

    video = behavior.video
    if video.enabled and video.timeout_s > behavior.agent.total_timeout_s:
        warn(
            f"video.timeout_s={video.timeout_s} 大于 agent.total_timeout_s="
            f"{behavior.agent.total_timeout_s}，整轮超时会先掐断视频解析"
        )

    tts = behavior.tts
    if tts.enabled:
        if tts.provider in {"deepseek", "modelverse"} and not (tts.api_key or "").strip():
            invalid.append(
                f"tts.api_key：tts.provider={tts.provider} 时必须填对应平台的 key"
                "（合成不复用 llm.api_key；主模型是 Gemini / 豆包时那个 key 会直接 401）"
            )
        if tts.provider == "amiya" and not (tts.base_url or "").strip():
            invalid.append("tts.base_url：provider=amiya 时必须填自建 Amiya-TTS 服务的地址（没有内置默认值）")
        elif not _URL_PATTERN.match(tts.effective_base_url or ""):
            invalid.append(f"tts.base_url：需要 http(s)://host[:port]，当前值 {tts.effective_base_url!r}")
        if tts.provider == "modelverse" and not (tts.voice_id or "").strip():
            invalid.append(
                "tts.voice_id：provider=modelverse 时必须给音色 ID"
                "（用 GET /v1/audio/voice/list 查预设音色，或先上传参考音登记自建音色）"
            )
        if tts.provider == "amiya":
            if not (tts.ref_audio_path or "").strip():
                invalid.append("tts.ref_audio_path：provider=amiya 时必须给参考音路径")
            if not (tts.prompt_text or "").strip():
                invalid.append("tts.prompt_text：provider=amiya 时必须给参考音的逐字文本，空着会合成出乱音")
    return invalid


def _cross_validate(
    behavior: BehaviorConfig,
    profiles: ProfilesSection,
    invalid: list[str],
    *,
    quiet: bool = False,
) -> None:
    """字段级 validator 覆盖不到的语义校验（跨字段 / 跨段落）。

    ``quiet=True`` 给配置控制台用：它每读一次页面就会校验一遍，同样的 warning
    重复打进日志只会把真正有用的行淹掉。
    """

    def warn(message: str) -> None:
        if not quiet:
            _log.warning(message)

    servers = behavior.mcp.servers

    if not servers:
        invalid.append("mcp.servers：至少配置一个服务端")
    elif not any(server.enabled for server in servers):
        invalid.append("mcp.servers：至少有一个 enabled=true")

    seen_names: dict[str, int] = {}
    for index, server in enumerate(servers):
        if server.name in seen_names:
            invalid.append(f"mcp.servers[{index}].name：与第 {seen_names[server.name]} 项重复（工具名前缀会冲突）")
        else:
            seen_names[server.name] = index

        if not (server.url or "").strip():
            invalid.append(
                f"mcp.servers[{index}].url：必填（在 config.yaml 里填写 MCP 服务地址，如 http://host:port/mcp）"
            )
        elif not _URL_PATTERN.match(server.url):
            invalid.append(f"mcp.servers[{index}].url：需要 http(s)://host:port/path，当前值 {server.url!r}")
        if server.timeout_ms < 1000:
            invalid.append(f"mcp.servers[{index}].timeout_ms：必须 >= 1000（毫秒）")
        if server.max_retry < 0:
            invalid.append(f"mcp.servers[{index}].max_retry：不能为负数")
        if server.proxy and not _URL_PATTERN.match(server.proxy):
            invalid.append(f"mcp.servers[{index}].proxy：需要 http(s)://host:port，当前值 {server.proxy!r}")
        if server.proxy and server.use_env_proxy:
            warn(
                f"mcp.servers[{index}] 同时配置了 proxy 与 use_env_proxy=true，"
                f"将以显式 proxy={server.proxy} 为准，环境代理被忽略"
            )

    llm = behavior.llm
    if llm.thinking and llm.thinking not in _THINKING_VALUES:
        invalid.append("llm.thinking：只能是 enabled / disabled（留空 = 不传，跟随服务端默认）")
    if llm.reasoning_effort:
        profile = provider_profile(llm.provider)
        if llm.reasoning_effort not in profile.effort_values:
            allowed = " / ".join(sorted(profile.effort_values))
            invalid.append(
                f"llm.reasoning_effort：{profile.label} 不接受 {llm.reasoning_effort!r}，"
                f"可选 {allowed}（别名会先归一到 low/high/max 再判断）"
            )
    reserved = {"model", "messages", "tools", "tool_choice", "stream"} & set(llm.extra_body)
    if reserved:
        invalid.append(f"llm.extra_body：不要覆盖核心字段 {sorted(reserved)}")
    if llm.proxy and not llm.proxy.startswith(("http://", "https://")):
        invalid.append("llm.proxy：必须带协议头（http://host:port），留空表示直连")

    # 模型配置与顶层 llm 共用同一份检查：网页保存前拿到的问题清单必须和启动期一致
    invalid.extend(check_profiles(profiles, llm))

    invalid.extend(check_group_behavior(behavior, quiet=quiet))

    if behavior.agent.total_timeout_s <= behavior.llm.timeout_s:
        warn(
            f"agent.total_timeout_s={behavior.agent.total_timeout_s} 不大于 "
            f"llm.timeout_s={behavior.llm.timeout_s}，整轮超时会先掐断单次调用"
        )

    # 配置控制台能手改全部凭据，等于一个无密码的配置后台：
    # 只要不是只绑本机，就必须带口令，否则启动直接拦下。
    webui = behavior.webui
    if webui.enabled:
        if not (webui.host or "").strip():
            invalid.append("webui.host：不能为空（仅本机访问写 127.0.0.1，容器外访问写 0.0.0.0）")
        elif webui.host.strip() not in _LOOPBACK_HOSTS and not (webui.token or "").strip():
            invalid.append(
                "webui.token：webui.host 不是环回地址时必须设置访问口令（否则任何人都能改你的 QQ 与模型凭据）"
            )


def check_config(raw: dict[str, Any], *, quiet: bool = False) -> tuple[list[str], list[str], Settings | None]:
    """按启动期同一套规则校验一份**已在内存里**的配置。

    存在的意义：配置控制台保存前要给出与启动时**完全一致**的判定，不能自己另写一套。
    返回 ``(missing, invalid, settings)``；``settings`` 为 ``None`` 表示不可用。

    Args:
        raw: 已解析的顶层映射（``secrets`` + 各行为段）。
    """
    missing: list[str] = []
    invalid: list[str] = []

    hoisted = _hoist_legacy(raw, quiet=quiet)
    behavior = _load_behavior(hoisted, "<memory>", invalid)
    profiles = _load_profiles(hoisted, invalid)
    plugins = _load_plugins(hoisted, invalid)
    _cross_validate(behavior, profiles, invalid, quiet=quiet)
    secrets = _collect_secrets(hoisted.get("secrets"), missing, invalid)
    _collect_required(behavior, missing)

    if missing or invalid or secrets is None:
        return missing, invalid, None
    return missing, invalid, Settings(secrets=secrets, behavior=behavior, profiles=profiles, plugins=plugins)


def load_settings(config_path: str = DEFAULT_CONFIG_PATH) -> Settings:
    """加载并校验 ``config.yaml``；任何缺失/非法项汇总进 ``ConfigError`` 一次性抛出。

    Args:
        config_path: ``config.yaml`` 路径；文件不存在时用内置默认值并 warn，
            但 ``secrets`` 与 ``mcp.servers[].url`` 仍会被校验拦下。

    Returns:
        校验通过的 ``Settings``。

    Raises:
        ConfigError: 存在缺失项或非法项。
    """
    missing: list[str] = []
    invalid: list[str] = []

    raw = _hoist_legacy(_read_config(config_path, invalid))
    behavior = _load_behavior(raw, config_path, invalid)
    profiles = _load_profiles(raw, invalid)
    plugins = _load_plugins(raw, invalid)
    _cross_validate(behavior, profiles, invalid)
    secrets = _collect_secrets(raw.get("secrets"), missing, invalid)
    _collect_required(behavior, missing)

    if missing or invalid or secrets is None:
        raise ConfigError(missing=missing, invalid=invalid)

    return Settings(secrets=secrets, behavior=behavior, profiles=profiles, plugins=plugins)


__all__ = [
    "DEFAULT_CONFIG_PATH",
    "EXAMPLE_CONFIG_PATH",
    "FIELD_HINTS",
    "REQUIRED_FIELD_HINTS",
    "Secrets",
    "ServerConfig",
    "Settings",
    "load_settings",
]
