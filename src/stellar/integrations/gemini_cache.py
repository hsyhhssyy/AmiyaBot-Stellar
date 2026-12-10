"""Gemini 显式缓存的本地记账与生命周期。

为什么需要这一层：``cachedContents`` 只接受「建一次、用多次」的内容，服务端不认
「内容一样就复用」——每次请求都把稳定段重新发一遍时，只能靠本轮自己缓存 cache_id。
所以这里做三件事：按内容哈希去重、到期前续期、失效就重建。

三条硬约束（写错就会静默失效）：

1. **缓存与 tools 互斥**：创建时带 ``tools`` 会 400，使用缓存时也不能带函数声明。
   所以本模块只服务于「这一轮没有工具」的调用，由调用方判断。
2. **内容必须够长**：平台最低 4096 token，低于门槛创建直接失败。这里按字符数先挡一道，
   免得每分钟都发一次注定失败的请求。
3. **失败必须降级，不能重试**：缓存挂了不该让整次回答失败——调用方拿 ``None``
   就退回普通请求（带 ``systemInstruction``），代价只是这次不省。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from stellar.core.logging import get_logger

_log = get_logger(stage="gemini.cache")

# 平台门槛是 4096 token；中文按 0.6 token/字估，2400 字是保守下限。
# 宁可放过一个勉强够长的稳定段，也不要每次都发一个注定 400 的请求。
MIN_CACHE_CHARS = 2400

# 记账文件位置：与 data/ 下的会话记忆、群风格同级，容器里正好落在命名卷上
DEFAULT_CACHE_PATH = "data/gemini-cache.json"

# 剩不到这么久就续期：续期失败还有时间重建，不会在请求当口才发现缓存没了。
_RENEW_MARGIN_S = 300.0


class CacheTransport(Protocol):
    """发 ``cachedContents`` 请求所需的最小能力（由 :class:`GeminiClient` 实现）。"""

    async def create_cache(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """``POST /cachedContents``；返回 ``(状态码, 响应体)``，不抛网络异常。"""
        ...

    async def renew_cache(self, cache_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """``PATCH /cachedContents/{id}``；返回 ``(状态码, 响应体)``。"""
        ...


@dataclass(frozen=True)
class CacheEntry:
    """一条本地记账：哪个内容（``key``）对应服务端哪个缓存、什么时候过期。"""

    key: str
    cache_id: str
    tokens: int
    expire_at: float

    def to_json(self) -> dict[str, Any]:
        return {"key": self.key, "cache_id": self.cache_id, "tokens": self.tokens, "expire_at": self.expire_at}

    @classmethod
    def from_json(cls, raw: Any) -> CacheEntry | None:
        """读盘时容错：字段缺了或类型不对就当这条不存在，不影响启动。"""
        if not isinstance(raw, dict):
            return None
        cache_id = str(raw.get("cache_id") or "").strip()
        key = str(raw.get("key") or "").strip()
        expire_at = raw.get("expire_at")
        if not cache_id or not key or not isinstance(expire_at, (int, float)):
            return None
        tokens = raw.get("tokens")
        return cls(
            key=key,
            cache_id=cache_id,
            tokens=tokens if isinstance(tokens, int) else 0,
            expire_at=float(expire_at),
        )


def cache_key(model: str, system: str) -> str:
    """内容指纹：同模型 + 同文本 → 同缓存。换模型必须重建（缓存绑定模型）。"""
    digest = hashlib.sha256(system.encode("utf-8")).hexdigest()
    return f"{model}:{digest[:32]}"


def _parse_expire(text: Any, fallback: float) -> float:
    """``expire_time`` 是 ISO8601（带 ``Z``）；解析不了就用本地估算兜底。"""
    if not isinstance(text, str) or not text.strip():
        return fallback
    try:
        return datetime.fromisoformat(text.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return fallback


class CacheStore:
    """``cache_id`` 落盘：进程重启后复用未过期的缓存，不必重新付创建费。

    文件坏了就当空表——缓存是加速手段，不该成为启动阻塞项。
    """

    def __init__(self, path: str | Path | None) -> None:
        self._path = Path(path) if path else None
        self._entries: dict[str, CacheEntry] = {}
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _log.warning(f"cache store unreadable, starting empty err={type(exc).__name__}")
            return
        items = raw.get("entries") if isinstance(raw, dict) else None
        for item in items or []:
            entry = CacheEntry.from_json(item)
            if entry is not None:
                self._entries[entry.key] = entry

    def get(self, key: str) -> CacheEntry | None:
        return self._entries.get(key)

    def entries(self) -> list[CacheEntry]:
        """当前全部记账（``forget`` 按 cache_id 反查要用）。"""
        return list(self._entries.values())

    def put(self, entry: CacheEntry) -> None:
        self._entries[entry.key] = entry
        self.save()

    def drop(self, key: str) -> None:
        if self._entries.pop(key, None) is not None:
            self.save()

    def save(self) -> None:
        """原子写：先写临时文件再 rename，避免半截 JSON 让下次启动读不出来。"""
        if self._path is None:
            return
        payload = {"entries": [entry.to_json() for entry in self._entries.values()]}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            _log.warning(f"cache store write failed err={type(exc).__name__}: {exc}")


class GeminiCache:
    """按内容哈希管理显式缓存；任何失败都返回 ``None``，由调用方退回普通请求。"""

    def __init__(
        self,
        transport: CacheTransport,
        model: str,
        *,
        ttl_s: float = 3600.0,
        store: CacheStore | None = None,
        clock: Any = time.time,
    ) -> None:
        self._transport = transport
        self._model = model
        self._ttl_s = max(60.0, float(ttl_s))
        self._store = store or CacheStore(None)
        self._clock = clock
        # 同一份内容并发进来时只建一次：创建要按全部 token 计一次输入费
        self._locks: dict[str, asyncio.Lock] = {}
        # 创建失败过的内容在本进程里不再尝试（内容太短、模型不支持都会稳定失败）
        self._blocked: set[str] = set()

    async def ensure(self, system: str) -> str | None:
        """拿到可用的 ``cache_id``；``None`` 表示这次别用缓存。

        Args:
            system: 稳定段全文（第一条 system 消息），跨轮次逐字节相同。
        """
        text = (system or "").strip()
        if len(text) < MIN_CACHE_CHARS:
            return None

        key = cache_key(self._model, text)
        if key in self._blocked:
            return None

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = self._store.get(key)
            now = self._clock()
            if entry is not None and entry.expire_at - _RENEW_MARGIN_S > now:
                return entry.cache_id
            if entry is not None and entry.expire_at > now:
                # 快到期：先续，续不上就重建（重建比等它过期再建便宜一次失败请求）
                if await self._renew(entry):
                    return entry.cache_id
                self._store.drop(key)
            return await self._create(key, text)

    def forget(self, cache_id: str) -> None:
        """服务端说缓存不存在（过期/被清）时调用：本地记账一起清掉，下次重建。"""
        for entry in self._store.entries():
            if entry.cache_id == cache_id:
                self._store.drop(entry.key)

    async def _create(self, key: str, system: str) -> str | None:
        payload = {
            "model": self._model,
            "systemInstruction": {"parts": [{"text": system}]},
            "ttl": f"{int(self._ttl_s)}s",
        }
        status, data = await self._transport.create_cache(payload)
        cache_id = data.get("cache_id") if isinstance(data, dict) else None
        if status != 200 or not isinstance(cache_id, str) or not cache_id:
            # 400 多为内容不足门槛或模型不支持：重试同样的内容只会重复失败
            self._blocked.add(key)
            _log.warning(f"cache create failed model={self._model} status={status} chars={len(system)}")
            return None

        tokens = data.get("total_token_count")
        expire_at = _parse_expire(data.get("expire_time"), self._clock() + self._ttl_s)
        entry = CacheEntry(
            key=key,
            cache_id=cache_id,
            tokens=tokens if isinstance(tokens, int) else 0,
            expire_at=expire_at,
        )
        self._store.put(entry)
        _log.info(f"cache created model={self._model} id={cache_id} tokens={entry.tokens}")
        return cache_id

    async def _renew(self, entry: CacheEntry) -> bool:
        """续期叠加在当前过期时间上（服务端语义），返回是否成功。"""
        status, _ = await self._transport.renew_cache(entry.cache_id, {"ttl": f"{int(self._ttl_s)}s"})
        if status != 200:
            _log.info(f"cache renew failed id={entry.cache_id} status={status}")
            return False
        self._store.put(
            CacheEntry(
                key=entry.key,
                cache_id=entry.cache_id,
                tokens=entry.tokens,
                expire_at=entry.expire_at + self._ttl_s,
            )
        )
        return True


__all__ = [
    "DEFAULT_CACHE_PATH",
    "MIN_CACHE_CHARS",
    "CacheEntry",
    "CacheStore",
    "CacheTransport",
    "GeminiCache",
    "cache_key",
]
