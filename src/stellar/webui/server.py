"""配置控制台：一个随进程启动的小型 HTTP 界面。

页面分为**控制台**（运行状态与回复统计）、**系统配置**与**模型配置**（改 ``config.yaml``）、
**群聊管理**（群档案、模型组合、按群接话覆盖，以及两份学习档案的按群视图）、
**回复记录**（每次回复的完整链路，数据来自 :class:`ReplyJournal`）、
**运行日志**（内存日志环与日志文件尾部，见 :mod:`stellar.webui.logs_api`）与
**表情包**（库、学习队列与批量操作，数据来自 :class:`StickerSource`）。
写配置那部分的约束：

1. **零新依赖**：标准库 ``http.server`` + 原生前端。控制台不该为了「改配置」
   把 fastapi/uvicorn 拖进来——它们会连带一堆核心层不需要的东西。
2. **只改值**：写盘走 :mod:`stellar.webui.yamlpatch` 的文本级补丁，
   ``config.yaml`` 里那些「为什么是这个数」的注释一行都不能少。
3. **默认不可裸奔**：只监听得懂的口令或环回地址；非环回地址没有口令时，
   ``loader`` 直接拒绝启动，而不是等到被人改掉凭据才发现。
4. **出站请求只有两类**：配置页的「测试连接」（发一次最小补全，见
   :mod:`stellar.webui.probe`）与群聊图片代理（只允许 QQ 图床域名，见
   :mod:`stellar.webui.chat_image`）。两者都走标准库 ``urllib``。
"""

from __future__ import annotations

import hmac
import json
import os
import platform
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import yaml

from stellar import __version__
from stellar.config import (
    DEFAULT_CONFIG_PATH,
    GROUP_AMBIENT_FIELDS,
    Blocklist,
    GroupConfigStore,
    LLMConfig,
    Settings,
    check_config,
)
from stellar.config.models import (
    ServerConfig,
    WebUIConfig,
)
from stellar.core.accounts import AccountGroupMap
from stellar.core.billing import BillingStore, day_of
from stellar.core.chatlog import ChatLog
from stellar.core.journal import ReplyJournal
from stellar.core.logging import get_logger
from stellar.webui.chat_image import fetch_image
from stellar.webui.groups_api import (
    _ambient_from_raw as _ambient_from_raw,
)
from stellar.webui.groups_api import (
    _behavior_from_raw as _behavior_from_raw,
)
from stellar.webui.groups_api import (
    _GroupsStateMixin,
)
from stellar.webui.groups_api import (
    _overridable_dump as _overridable_dump,
)
from stellar.webui.logs_api import (
    _LogsStateMixin,
)
from stellar.webui.probe import chat_probe as chat_probe
from stellar.webui.profiles_api import (
    _llm_from_raw as _llm_from_raw,
)
from stellar.webui.profiles_api import (
    _next_preset_id as _next_preset_id,
)
from stellar.webui.profiles_api import (
    _next_profile_id as _next_profile_id,
)
from stellar.webui.profiles_api import (
    _profile_choices as _profile_choices,
)
from stellar.webui.profiles_api import (
    _ProfilesStateMixin,
)
from stellar.webui.schema import (
    SECTIONS,
    describe,
    describe_servers,
    field_defaults,
)
from stellar.webui.stickers_api import (
    _sticker_image as _sticker_image,
)
from stellar.webui.stickers_api import (
    _sticker_uploads as _sticker_uploads,
)
from stellar.webui.stickers_api import (
    _StickersStateMixin,
)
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
# 群列表一次最多探测多少个群的「在群状态」：bot_state 是 30 QPM，多出来的群不探测，
# 页面显示未知（不误标），点进详情再按单个群判定。
GROUP_PROBE_LIMIT = 24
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
    r"|profiles\.role_presets\[\d+\]\.(?:id|name|roles\.[\w]+)"
    r"|profiles\.active"
    r"|profiles\.bindings\[\d+\]\.(?:group|preset)"
    r")$"
)
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
# 会发外网请求或改东西的接口（配置保存、模型配置保存与测试、清空记录、重置单群风格/记忆）
_POST_ROUTES = (
    "/api/save",
    "/api/profiles/save",
    "/api/profiles/test",
    "/api/groups/ambient",
    "/api/groups/config",
    "/api/groups/self-tune/reset",
    "/api/groups/delete",
    "/api/groups/blocked",
    "/api/groups/chat/clear",
    "/api/records/clear",
    "/api/kb/reset",
    "/api/style/reset",
    "/api/style/trait/delete",
    "/api/style/block",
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
# 模型配置（由控制台维护）：模型预设 + 角色配置预设 + 群绑定
#   items[]          模型预设：provider / model / key / 温度 / 思考档位
#   role_presets[]   角色配置预设：一套「模型组合」，每个角色指向一个模型预设
#   active           进程生效的组合；留空 = 上面的 llm 段
#   bindings[].preset  群绑哪一套角色组合；调用失败由链尾的默认模型接手
#   在控制台「模型配置 / 群聊管理」页保存会重写本段，段外内容不受影响
# ----------------------------------------------------------------------------"""

# 模型配置弹窗提交的模型字段（其余手写字段按 id 合并保留）
_PROFILE_LLM_FIELDS = frozenset(LLMConfig.model_fields)

# 配置文件缺失时写出的最小骨架（example 也不在时兜底）
_SKELETON = """# AmiyaBot-Stellar 配置（由配置控制台创建）
secrets:
  qq_appid: ""
  qq_client_secret: ""

llm:
  provider: openai
  api_key: ""
  model: ""

mcp:
  servers:
    - name: amiya
      url: ""
"""


def _mask_accounts(value: Any) -> list[dict[str, Any]]:
    """账号列表的展示副本：密钥位清空，界面编辑时留空表示沿用原值（明文不出接口）。"""
    if not isinstance(value, list):
        return []
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        entry = {key: val for key, val in item.items() if key not in ("qq_client_secret", "qq_token")}
        entry["qq_client_secret"] = ""
        entry["qq_token"] = ""
        out.append(entry)
    return out


def _restore_account_secrets(raw: dict[str, Any], changes: dict[str, Any]) -> None:
    """把提交的 accounts 里留空的密钥补回当前文件里的旧值（按 id 或 appid 对齐）。"""
    secrets_block = changes.get("secrets")
    if not isinstance(secrets_block, dict) or "accounts" not in secrets_block:
        return
    incoming = secrets_block.get("accounts")
    if not isinstance(incoming, list):
        return
    existing_block = raw.get("secrets") if isinstance(raw.get("secrets"), dict) else {}
    existing_list = existing_block.get("accounts") if isinstance(existing_block.get("accounts"), list) else []
    if not existing_list and existing_block:
        appid = str(existing_block.get("qq_appid") or "").strip()
        if appid or str(existing_block.get("qq_client_secret") or "").strip():
            existing_list = [
                {
                    "id": appid,
                    "qq_appid": appid,
                    "qq_client_secret": existing_block.get("qq_client_secret") or "",
                    "qq_token": existing_block.get("qq_token") or "",
                }
            ]
    by_id: dict[str, dict[str, Any]] = {}
    by_appid: dict[str, dict[str, Any]] = {}
    for entry in existing_list:
        if not isinstance(entry, dict):
            continue
        appid = str(entry.get("qq_appid") or "").strip()
        ident = str(entry.get("id") or "").strip() or appid
        if ident:
            by_id[ident] = entry
        if appid:
            by_appid[appid] = entry
    for item in incoming:
        if not isinstance(item, dict):
            continue
        appid = str(item.get("qq_appid") or "").strip()
        ident = str(item.get("id") or "").strip() or appid
        old = by_id.get(ident) or by_appid.get(appid)
        if old is None:
            continue
        if not str(item.get("qq_client_secret") or "").strip():
            item["qq_client_secret"] = old.get("qq_client_secret") or ""
        if not str(item.get("qq_token") or "").strip():
            item["qq_token"] = old.get("qq_token") or ""


def _secret_paths() -> set[str]:
    """需要掩码的字段（界面上只显示「已设置 · 尾号」）。"""
    return {f"{section.id}.{item.key}" for section in SECTIONS for item in section.fields if item.kind == "secret"}


SECRET_PATHS = _secret_paths()

# 系统配置页的字段 + 顶层 ``llm``（模型配置页的默认模型卡会写这一组；
# 它不再出现在系统配置里，但保存接口仍要放行）
_ALLOWED_PATHS = {f"{section.id}.{item.key}" for section in SECTIONS for item in section.fields} | {
    f"llm.{key}" for key in LLMConfig.model_fields
} | {
    # 接话字段从系统配置搬到了群聊页：全局默认仍由同一个保存接口写回 ambient 段
    f"ambient.{key}" for key in GROUP_AMBIENT_FIELDS
}


def token_matches(expected: str, supplied: str) -> bool:
    """口令比对：空口令表示不鉴权；用 ``compare_digest`` 让比较耗时与内容无关。"""
    if not expected:
        return True
    return bool(supplied) and hmac.compare_digest(supplied, expected)


# 公网暴露时短口令撑不过几小时字典扫：按来源 IP 记失败次数，超限先锁一段时间。
# 只认对端地址不读 X-Forwarded-For——那个头可伪造；套反向代理时要在这里换成可信来源。
_GATE_LOCK = threading.Lock()
_GATE_FAILS: dict[str, tuple[int, float]] = {}
_GATE_MAX_FAILS = 5
_GATE_LOCK_S = 300.0
_GATE_TRACK_MAX = 4096


def _gate_prune(stamp: float) -> None:
    """清掉已解封的来源，防止字典被扫端口的人越撑越大。"""
    for ip, (_, until) in list(_GATE_FAILS.items()):
        if until <= stamp:
            _GATE_FAILS.pop(ip, None)


def gate_failed(ip: str, *, now: float | None = None) -> int:
    """记一次口令失败，返回剩余封禁秒数；0 表示这次照常按 401 处理。"""
    stamp = time.monotonic() if now is None else now
    with _GATE_LOCK:
        if len(_GATE_FAILS) >= _GATE_TRACK_MAX:
            _gate_prune(stamp)
        count, until = _GATE_FAILS.get(ip, (0, 0.0))
        if until > stamp:
            return int(until - stamp) + 1
        count += 1
        if count >= _GATE_MAX_FAILS:
            _GATE_FAILS[ip] = (0, stamp + _GATE_LOCK_S)
            return int(_GATE_LOCK_S) + 1
        _GATE_FAILS[ip] = (count, 0.0)
        return 0


def gate_reset(ip: str) -> None:
    """口令正确时清空计数，免得正常用户被自己之前打错的几次拖累。"""
    with _GATE_LOCK:
        _GATE_FAILS.pop(ip, None)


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
    # 控制台手改：删一条特征 / 整段替换注入块；为 ``None`` 时页面只读
    drop_trait: Callable[[str, str, str], bool] | None = None
    set_block: Callable[[str, str], bool] | None = None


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


@dataclass
class _State(_GroupsStateMixin, _ProfilesStateMixin, _StickersStateMixin, _LogsStateMixin):
    """控制台共享的可变状态（写盘用锁串行，避免两次保存互相覆盖）。"""

    config_path: Path
    settings: Settings | None
    boot_error: str | None = None
    started_at: float = 0.0
    backup_dir: Path | None = None
    # 回复记录：装配根创建的同一个实例（管线写、控制台读）。None = 记录关闭。
    journal: ReplyJournal | None = None
    # 聊天记录：与网关、回复通道共用同一个实例。None = 记录关闭或救援模式。
    chatlog: ChatLog | None = None
    billing: BillingStore | None = None
    # 首屏的累计费用：账单按天存盘，全量扫一遍不便宜，5 秒轮询下缓存一会儿
    _billing_cache: tuple[float, dict[str, Any]] | None = None
    # 实时运行态（并发占用、活跃会话数、MCP 探测结果）：由装配根注入的只读回调，
    # 控制台不反向 import 会话层，读不到也只是少一块信息。
    live: Callable[[], dict[str, Any]] | None = None
    # 「知识库」「群风格」两页的数据来源（键是页面名：kb / style）
    sources: dict[str, PageSource] = field(default_factory=dict)
    stickers: StickerSource | None = None
    # 群名解析：装配完成后注入的同步目录（内部会投递回机器人事件循环）。
    # None = 救援模式或尚未装配，页面显示群标识。
    group_directory: Any | None = None
    # 分群接话覆盖：与运行期共用的同一份 store，写盘后立即影响判定。
    group_config: GroupConfigStore | None = None
    # 分群观察期状态（由 AmbientWatcher.observe_status 注入）
    observe_status: Callable[[str], dict[str, Any]] | None = None
    # 分群屏蔽名单：与网关、主链路共用同一个实例
    blocklist: Blocklist | None = None
    # 群 → 机器人账号归属（群聊管理切换账号时用来分组）
    group_accounts: AccountGroupMap | None = None
    # 未注入持久映射时的内存回退（同进程内保存过的群仍可切账号看到）
    _group_account_local: dict[str, str] = field(default_factory=dict)
    # 热重载：保存成功后由装配根提供的回调（内部投递回事件循环）。
    # None = 救援模式（没有运行中的组件），改动只能重启生效。
    reloader: Callable[[], dict[str, Any]] | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)
    _parsed_cache: tuple[tuple[int, int], dict[str, Any], str] | None = field(
        default=None, init=False, repr=False
    )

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

    def invalidate_parsed_cache(self) -> None:
        """清空 YAML 解析缓存（写盘或重载后调用）。"""
        self._parsed_cache = None

    def _read_parsed(self) -> tuple[dict[str, Any], str]:
        """带 ``(mtime_ns, size)`` 缓存的配置文件解析；未变动时免去重复 ``yaml.safe_load``。"""
        with self.lock:
            key: tuple[int, int] | None = None
            try:
                st = self.config_path.stat()
                key = (st.st_mtime_ns, st.st_size)
            except OSError:
                key = None
            cached = getattr(self, "_parsed_cache", None)
            if cached is not None and key is not None and cached[0] == key:
                return cached[1], cached[2]
        text, _meta = self.read_text()
        parsed, err = _parse_raw(text)
        with self.lock:
            self._parsed_cache = (key, parsed, err) if key is not None else None
        return parsed, err
    def snapshot(self) -> dict[str, Any]:
        """一次给全界面需要的东西：字段表、当前值、掩码、启动问题。"""
        text, meta = self.read_text()
        raw, parse_error = self._read_parsed()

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
                elif path == "secrets.accounts":
                    values[path] = _mask_accounts(block[item.key])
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
            "accounts": self._accounts_view(),
        }

    def _status(self) -> dict[str, Any]:
        settings = self.settings
        servers: list[dict[str, Any]] = []
        if settings is not None:
            servers = [
                {"name": item.name, "url": item.url, "enabled": item.enabled} for item in settings.behavior.mcp.servers
            ]
        return {
            "uptime_s": int(time.time() - self.started_at) if self.started_at else 0,
            "servers": servers,
            "accounts": self._accounts_view() if settings is not None else [],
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
            "mcp": self._mcp_view(),
            "features": self._feature_view(),
            "stats": stats,
            "recent": recent,
            "system": self._system_view(),
            "billing": self._billing_view(),
        }

    def _billing_view(self) -> dict[str, Any]:
        """首屏的总费用：全量累计 + 今日。30 秒内复用上一次结果。

        账单是按天的 JSONL，全量求和要把所有文件读一遍；首屏每 5 秒轮询，
        不缓存的话等于每 5 秒扫一次历史。
        """
        store = self.billing
        if store is None:
            return {"available": False}
        now = time.time()
        cached = self._billing_cache
        if cached is not None and now - cached[0] < 30:
            return cached[1]
        today = day_of(now)
        total = store.query(group_by="day", limit=1)
        current = store.query(start=today, end=today, group_by="day", limit=1)
        view = {
            "available": True,
            "total": total["cost"],
            "requests": total["requests"],
            "today": current["cost"],
            "today_requests": current["requests"],
            "unknown": total["unknown"],
            "unpriced": total["unpriced"],
        }
        self._billing_cache = (now, view)
        return view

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

        account = one("account")
        items, total = journal.summaries(
            limit=_int_param(params, "limit", 60, 1, 200),
            offset=_int_param(params, "offset", 0, 0, 100000),
            status=one("status"),
            mode=one("mode"),
            channel=one("channel"),
            query=one("q"),
            session_key=one("session"),
            account=account,
        )
        return {
            "ok": True,
            "enabled": journal.enabled,
            "records": items,
            "total": total,
            "capacity": journal.capacity,
            "file": str(journal.path) if journal.path else "",
            "accounts": self._accounts_view(),
            "account": account,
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

    def delete_style_trait(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """删掉某群一条特征权重：控制台「这条不像我们说话」的唯一修法。"""
        target = str(payload.get("group_id") or "").strip()
        bucket = str(payload.get("bucket") or "").strip()
        value = str(payload.get("value") or "").strip()
        if not target or not bucket or not value:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少 group_id / bucket / value"}
        source = self.sources.get("style")
        if source is None or source.drop_trait is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "群风格页不支持编辑"}
        try:
            removed = bool(source.drop_trait(target, bucket, value))
        except Exception as exc:
            _log.warning(f"style trait drop failed group={target} err={type(exc).__name__}: {exc}")
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"删除失败：{type(exc).__name__}"}
        _log.info(f"style trait dropped group={target} bucket={bucket} removed={removed}")
        return HTTPStatus.OK, {"ok": True, "removed": removed, "bucket": bucket, "value": value}

    def save_style_block(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """整段替换注入块；空串等于交还给自动渲染。"""
        target = str(payload.get("group_id") or "").strip()
        if not target:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少 group_id"}
        text = payload.get("text")
        if text is not None and not isinstance(text, str):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "text 必须是字符串"}
        source = self.sources.get("style")
        if source is None or source.set_block is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "群风格页不支持编辑"}
        try:
            saved = bool(source.set_block(target, text or ""))
        except Exception as exc:
            _log.warning(f"style block save failed group={target} err={type(exc).__name__}: {exc}")
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "message": f"保存失败：{type(exc).__name__}"}
        _log.info(f"style block saved group={target} manual={bool(text)}")
        return HTTPStatus.OK, {"ok": True, "saved": saved, "manual": bool(text)}


    def _live(self) -> dict[str, Any]:
        if self.live is None:
            return {}
        try:
            return dict(self.live() or {})
        except Exception as exc:  # 读不到实时状态不该让整页 500
            _log.debug(f"live view failed err={type(exc).__name__}: {exc}")
            return {"error": f"{type(exc).__name__}: {exc}"}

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
                    f"{len(self.settings.profiles.items)} 套模型 · "
                    f"{len(self.settings.profiles.role_presets)} 套组合 · 绑定 "
                    f"{len(self.settings.profiles.bindings)} 群 · 生效 "
                    f"{self.settings.active_preset_name()}"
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
            _restore_account_secrets(raw, changes)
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
                self.invalidate_parsed_cache()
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

    def _chat_image(self, query: dict[str, list[str]]) -> None:
        """代理 QQ 图床的一张图：防盗链与 https 页面里的 http 链接都靠它消掉。"""
        status, body, mime = fetch_image((query.get("url") or [""])[0])
        if status != HTTPStatus.OK or not body:
            self._json(status, {"ok": False, "message": "图片取不到（可能已过期，或不是 QQ 图床域名）"})
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        # 签名链接会过期，一天内通常仍有效；缓存住能省掉来回滚动时的重复拉取
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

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

    @property
    def _client_ip(self) -> str:
        """对端地址；单测里手搓的 handler 没有 socket 信息，按空来源处理。"""
        addr = getattr(self, "client_address", None)
        return addr[0] if addr else ""

    def _gate(self, query: dict[str, list[str]]) -> bool:
        """口令校验 + 失败限流；拒绝时响应已经发出去了，调用方直接 return。"""
        if not self.token:
            return True
        supplied = self.headers.get("X-Stellar-Token") or (query.get("token") or [""])[0]
        if token_matches(self.token, supplied):
            gate_reset(self._client_ip)
            return True
        # 没有来源地址就无从按 IP 记账（单测里手搓的 handler），照旧只回 401
        ip = self._client_ip
        wait = gate_failed(ip) if ip else 0
        if wait:
            _log.warning(f"console gate locked ip={ip} wait={wait}s")
            self._json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "message": f"尝试过于频繁，{wait} 秒后再试", "auth": True, "retry_after": wait},
            )
            return False
        self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "message": "需要访问口令", "auth": True})
        return False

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
        if not self._gate(query):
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
        elif route == "/api/groups":
            account = (query.get("account") or [""])[0]
            self._json(HTTPStatus.OK, self.state.groups_view(account))
        elif route == "/api/groups/detail":
            group = (query.get("group") or [""])[0]
            account = (query.get("account") or [""])[0]
            status, body = self.state.group_detail(group, account)
            self._json(status, body)
        elif route == "/api/groups/membership":
            raw_ids = (query.get("ids") or [""])[0]
            account = (query.get("account") or [""])[0]
            ids = [part.strip() for part in raw_ids.split(",") if part.strip()][:GROUP_PROBE_LIMIT]
            self._json(HTTPStatus.OK, self.state.group_membership(ids, account))
        elif route == "/api/groups/chat":
            self._json(HTTPStatus.OK, self.state.group_chat(query))
        elif route == "/api/groups/chat/image":
            self._chat_image(query)
        elif route == "/api/groups/members":
            self._json(HTTPStatus.OK, self.state.group_members(query))
        elif route == "/api/group-names":
            raw_ids = (query.get("ids") or [""])[0]
            account = (query.get("account") or [""])[0]
            ids = [part.strip() for part in raw_ids.split(",") if part.strip()][:50]
            self._json(HTTPStatus.OK, self.state.group_names(ids, account))
        elif route == "/api/dashboard":
            self._json(HTTPStatus.OK, self.state.dashboard())
        elif route == "/api/billing":
            status, body = self.state.expenses(query)
            self._json(status, body)
        elif route == "/api/records":
            self._json(HTTPStatus.OK, self.state.records(query))
        elif route == "/api/logs":
            self._json(HTTPStatus.OK, self.state.logs(query))
        elif route == "/api/logs/entry":
            self._json(HTTPStatus.OK, self.state.log_entry(query))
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
        if not self._gate(query):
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
        if route == "/api/groups/ambient":
            status, body = self.state.save_group_ambient(payload)
            self._json(status, body)
            return
        if route == "/api/groups/config":
            status, body = self.state.save_group_config(payload)
            self._json(status, body)
            return
        if route == "/api/groups/self-tune/reset":
            status, body = self.state.reset_group_self_tune(payload)
            self._json(status, body)
            return
        if route == "/api/groups/delete":
            status, body = self.state.delete_group(payload)
            self._json(status, body)
            return
        if route == "/api/groups/blocked":
            status, body = self.state.save_blocked(payload)
            self._json(status, body)
            return
        if route == "/api/groups/chat/clear":
            status, body = self.state.clear_group_chat(payload)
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
        if route == "/api/style/trait/delete":
            status, body = self.state.delete_style_trait(payload)
            self._json(status, body)
            return
        if route == "/api/style/block":
            status, body = self.state.save_style_block(payload)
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

    def attach_group_config(self, store: GroupConfigStore) -> None:
        """注入分群配置 store：与运行期共用同一实例，写盘即生效。"""
        self.server.state.group_config = store  # type: ignore[attr-defined]

    def attach_chatlog(self, log: ChatLog | None) -> None:
        """注入聊天记录：网关与回复通道写的是同一份内存，控制台只读。"""
        self.server.state.chatlog = log  # type: ignore[attr-defined]

    def attach_observe_status(self, fn: Callable[[str], dict[str, Any]]) -> None:
        """注入分群观察期状态回调：供群聊列表与详情页展示进度。"""
        self.server.state.observe_status = fn  # type: ignore[attr-defined]

    def attach_blocklist(self, store: Blocklist) -> None:
        """注入屏蔽名单：网关与主链路用的是同一份内存。"""
        self.server.state.blocklist = store  # type: ignore[attr-defined]

    def attach_group_accounts(self, store: AccountGroupMap | None) -> None:
        """注入群归属账号映射：群聊管理按账号切换展示时读它。"""
        self.server.state.group_accounts = store  # type: ignore[attr-defined]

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
