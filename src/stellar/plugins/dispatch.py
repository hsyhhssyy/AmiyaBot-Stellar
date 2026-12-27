"""只读匹配与执行分离。每个会话只等下一轮，等待期间不占执行锁。"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from weakref import WeakValueDictionary

from stellar.core.contracts import (
    PluginHandler,
    PluginMessage,
    PluginPattern,
    PluginReply,
    PluginTimeout,
    ReplyChannel,
    RequestContext,
)
from stellar.core.journal import (
    ANSWER_LIMIT,
    LEVEL_ERROR,
    MODE_COMMAND,
    STATUS_ERROR,
    STATUS_SKIPPED,
    ReplyJournal,
    clip,
    event,
    short_urls,
)
from stellar.core.logging import get_logger
from stellar.plugins.context import Context, validate_delay, validate_pattern

_Scope = tuple[str, str, str, str]
_Key = tuple[_Scope, str | None]
_SEEN_LIMIT = 4096


def _scope(msg: PluginMessage | RequestContext) -> _Scope:
    target = msg.user_id if msg.channel == "direct" else msg.channel_id
    return msg.account_id, msg.channel, msg.guild_id, target


def _matches(pattern: PluginPattern | None, text: str) -> bool:
    if pattern is None:
        return True
    return pattern == text if isinstance(pattern, str) else pattern.fullmatch(text) is not None


@dataclass
class _Wait:
    handler: PluginHandler
    timeout: float
    on_timeout: PluginTimeout | None
    match: PluginPattern | None
    group: bool


class _Turn:
    def __init__(self, message: PluginMessage) -> None:
        self.message = message
        self.next: _Wait | None = None

    def _set(self, wait: _Wait) -> None:
        if self.next is not None:
            raise RuntimeError("one continuation per turn")
        validate_delay(wait.timeout)
        if wait.match is not None:
            validate_pattern(wait.match)
        self.next = wait

    def wait_user(
        self,
        handler: PluginHandler,
        *,
        timeout: float,
        match: PluginPattern | None = None,
        on_timeout: PluginTimeout | None = None,
    ) -> None:
        self._set(_Wait(handler, timeout, on_timeout, match, False))

    def exclusive(
        self,
        handler: PluginHandler,
        *,
        timeout: float,
        on_timeout: PluginTimeout | None = None,
    ) -> None:
        if self.message.channel != "group" or not self.message.channel_id:
            raise ValueError("group required")
        self._set(_Wait(handler, timeout, on_timeout, None, True))


@dataclass
class _Session:
    owner: Context
    wait: _Wait
    timer: asyncio.Task[None] | None = None


class Dispatcher:
    def __init__(
        self,
        channel: ReplyChannel,
        journal: ReplyJournal | None,
        can_reply: Callable[[RequestContext], bool] | None,
    ) -> None:
        self.routes: tuple[Context, ...] = ()
        self._channel = channel
        self._journal = journal
        self._can_reply = can_reply
        self._sessions: dict[_Key, _Session] = {}
        self._locks: WeakValueDictionary[_Scope, asyncio.Lock] = WeakValueDictionary()
        self._seen: OrderedDict[tuple[_Scope, str], None] = OrderedDict()

    def is_exclusive(self, ctx: RequestContext) -> bool:
        return (_scope(ctx), None) in self._sessions

    def detach(self, owner: Context) -> None:
        self.routes = tuple(ctx for ctx in self.routes if ctx is not owner)
        for key, session in list(self._sessions.items()):
            if session.owner is owner:
                self._release(key)

    def _release(self, key: _Key) -> None:
        session = self._sessions.pop(key, None)
        if session and session.timer and session.timer is not asyncio.current_task():
            session.timer.cancel()

    def _route(self, msg: PluginMessage) -> tuple[Context, PluginHandler, _Key | None] | None:
        scope = _scope(msg)
        for key in ((scope, None), (scope, msg.user_id)):
            session = self._sessions.get(key)
            if session and _matches(session.wait.match, msg.original or msg.text):
                return session.owner, session.wait.handler, key
        if msg.addressed and msg.text:
            for ctx in self.routes:
                if ctx.accepts(msg):
                    for pattern, handler in ctx.commands:
                        if _matches(pattern, msg.text):
                            return ctx, handler, None
        return None

    def matches(self, message: PluginMessage) -> bool:
        """验证阶段只查声明和会话，不调用插件，也不消耗下一轮。"""
        return (_scope(message), message.message_id) in self._seen or self._route(message) is not None

    async def dispatch(self, message: PluginMessage, ctx: RequestContext) -> bool:
        if not self.matches(message):
            return False
        scope = _scope(message)
        async with self._locks.setdefault(scope, asyncio.Lock()):
            identity = (scope, message.message_id)
            if identity in self._seen:
                return True
            route = self._route(message)
            # 排队时上一条可能刚刚结束游戏，已匹配的答案仍然不应送入 Agent。
            if not route:
                return True
            if message.message_id:
                self._seen[identity] = None
                if len(self._seen) > _SEEN_LIMIT:
                    self._seen.popitem(last=False)
            owner, handler, key = route
            if key is not None and message.original:
                message = replace(message, text=message.original)
            turn = _Turn(message)
            try:
                succeeded = await owner.spawn(self._invoke(owner, ctx, lambda: handler(turn)))
            except asyncio.CancelledError:
                if (task := asyncio.current_task()) and task.cancelling():
                    raise
                return True
            finally:
                if key is not None:
                    self._release(key)
            if succeeded and turn.next and owner in self.routes:
                target = (scope, None if turn.next.group else message.user_id)
                self._release(target)
                session = self._sessions[target] = _Session(owner, turn.next)
                session.timer = owner.spawn(self._expire(target, session, replace(ctx)))
            return True

    async def _expire(self, key: _Key, session: _Session, ctx: RequestContext) -> None:
        await asyncio.sleep(session.wait.timeout)
        async with self._locks.setdefault(key[0], asyncio.Lock()):
            if self._sessions.get(key) is not session:
                return
            self._release(key)
            if session.wait.on_timeout:
                await self._invoke(session.owner, ctx, session.wait.on_timeout, expired=True)

    async def _invoke(
        self,
        owner: Context,
        ctx: RequestContext,
        callback: PluginTimeout,
        *,
        expired: bool = False,
    ) -> bool:
        started = time.monotonic()
        stage = "plugin.timeout" if expired else "plugin.message"
        journal = self._journal
        rec = journal.begin(ctx, mode=MODE_COMMAND) if journal else None
        if rec is not None:
            ctx.reply_record_id = rec["id"]
            rec["trigger"].update(action=stage, reason=owner.name)
            event(rec, "gate", stage, summary=owner.name)
        try:
            async with asyncio.timeout(owner.timeout):
                result = await callback()
                if result is None or (self._can_reply and not self._can_reply(ctx)):
                    if rec is not None:
                        rec["status"] = STATUS_SKIPPED
                    return True
                reply = PluginReply(text=result) if isinstance(result, str) else result
                await self._channel.send(
                    ctx,
                    reply.text,
                    reply.images,
                    at=reply.at,
                    voice=reply.voice,
                    sticker=reply.local_image,
                )
                if rec is not None:
                    rec["outbound"].update(
                        text=clip(reply.text, ANSWER_LIMIT),
                        chars=len(reply.text),
                        images=short_urls(list(reply.images)),
                        at=reply.at,
                    )
                    event(rec, "send", "plugin.reply", summary=owner.name)
                return True
        except (Exception, asyncio.CancelledError) as exc:
            kind = type(exc).__name__
            if rec is not None:
                rec["status"] = STATUS_ERROR
                rec["error"] = {"type": kind, "stage": stage, "message": kind}
                event(rec, "send", "plugin.error", summary=kind, level=LEVEL_ERROR)
            get_logger(ctx.session_key, stage=stage).warning(f"plugin={owner.name} err={kind}")
            if isinstance(exc, asyncio.CancelledError):
                raise
            return False
        finally:
            if journal:
                journal.commit(rec, ms=int((time.monotonic() - started) * 1000))
