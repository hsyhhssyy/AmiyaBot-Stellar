"""配置热重载：把重新读出的配置落到**运行中**的组件上。

装配时各组件拿的是配置对象的引用（``self.reply_cfg`` / ``self._cfg``），每次用都从
引用上读字段。所以原地改字段就等于改运行中的行为——不用重启，也不用重建对象图。

少数几项不能这样改：QQ 凭据已握手、配置台端口已绑定、MCP 工具清单已探测、落盘目录
已绑给 store 实例。它们留在旧值上，并明确回报「需重启」——改掉一半再让人猜哪里没生效
更难排查。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from stellar.config.models import Settings

# 整段不能热更：段内任何字段变化都要求重启
_RESTART_SECTIONS: dict[str, str] = {
    "secrets": "QQ 凭据在启动时完成握手",
    "webui": "配置台的监听端口与口令在启动时绑定",
    "mcp": "MCP 连接与工具清单在启动时探测",
    "plugins": "可信插件清单与依赖在启动时装配",
}

# 段内个别字段不能热更（同段其余字段可以）
_RESTART_FIELDS: dict[str, str] = {
    "logging.file": "日志文件句柄在启动时打开",
    "memory.dir": "会话存储目录在装配时绑定",
    "memory.persist": "会话存储实例在装配时创建",
    "ambient.dir": "旁听存储目录在装配时绑定",
    "ambient.persist": "旁听存储实例在装配时创建",
    "style.dir": "群风格档案目录在装配时绑定",
    "groupkb.dir": "群记忆档案目录在装配时绑定",
    "stickers.enabled": "表情包实例在装配时创建",
    "stickers.dir": "表情包存储目录在装配时绑定",
    # 这两项在装配时用来建 HTTP 连接池，改完不重建就一直用旧值
    "images.timeout_s": "图片抓取器的连接池在装配时创建",
    "images.use_env_proxy": "图片抓取器的连接池在装配时创建",
    "media.host": "媒体回调服务在启动时绑定",
    "media.port": "媒体回调服务在启动时绑定",
    "media.download_images": "媒体下载方式在网关装配时绑定",
    "media.download_timeout": "媒体下载超时在网关装配时绑定",
}

# 字段已原地写入，但持有连接/实例的组件要重建才是真的生效
_REBUILD_PREFIXES: tuple[tuple[str, str], ...] = (
    ("llm.", "llm"),
    ("profiles.", "profiles"),
    ("tts.", "tts"),
    ("web.", "web"),
    ("video.", "video"),
)
_REBUILD_FIELDS: dict[str, str] = {
    "concurrency.max_concurrent": "limiter",
    "concurrency.global_wait_s": "limiter",
    "stickers.learn_profile": "stickers",
}


@dataclass(frozen=True)
class ReloadPlan:
    """一次热重载的分配结果。"""

    # 已原地写入、立即生效的字段
    hot: tuple[str, ...] = ()
    # （字段, 原因）：留在旧值上，要重启才生效
    restart: tuple[tuple[str, str], ...] = ()
    # 需要调用方重建的组件：llm / profiles / tts / web / limiter / stickers
    rebuild: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.hot or self.restart or self.rebuild)

    def restart_items(self) -> list[dict[str, str]]:
        """按原因归并的「需重启」清单（界面上按原因分组比逐字段列更好读）。"""
        grouped: dict[str, list[str]] = {}
        for path, reason in self.restart:
            grouped.setdefault(reason, []).append(path)
        return [{"reason": reason, "fields": fields} for reason, fields in grouped.items()]


def _flatten(model: BaseModel, prefix: str = "") -> dict[str, Any]:
    """展开成 ``{"ambient.cooldown_s": 1.0}``；list 与标量整体当一个叶子。

    列表整体比较（``mcp.servers`` / ``profiles.items``）是有意的：段里任何一项变化
    都该整体重算，逐元素 diff 只会产出没人读的噪音。
    """
    flat: dict[str, Any] = {}
    for name in type(model).model_fields:
        value = getattr(model, name)
        path = f"{prefix}{name}"
        if isinstance(value, BaseModel):
            flat.update(_flatten(value, f"{path}."))
        else:
            flat[path] = value
    return flat


def paths_of(settings: Settings) -> dict[str, Any]:
    """``Settings`` 的扁平视图（热更比对与生效落点共用同一套路径）。"""
    flat = _flatten(settings.behavior)
    flat.update(_flatten(settings.profiles, "profiles."))
    flat.update(_flatten(settings.plugins, "plugins."))
    flat.update(_flatten(settings.secrets, "secrets."))
    if getattr(settings.secrets, "_legacy_single", False):
        # 单账号简写会推导出 accounts：变更已由 secrets.qq_* 表达，别重复报需重启
        flat.pop("secrets.accounts", None)
    return flat


def changed_paths(old: Settings, new: Settings) -> list[str]:
    """两份配置之间真正变化的字段路径（排序后返回，便于日志与断言）。"""
    before, after = paths_of(old), paths_of(new)
    return sorted(path for path in before if before[path] != after.get(path))


def _restart_reason(path: str) -> str:
    section = path.split(".", 1)[0]
    if section in _RESTART_SECTIONS:
        return _RESTART_SECTIONS[section]
    return _RESTART_FIELDS.get(path, "")


def _rebuild_target(path: str) -> str:
    for prefix, target in _REBUILD_PREFIXES:
        if path.startswith(prefix):
            return target
    return _REBUILD_FIELDS.get(path, "")


def _assign(settings: Settings, path: str, value: Any) -> None:
    """把值写到 ``settings`` 上（``ambient.cooldown_s`` / ``profiles.active``）。

    行为段都挂在 ``behavior`` 下，而路径按人读的顺序写（``ambient.cooldown_s``
    而不是 ``behavior.ambient.cooldown_s``），所以定位时补这一层。
    """
    head, _, tail = path.partition(".")
    if tail and hasattr(settings, head):
        _assign_nested(getattr(settings, head), tail, value)
        return
    _assign_nested(settings.behavior, path, value)


def _assign_nested(root: Any, path: str, value: Any) -> None:
    head, _, tail = path.partition(".")
    if not tail:
        setattr(root, head, value)
        return
    _assign_nested(getattr(root, head), tail, value)


def apply_hot(current: Settings, fresh: Settings) -> ReloadPlan:
    """把 ``fresh`` 里可热更的字段原地写进 ``current``。

    只写可热更的项：需要重启的字段保持旧值，这样 ``current`` 始终等于「实际生效的
    那份配置」，控制台顶栏读它显示的就不是一句谎话。

    Args:
        current: 正在被各组件引用的配置对象（会被就地修改）。
        fresh: 刚从 ``config.yaml`` 读出的新配置。
    """
    before, after = paths_of(current), paths_of(fresh)
    hot: list[str] = []
    restart: list[tuple[str, str]] = []
    rebuild: list[str] = []

    for path in sorted(set(before) | set(after)):
        new_value = after.get(path)
        if before.get(path) == new_value:
            continue
        reason = _restart_reason(path)
        if reason:
            restart.append((path, reason))
            continue
        _assign(current, path, new_value)
        hot.append(path)
        target = _rebuild_target(path)
        if target and target not in rebuild:
            rebuild.append(target)

    return ReloadPlan(hot=tuple(hot), restart=tuple(restart), rebuild=tuple(rebuild))


__all__ = ["ReloadPlan", "apply_hot", "changed_paths", "paths_of"]
