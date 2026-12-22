"""群归属账号表：群聊管理按账号切换展示、写操作知道该记到哪个账号下。

QQ 的 ``group_openid`` 按机器人维度下发，同一群在不同账号下本来就不共享 id；
控制台仍要记住「这个群是在哪个账号收到的」，否则切账号时只能看到一堆无主群。
这里只做轻量的持久化映射（标准库 only），写盘失败只影响展示分组，不能反过来
影响消息收发。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

from stellar.core.logging import get_logger

_log = get_logger(stage="accounts")


class AccountGroupMap:
    """``group_openid → 账号 id`` 的线程安全映射；可选 JSON 落盘。"""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path).expanduser() if path else None
        self._lock = threading.RLock()
        self._groups: dict[str, str] = {}
        self._dirty = False
        if self.path is not None:
            self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _log.warning(f"account map read failed path={self.path} err={type(exc).__name__}: {exc}")
            return
        groups = raw.get("groups") if isinstance(raw, dict) else None
        if not isinstance(groups, dict):
            return
        with self._lock:
            for group_id, account_id in groups.items():
                group = str(group_id or "").strip()
                account = str(account_id or "").strip()
                if group and account:
                    self._groups[group] = account

    def bind(self, account_id: str, group_id: str) -> None:
        """记录某群属于某账号；已一致时不重复写盘。"""
        account = str(account_id or "").strip()
        group = str(group_id or "").strip()
        if not account or not group:
            return
        with self._lock:
            if self._groups.get(group) == account:
                return
            self._groups[group] = account
            self._dirty = True
            snapshot = dict(self._groups)
        self._flush(snapshot)

    def forget(self, group_id: str) -> None:
        """删群时清掉映射；未收录过不写盘。"""
        group = str(group_id or "").strip()
        if not group:
            return
        with self._lock:
            if group not in self._groups:
                return
            self._groups.pop(group, None)
            snapshot = dict(self._groups)
        self._flush(snapshot)

    def account_of(self, group_id: str) -> str:
        with self._lock:
            return self._groups.get(str(group_id or "").strip(), "")

    def groups_of(self, account_id: str) -> set[str]:
        account = str(account_id or "").strip()
        if not account:
            return set()
        with self._lock:
            return {group for group, owner in self._groups.items() if owner == account}

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._groups)

    def _flush(self, snapshot: dict[str, str]) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"groups": snapshot}, ensure_ascii=False, indent=2)
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.path.parent, prefix=".group-accounts.", suffix=".tmp", delete=False
            ) as fp:
                fp.write(payload)
                temp = Path(fp.name)
            os.replace(temp, self.path)
        except OSError as exc:
            _log.warning(f"account map write failed path={self.path} err={type(exc).__name__}: {exc}")


__all__ = ["AccountGroupMap"]
