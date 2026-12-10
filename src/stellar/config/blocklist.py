"""分群屏蔽名单：谁在这个群被静音，以及静音到哪一档。

两档语义不同，落点也不同：

- ``ignore``：消息**进上下文**（旁听缓冲照记），但不学群风格/群记忆、不评估、不回复；
- ``drop``：整条消息**不落地**——不进上下文、不学习、不回复，连图片都不抓。

存储与分群覆盖同构：``data/group-block/<sha256(group)[:16]>.json``，只写有屏蔽的群；
名字里不带原始 openid，避免目录被直接读出群号。文件写坏时只丢坏用户，不拖垮启动。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from stellar.config.groupconfig import group_file_stem
from stellar.core.logging import get_logger

_log = get_logger(stage="config")

BlockLevel = Literal["ignore", "drop"]
# 只有这两档；空串表示「不在名单里」，调用方少写一个 Optional 分支
BLOCK_LEVELS: tuple[BlockLevel, ...] = ("ignore", "drop")
BLOCK_NONE = ""
# 单群上限：屏蔽名单是人工维护的小表，给到 500 已经远超真实需求
MAX_BLOCKED_USERS = 500
# 用户标识长度上限：群成员 openid 是 32 位十六进制，留出别的渠道的余量
MAX_USER_ID_CHARS = 128


class BlocklistError(ValueError):
    """屏蔽名单的输入或落盘失败（消息可直接展示给控制台用户）。"""


def block_root(ambient_dir: str) -> Path:
    """屏蔽名单目录与旁听存档同级：``data/ambient`` → ``data/group-block``。"""
    base = Path(str(ambient_dir or "").strip() or "data/ambient")
    return base.parent / "group-block"


def block_file_stem(group_id: str) -> str:
    """群文件名：复用分群覆盖的散列口径，两个目录里的同名文件指向同一个群。"""
    return group_file_stem(group_id)


@dataclass(frozen=True)
class BlockedUser:
    """名单里的一条：谁、静音到哪一档、什么时候加的。"""

    user_id: str
    level: BlockLevel
    added_at: float


class Blocklist:
    """按群维护屏蔽名单；读写都在锁内，写盘走临时文件 + 原子替换。"""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)
        self._lock = threading.RLock()
        self._items: dict[str, dict[str, BlockedUser]] = {}
        self._error = ""
        self.reload()

    # ------------------------------------------------------------------ 读

    @property
    def root(self) -> Path:
        return self._root

    @property
    def error(self) -> str:
        """扫描目录时的全局性失败；空串表示正常。"""
        return self._error

    def reload(self) -> None:
        """重新扫目录；坏文件跳过，坏用户单独丢弃。"""
        items: dict[str, dict[str, BlockedUser]] = {}
        error = ""
        if self._root.exists() and not self._root.is_dir():
            error = f"屏蔽名单路径不是目录：{self._root}"
        elif self._root.is_dir():
            for path in sorted(self._root.glob("*.json")):
                entry = self._read_file(path)
                if entry is None:
                    continue
                group, users = entry
                if users:
                    items[group] = users
        with self._lock:
            self._items = items
            self._error = error

    def groups(self) -> list[str]:
        """有屏蔽名单的群（已排序）。"""
        with self._lock:
            return sorted(self._items)

    def users(self, group_id: str) -> list[BlockedUser]:
        """该群被屏蔽的人（新加的在前）。"""
        with self._lock:
            bucket = self._items.get(self._normalize_group(group_id))
            if not bucket:
                return []
            return sorted(bucket.values(), key=lambda item: item.added_at, reverse=True)

    def level(self, group_id: str, user_id: str) -> str:
        """该用户在这个群的屏蔽档位；不在名单里返回空串。"""
        group = self._normalize_group(group_id)
        user = str(user_id or "").strip()
        if not group or not user:
            return BLOCK_NONE
        with self._lock:
            item = (self._items.get(group) or {}).get(user)
            return item.level if item is not None else BLOCK_NONE

    # ------------------------------------------------------------------ 写

    def set_level(self, group_id: str, user_id: str, level: str) -> BlockedUser:
        """加入或改档；已存在时保留原始 added_at。"""
        group = self._normalize_group(group_id, required=True)
        user = self._normalize_user(user_id)
        target = self._normalize_level(level)
        with self._lock:
            bucket = dict(self._items.get(group) or {})
            existed = bucket.get(user)
            if existed is None and len(bucket) >= MAX_BLOCKED_USERS:
                raise BlocklistError(f"单个群最多屏蔽 {MAX_BLOCKED_USERS} 人，先清理名单")
            entry = BlockedUser(
                user_id=user,
                level=target,
                added_at=existed.added_at if existed is not None else time.time(),
            )
            bucket[user] = entry
            self._write(group, bucket)
            self._items[group] = bucket
        _log.info(f"blocked user set group={group[:8]}… user={_mask(user)} level={target}")
        return entry

    def remove(self, group_id: str, user_id: str) -> bool:
        """从名单里移除一个人；本来就不在返回 False。"""
        group = self._normalize_group(group_id)
        user = str(user_id or "").strip()
        with self._lock:
            bucket = dict(self._items.get(group) or {})
            if user not in bucket:
                return False
            del bucket[user]
            if bucket:
                self._write(group, bucket)
                self._items[group] = bucket
            else:
                self._delete(group)
                self._items.pop(group, None)
        _log.info(f"blocked user removed group={group[:8]}… user={_mask(user)}")
        return True

    def clear(self, group_id: str) -> bool:
        """清空一个群的屏蔽名单（删除群时用）；没有名单返回 False。"""
        group = self._normalize_group(group_id)
        with self._lock:
            existed = self._items.pop(group, None) is not None
            if existed:
                self._delete(group)
        return existed

    # ------------------------------------------------------------------ 内部

    def _normalize_group(self, group_id: str, *, required: bool = False) -> str:
        group = str(group_id or "").strip()
        if required and not group:
            raise BlocklistError("缺少群标识")
        return group

    def _normalize_user(self, user_id: str) -> str:
        user = str(user_id or "").strip()
        if not user:
            raise BlocklistError("缺少用户标识")
        if len(user) > MAX_USER_ID_CHARS:
            raise BlocklistError(f"用户标识过长（上限 {MAX_USER_ID_CHARS} 字符）")
        if any(ch in user for ch in "\r\n\t"):
            raise BlocklistError("用户标识不能包含换行或制表符")
        return user

    def _normalize_level(self, level: str) -> BlockLevel:
        target = str(level or "").strip()
        if target not in BLOCK_LEVELS:
            raise BlocklistError("屏蔽等级只能是 ignore（接收不回应）或 drop（不接收）")
        return target  # type: ignore[return-value]

    def _path(self, group_id: str) -> Path:
        return self._root / f"{block_file_stem(group_id)}.json"

    def _write(self, group_id: str, bucket: Mapping[str, BlockedUser]) -> None:
        payload = {
            "group": group_id,
            "users": {
                user: {"level": item.level, "added_at": item.added_at}
                for user, item in bucket.items()
            },
            "updated_at": time.time(),
        }
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".block-", dir=str(self._root), text=True)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                os.chmod(temp_name, 0o600)
                os.replace(temp_name, self._path(group_id))
            except Exception:
                Path(temp_name).unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise BlocklistError(f"屏蔽名单写盘失败：{exc}") from exc

    def _delete(self, group_id: str) -> None:
        try:
            self._path(group_id).unlink(missing_ok=True)
        except OSError as exc:
            raise BlocklistError(f"屏蔽名单删除失败：{exc}") from exc

    def _read_file(self, path: Path) -> tuple[str, dict[str, BlockedUser]] | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _log.warning(f"block file skipped path={path.name} err={type(exc).__name__}")
            return None
        if not isinstance(raw, dict):
            return None
        group = str(raw.get("group") or "").strip()
        if not group:
            return None
        users: dict[str, BlockedUser] = {}
        source = raw.get("users")
        if isinstance(source, dict):
            for user, item in source.items():
                name = str(user or "").strip()
                if not name or len(name) > MAX_USER_ID_CHARS:
                    continue
                level = str((item or {}).get("level") or "").strip() if isinstance(item, dict) else ""
                if level not in BLOCK_LEVELS:
                    continue
                added = (item or {}).get("added_at")
                stamp = float(added) if isinstance(added, int | float) else time.time()
                users[name] = BlockedUser(user_id=name, level=level, added_at=stamp)
        return group, users


def _mask(user_id: str) -> str:
    """日志里只留首尾：名单本身就是隐私数据，不该整串进日志。"""
    if len(user_id) <= 8:
        return user_id
    return f"{user_id[:4]}…{user_id[-4:]}"


__all__ = [
    "BLOCK_LEVELS",
    "BLOCK_NONE",
    "BlockLevel",
    "Blocklist",
    "BlocklistError",
    "BlockedUser",
    "block_root",
]
