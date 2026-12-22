"""分群配置：把「这个群想要什么」从全局配置里分出来。

``config.yaml`` 是**全局默认**；``data/group-config/<hash>.json`` 只记录某群**显式改过**的字段
（按配置段保存）以及版本号、自动调节状态。生效顺序：内置默认 → ``config.yaml`` → 该群覆盖，
私聊与频道直接用全局值。删掉一个字段就回到继承，不需要写「等于默认值」。

可覆盖边界在 ``config/models.py`` 定义处声明（标记 ``global_only`` 的段与字段除外），
因此新增普通字段会自动被加载、校验与控制台识别。

文件用 ``sha256(group_openid)[:16]`` 命名：openid 本身是群标识，不该出现在目录名里；
文件内容保留完整 openid，否则控制台只看到哈希，认不出是哪个群。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from stellar.config.loader import check_group_behavior
from stellar.config.models import (
    AmbientConfig,
    BehaviorConfig,
    overridable_fields,
    overridable_sections,
    section_model,
)

# 保留导出名：从模型自动派生可按群覆盖的 ``ambient`` 字段清单。
GROUP_AMBIENT_FIELDS: tuple[str, ...] = overridable_fields("ambient")
GROUP_AMBIENT_FIELD_SET = frozenset(GROUP_AMBIENT_FIELDS)

# 默认目录跟着 ``ambient.dir`` 走：同一个 data 卷下另开一个子目录，
# 容器重建镜像时不会跟着丢。
GROUP_CONFIG_DIRNAME = "group-config"

_UNSET = object()


class GroupConfigError(ValueError):
    """提交的分群覆盖不合法（未知段/字段、仅全局字段或值非法）。"""


class GroupConfigConflictError(GroupConfigError):
    """基于过期版本号提交分群更新。"""

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(f"分群配置版本冲突（期望 {expected}，当前 {actual}），请重新读取后重试")


def group_config_root(ambient_dir: str) -> Path:
    """``data/ambient`` → ``data/group-config``；空值按默认布局处理。"""
    base = Path(ambient_dir or "data/ambient").parent
    return base / GROUP_CONFIG_DIRNAME


def group_file_stem(group_id: str) -> str:
    """群标识 → 文件名（稳定、不可逆、不含 openid）。"""
    return hashlib.sha256(group_id.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class GroupOverride:
    """一个群的覆盖集合；所有段与自调节状态均空等价于没有文件。"""

    group: str
    sections: dict[str, dict[str, Any]] = field(default_factory=dict)
    version: int = 0
    updated_at: float = 0.0
    self_tune: dict[str, Any] = field(default_factory=dict)

    @property
    def ambient(self) -> dict[str, Any]:
        """兼容单段视角：返回 ``ambient`` 覆盖字典副本。"""
        return dict(self.sections.get("ambient") or {})

    @property
    def empty(self) -> bool:
        return not any(self.sections.values()) and not self.self_tune


class GroupConfigStore:
    """按群覆盖的并发读写、版本控制与合并。

    - 不同群用独立锁，互不阻塞；同一群在锁内读最新状态、校验版本与值域、原子写盘后发布快照。
    - 兼容传入 ``BehaviorConfig`` 或旧调用方传入的 ``AmbientConfig``，并保持对传入对象
      的引用：全局热重载原地改字段时，未覆盖的字段立即反映到 ``resolve()``。
    """

    def __init__(self, root: Path | str, default: BehaviorConfig | AmbientConfig) -> None:
        self._root = Path(root)
        if isinstance(default, AmbientConfig):
            behavior = BehaviorConfig()
            behavior.ambient = default
            self._default = behavior
        else:
            self._default = default
        self._meta_lock = threading.Lock()
        self._group_locks: dict[str, threading.RLock] = {}
        self._items: dict[str, GroupOverride] = {}
        # (version, overridden_base_dicts, unoverridden_ids, merged_behavior)
        self._resolved_cache: dict[
            str, tuple[int, dict[str, dict[str, Any]], dict[str, int], BehaviorConfig]
        ] = {}
        self._error = ""
        self.reload()

    # ------------------------------------------------------------------ 读

    @property
    def root(self) -> Path:
        return self._root

    @property
    def error(self) -> str:
        """扫描目录时的全局性失败（权限、目录不是目录）；空串表示正常。"""
        return self._error

    @property
    def default_behavior(self) -> BehaviorConfig:
        """当前全局默认配置对象引用。"""
        return self._default

    def _lock_for(self, group_id: str) -> threading.RLock:
        with self._meta_lock:
            lock = self._group_locks.get(group_id)
            if lock is None:
                lock = threading.RLock()
                self._group_locks[group_id] = lock
            return lock

    def reload(self) -> None:
        """重新扫目录；坏文件跳过，坏字段单独丢弃，不能让一个群的手滑拖垮启动。"""
        items: dict[str, GroupOverride] = {}
        error = ""
        if self._root.exists() and not self._root.is_dir():
            error = f"分群配置路径不是目录：{self._root}"
        elif self._root.is_dir():
            for path in sorted(self._root.glob("*.json")):
                entry = _read_file(path)
                if entry is None:
                    continue
                clean = self._sanitize_sections(entry.sections)
                tune = dict(entry.self_tune) if isinstance(entry.self_tune, dict) else {}
                if clean or tune:
                    items[entry.group] = GroupOverride(
                        group=entry.group,
                        sections=clean,
                        version=max(1, int(entry.version or 1)),
                        updated_at=entry.updated_at,
                        self_tune=tune,
                    )
        with self._meta_lock:
            self._items = items
            self._resolved_cache.clear()
            self._error = error

    def _allowed_fields(self, section: str) -> frozenset[str]:
        provider = self._default.tts.provider
        return frozenset(overridable_fields(section, tts_provider=provider))

    def _sanitize_sections(self, raw_sections: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        """把磁盘文件里的多段覆盖逐字段清洗成运行时可直接使用的形状。"""
        clean: dict[str, dict[str, Any]] = {}
        for section in overridable_sections():
            raw = raw_sections.get(section)
            if not isinstance(raw, Mapping) or not raw:
                continue
            model = section_model(section)
            if model is None:
                continue
            allowed = self._allowed_fields(section)
            base_dump = getattr(self._default, section).model_dump()
            sec_clean: dict[str, Any] = {}
            for key, value in raw.items():
                if key not in allowed:
                    continue
                try:
                    merged = model.model_validate({**base_dump, key: value})
                except ValidationError:
                    continue
                sec_clean[key] = getattr(merged, key)
            if sec_clean:
                clean[section] = sec_clean

        if not clean:
            return {}

        merged_behavior = self._build_merged_behavior(clean)
        bad_pairs: set[tuple[str, str]] = set()
        for issue in check_group_behavior(merged_behavior, quiet=True):
            head = issue.split("：", 1)[0].strip()
            sec, sep, field_name = head.partition(".")
            if sep:
                bad_pairs.add((sec, field_name.split(".", 1)[0]))
        if not bad_pairs:
            return clean
        out: dict[str, dict[str, Any]] = {}
        for sec, fields in clean.items():
            filtered = {k: v for k, v in fields.items() if (sec, k) not in bad_pairs}
            if filtered:
                out[sec] = filtered
        return out

    def _build_merged_behavior(self, sections: Mapping[str, Mapping[str, Any]]) -> BehaviorConfig:
        """把分群覆盖浅合并到全局 ``BehaviorConfig`` 上（无覆盖段保持原引用）。"""
        updates: dict[str, Any] = {}
        for section, fields in sections.items():
            if not fields:
                continue
            base_section = getattr(self._default, section, None)
            if base_section is None:
                continue
            updates[section] = base_section.model_copy(update=fields)
        if not updates:
            return self._default
        return self._default.model_copy(update=updates)

    def _get(self, group_id: str) -> GroupOverride | None:
        key = str(group_id or "").strip()
        if not key:
            return None
        with self._meta_lock:
            return self._items.get(key)

    def groups(self) -> list[str]:
        """有覆盖或自调节状态的群标识（已排序，便于控制台稳定展示）。"""
        with self._meta_lock:
            return sorted(self._items)

    def version_of(self, group_id: str) -> int:
        """当前群覆盖版本号（没有覆盖返回 0）。"""
        entry = self._get(group_id)
        return entry.version if entry is not None else 0

    def override_sections(self, group_id: str) -> dict[str, dict[str, Any]]:
        """该群各段显式覆盖字段（返回深拷贝，调用方修改不影响内部快照）。"""
        entry = self._get(group_id)
        if entry is None:
            return {}
        return {sec: copy.deepcopy(fields) for sec, fields in entry.sections.items() if fields}

    def override(self, group_id: str) -> dict[str, Any]:
        """该群显式覆盖的 ``ambient`` 字段；没有覆盖返回空表。"""
        entry = self._get(group_id)
        if entry is None:
            return {}
        return copy.deepcopy(entry.sections.get("ambient") or {})

    def self_tune_state(self, group_id: str) -> dict[str, Any]:
        """该群的发言倾向自调节状态与审计历史（无状态返回空表）。"""
        entry = self._get(group_id)
        return copy.deepcopy(entry.self_tune) if entry is not None and entry.self_tune else {}

    def resolve(self, group_id: str) -> BehaviorConfig:
        """该群生效的完整 ``BehaviorConfig`` 快照（带版本与全局引用一致性缓存）。"""
        key = str(group_id or "").strip()
        with self._meta_lock:
            entry = self._items.get(key) if key else None
            if entry is None or not any(entry.sections.values()):
                return self._default
            cached = self._resolved_cache.get(key)
            if cached is not None:
                c_ver, c_bases, c_refs, c_behavior = cached
                if (
                    c_ver == entry.version
                    and all(getattr(self._default, sec).__dict__ == saved for sec, saved in c_bases.items())
                    and all(id(getattr(self._default, sec)) == ref_id for sec, ref_id in c_refs.items())
                ):
                    return c_behavior

            overridden_bases = {
                sec: copy.deepcopy(getattr(self._default, sec).__dict__)
                for sec, fields in entry.sections.items()
                if fields and hasattr(self._default, sec)
            }
            unoverridden_refs = {
                sec: id(getattr(self._default, sec))
                for sec in overridable_sections()
                if sec not in overridden_bases and hasattr(self._default, sec)
            }
            merged = self._build_merged_behavior(entry.sections)
            self._resolved_cache[key] = (entry.version, overridden_bases, unoverridden_refs, merged)
            return merged

    def section_for(self, group_id: str, section: str) -> BaseModel:
        """该群某一段的生效配置对象；未覆盖该段时返回全局段对象本身。"""
        return getattr(self.resolve(group_id), section)

    def ambient_for(self, group_id: str) -> AmbientConfig:
        return self.section_for(group_id, "ambient")  # type: ignore[return-value]

    def bot_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "bot")

    def reply_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "reply")

    def agent_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "agent")

    def style_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "style")

    def groupkb_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "groupkb")

    def memory_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "memory")

    def concurrency_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "concurrency")

    def images_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "images")

    def media_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "media")

    def web_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "web")

    def video_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "video")

    def tts_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "tts")

    def stickers_for(self, group_id: str) -> Any:
        return self.section_for(group_id, "stickers")

    # ------------------------------------------------------------------ 写

    def patch_group(
        self,
        group_id: str,
        *,
        set_sections: Mapping[str, Mapping[str, Any]] | None = None,
        delete_fields: Mapping[str, Sequence[str]] | None = None,
        self_tune: Mapping[str, Any] | None | object = _UNSET,
        expected_version: int | None = None,
    ) -> GroupOverride:
        """在同一把群级锁内执行增量合并、全量校验与原子落盘。"""
        target = str(group_id or "").strip()
        if not target:
            raise GroupConfigError("缺少群标识")

        valid_sections = set(overridable_sections())
        if set_sections is not None and not isinstance(set_sections, Mapping):
            raise GroupConfigError("覆盖内容应当是按段分组的字段表")
        if delete_fields is not None and not isinstance(delete_fields, Mapping):
            raise GroupConfigError("删除内容应当是按段分组的字段列表")

        for sec, values in (set_sections or {}).items():
            if sec not in valid_sections:
                raise GroupConfigError(f"不能按群覆盖的配置段：{sec}")
            if not isinstance(values, Mapping):
                raise GroupConfigError(f"{sec} 的覆盖内容应当是字段表")
            allowed = self._allowed_fields(sec)
            unknown = sorted(set(values) - allowed)
            if unknown:
                raise GroupConfigError(
                    f"不能按群覆盖的字段：{', '.join(f'{sec}.{k}' for k in unknown)}"
                )

        for sec, keys in (delete_fields or {}).items():
            if sec not in valid_sections:
                raise GroupConfigError(f"不能按群覆盖的配置段：{sec}")
            if not isinstance(keys, Sequence) or isinstance(keys, (str, bytes)):
                raise GroupConfigError(f"{sec} 待删除字段应当是列表")

        lock = self._lock_for(target)
        with lock:
            current = self._get(target) or GroupOverride(group=target)
            if expected_version is not None and current.version != expected_version:
                raise GroupConfigConflictError(expected_version, current.version)

            next_sections: dict[str, dict[str, Any]] = {
                sec: copy.deepcopy(fields) for sec, fields in current.sections.items() if fields
            }
            for sec, keys in (delete_fields or {}).items():
                bucket = next_sections.get(sec)
                if not bucket:
                    continue
                for key in keys:
                    bucket.pop(str(key), None)
                if not bucket:
                    next_sections.pop(sec, None)

            for sec, values in (set_sections or {}).items():
                if not values:
                    continue
                bucket = next_sections.setdefault(sec, {})
                for key, value in values.items():
                    bucket[key] = copy.deepcopy(value)

            normalized = self._validate_and_normalize(next_sections)

            if self_tune is _UNSET:
                next_tune = copy.deepcopy(current.self_tune) if current.self_tune else {}
                # 当所有配置段都被清回全局默认时，若未专门保留自调节状态，则一并清理以避免空壳文件残留
                if not normalized and next_tune:
                    next_tune = {}
            elif self_tune is None:
                next_tune = {}
            else:
                next_tune = copy.deepcopy(dict(self_tune))

            if not normalized and not next_tune:
                self._remove_file(target)
                with self._meta_lock:
                    self._items.pop(target, None)
                    self._resolved_cache.pop(target, None)
                return GroupOverride(group=target)

            entry = GroupOverride(
                group=target,
                sections=normalized,
                version=current.version + 1,
                updated_at=time.time(),
                self_tune=next_tune,
            )
            self._write_file(entry)
            with self._meta_lock:
                self._items[target] = entry
                self._resolved_cache.pop(target, None)
            return entry

    def _validate_and_normalize(self, sections: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        """校验多段覆盖并输出归一化后的字典（与启动期同一套规则）。"""
        normalized: dict[str, dict[str, Any]] = {}
        merged_models: dict[str, BaseModel] = {}

        for sec, fields in sections.items():
            if not fields:
                continue
            model = section_model(sec)
            if model is None:
                raise GroupConfigError(f"不能按群覆盖的配置段：{sec}")
            base_dump = getattr(self._default, sec).model_dump()
            try:
                validated = model.model_validate({**base_dump, **fields})
            except ValidationError as exc:
                first = exc.errors()[0] if exc.errors() else {}
                where = ".".join(str(part) for part in (first.get("loc") or ()))
                message = str(first.get("msg") or "取值非法")
                prefix = f"{sec}.{where}" if where else sec
                raise GroupConfigError(f"{prefix}：{message}") from exc
            merged_models[sec] = validated
            normalized[sec] = {key: getattr(validated, key) for key in fields}

        merged_behavior = (
            self._default.model_copy(update=merged_models) if merged_models else self._default
        )
        issues = check_group_behavior(merged_behavior, quiet=True)
        if issues:
            raise GroupConfigError(issues[0])
        return normalized

    def save_section(
        self,
        group_id: str,
        section: str,
        values: Mapping[str, Any],
        *,
        expected_version: int | None = None,
    ) -> tuple[dict[str, Any], int]:
        """整份替换某群单个配置段的覆盖；返回 ``(落盘字段, 新版本号)``。"""
        if not isinstance(values, Mapping):
            raise GroupConfigError("覆盖内容应当是字段表")
        target = str(group_id or "").strip()
        if not target:
            raise GroupConfigError("缺少群标识")
        with self._lock_for(target):
            current = self._get(target)
            existing = list((current.sections.get(section) or {}).keys()) if current is not None else []
            to_delete = [key for key in existing if key not in values]
            entry = self.patch_group(
                target,
                set_sections={section: values} if values else None,
                delete_fields={section: to_delete} if to_delete else None,
                expected_version=expected_version,
            )
            return copy.deepcopy(entry.sections.get(section) or {}), entry.version

    def save_ambient(
        self,
        group_id: str,
        values: Mapping[str, Any],
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """整份替换某群的 ``ambient`` 覆盖集合；返回落盘后的显式字段。"""
        saved, _ = self.save_section(group_id, "ambient", values, expected_version=expected_version)
        return saved

    def clear(self, group_id: str) -> bool:
        """删掉该群的全部覆盖与自调节状态；返回是否真的删了东西。"""
        target = str(group_id or "").strip()
        if not target:
            return False
        with self._lock_for(target):
            with self._meta_lock:
                existed = target in self._items
            existed = existed or self._path(target).exists()
            self._remove_file(target)
            with self._meta_lock:
                self._items.pop(target, None)
                self._resolved_cache.pop(target, None)
            return existed

    def revalidate(self) -> list[str]:
        """全局热重载后重检全部群覆盖，清掉与新全局配置冲突或已失效的字段。"""
        with self._meta_lock:
            self._resolved_cache.clear()
        changed: list[str] = []
        for target in self.groups():
            with self._lock_for(target):
                current = self._get(target)
                if current is None:
                    continue
                clean = self._sanitize_sections(current.sections)
                if clean == current.sections:
                    continue
                changed.append(target)
                tune = copy.deepcopy(current.self_tune) if clean and current.self_tune else {}
                if not clean and not tune:
                    self._remove_file(target)
                    with self._meta_lock:
                        self._items.pop(target, None)
                        self._resolved_cache.pop(target, None)
                    continue
                updated = GroupOverride(
                    group=target,
                    sections=clean,
                    version=current.version + 1,
                    updated_at=time.time(),
                    self_tune=tune,
                )
                self._write_file(updated)
                with self._meta_lock:
                    self._items[target] = updated
                    self._resolved_cache.pop(target, None)
        return changed

    def clear_self_tune(self, group_id: str) -> bool:
        """仅撤销自动调节托管的字段与自调节状态，保留管理员手改的其它覆盖。"""
        target = str(group_id or "").strip()
        if not target:
            return False
        with self._lock_for(target):
            current = self._get(target)
            if current is None or not current.self_tune:
                return False
            managed = current.self_tune.get("managed_fields") or []
            to_delete: dict[str, list[str]] = {}
            for item in managed:
                text = str(item or "").strip()
                if not text:
                    continue
                sec, sep, key = text.partition(".")
                if not sep:
                    sec, key = "ambient", sec
                to_delete.setdefault(sec, []).append(key)
            self.patch_group(
                target,
                delete_fields=to_delete or None,
                self_tune=None,
            )
            return True

    # ------------------------------------------------------------------ 落盘

    def _path(self, group_id: str) -> Path:
        return self._root / f"{group_file_stem(group_id)}.json"

    def _write_file(self, entry: GroupOverride) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "group": entry.group,
            "version": entry.version,
        }
        for section in overridable_sections():
            fields = entry.sections.get(section)
            if fields:
                payload[section] = fields
        if entry.self_tune:
            payload["self_tune"] = entry.self_tune
        payload["updated_at"] = round(entry.updated_at, 3)

        body = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        target = self._path(entry.group)
        # 先写临时文件再 rename：进程被杀在半路时，旧文件仍然完整可读
        handle, temp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(self._root), text=True)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(body)
            os.chmod(temp_name, 0o600)
            os.replace(temp_name, target)
        except OSError:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def _remove_file(self, group_id: str) -> None:
        try:
            self._path(group_id).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _read_file(path: Path) -> GroupOverride | None:
    """读一个覆盖文件；坏文件返回 ``None``，一个群写坏不该影响别的群。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    group = str(data.get("group") or "").strip()
    if not group:
        return None

    sections: dict[str, dict[str, Any]] = {}
    for section in overridable_sections():
        raw = data.get(section)
        if not isinstance(raw, dict):
            continue
        allowed = set(overridable_fields(section))
        cleaned = {key: value for key, value in raw.items() if key in allowed}
        if cleaned:
            sections[section] = cleaned

    raw_tune = data.get("self_tune")
    self_tune = dict(raw_tune) if isinstance(raw_tune, dict) else {}
    if not sections and not self_tune:
        return None

    version_raw = data.get("version")
    version = int(version_raw) if isinstance(version_raw, int) and version_raw >= 1 else 1
    updated = data.get("updated_at")
    return GroupOverride(
        group=group,
        sections=sections,
        version=version,
        updated_at=float(updated) if isinstance(updated, int | float) else path.stat().st_mtime,
        self_tune=self_tune,
    )


def ambient_fields(values: Sequence[str] | None = None) -> list[str]:
    """可覆盖字段的显式清单（测试与配置台共用一处定义）。"""
    allowed = overridable_fields("ambient")
    if values is None:
        return list(allowed)
    allowed_set = frozenset(allowed)
    return [item for item in values if item in allowed_set]


__all__ = [
    "GROUP_AMBIENT_FIELDS",
    "GROUP_AMBIENT_FIELD_SET",
    "GROUP_CONFIG_DIRNAME",
    "GroupConfigConflictError",
    "GroupConfigError",
    "GroupConfigStore",
    "GroupOverride",
    "ambient_fields",
    "group_config_root",
    "group_file_stem",
]
