"""会话键规则与进程内会话记忆（滑动窗口裁剪 / 空闲清理 / LRU 上限）。

并发说明：本模块所有方法都是**无 await 的同步纯函数式操作**，在单事件循环下天然原子；
同一会话键的请求已被 ``pipeline.SessionGate`` 串行化，不同键互不重叠，故无需加锁。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from stellar.config import MemoryConfig
from stellar.core.contracts import ChatMessage, RequestContext
from stellar.core.logging import get_logger

_log = get_logger(stage="memory")

TRUNCATE_MARKER = "…（长内容已截断）…"
_HEAD_RATIO = 0.6
# 超过上限一次裁掉 3 轮：每轮只丢两条会让历史前缀每轮都变，上下文缓存永远打不中；
# 攒够再裁，代价只是多带最多两轮陈旧对话。
_TRIM_CHUNK = 6


def build_session_key(ctx: RequestContext) -> str:
    """按场景生成会话键。

    - 私聊 → ``direct:{user_id}``
    - QQ 频道（guild_id 非空）→ ``channel:{guild_id}:{channel_id}:{user_id}``
    - QQ 群（channel_id 即 group_id）→ ``group:{channel_id}:{user_id}``
    - 兜底（channel_id 与 guild_id 皆空）→ ``unknown:{user_id}``
    """
    user_id = ctx.user_id or "unknown"
    if ctx.channel == "direct":
        return f"direct:{user_id}"
    if ctx.guild_id:
        return f"channel:{ctx.guild_id}:{ctx.channel_id}:{user_id}"
    if ctx.channel_id:
        return f"group:{ctx.channel_id}:{user_id}"
    return f"unknown:{user_id}"


@dataclass
class _Record:
    """单个会话键的记忆记录。"""

    turns: deque[ChatMessage] = field(default_factory=deque)
    last_active: float = 0.0


def _safe_name(key: str) -> str:
    """把会话键变成安全文件名（保留可读前缀 + 短哈希防碰撞）。"""
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", key)[:40]
    digest = hashlib.sha1(key.encode()).hexdigest()[:8]
    return f"{slug}-{digest}" if slug else digest


class SessionStore:
    """会话记忆落盘：每个会话键一个 JSON，原子写，任何 OSError 都降级为「没存上」。

    只存 user / assistant 的文本——tool 消息本来就不进记忆（见 ``append``），
    存它等于把工具结果也长期留在盘上。
    """

    def __init__(self, directory: str | Path) -> None:
        self._dir = Path(directory)

    def path(self, key: str) -> Path:
        """该会话的文件路径。"""
        return self._dir / f"{_safe_name(key)}.json"

    def load(self, key: str) -> tuple[list[ChatMessage], float] | None:
        """返回 ``(消息列表, 距保存时刻的秒数)``；不存在或读坏都返回 ``None``。"""
        try:
            raw = json.loads(self.path(key).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None

        turns = raw.get("turns")
        if not isinstance(turns, list):
            return None

        messages: list[ChatMessage] = []
        for item in turns:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content:
                messages.append(ChatMessage(role=role, content=content))
        if not messages:
            return None

        saved_at = raw.get("saved_at")
        age = time.time() - float(saved_at) if isinstance(saved_at, (int, float)) else 0.0
        return messages, max(0.0, age)

    def save(self, key: str, turns: Sequence[ChatMessage]) -> bool:
        """原子写入；成功返回 True，失败只记 debug（不能影响回复）。"""
        path = self.path(key)
        tmp = path.with_name(f"{path.name}.tmp")
        payload = {
            "key": key,
            "saved_at": time.time(),
            "turns": [{"role": item.role, "content": item.content} for item in turns],
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
            return True
        except OSError as exc:
            _log.debug(f"session save failed key={key} err={type(exc).__name__}: {exc}")
            try:
                tmp.unlink()
            except OSError:
                pass
            return False

    def delete(self, key: str) -> bool:
        """删除该会话的文件；存在并被删掉返回 True。"""
        try:
            self.path(key).unlink()
            return True
        except OSError:
            return False


class SessionMemory:
    """进程内会话记忆（只存 user/assistant，不存 tool 消息）。"""

    def __init__(
        self,
        cfg: MemoryConfig,
        clock: Callable[[], float] = time.monotonic,
        store: SessionStore | None = None,
        cfg_of: Callable[[str], MemoryConfig] | None = None,
    ) -> None:
        self._cfg = cfg
        self._cfg_of = cfg_of
        self._clock = clock
        self._sessions: OrderedDict[str, _Record] = OrderedDict()
        # None = 纯内存（``memory.persist=false``），重启即忘
        self._store = store
        # 已经尝试过读盘的键（每会话只读一次，不在热路径上反复 stat）
        self._loaded: set[str] = set()

    def _cfg_for(self, key: str) -> MemoryConfig:
        """群会话按群解析记忆参数（``max_turns`` / ``idle_ttl_s`` / ``max_chars_per_message``）。"""
        if self._cfg_of is None:
            return self._cfg
        parts = key.split(":", 2)
        if len(parts) >= 2 and parts[0] in ("group", "ambient") and parts[1]:
            try:
                return self._cfg_of(parts[1])
            except Exception:
                return self._cfg
        return self._cfg

    # ---------- 读 ----------

    def snapshot(self, key: str) -> list[ChatMessage]:
        """返回裁剪后的历史消息（首条保证是 user；不含 system 与本轮输入）。"""
        self._ensure_loaded(key)
        self.prune()
        record = self._sessions.get(key)
        if record is None:
            return []

        cfg = self._cfg_for(key)
        messages = list(record.turns)
        while messages and messages[0].role != "user":
            messages.pop(0)
        return [self._trim_message(message, cfg) for message in messages]

    def size(self) -> int:
        """当前会话键数量。"""
        return len(self._sessions)

    # ---------- 写 ----------

    def append(self, key: str, user_text: str, answer: str) -> None:
        """追加一轮问答并刷新活跃时间（就地裁剪 + LRU 上限）。"""
        if not key:
            return
        # 先读盘：否则重启后的第一轮会把之前的会话直接覆盖掉
        self._ensure_loaded(key)

        record = self._sessions.get(key)
        if record is None:
            record = _Record(turns=deque(), last_active=self._clock())
            self._sessions[key] = record

        record.turns.append(ChatMessage(role="user", content=user_text))
        record.turns.append(ChatMessage(role="assistant", content=answer))
        self._trim(record.turns, self._cfg_for(key))

        record.last_active = self._clock()
        self._sessions.move_to_end(key)
        self._enforce_session_limit()
        self._save(key)

    def reset(self, key: str) -> bool:
        """清空指定会话；存在则返回 True。"""
        existed = self._sessions.pop(key, None) is not None
        self._loaded.add(key)
        if self._store is not None:
            self._store.delete(key)
        return existed

    def prune(self) -> int:
        """清理空闲超时的会话，返回清理数量。"""
        now = self._clock()
        expired = [
            key
            for key, record in self._sessions.items()
            if now - record.last_active > self._cfg_for(key).idle_ttl_s
        ]
        for key in expired:
            del self._sessions[key]
            if self._store is not None:
                self._store.delete(key)
        return len(expired)

    # ---------- 内部 ----------

    def _ensure_loaded(self, key: str) -> None:
        """重启后第一次碰到这个会话时才读盘；超过空闲期的文件直接清掉。"""
        if self._store is None or key in self._loaded:
            return
        self._loaded.add(key)
        if key in self._sessions:
            return
        loaded = self._store.load(key)
        if loaded is None:
            return
        messages, age = loaded
        cfg = self._cfg_for(key)
        if age > cfg.idle_ttl_s:
            # 盘上的已经是「半个多小时前」的对话，恢复它只会让模型把旧话题当刚才
            self._store.delete(key)
            return
        self._sessions[key] = _Record(turns=deque(messages), last_active=self._clock() - age)
        self._trim(self._sessions[key].turns, cfg)

    def _trim(self, turns: deque[ChatMessage], cfg: MemoryConfig | None = None) -> None:
        """超过 ``max_turns`` 时成批裁掉，不在每个轮次都挪动历史开头。"""
        limit = max(0, 2 * (cfg or self._cfg).max_turns)
        if not limit or len(turns) <= limit:
            return
        chunk = min(_TRIM_CHUNK, max(2, limit // 2))
        drop = min(max(chunk, len(turns) - limit), len(turns) - 2)
        for _ in range(drop):
            turns.popleft()


    def _save(self, key: str) -> None:
        """把该会话写盘（``persist=false`` 时什么都不做）。"""
        if self._store is None:
            return
        record = self._sessions.get(key)
        if record is not None:
            self._store.save(key, list(record.turns))

    def _enforce_session_limit(self) -> None:
        """按 ``last_active`` 最小者淘汰，直到不超过 ``max_sessions``。"""
        while len(self._sessions) > self._cfg.max_sessions:
            oldest_key: str | None = None
            oldest_time = float("inf")
            for key, record in self._sessions.items():
                if record.last_active < oldest_time:
                    oldest_time = record.last_active
                    oldest_key = key
            if oldest_key is None:
                return
            del self._sessions[oldest_key]

    def _trim_message(self, message: ChatMessage, cfg: MemoryConfig | None = None) -> ChatMessage:
        """单条消息瘦身：超长时保留前 60% + 后 40%。"""
        limit = (cfg or self._cfg).max_chars_per_message
        content = message.content
        if limit <= 0 or len(content) <= limit:
            return ChatMessage(
                role=message.role,
                content=content,
                tool_calls=list(message.tool_calls),
                tool_call_id=message.tool_call_id,
                name=message.name,
            )

        head_len = max(1, int(limit * _HEAD_RATIO))
        tail_len = max(1, limit - head_len)
        trimmed = f"{content[:head_len]}{TRUNCATE_MARKER}{content[-tail_len:]}"
        return ChatMessage(
            role=message.role,
            content=trimmed,
            tool_calls=list(message.tool_calls),
            tool_call_id=message.tool_call_id,
            name=message.name,
        )

    def keys(self) -> list[str]:
        """返回当前会话键列表（按最近活跃排序，调试用）。"""
        return list(self._sessions.keys())

    def last_active(self, key: str) -> float | None:
        """返回指定会话的最近活跃时间（调试/测试用）。"""
        record = self._sessions.get(key)
        return record.last_active if record else None


__all__ = ["TRUNCATE_MARKER", "SessionMemory", "SessionStore", "build_session_key"]
