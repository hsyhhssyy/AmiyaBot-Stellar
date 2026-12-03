"""配置控制台：一个随进程启动的小型 HTTP 界面。

页面分为**控制台**（运行状态与回复统计）、**系统配置**与**模型配置**（改 ``config.yaml``）、
**回复记录**（每次回复的完整链路，数据来自 :class:`ReplyJournal`）、
**知识库**、**群风格**（两份学习档案，数据来自组件自己的 ``snapshot()``）与
**表情包**（库、学习队列与批量操作，数据来自 :class:`StickerSource`）。
写配置那部分的约束：

1. **零新依赖**：标准库 ``http.server`` + 原生前端。控制台不该为了「改配置」
   把 fastapi/uvicorn 拖进来——它们会连带一堆核心层不需要的东西。
2. **只改值**：写盘走 :mod:`stellar.webui.yamlpatch` 的文本级补丁，
   ``config.yaml`` 里那些「为什么是这个数」的注释一行都不能少。
3. **默认不可裸奔**：只监听得懂的口令或环回地址；非环回地址没有口令时，
   ``loader`` 直接拒绝启动，而不是等到被人改掉凭据才发现。
4. **唯一出站请求**是「测试连接」：发一次最小补全，走标准库 ``urllib``，
   并按代理开关显式决定走不走代理（见 :mod:`stellar.webui.probe`）。
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import platform
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import yaml
from pydantic import ValidationError

from stellar import __version__
from stellar.config import DEFAULT_CONFIG_PATH, LLMConfig, ProfilesSection, Settings, check_config, check_profiles
from stellar.config.models import TTS_DEFAULT_BASE_URLS, ServerConfig, WebUIConfig
from stellar.core.billing import BillingStore
from stellar.core.journal import ReplyJournal
from stellar.core.logging import get_logger
from stellar.integrations.tts import ModelVerseVoiceAdmin, ModelVerseVoiceError
from stellar.stickers import UPDATE_EMPTY
from stellar.webui.probe import chat_probe
from stellar.webui.schema import SECTIONS, describe, describe_profile_fields, describe_servers, field_defaults
from stellar.webui.yamlpatch import (
    SERVER_FIELD_ORDER,
    ConfigDocument,
    PatchError,
    render_section,
    write_config,
)

if TYPE_CHECKING:
    from stellar.stickers import StickerService

_log = get_logger(stage="webui")

ASSET_DIR = Path(__file__).parent / "assets"
# 静态资源的 MIME：只列 assets 里真实存在的类型，其余按二进制流发
_ASSET_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
}
MAX_BODY_BYTES = 512 * 1024
MAX_STICKER_BODY_BYTES = 64 * 1024 * 1024
MAX_STICKER_BYTES = 2 * 1024 * 1024
MAX_STICKER_FILES = 50
_STICKER_ID = re.compile(r"s_[0-9a-f]{12}\Z")
_STICKER_TYPES = {"gif": "image/gif", "png": "image/png", "webp": "image/webp", "jpg": "image/jpeg"}
# 音色管理要传参考音（平台上限 15 MiB），base64 后约 1.34 倍，留一点余量
MAX_VOICE_BYTES = 15 * 1024 * 1024
MAX_VOICE_BODY_BYTES = MAX_VOICE_BYTES * 4 // 3 + 256 * 1024
# 出现在「问题」字符串开头、且能被界面定位到字段的路径形态
_PATH_RE = re.compile(
    r"^(?:"
    r"secrets\.[\w]+|webui\.[\w]+|[\w]+\.[\w]+"
    r"|mcp\.servers\[\d+\]\.[\w]+"
    r"|profiles\.items\[\d+\]\.(?:id|name|llm\.[\w]+)"
    r"|profiles\.bindings\[\d+\]\.(?:group|profile)"
    r")$"
)
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
# 会发外网请求或改东西的接口（配置保存、模型配置保存与测试、清空记录、重置单群风格/记忆）
_POST_ROUTES = (
    "/api/save",
    "/api/profiles/save",
    "/api/profiles/test",
    "/api/records/clear",
    "/api/kb/reset",
    "/api/style/reset",
    "/api/tts/voices/create",
    "/api/tts/voices/delete",
    "/api/stickers/import",
    "/api/stickers/update",
    "/api/stickers/relearn",
    "/api/stickers/relearn-all",
    "/api/stickers/block",
    "/api/stickers/unblock",
    "/api/stickers/delete",
    "/api/stickers/clear",
)

# 模型配置整段重写时的段落标题（段已存在时保留原注释，不会重复追加）
_PROFILES_HEADER = """\
# ----------------------------------------------------------------------------
# 模型配置（由控制台维护）：给指定群换一套模型；未绑定的群用默认
#   默认 = default 指定的 id；留空 = 上面的 llm 段
#   bindings[].profiles 是有序兜底链：前面的调用失败就用下一档，链尾自动补默认模型
#   在控制台「模型配置」页保存会重写本段，段外内容不受影响
# ----------------------------------------------------------------------------"""

# 模型配置弹窗提交的模型字段（其余手写字段按 id 合并保留）
_PROFILE_LLM_FIELDS = frozenset(LLMConfig.model_fields)

# 配置文件缺失时写出的最小骨架（example 也不在时兜底）
_SKELETON = """# AmiyaBot-Stellar 配置（由配置控制台创建）
secrets:
  qq_appid: ""
  qq_client_secret: ""

llm:
  provider: deepseek
  api_key: ""
  model: ""

mcp:
  servers:
    - name: amiya
      url: ""
"""


def _secret_paths() -> set[str]:
    """需要掩码的字段（界面上只显示「已设置 · 尾号」）。"""
    return {f"{section.id}.{item.key}" for section in SECTIONS for item in section.fields if item.kind == "secret"}


SECRET_PATHS = _secret_paths()

# 系统配置页的字段 + 顶层 ``llm``（模型配置页的默认模型卡会写这一组；
# 它不再出现在系统配置里，但保存接口仍要放行）
_ALLOWED_PATHS = {f"{section.id}.{item.key}" for section in SECTIONS for item in section.fields} | {
    f"llm.{key}" for key in LLMConfig.model_fields
}


def token_matches(expected: str, supplied: str) -> bool:
    """口令比对：空口令表示不鉴权；用 ``compare_digest`` 让比较耗时与内容无关。"""
    if not expected:
        return True
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _mask(value: str) -> dict[str, Any]:
    """生成「已设置」的展示信息：只给尾 4 位，够核对、不够泄露。"""
    text = value or ""
    if not text:
        return {"set": False, "hint": ""}
    hint = f"尾号 {text[-4:]}" if len(text) >= 8 else "已设置"
    return {"set": True, "hint": hint}


def _unflatten(values: dict[str, Any]) -> dict[str, Any]:
    """``{"ambient.cooldown_s": 1}`` → ``{"ambient": {"cooldown_s": 1}}``。"""
    nested: dict[str, Any] = {}
    for path, value in values.items():
        head, _, tail = path.partition(".")
        if not tail:
            continue
        nested.setdefault(head, {})[tail] = value
    return nested


def _parse_raw(text: str) -> tuple[dict[str, Any], str]:
    """解析配置文本，返回 ``(顶层映射, 错误说明)``；坏 YAML 只报错、绝不抛。"""
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return {}, f"{type(exc).__name__}: {exc}"
    if loaded is None:
        return {}, ""
    if not isinstance(loaded, dict):
        return {}, "顶层不是映射（key: value）结构"
    return loaded, ""


def _profile_choices(raw: dict[str, Any]) -> list[dict[str, str]]:
    """「学习模型配置」下拉的候选：留空 = 顶层模型，其余是 ``profiles.items`` 的 id。

    从原始 yaml 读而不是从运行中的 settings：控制台看到的是文件里的现状，
    刚加进去、还没重载的模型配置也要能选中。
    """
    choices = [{"value": "", "label": "顶层模型"}]
    block = raw.get("profiles")
    items = block.get("items") if isinstance(block, dict) else None
    for entry in items if isinstance(items, list) else ():
        if not isinstance(entry, dict):
            continue
        profile_id = str(entry.get("id") or "").strip()
        if not profile_id:
            continue
        name = str(entry.get("name") or "").strip()
        choices.append({"value": profile_id, "label": f"{name}（{profile_id}）" if name else profile_id})
    return choices


def _merge_servers(raw: dict[str, Any], servers: list[Any]) -> list[dict[str, Any]]:
    """把提交的服务端列表合并成**完整**对象。

    前端只提交改过的字段（``{_origin: 0, url: "..."}``），直接用它会得到
    一堆 ``None`` 字段；这里以 ``ServerConfig`` 的默认值为底、原文件的值次之、
    提交值最后覆盖，缺什么补什么。
    """
    mcp_block = raw.get("mcp")
    existing = mcp_block.get("servers") if isinstance(mcp_block, dict) else None
    existing = existing if isinstance(existing, list) else []
    defaults = ServerConfig().model_dump()

    merged: list[dict[str, Any]] = []
    for item in servers:
        if not isinstance(item, dict):
            continue
        origin = item.get("_origin")
        base = dict(defaults)
        if isinstance(origin, int) and 0 <= origin < len(existing) and isinstance(existing[origin], dict):
            base.update(existing[origin])
        for key in SERVER_FIELD_ORDER:
            if key not in item:
                continue
            value = item[key]
            # 前端对「没填的字段」会送 null；除了代理地址（null = 不使用代理），
            # 其余 null 一律视为「没提供」，否则默认值会被 null 覆盖成类型错误
            if value is None and key != "proxy":
                continue
            base[key] = value
        merged.append(base)
    return merged


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """把提交值合并进当前配置（只在内存里做，用于校验）。"""
    merged = dict(base)
    for key, value in patch.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _issue(text: str, level: str) -> dict[str, str]:
    """把 ``"mcp.servers[0].url：必填"`` 拆成可定位的 ``{path, message}``。

    pydantic 的 ``loc`` 是点号分隔的（``mcp.servers.0.url``），这里归一成
    界面使用的方括号下标，否则服务端字段的错误挂不到任何输入框上。
    """
    head, sep, tail = text.partition("：")
    path = re.sub(r"\.(\d+)\.", r"[\1].", head.strip())
    if sep and _PATH_RE.match(path):
        return {"path": path, "message": tail.strip() or text, "level": level}
    return {"path": "", "message": text, "level": level}


def _collect_issues(missing: list[str], invalid: list[str]) -> list[dict[str, str]]:
    """把启动期校验结果转成界面能定位的问题列表。"""
    issues = [_issue(item, "missing") for item in missing]
    for issue in issues:
        issue["message"] = f"必填 · {issue['message']}"
    issues.extend(_issue(item, "invalid") for item in invalid)
    return issues


def _save_blockers(
    raw: dict[str, Any], issues: list[dict[str, str]], sections: set[str]
) -> list[dict[str, str]]:
    """未改动的其他段落可以暂缺必填项，但本次改动和非法配置仍须校验。"""
    missing, invalid, _ = check_config(raw, quiet=True)
    previous = _collect_issues(missing, invalid)
    blockers: list[dict[str, str]] = []
    for issue in issues:
        path = issue["path"]
        # MCP 地址留空在启动期归入 invalid；它与缺凭据一样是首次配置尚未完成。
        pending = issue["level"] == "missing" or (
            re.fullmatch(r"mcp\.servers\[\d+\]\.url", path) is not None
            and issue["message"].startswith("必填（")
        )
        if not pending or not path or path.split(".", 1)[0] in sections or issue not in previous:
            blockers.append(issue)
    return blockers


def _next_profile_id(used: set[str]) -> str:
    """给新建的模型配置分配 ``p1`` / ``p2``…；只保证本次提交内不重复。"""
    index = 1
    while f"p{index}" in used:
        index += 1
    return f"p{index}"


def _llm_from_raw(raw: dict[str, Any]) -> LLMConfig:
    """从文件里的 ``llm`` 段尽力取一份模型参数（只用于「key 是否复用」判断）。"""
    block = raw.get("llm")
    try:
        return LLMConfig.model_validate(block if isinstance(block, dict) else {})
    except ValidationError:
        return LLMConfig()


def _int_param(params: dict[str, list[str]], key: str, default: int, low: int, high: int) -> int:
    """取一个夹在 ``[low, high]`` 的整数查询参数；非法值退回默认值。"""
    raw = (params.get(key) or [""])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _empty_stats() -> dict[str, Any]:
    """没开记录时的空统计（前端不必区分「没有」与「零」）。"""
    return {
        "total": 0,
        "status": {},
        "mode": {},
        "skipped": 0,
        "answered": 0,
        "errors": 0,
        "degraded": 0,
        "avg_ms": 0,
        "p50_ms": 0,
        "p95_ms": 0,
        "max_ms": 0,
        "tokens": 0,
        "tool_calls": 0,
        "tool_failures": 0,
        "servers": {},
        "first_ts": 0,
        "last_ts": 0,
        "capacity": 0,
        "file": "",
    }


@dataclass(frozen=True)
class PageSource:
    """一个数据页的来源：读快照 + 单群重置。

    控制台不反向 import 会话层，所以「群风格」「知识库」这两页由装配根把组件
    的两个方法交进来。``reset`` 为 ``None`` 时页面只读（不显示重置按钮）。
    """

    snapshot: Callable[[], dict[str, Any]]
    reset: Callable[[str], bool] | None = None
    # 单群正文（列表不带正文的页面用；返回条目数组）
    detail: Callable[[str], list[dict[str, Any]]] | None = None


@dataclass(frozen=True)
class StickerSource:
    """表情包页的数据来源（装配根把 ``StickerService`` 的方法绑进来）。

    与 :class:`PageSource` 同一个理由：控制台不持有运行时组件，测试也只需一组假函数。
    """

    snapshot: Callable[[], dict[str, Any]]
    page: Callable[..., dict[str, Any]]
    file: Callable[[str], tuple[bytes, str] | None]
    add: Callable[..., str]
    update_tags: Callable[[str, dict[str, Any]], str]
    relearn_all: Callable[[], int]
    set_blocked: Callable[[str, str], bool]
    unblock: Callable[[str], bool]
    delete: Callable[[str], bool]
    relearn: Callable[[str], bool]
    export: Callable[[], bytes]
    clear: Callable[[], int]

    def get_file(self, sticker_id: str) -> tuple[bytes, str] | None:
        """``file`` 的别名：服务层用 ``get_file``，测试替身用 ``file``。"""
        return self.file(sticker_id)


def _sticker_image(data: bytes) -> bool:
    return (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith((b"GIF87a", b"GIF89a", b"\xff\xd8\xff"))
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    )


def _sticker_uploads(content_type: str, body: bytes) -> list[bytes]:
    """完整校验 multipart 后再入库，数量超限时不产生部分写入。"""
    if len(body) > MAX_STICKER_BODY_BYTES:
        raise ValueError("请求体最大 64MB")
    if "\r" in content_type or "\n" in content_type:
        raise ValueError("上传格式无效")
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
    )
    if message.get_content_type() != "multipart/form-data" or not message.is_multipart() or message.defects:
        raise ValueError("上传格式无效")
    files = [part for part in message.iter_parts() if part.get_filename() is not None]
    if not files:
        raise ValueError("还没选文件")
    if len(files) > MAX_STICKER_FILES:
        raise ValueError("一次最多 50 个文件")
    if any(part.is_multipart() or part.defects for part in files):
        raise ValueError("上传格式无效")
    return [part.get_payload(decode=True) or b"" for part in files]


@dataclass
class _State:
    """控制台共享的可变状态（写盘用锁串行，避免两次保存互相覆盖）。"""

    config_path: Path
    settings: Settings | None
    boot_error: str | None = None
    started_at: float = 0.0
    backup_dir: Path | None = None
    # 回复记录：装配根创建的同一个实例（管线写、控制台读）。None = 记录关闭。
    journal: ReplyJournal | None = None
    billing: BillingStore | None = None
    # 实时运行态（并发占用、活跃会话数、MCP 探测结果）：由装配根注入的只读回调，
    # 控制台不反向 import 会话层，读不到也只是少一块信息。
    live: Callable[[], dict[str, Any]] | None = None
    # 「知识库」「群风格」两页的数据来源（键是页面名：kb / style）
    sources: dict[str, PageSource] = field(default_factory=dict)
    stickers: StickerSource | None = None
    # 群名解析：装配完成后注入的同步目录（内部会投递回机器人事件循环）。
    # None = 救援模式或尚未装配，页面显示群标识。
    group_directory: Any | None = None
    # 热重载：保存成功后由装配根提供的回调（内部投递回事件循环）。
    # None = 救援模式（没有运行中的组件），改动只能重启生效。
    reloader: Callable[[], dict[str, Any]] | None = None
    lock: threading.Lock = threading.Lock()

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    def read_text(self) -> tuple[str, dict[str, Any]]:
        """读取配置文本；文件不存在时给出模板文本，保存时才真正落盘。"""
        meta: dict[str, Any] = {
            "path": str(self.config_path),
            "exists": self.config_path.exists(),
            "seeded_from": "",
            "mtime": 0,
            "writable": os.access(self.config_path.parent, os.W_OK),
        }
        if self.config_path.exists():
            meta["mtime"] = int(self.config_path.stat().st_mtime)
            return self.config_path.read_text(encoding="utf-8"), meta

        example = self.config_path.with_name("config.yaml.example")
        if example.exists():
            meta["seeded_from"] = example.name
            return example.read_text(encoding="utf-8"), meta
        meta["seeded_from"] = "内置骨架"
        return _SKELETON, meta

    def snapshot(self) -> dict[str, Any]:
        """一次给全界面需要的东西：字段表、当前值、掩码、启动问题。"""
        text, meta = self.read_text()
        raw, parse_error = _parse_raw(text)

        values = field_defaults()
        masks: dict[str, dict[str, Any]] = {}
        for section in SECTIONS:
            block = raw.get(section.id)
            if not isinstance(block, dict):
                continue
            for item in section.fields:
                if item.key not in block:
                    continue
                path = f"{section.id}.{item.key}"
                if path in SECRET_PATHS:
                    masks[path] = _mask(str(block[item.key] or ""))
                    values[path] = ""
                else:
                    values[path] = block[item.key]

        servers = []
        mcp_block = raw.get("mcp")
        if isinstance(mcp_block, dict) and isinstance(mcp_block.get("servers"), list):
            for entry in mcp_block["servers"]:
                if not isinstance(entry, dict):
                    continue
                servers.append({key: entry.get(key) for key in SERVER_FIELD_ORDER})

        missing, invalid, _ = check_config(raw, quiet=True) if not parse_error else ([], [], None)
        issues = _collect_issues(missing, invalid)

        return {
            "version": __version__,
            "meta": {**meta, "parse_error": parse_error},
            "status": self._status(),
            "sections": describe(),
            "serverFields": describe_servers(),
            # 新增服务端时的完整默认值：前端不必猜哪些字段必填
            "serverDefaults": ServerConfig().model_dump(),
            # 「学习模型配置」这类字段的候选来自 profiles 段，不是静态枚举
            "profileChoices": _profile_choices(raw),
            "values": values,
            "servers": servers,
            "secrets": masks,
            "issues": issues,
            # 顶栏用它显示「记录」徽标，不必为了一个数字再拉一次 dashboard
            "records": {
                "count": self.journal.count() if self.journal is not None else 0,
                "capacity": self.journal.capacity if self.journal is not None else 0,
            },
        }

    def _status(self) -> dict[str, Any]:
        settings = self.settings
        servers: list[dict[str, Any]] = []
        model = ""
        ai_profile = ""
        ai_profiles = 0
        ai_default_custom = False
        groups_bound = 0
        if settings is not None:
            model = settings.default_llm().model
            ai_profile = settings.profile_name(settings.profiles.default)
            ai_profiles = len(settings.profiles.items)
            ai_default_custom = bool(settings.profiles.default)
            groups_bound = len(settings.profiles.bindings)
            servers = [
                {"name": item.name, "url": item.url, "enabled": item.enabled} for item in settings.behavior.mcp.servers
            ]
        return {
            "uptime_s": int(time.time() - self.started_at) if self.started_at else 0,
            "model": model,
            "ai_profile": ai_profile,
            "ai_profiles": ai_profiles,
            "ai_default_custom": ai_default_custom,
            "groups_bound": groups_bound,
            "servers": servers,
            "boot_error": self.boot_error or "",
            "config_ok": self.settings is not None,
            "pid": os.getpid(),
            "python": platform.python_version(),
        }

    # ------------------------------------------------------------------
    # 控制台：运行态与回复记录
    # ------------------------------------------------------------------

    def dashboard(self) -> dict[str, Any]:
        """控制台首屏：运行状态、聚合指标、最近活动。

        配置项来自启动时的 :class:`Settings`（所以页面上写「改动需重启生效」），
        实时计数来自装配根注入的 ``live`` 回调，缺哪块就省哪块，绝不因此 500。
        """
        journal = self.journal
        stats = journal.stats() if journal is not None else _empty_stats()
        recent = journal.summaries(limit=8)[0] if journal is not None else []
        return {
            "version": __version__,
            "now": time.time(),
            "status": self._status(),
            "live": self._live(),
            "model": self._model_view(),
            "mcp": self._mcp_view(),
            "features": self._feature_view(),
            "stats": stats,
            "recent": recent,
            "system": self._system_view(),
        }

    def expenses(self, params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        def one(key: str, default: str = "") -> str:
            return (params.get(key) or [default])[0]

        store = self.billing
        if store is None:
            return HTTPStatus.OK, {
                "ok": True, "items": [], "total": 0, "cost": "0",
                "requests": 0, "unknown": 0, "unpriced": 0, "options": {}, "keys": {},
                "group_ids": [],
            }
        try:
            result = store.query(
                start=one("start"), end=one("end"), group_by=one("group_by", "key_scope"),
                filters={key: one(key) for key in (
                    "key_id", "channel", "channel_id", "provider", "model", "purpose", "status", "billing_status",
                )},
                offset=_int_param(params, "offset", 0, 0, 1_000_000_000),
                limit=_int_param(params, "limit", 100, 1, 1000),
            )
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)}
        return HTTPStatus.OK, result

    def records(self, params: dict[str, list[str]]) -> dict[str, Any]:
        """回复记录列表（摘要），支持状态 / 模式 / 渠道 / 关键词过滤。"""
        journal = self.journal
        if journal is None:
            return {"ok": True, "enabled": False, "records": [], "total": 0, "capacity": 0, "file": ""}

        def one(key: str) -> str:
            return (params.get(key) or [""])[0].strip()

        items, total = journal.summaries(
            limit=_int_param(params, "limit", 60, 1, 200),
            offset=_int_param(params, "offset", 0, 0, 100000),
            status=one("status"),
            mode=one("mode"),
            channel=one("channel"),
            query=one("q"),
            session_key=one("session"),
        )
        return {
            "ok": True,
            "enabled": journal.enabled,
            "records": items,
            "total": total,
            "capacity": journal.capacity,
            "file": str(journal.path) if journal.path else "",
        }

    def record(self, record_id: str) -> dict[str, Any] | None:
        """一条完整记录（含提示词块与工具轨迹）。"""
        if self.journal is None:
            return None
        return self.journal.get(record_id)

    def clear_records(self) -> int:
        """清空内存里的记录（归档文件保留，重启后仍会回填）。"""
        if self.journal is None:
            return 0
        removed = self.journal.clear()
        _log.info(f"records cleared count={removed}")
        return removed

    def page(self, name: str, group_id: str = "") -> dict[str, Any]:
        """取一个数据页的快照；``group`` 给了就附带该群的正文条目。"""
        source = self.sources.get(name)
        if source is None:
            return {
                "ok": True,
                "available": False,
                "reason": "没有装配这个组件（救援模式，或功能被关闭）",
                "data": {},
            }
        try:
            data = source.snapshot()
            target = (group_id or "").strip()
            if target and source.detail is not None:
                data["detail"] = {"group_id": target, "notes": source.detail(target)}
        except Exception as exc:  # 快照失败不该让整页 500
            _log.warning(f"page snapshot failed name={name} err={type(exc).__name__}: {exc}")
            return {"ok": False, "available": True, "message": f"读取失败：{type(exc).__name__}", "data": {}}
        return {"ok": True, "available": True, "data": data}

    def reset_page(self, name: str, group_id: str) -> tuple[int, dict[str, Any]]:
        """忘掉某个群的风格/记忆。写操作，走与命令同一条路径（内存 + 磁盘 + 取消在飞任务）。"""
        target = (group_id or "").strip()
        if not target:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少 group_id"}
        source = self.sources.get(name)
        if source is None or source.reset is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "这个页面不支持重置"}
        try:
            removed = bool(source.reset(target))
        except Exception as exc:
            _log.warning(f"page reset failed name={name} group={target} err={type(exc).__name__}: {exc}")
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"重置失败：{type(exc).__name__}"}
        _log.info(f"page reset name={name} group={target} removed={removed}")
        return HTTPStatus.OK, {"ok": True, "removed": removed, "group_id": target}

    def sticker_page(self, params: dict[str, list[str]], *, stats: bool = False) -> dict[str, Any]:
        source = self.stickers
        if source is None:
            return {
                "ok": True, "available": False,
                "reason": "没有装配这个组件（救援模式，或功能被关闭）", "items": [], "total": 0,
            }
        try:
            if stats:
                data = source.snapshot()
            else:
                data = source.page(
                    status=(params.get("status") or [""])[0],
                    q=(params.get("q") or [""])[0],
                    offset=_int_param(params, "offset", 0, 0, 1000000),
                    limit=_int_param(params, "limit", 60, 1, 200),
                )
            return {**data, "ok": True, "available": True}
        except Exception as exc:
            _log.warning(f"sticker read failed err={type(exc).__name__}: {exc}")
            return {"ok": False, "available": True, "message": f"读取失败：{type(exc).__name__}"}

    def sticker_import(self, content_type: str, body: bytes) -> tuple[int, dict[str, Any]]:
        source = self.stickers
        if source is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有装配这个组件"}
        try:
            files = _sticker_uploads(content_type, body)
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)}
        counts = dict.fromkeys(("added", "duplicate", "blocked", "invalid", "full"), 0)
        try:
            for data in files:
                outcome = (
                    source.add(data, source="import")
                    if len(data) <= MAX_STICKER_BYTES and _sticker_image(data) else "invalid"
                )
                counts[outcome if outcome in counts else "invalid"] += 1
        except Exception as exc:
            _log.warning(f"sticker import failed err={type(exc).__name__}: {exc}")
            return HTTPStatus.INTERNAL_SERVER_ERROR, {
                "ok": False, **counts, "message": f"导入失败：{type(exc).__name__}",
            }
        return HTTPStatus.OK, {"ok": True, **counts}

    def sticker_action(self, action: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        source = self.stickers
        if source is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有装配这个组件"}
        sticker_id = payload.get("id")
        # 整库操作不需要单条 id
        if action not in ("clear", "relearn-all") and (
            not isinstance(sticker_id, str) or not _STICKER_ID.fullmatch(sticker_id)
        ):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "表情 ID 无效"}
        try:
            if action == "clear":
                if payload.get("confirm") is not True:
                    return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "请确认清空"}
                return HTTPStatus.OK, {"ok": True, "removed": source.clear()}
            if action == "relearn-all":
                if payload.get("confirm") is not True:
                    return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "请确认全部重新学习"}
                return HTTPStatus.OK, {"ok": True, "queued": source.relearn_all()}
            if action == "update":
                for key in ("meaning", "tone", "text_in_image"):
                    if key in payload and not isinstance(payload[key], str):
                        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "标签格式无效"}
                for key in ("emotions", "scenes"):
                    if key in payload and (
                        not isinstance(payload[key], list) or not all(isinstance(item, str) for item in payload[key])
                    ):
                        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "标签格式无效"}
                if "pinned" in payload and not isinstance(payload["pinned"], bool):
                    return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "标签格式无效"}
                verdict = source.update_tags(sticker_id, payload)
                if verdict == UPDATE_EMPTY:
                    return HTTPStatus.BAD_REQUEST, {
                        "ok": False, "message": "含义、情绪、场景不能同时为空（全被过滤也一样）",
                    }
                changed = verdict == "ok"
            elif action == "block":
                changed = source.set_blocked(sticker_id, "人工拉黑")
            elif action in ("unblock", "delete", "relearn"):
                changed = getattr(source, action)(sticker_id)
            else:
                return HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有这个接口"}
        except Exception as exc:
            _log.warning(f"sticker action failed action={action} err={type(exc).__name__}: {exc}")
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"操作失败：{type(exc).__name__}"}
        if not changed:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "这条记录不在了"}
        return HTTPStatus.OK, {"ok": True}

    def _live(self) -> dict[str, Any]:
        if self.live is None:
            return {}
        try:
            return dict(self.live() or {})
        except Exception as exc:  # 读不到实时状态不该让整页 500
            _log.debug(f"live view failed err={type(exc).__name__}: {exc}")
            return {"error": f"{type(exc).__name__}: {exc}"}

    def _model_view(self) -> dict[str, Any]:
        if self.settings is None:
            return {}
        llm = self.settings.behavior.llm
        return {
            "provider": llm.provider,
            "model": llm.model,
            "base_url": llm.base_url or "",
            "vision": llm.vision_model or "",
            "thinking": llm.thinking or "",
            "effort": llm.reasoning_effort or "",
            "join_thinking": llm.join_thinking or "",
            "join_effort": llm.join_reasoning_effort or "",
            "temperature": llm.temperature,
            "max_tokens": llm.max_tokens,
            "timeout_s": llm.timeout_s,
            "max_retries": llm.max_retries,
            "proxy": "on" if llm.effective_proxy else "off",
        }

    def _mcp_view(self) -> dict[str, Any]:
        if self.settings is None:
            return {"servers": [], "auth": False}
        probe = self._live().get("probe") or {}
        servers = []
        for item in self.settings.behavior.mcp.servers:
            result = probe.get(item.name) if isinstance(probe, dict) else None
            result = result if isinstance(result, dict) else {}
            servers.append(
                {
                    "name": item.name,
                    "url": item.url,
                    "enabled": item.enabled,
                    "timeout_ms": item.timeout_ms,
                    "max_retry": item.max_retry,
                    "proxy": "on" if item.proxy else "off",
                    "ok": result.get("ok"),
                    "tools": result.get("tools") or 0,
                    "instructions": bool(result.get("instructions")),
                    "error": result.get("error") or "",
                }
            )
        return {"servers": servers, "auth": bool(self.settings.behavior.mcp.auth_token)}

    def _feature_view(self) -> list[dict[str, str]]:
        """各能力的开关状态（控制台首页的能力开关区）。"""
        if self.settings is None:
            return []
        b = self.settings.behavior
        ambient = b.ambient
        if not ambient.enabled:
            ambient_state = "off"
        else:
            ambient_state = "observe" if ambient.observe_only else "on"
        return [
            {
                "name": "触发",
                "state": "on",
                "detail": f"名字 {'、'.join(ambient.names) or '—'} · 前缀 {b.bot.prefix or '无'}",
            },
            {
                "name": "模型配置",
                # 默认模型永远存在（顶层 llm），没有自定义模型配置也不算关闭
                "state": "on" if self.settings is not None else "off",
                "detail": (
                    f"{len(self.settings.profiles.items)} 套 · 绑定 "
                    f"{len(self.settings.profiles.bindings)} 群 · 默认 "
                    f"{self.settings.profile_name(self.settings.profiles.default)}"
                )
                if self.settings is not None
                else "—",
            },
            {
                "name": "旁听",
                "state": ambient_state,
                "detail": (
                    f"窗口 {ambient.window_size} 条 · 冷却 {ambient.cooldown_s:g}s · "
                    f"配额 {ambient.quota_per_hour or '不限'}/h"
                ),
            },
            {
                "name": "群风格",
                "state": "on" if b.style.enabled else "off",
                "detail": f"{b.style.min_messages} 条起学 · 每 {b.style.distill_every} 条归纳",
            },
            {
                "name": "群记忆",
                "state": "on" if b.groupkb.enabled else "off",
                "detail": f"注入 recent{b.groupkb.inject_recent}+top{b.groupkb.inject_top_k}",
            },
            {
                "name": "联网搜索",
                "state": "on" if b.web.enabled else "off",
                "detail": f"配额 {b.web.quota_per_hour or '不限'}/h · 每轮 {b.web.max_searches_per_turn} 次",
            },
            {
                "name": "语音合成",
                "state": "on" if b.tts.enabled else "off",
                "detail": f"音色 {b.tts.voice_id} · 最多 {b.tts.max_chars} 字",
            },
            {
                "name": "按钮",
                "state": "on" if b.reply.buttons_enabled else "off",
                "detail": f"{b.reply.button_columns} 列 · 有效期 {b.reply.button_ttl_s:g}s",
            },
            {
                "name": "图片",
                "state": "on" if b.images.enabled else "off",
                "detail": f"入向最多 {b.images.max_images} 张 · 出向最多 {b.reply.max_images} 张",
            },
            {
                "name": "会话记忆",
                "state": "on",
                "detail": f"{b.memory.max_turns} 轮 · {b.memory.idle_ttl_s:g}s 过期"
                f"{' · 落盘' if b.memory.persist else ' · 仅内存'}",
            },
            {
                "name": "并发",
                "state": "on",
                "detail": f"上限 {b.concurrency.max_concurrent} · 全局等待 {b.concurrency.global_wait_s:g}s",
            },
            {
                "name": "回复",
                "state": "on",
                "detail": f"单条 {b.reply.max_chars} 字 · 间隔 {b.reply.chunk_interval_s:g}s",
            },
            {
                "name": "日志",
                "state": "on",
                "detail": f"{b.logging.level.upper()} · {b.logging.file or '仅控制台'}",
            },
        ]

    def _system_view(self) -> dict[str, Any]:
        settings = self.settings
        mtime = 0
        if self.config_path.exists():
            try:
                mtime = int(self.config_path.stat().st_mtime)
            except OSError:
                mtime = 0
        return {
            "pid": os.getpid(),
            "python": platform.python_version(),
            "version": __version__,
            "config_path": str(self.config_path),
            "config_exists": self.config_path.exists(),
            "config_mtime": mtime,
            "uptime_s": int(time.time() - self.started_at) if self.started_at else 0,
            "started_at": self.started_at,
            "log_level": settings.behavior.logging.level if settings else "",
            "log_file": (settings.behavior.logging.file or "") if settings else "",
            "boot_error": self.boot_error or "",
            "records_file": str(self.journal.path) if self.journal and self.journal.path else "",
            "records_capacity": self.journal.capacity if self.journal else 0,
        }

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------

    def _reload(self) -> dict[str, Any]:
        """保存成功后让运行中的组件吃下新配置。

        没有装配根（救援模式）时明确说「只能重启」——比让页面显示「已生效」
        然后发现没变要省事得多。
        """
        reloader = self.reloader
        if reloader is None:
            return {
                "available": False,
                "ok": False,
                "hot": [],
                "restart": [],
                "rebuilt": [],
                "message": "控制台还没连上机器人，改动重启后生效",
            }
        try:
            result = reloader() or {}
        except Exception as exc:  # 热更失败不该让保存接口 500
            _log.warning(f"hot reload failed err={type(exc).__name__}: {exc}")
            return {
                "available": True,
                "ok": False,
                "hot": [],
                "restart": [],
                "rebuilt": [],
                "message": f"改动已写入文件，但没能即时生效（{type(exc).__name__}），重启后生效",
            }
        return {"available": True, **result}

    def save(self, values: dict[str, Any], servers: list[Any] | None, force: bool) -> tuple[int, dict[str, Any]]:
        """校验 → 文本级补丁 → 原子写。返回 ``(HTTP 状态码, 响应体)``。"""
        unknown = sorted(path for path in values if path not in _ALLOWED_PATHS)
        if unknown:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": f"未知字段：{', '.join(unknown)}"}

        with self.lock:
            text, meta = self.read_text()
            try:
                loaded = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "message": f"当前 config.yaml 无法解析，先手工修好再保存：{exc}",
                }
            raw = loaded if isinstance(loaded, dict) else {}

            changes = _unflatten(values)
            sections = set(changes)
            merged = _deep_merge(raw, changes)
            if servers is not None:
                sections.add("mcp")
                mcp_block = merged.get("mcp")
                merged["mcp"] = {
                    **(mcp_block if isinstance(mcp_block, dict) else {}),
                    "servers": _merge_servers(raw, servers),
                }

            missing, invalid, _ = check_config(merged, quiet=True)
            issues = _collect_issues(missing, invalid)
            if issues and not force:
                blockers = _save_blockers(raw, issues, sections)
                if blockers:
                    return HTTPStatus.UNPROCESSABLE_ENTITY, {
                        "ok": False,
                        "message": "按启动期的规则校验没通过；确认要写进去可以强制保存",
                        "issues": blockers,
                    }

            document = ConfigDocument(text)
            created = sections - raw.keys()
            for section in merged:
                if section in created:
                    document.replace_section(section, render_section(section, merged[section]))

            wrote: list[str] = []
            failed: list[dict[str, str]] = []
            for path, value in values.items():
                section, _, key = path.partition(".")
                try:
                    if section not in created:
                        document.set_value(section, key, value)
                    wrote.append(path)
                except PatchError as exc:
                    failed.append({"path": path, "message": str(exc)})

            if servers is not None:
                existing_mcp = raw.get("mcp")
                existing_servers = existing_mcp.get("servers") if isinstance(existing_mcp, dict) else None
                if isinstance(existing_servers, list) and existing_servers:
                    wrote_servers, failed_servers = self._patch_servers(document, raw, servers)
                    wrote.extend(wrote_servers)
                    failed.extend(failed_servers)
                else:
                    initial_servers = merged["mcp"]["servers"]
                    try:
                        if "mcp" not in created and initial_servers != existing_servers:
                            document.set_initial_servers(initial_servers)
                        wrote.extend("mcp.servers[+]" for _ in initial_servers)
                    except PatchError as exc:
                        failed.append({"path": "mcp.servers", "message": str(exc)})

            if failed:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "message": "有字段没能写入，文件保持原样（未保存）",
                    "failed": failed,
                    "issues": issues,
                }

            if not document.changed:
                return HTTPStatus.OK, {"ok": True, "wrote": [], "issues": issues, "backup": "", "changed": False}

            try:
                backup = write_config(self.config_path, document.text, self.backup_dir)
            except OSError as exc:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "message": f"写盘失败：{exc}",
                    "issues": issues,
                }

            _log.info(
                f"config saved path={self.config_path} fields={len(wrote)} force={force} "
                f"issues={len(issues)} backup={backup.name if backup else '-'}"
            )
            reload = self._reload()
            return HTTPStatus.OK, {
                "ok": True,
                "changed": True,
                "wrote": wrote,
                "issues": issues,
                "backup": str(backup) if backup else "",
                "reload": reload,
                "restart_required": not reload.get("ok") or bool(reload.get("restart")),
            }

    # ------------------------------------------------------------------
    # 模型配置：顶层默认模型 + 读写 ``profiles`` 段
    # ------------------------------------------------------------------

    @staticmethod
    def _llm_view(llm: dict[str, Any]) -> dict[str, Any]:
        """一套模型参数的展示形态（默认模型卡与配置项共用，明文 key 只给掩码）。"""
        return {
            "provider": str(llm.get("provider") or "deepseek"),
            "model": str(llm.get("model") or ""),
            "base_url": str(llm.get("base_url") or ""),
            "vision_model": str(llm.get("vision_model") or ""),
            "temperature": llm.get("temperature", 0.3),
            "max_tokens": llm.get("max_tokens", 0),
            "thinking": str(llm.get("thinking") or ""),
            "reasoning_effort": str(llm.get("reasoning_effort") or ""),
            "timeout_s": llm.get("timeout_s", 60.0),
            "max_retries": llm.get("max_retries", 2),
            "proxy_enabled": bool(llm.get("proxy_enabled", False)),
            "proxy": str(llm.get("proxy") or ""),
            "billing_cache_hit": llm.get("billing_cache_hit"),
            "billing_cache_miss": llm.get("billing_cache_miss"),
            "billing_output": llm.get("billing_output"),
            "billing_offpeak_cache_hit": llm.get("billing_offpeak_cache_hit"),
            "billing_offpeak_cache_miss": llm.get("billing_offpeak_cache_miss"),
            "billing_offpeak_output": llm.get("billing_offpeak_output"),
            "billing_peak_hours": llm.get("billing_peak_hours", ""),
            "billing_peak_days": llm.get("billing_peak_days", ""),
            "api_key": _mask(str(llm.get("api_key") or "")),
        }

    # ------------------------------------------------------------------
    # 音色管理（IndexTTS-2.5）：控制台上传参考音、登记与删除音色
    # ------------------------------------------------------------------

    def _voice_admin(self) -> tuple[ModelVerseVoiceAdmin | None, str]:
        """按文件里当前的 ``tts`` 段造客户端——保存后不重启也能管理音色。"""
        raw = _parse_raw(self.read_text()[0])[0]
        tts = raw.get("tts")
        tts = tts if isinstance(tts, dict) else {}
        if str(tts.get("provider") or "") != "modelverse":
            return None, "只有合成方式选 IndexTTS-2.5 时才能管理音色"
        api_key = str(tts.get("api_key") or "").strip()
        if not api_key:
            return None, "先填「合成 Key」（ModelVerse 的 API Key）"
        base = str(tts.get("base_url") or "").strip() or TTS_DEFAULT_BASE_URLS["modelverse"]
        return ModelVerseVoiceAdmin(api_key, base_url=base), ""

    def tts_voices(self) -> tuple[int, dict[str, Any]]:
        """列出平台预设音色与自建音色。"""
        admin, reason = self._voice_admin()
        if admin is None:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": reason}
        try:
            voices = admin.list()
        except ModelVerseVoiceError as exc:
            return HTTPStatus.BAD_GATEWAY, {"ok": False, "message": str(exc)}
        return HTTPStatus.OK, {"ok": True, **voices}

    def create_tts_voice(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """上传参考音并登记成音色：一步完成，前端不必分两次请求。"""
        admin, reason = self._voice_admin()
        if admin is None:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": reason}

        encoded = str(payload.get("audio") or "").strip()
        if not encoded:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "还没选参考音"}
        try:
            audio = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "参考音数据不是合法的 base64"}
        if len(audio) > MAX_VOICE_BYTES:
            return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {
                "ok": False,
                "message": f"参考音最大 15 MiB，当前 {len(audio) / 1024 / 1024:.1f} MiB",
            }
        try:
            duration_ms = int(payload.get("duration_ms") or 0)
        except (TypeError, ValueError):
            duration_ms = 0
        if duration_ms <= 0:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "读不出参考音时长，换一个文件再试"}

        try:
            created = admin.create(
                str(payload.get("name") or ""),
                audio,
                str(payload.get("filename") or "reference.wav"),
                duration_ms,
            )
        except ModelVerseVoiceError as exc:
            return HTTPStatus.BAD_GATEWAY, {"ok": False, "message": str(exc)}
        _log.info(f"tts voice created id={created['id']} name={created['name']} bytes={len(audio)}")
        return HTTPStatus.OK, {"ok": True, **created}

    def delete_tts_voice(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        admin, reason = self._voice_admin()
        if admin is None:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": reason}
        voice_id = str(payload.get("id") or "").strip()
        if not voice_id:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺音色 ID"}
        try:
            admin.delete(voice_id)
        except ModelVerseVoiceError as exc:
            return HTTPStatus.BAD_GATEWAY, {"ok": False, "message": str(exc)}
        _log.info(f"tts voice deleted id={voice_id}")
        return HTTPStatus.OK, {"ok": True}

    def profiles_view(self) -> dict[str, Any]:
        """模型配置页的全部数据：文件里的现值 + 掩码 + 校验问题 + 弹窗字段表。

        刻意读**文件**而不是启动期的 :class:`Settings`：保存后不重启也要看到
        刚写进去的内容，否则用户会以为保存失败了。
        """
        text, meta = self.read_text()
        raw, parse_error = _parse_raw(text)

        block = raw.get("profiles")
        block = block if isinstance(block, dict) else {}
        items_raw = block.get("items")
        items_raw = items_raw if isinstance(items_raw, list) else []
        bindings_raw = block.get("bindings")
        bindings_raw = bindings_raw if isinstance(bindings_raw, list) else []

        profiles: list[dict[str, Any]] = []
        for entry in items_raw:
            if not isinstance(entry, dict):
                continue
            llm = entry.get("llm")
            llm = llm if isinstance(llm, dict) else {}
            profiles.append(
                {
                    "id": str(entry.get("id") or ""),
                    "name": str(entry.get("name") or ""),
                    **self._llm_view(llm),
                    "bound": [],
                }
            )

        bindings: list[dict[str, Any]] = []
        for entry in bindings_raw:
            if not isinstance(entry, dict):
                continue
            group = str(entry.get("group") or "").strip()
            chain = entry.get("profiles")
            if isinstance(chain, list):
                chain = [str(item).strip() for item in chain if str(item).strip()]
            else:
                # 旧版单值写法：一个群一条绑定
                legacy = str(entry.get("profile") or "").strip()
                chain = [legacy] if legacy else []
            if group:
                bindings.append({"group": group, "profiles": chain})

        bound: dict[str, list[str]] = {}
        for binding in bindings:
            for profile in binding["profiles"]:
                bound.setdefault(profile, []).append(binding["group"])
        for item in profiles:
            item["bound"] = bound.get(item["id"], [])

        base_llm = raw.get("llm")
        base_llm = base_llm if isinstance(base_llm, dict) else {}
        base = {**self._llm_view(base_llm), "bound": bound.get("", [])}

        issues: list[dict[str, str]] = []
        if not parse_error:
            try:
                section = ProfilesSection.model_validate(block)
                issues = [_issue(item, "invalid") for item in check_profiles(section, _llm_from_raw(raw))]
            except ValidationError as exc:
                for error in exc.errors():
                    location = ".".join(str(part) for part in (error.get("loc") or ()))
                    issues.append(_issue(f"profiles.{location}：{error.get('msg', '取值非法')}", "invalid"))

        return {
            "ok": True,
            "meta": {**meta, "parse_error": parse_error},
            "default": str(block.get("default") or "").strip(),
            "profiles": profiles,
            "bindings": bindings,
            # 群绑定只能选「群风格已记录」的群：至少说明这个群有历史、不是凭空填的 id
            "style_groups": self._style_groups(),
            "base": base,
            "fields": describe_profile_fields(),
            "issues": issues,
        }

    def group_names(self, group_ids: list[str]) -> dict[str, Any]:
        """批量把群标识解析成群名；失败也返回 ``ok``，由前端用短标识兜底。"""
        directory = self.group_directory
        if directory is None:
            return {"ok": True, "names": {}, "error": "群名称解析不可用（控制台未连上机器人）"}
        try:
            names, error = directory.resolve(group_ids)
        except Exception as exc:  # 展示层失败不该让请求 500
            return {"ok": True, "names": {}, "error": f"群名称解析失败（{type(exc).__name__}）"}
        return {"ok": True, "names": names, "error": error}

    def _style_groups(self) -> list[dict[str, Any]]:
        """群风格已记录的群（按活跃度排序）；没装配风格组件时为空。"""
        source = self.sources.get("style")
        if source is None:
            return []
        try:
            data = source.snapshot()
        except Exception as exc:  # 读不到候选不该让整页失败
            _log.debug(f"style groups failed err={type(exc).__name__}: {exc}")
            return []
        groups = data.get("groups") if isinstance(data, dict) else None
        result: list[dict[str, Any]] = []
        for item in groups or []:
            if not isinstance(item, dict):
                continue
            group_id = str(item.get("group_id") or "").strip()
            if not group_id:
                continue
            result.append(
                {
                    "id": group_id,
                    "messages": int(item.get("messages_seen") or 0),
                    "level": int(item.get("level") or 0),
                    "level_text": str(item.get("level_text") or ""),
                }
            )
        return result

    def save_profiles(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """校验并整段重写 ``profiles``；其余段落逐字节不动。

        ``api_key`` 的约定：字段**缺省** = 保持原值（界面不回显密钥），
        显式传空串 = 清空（改成复用顶层 key），传非空 = 覆盖。
        """
        with self.lock:
            text, _meta = self.read_text()
            try:
                loaded = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                return HTTPStatus.CONFLICT, {
                    "ok": False,
                    "message": f"当前 config.yaml 无法解析，先手工修好再保存：{exc}",
                }
            raw = loaded if isinstance(loaded, dict) else {}

            existing_block = raw.get("profiles")
            existing_block = existing_block if isinstance(existing_block, dict) else {}
            existing_items = existing_block.get("items")
            existing_items = existing_items if isinstance(existing_items, list) else []
            existing = {
                str(entry["id"]): entry
                for entry in existing_items
                if isinstance(entry, dict) and entry.get("id")
            }

            # 缺哪个键就保留哪个：接口可以被单独调用（只改默认 / 只改绑定），
            # 不能因为请求里没带 profiles 就把整段删掉。
            replace_items = isinstance(payload.get("profiles"), list)
            if replace_items:
                items_payload = payload["profiles"]
            else:
                items_payload = existing_items
            if isinstance(payload.get("bindings"), list):
                bindings_payload = payload["bindings"]
            else:
                existing_bindings = existing_block.get("bindings")
                bindings_payload = existing_bindings if isinstance(existing_bindings, list) else []
            default = (
                str(payload.get("default") or "").strip()
                if "default" in payload
                else str(existing_block.get("default") or "").strip()
            )

            used: set[str] = set()
            built: list[dict[str, Any]] = []
            for index, entry in enumerate(items_payload):
                if not isinstance(entry, dict):
                    continue
                profile_id = str(entry.get("id") or "").strip() or _next_profile_id(used | set(existing))
                if profile_id in used:
                    return HTTPStatus.UNPROCESSABLE_ENTITY, {
                        "ok": False,
                        "message": f"模型配置 id 重复：{profile_id}",
                        "issues": [
                            {
                                "path": f"profiles.items[{index}].id",
                                "message": "id 必须唯一",
                                "level": "invalid",
                            }
                        ],
                    }
                used.add(profile_id)

                submitted = entry.get("llm")
                submitted = submitted if isinstance(submitted, dict) else {}
                # 只校验客户端提交的字段；原样透传的旧配置不该因为一条历史拼写错误
                # 让「只改默认」这种请求整个失败（pydantic 会忽略未知键）。
                if replace_items:
                    unknown = sorted(set(submitted) - _PROFILE_LLM_FIELDS)
                    if unknown:
                        return HTTPStatus.BAD_REQUEST, {
                            "ok": False,
                            "message": f"模型配置 {profile_id} 含未知字段：{', '.join(unknown)}",
                        }
                old = existing.get(profile_id)
                old_llm = old.get("llm") if isinstance(old, dict) and isinstance(old.get("llm"), dict) else {}
                # 手写的高级字段（stop_sequences / extra_body / join_*）不在界面上，
                # 按 id 合并保留；界面上有的字段以提交值为准（空串表示清空）。
                llm = {**old_llm, **{key: value for key, value in submitted.items() if key in _PROFILE_LLM_FIELDS}}
                built.append(
                    {
                        "id": profile_id,
                        "name": str(entry.get("name") or "").strip() or profile_id,
                        "llm": llm,
                    }
                )

            bindings: list[dict[str, Any]] = []
            for entry in bindings_payload:
                if not isinstance(entry, dict):
                    continue
                group = str(entry.get("group") or "").strip()
                submitted = entry.get("profiles")
                if isinstance(submitted, list):
                    chain = [str(item).strip() for item in submitted if str(item).strip()]
                else:
                    legacy = str(entry.get("profile") or "").strip()
                    chain = [legacy] if legacy else []
                if not group and not chain:
                    continue
                bindings.append({"group": group, "profiles": chain})

            try:
                section = ProfilesSection.model_validate(
                    {"default": default, "items": built, "bindings": bindings}
                )
            except ValidationError as exc:
                issues = []
                for error in exc.errors():
                    location = ".".join(str(part) for part in (error.get("loc") or ()))
                    issues.append(_issue(f"profiles.{location}：{error.get('msg', '取值非法')}", "invalid"))
                return HTTPStatus.UNPROCESSABLE_ENTITY, {
                    "ok": False,
                    "message": "模型配置里有非法项",
                    "issues": issues,
                }

            issues = [_issue(item, "invalid") for item in check_profiles(section, _llm_from_raw(raw))]
            if issues:
                return HTTPStatus.UNPROCESSABLE_ENTITY, {
                    "ok": False,
                    "message": "按启动期的规则校验没通过",
                    "issues": issues,
                }

            # exclude_none：null 在这里等于「用默认」，写出来只是噪声。
            # 空串（例如被清空的 api_key）保留——它表达「不自己填，复用顶层 key」。
            block = render_section("profiles", section.model_dump(exclude_unset=True, exclude_none=True))
            document = ConfigDocument(text)
            document.replace_section("profiles", block, header=_PROFILES_HEADER)
            if not document.changed:
                return HTTPStatus.OK, {"ok": True, "changed": False, "view": self.profiles_view()}

            try:
                backup = write_config(self.config_path, document.text, self.backup_dir)
            except OSError as exc:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"写盘失败：{exc}"}

            _log.info(
                f"profiles saved path={self.config_path} count={len(section.items)} "
                f"bindings={len(section.bindings)} default={section.default or 'llm'} "
                f"backup={backup.name if backup else '-'}"
            )
            reload = self._reload()
            return HTTPStatus.OK, {
                "ok": True,
                "changed": True,
                "backup": str(backup) if backup else "",
                "reload": reload,
                "restart_required": not reload.get("ok") or bool(reload.get("restart")),
                # 视图在热更之后再取：模型配置卡要显示刚刚换成的那套
                "view": self.profiles_view(),
            }

    def test_profile(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """用提交值（或已存配置）发一次最小补全，验证端点、密钥与模型能不能通。

        读**文件**而不是运行中的 :class:`Settings`：刚保存、还没重启的配置也要能测。
        提交里的 ``api_key`` 为空 = 沿用原值（这套自己的 key，其次顶层 ``llm.api_key``），
        与界面「留空保持不变」的约定一致。
        """
        target = str(payload.get("id") or "").strip()
        draft = payload.get("llm")
        draft = draft if isinstance(draft, dict) else {}

        raw = _parse_raw(self.read_text()[0])[0]
        # 顶层 llm 既充当默认模型卡的底稿，也是这套配置没自己 key 时的回落来源
        base_llm = raw.get("llm")
        base_llm = base_llm if isinstance(base_llm, dict) else {}
        base = _llm_from_raw(raw)

        stored: dict[str, Any] = dict(base_llm)
        if target:
            block = raw.get("profiles")
            items = block.get("items") if isinstance(block, dict) else None
            entry = next(
                (
                    item
                    for item in items or []
                    if isinstance(item, dict) and str(item.get("id") or "").strip() == target
                ),
                None,
            )
            if entry is None:
                return HTTPStatus.NOT_FOUND, {"ok": False, "message": f"没有这套模型配置：{target}"}
            entry_llm = entry.get("llm") if isinstance(entry, dict) else None
            stored = dict(entry_llm) if isinstance(entry_llm, dict) else {}
        stored.update({key: value for key, value in draft.items() if key in _PROFILE_LLM_FIELDS})

        try:
            llm = LLMConfig.model_validate(stored)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            where = ".".join(str(part) for part in (first.get("loc") or ()))
            message = f"{where}：{first.get('msg', '取值非法')}" if where else str(first.get("msg") or "取值非法")
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "message": f"模型参数不合法 · {message}"}

        api_key = (llm.api_key or "").strip() or (base.api_key or "").strip()
        if not api_key:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "message": "没有可用的 API Key：先填这一套的 key，或先填默认模型的 key",
            }
        if not llm.model:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "还没有填模型名"}

        result = (
            chat_probe(llm, api_key, billing=self.billing) if self.billing is not None else chat_probe(llm, api_key)
        )
        _log.info(
            f"profile probe id={target or 'base'} model={llm.model} endpoint={result.get('endpoint')} "
            f"proxy={'on' if result.get('proxy') else 'off'} ok={result.get('ok')} "
            f"status={result.get('status')} ms={result.get('latency_ms')}"
        )
        return HTTPStatus.OK, result

    def _patch_servers(
        self,
        document: ConfigDocument,
        raw: dict[str, Any],
        servers: list[Any],
    ) -> tuple[list[str], list[dict[str, str]]]:
        """服务端列表的增删改：先改现有、再追加、最后删除（降序删不动前面的下标）。"""
        wrote: list[str] = []
        failed: list[dict[str, str]] = []
        existing = raw.get("mcp", {}).get("servers") if isinstance(raw.get("mcp"), dict) else None
        existing_count = len(existing) if isinstance(existing, list) else 0

        submitted: set[int] = set()
        additions: list[dict[str, Any]] = []
        for item in servers:
            if not isinstance(item, dict):
                continue
            origin = item.get("_origin")
            origin = int(origin) if isinstance(origin, int) else -1
            payload = {key: item.get(key) for key in SERVER_FIELD_ORDER if key in item}
            if "proxy" in payload and not payload["proxy"]:
                payload["proxy"] = None
            if origin < 0 or origin >= existing_count:
                additions.append(payload)
                continue
            submitted.add(origin)
            for key, value in payload.items():
                try:
                    document.set_server_value(origin, key, value)
                    wrote.append(f"mcp.servers[{origin}].{key}")
                except PatchError as exc:
                    failed.append({"path": f"mcp.servers[{origin}].{key}", "message": str(exc)})

        for payload in additions:
            try:
                if not payload.get("url"):
                    payload["url"] = ""
                payload.setdefault("name", "amiya")
                document.add_server(payload)
                wrote.append("mcp.servers[+]")
            except PatchError as exc:
                failed.append({"path": "mcp.servers[+]", "message": str(exc)})

        for index in range(existing_count - 1, -1, -1):
            if index in submitted:
                continue
            try:
                document.remove_server(index)
                wrote.append(f"mcp.servers[{index}].deleted")
            except PatchError as exc:
                failed.append({"path": f"mcp.servers[{index}]", "message": str(exc)})
        return wrote, failed


class _Handler(BaseHTTPRequestHandler):
    """只认几个固定路由；不实现目录浏览，静态资源按白名单映射。"""

    server_version = "StellarConsole"
    sys_version = ""

    @property
    def state(self) -> _State:
        return self.server.state  # type: ignore[attr-defined]

    @property
    def token(self) -> str:
        return self.server.token  # type: ignore[attr-defined]

    # ------------------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # 覆盖基类签名
        _log.debug(f"http {self.address_string()} {fmt % args}")

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _sticker_binary(self, sticker_id: str = "", *, export: bool = False) -> None:
        source = self.state.stickers
        if source is None or (not export and not _STICKER_ID.fullmatch(sticker_id)):
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "资源不存在"})
            return
        try:
            if export:
                body, mime = source.export(), "application/zip"
            else:
                result = source.get_file(sticker_id)
                if result is None:
                    self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "资源不存在"})
                    return
                body, ext = result
                mime = _STICKER_TYPES.get(ext, ext)
                if mime not in _STICKER_TYPES.values():
                    self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "资源不存在"})
                    return
        except Exception as exc:
            _log.warning(f"sticker file failed err={type(exc).__name__}: {exc}")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": "读取失败"})
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if export:
            self.send_header("Content-Disposition", 'attachment; filename="stickers.zip"')
        self.end_headers()
        self.wfile.write(body)

    def _asset(self, name: str) -> None:
        """发一个静态资源。

        ``name`` 是相对 ``ASSET_DIR`` 的路径，来自请求 URL，因此必须自己挡住
        ``../``：解析后不在目录内一律当作不存在。页面自身不带凭据，所以也不需要口令。
        带 ETag：前端改造后刷新即可看到新版本，同时避免每次重下几百 KB 的 vendor。
        """
        root = ASSET_DIR.resolve()
        target = (root / name).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "资源不存在"})
            return

        info = target.stat()
        etag = f'"{info.st_mtime_ns}-{info.st_size}"'
        headers = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
        if self.headers.get("If-None-Match") == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            return

        body = target.read_bytes()
        encoding = ""
        # 构建时顺手留了一份 .gz；浏览器支持就直接发，1.5 MB 的 vendor 只走 436 KB
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            compressed = target.with_name(target.name + ".gz")
            if compressed.is_file():
                body = compressed.read_bytes()
                encoding = "gzip"

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", _ASSET_TYPES.get(target.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self, query: dict[str, list[str]]) -> bool:
        supplied = self.headers.get("X-Stellar-Token") or (query.get("token") or [""])[0]
        return token_matches(self.token, supplied)

    # ------------------------------------------------------------------

    def do_GET(self) -> None:  # BaseHTTPRequestHandler 约定
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        route = parsed.path.rstrip("/") or "/"

        if route in ("/", "/index.html"):
            self._asset("index.html")
            return
        if route.startswith("/assets/"):
            self._asset(route[len("/assets/") :])
            return
        if route == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return

        if not route.startswith("/api/"):
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有这个页面"})
            return
        if not self._authorized(query):
            self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "message": "需要访问口令", "auth": True})
            return

        if route == "/api/bootstrap":
            self._json(HTTPStatus.OK, self.state.snapshot())
        elif route == "/api/stickers":
            self._json(HTTPStatus.OK, self.state.sticker_page(query))
        elif route == "/api/stickers/stats":
            self._json(HTTPStatus.OK, self.state.sticker_page(query, stats=True))
        elif route == "/api/stickers/export":
            self._sticker_binary(export=True)
        elif route.startswith("/api/stickers/file/"):
            self._sticker_binary(route[len("/api/stickers/file/") :])
        elif route == "/api/profiles":
            self._json(HTTPStatus.OK, self.state.profiles_view())
        elif route == "/api/group-names":
            raw_ids = (query.get("ids") or [""])[0]
            ids = [part.strip() for part in raw_ids.split(",") if part.strip()][:50]
            self._json(HTTPStatus.OK, self.state.group_names(ids))
        elif route == "/api/dashboard":
            self._json(HTTPStatus.OK, self.state.dashboard())
        elif route == "/api/billing":
            status, body = self.state.expenses(query)
            self._json(status, body)
        elif route == "/api/records":
            self._json(HTTPStatus.OK, self.state.records(query))
        elif route == "/api/tts/voices":
            status, body = self.state.tts_voices()
            self._json(status, body)
        elif route in ("/api/kb", "/api/style"):
            group = (query.get("group") or [""])[0]
            self._json(HTTPStatus.OK, self.state.page(route.rsplit("/", 1)[-1], group))
        elif route.startswith("/api/records/"):
            record = self.state.record(route[len("/api/records/") :])
            if record is None:
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "这条记录不在了（可能已被挤掉或清空）"})
            else:
                self._json(HTTPStatus.OK, {"ok": True, "record": record})
        elif route == "/api/raw":
            text, meta = self.state.read_text()
            self._json(HTTPStatus.OK, {"ok": True, "text": text, "meta": meta})
        elif route == "/api/health":
            self._json(
                HTTPStatus.OK,
                {"ok": True, "version": __version__, "uptime_s": int(time.time() - self.state.started_at)},
            )
        else:
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有这个接口"})

    def do_POST(self) -> None:  # BaseHTTPRequestHandler 约定
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        route = parsed.path.rstrip("/") or "/"
        if route not in _POST_ROUTES:
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "没有这个接口"})
            return
        if not self._authorized(query):
            self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "message": "需要访问口令", "auth": True})
            return

        if route == "/api/stickers/import":
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_STICKER_BODY_BYTES:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "message": "请求体缺失或过大"})
                return
            status, body = self.state.sticker_import(self.headers.get("Content-Type") or "", self.rfile.read(length))
            self._json(status, body)
            return

        payload = self._read_json(MAX_VOICE_BODY_BYTES if route == "/api/tts/voices/create" else MAX_BODY_BYTES)
        if payload is None:
            return  # _read_json 已经回过错误

        if route.startswith("/api/stickers/"):
            status, body = self.state.sticker_action(route.rsplit("/", 1)[-1], payload)
            self._json(status, body)
            return
        if route == "/api/tts/voices/create":
            status, body = self.state.create_tts_voice(payload)
            self._json(status, body)
            return
        if route == "/api/tts/voices/delete":
            status, body = self.state.delete_tts_voice(payload)
            self._json(status, body)
            return
        if route == "/api/profiles/save":
            status, body = self.state.save_profiles(payload)
            self._json(status, body)
            return
        if route == "/api/profiles/test":
            status, body = self.state.test_profile(payload)
            self._json(status, body)
            return
        if route == "/api/records/clear":
            self._json(HTTPStatus.OK, {"ok": True, "removed": self.state.clear_records()})
            return
        if route in ("/api/kb/reset", "/api/style/reset"):
            status, body = self.state.reset_page(
                route.split("/")[2],
                str(payload.get("group_id") or ""),
            )
            self._json(status, body)
            return

        values = payload.get("values")
        if not isinstance(values, dict):
            values = {}
        servers = payload.get("servers")
        if servers is not None and not isinstance(servers, list):
            servers = None
        status, body = self.state.save(values, servers, bool(payload.get("force")))
        self._json(status, body)

    def _read_json(self, limit: int = MAX_BODY_BYTES) -> dict[str, Any] | None:
        """读请求体；失败时自己回 4xx 并返回 ``None``。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "message": "请求体缺失或过大"})
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": f"请求体不是合法 JSON：{exc}"})
            return None
        if not isinstance(payload, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": "请求体必须是对象"})
            return None
        return payload


class ConsoleHandle:
    """一个已启动（或待启动）的控制台，关停时先停线程再释放端口。"""

    def __init__(self, server: ThreadingHTTPServer, host: str) -> None:
        self.server = server
        self.host = host
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}"

    def serve_forever(self) -> None:
        """在当前线程阻塞运行（救援模式用）。"""
        self.server.serve_forever(poll_interval=0.2)

    def start(self) -> ConsoleHandle:
        self._thread = threading.Thread(target=self.serve_forever, name="stellar-webui", daemon=True)
        self._thread.start()
        return self

    def attach_live(self, view: Callable[[], dict[str, Any]]) -> None:
        """注入实时运行态回调（装配完成后才有组件可读，所以不能走构造函数）。"""
        self.server.state.live = view  # type: ignore[attr-defined]

    def attach_sources(self, sources: dict[str, PageSource]) -> None:
        """注入数据页来源（``kb`` / ``style``）；装配失败时页面显示「不可用」。"""
        self.server.state.sources.update(sources)  # type: ignore[attr-defined]

    def attach_stickers(self, service: StickerService | None) -> None:
        """把运行时服务绑成一组只读/动作函数；未装配时页面显示不可用。"""
        if service is None:
            self.server.state.stickers = None  # type: ignore[attr-defined]
            return
        self.server.state.stickers = StickerSource(  # type: ignore[attr-defined]
            snapshot=service.snapshot,
            page=service.page,
            file=service.get_file,
            add=service.add,
            update_tags=service.update_tags,
            set_blocked=service.set_blocked,
            unblock=service.unblock,
            delete=service.delete,
            relearn=service.relearn,
            relearn_all=service.relearn_all,
            export=service.export,
            clear=service.clear,
        )

    def attach_group_names(self, directory: Any) -> None:
        """注入群名目录（装配完成后才有 API 与事件循环）。"""
        self.server.state.group_directory = directory  # type: ignore[attr-defined]

    def attach_reload(self, reloader: Callable[[], dict[str, Any]]) -> None:
        """注入热重载回调；保存成功后同步调用，返回值原样给前端。"""
        self.server.state.reloader = reloader  # type: ignore[attr-defined]

    def close(self) -> None:
        try:
            self.server.shutdown()
        except Exception as exc:  # 关停失败不该阻塞进程退出
            _log.warning(f"console shutdown failed err={type(exc).__name__}: {exc}")
        try:
            self.server.server_close()
        except Exception as exc:
            _log.warning(f"console close failed err={type(exc).__name__}: {exc}")
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


def _build(state: _State, host: str, port: int, token: str) -> ConsoleHandle:
    server = ThreadingHTTPServer((host, port), _Handler)
    server.daemon_threads = True
    server.state = state  # type: ignore[attr-defined]
    server.token = token  # type: ignore[attr-defined]
    return ConsoleHandle(server, host)


def start_console(
    settings: Settings,
    config_path: str = DEFAULT_CONFIG_PATH,
    journal: ReplyJournal | None = None,
    billing: BillingStore | None = None,
) -> ConsoleHandle | None:
    """启动配置控制台（后台线程）。失败只 warn，绝不影响机器人本体。

    Args:
        settings: 启动期已校验通过的配置（用于状态栏展示，不回写）。
        config_path: 要读写的 ``config.yaml`` 路径；固定由调用方给，不接受客户端指定。
        journal: 回复记录（与 Pipeline 共用同一个实例）；``None`` 表示这个部署没开记录。
    """
    cfg = settings.behavior.webui
    if not cfg.enabled:
        _log.info("console disabled (webui.enabled=false)")
        return None

    state = _State(
        config_path=Path(config_path).resolve(),
        settings=settings,
        started_at=time.time(),
        backup_dir=_backup_dir(cfg.backup_dir),
        journal=journal,
        billing=billing,
    )
    try:
        handle = _build(state, cfg.host.strip(), cfg.port, cfg.token.strip())
    except OSError as exc:
        _log.warning(f"console bind failed host={cfg.host} port={cfg.port} err={exc}")
        return None

    handle.start()
    auth = "token" if cfg.token.strip() else "open"
    # 打实际绑定地址：容器里绑 0.0.0.0 时只写 127.0.0.1 会让人以为外面访问不到
    local = "" if cfg.host.strip() in _LOOPBACK else f" local={handle.url}"
    _log.info(f"console bound {cfg.host.strip()}:{cfg.port} (auth={auth}){local}")
    return handle


def run_rescue_console(config_path: str, error_text: str) -> bool:
    """配置校验失败时起一个「救援控制台」，让用户用网页改好再重启。

    没有 :class:`Settings` 时也只做纯文本编辑，因此照样能修「必填项没填」
    这类启动级错误——这正是它存在的理由：容器里起不来的那一刻，人能用的
    只有浏览器。

    Returns:
        ``True`` 表示控制台正常退出（用户按了 Ctrl-C），``False`` 表示绑不上端口。
    """
    path = Path(config_path).resolve()
    cfg = _best_effort_webui(path)

    token = cfg.token.strip()
    host = cfg.host.strip() or "127.0.0.1"
    if host not in _LOOPBACK and not token:
        # 救援模式下更要守住这条：宁可只给本机看，也不能把无口令的配置台放出去
        _log.warning(f"rescue console: host={host} without token, falling back to 127.0.0.1")
        host = "127.0.0.1"

    state = _State(
        config_path=path,
        settings=None,
        boot_error=error_text,
        started_at=time.time(),
        backup_dir=_backup_dir(cfg.backup_dir),
    )
    try:
        handle = _build(state, host, cfg.port, token)
    except OSError as exc:
        _log.warning(f"rescue console bind failed host={host} port={cfg.port} err={exc}")
        return False

    _log.info(f"rescue console on {handle.url} (startup config invalid, edit then restart)")
    try:
        handle.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        handle.server.server_close()
    return True


def _backup_dir(raw: str) -> Path | None:
    """``webui.backup_dir`` 留空 = 与配置文件同目录。"""
    text = (raw or "").strip()
    return Path(text).expanduser() if text else None


def _best_effort_webui(path: Path) -> WebUIConfig:
    """从可能已经坏掉的配置里尽力读 ``webui`` 段；读不到就用默认值。"""
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        block = loaded.get("webui") if isinstance(loaded, dict) else None
        if isinstance(block, dict):
            return WebUIConfig.model_validate(block)
    except Exception:  # 救援模式：任何解析失败都退回默认值
        pass
    return WebUIConfig()


__all__ = ["ConsoleHandle", "SECRET_PATHS", "run_rescue_console", "start_console", "token_matches"]
