"""受信任的已安装入口，依赖就绪后激活，按相反的依赖顺序释放。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from importlib import metadata
from typing import Any

from stellar.config import PluginsSection
from stellar.core.contracts import PLUGIN_API_VERSION, PluginSpec, ReplyChannel, RequestContext
from stellar.core.journal import ReplyJournal
from stellar.core.logging import get_logger
from stellar.plugins.context import Context
from stellar.plugins.dispatch import Dispatcher

_log = get_logger(stage="plugin.lifecycle")
_ENTRY_GROUP = "stellar.plugins"


class PluginRuntime:
    def __init__(
        self,
        config: PluginsSection,
        channel: ReplyChannel,
        *,
        services: Mapping[str, object] | None = None,
        journal: ReplyJournal | None = None,
        can_reply: Callable[[RequestContext], bool] | None = None,
    ) -> None:
        self._config = config
        self._services = dict(services or {})
        self._specs: dict[str, PluginSpec] = {}
        self._active: dict[str, Context] = {}
        self._disabled: set[str] = set()
        self._lock = asyncio.Lock()
        self._started = False
        self._closed = False
        self.failed: dict[str, str] = {}
        self.waiting: dict[str, tuple[str, ...]] = {}
        self.dispatcher = Dispatcher(channel, journal, can_reply)

    @property
    def active(self) -> tuple[str, ...]:
        return tuple(self._active)

    async def start(self) -> None:
        async with self._lock:
            if self._closed or self._started or not self._config.enabled:
                return
            self._started = True
            names = [key for key, item in self._config.items.items() if item.enabled]
            if not names:
                return
            try:
                entries = metadata.entry_points(group=_ENTRY_GROUP)
            except Exception as exc:
                _log.warning(f"discovery failed err={type(exc).__name__}")
                self.failed.update(dict.fromkeys(names, type(exc).__name__))
                return
            for name in names:
                try:
                    candidates = [ep for ep in entries if ep.name == name]
                    if len(candidates) != 1:
                        self._fail(name, "duplicate entry" if candidates else "missing entry")
                        continue
                    spec = candidates[0].load()
                    if not isinstance(spec, PluginSpec) or spec.name != name or spec.api_version != PLUGIN_API_VERSION:
                        self._fail(name, "incompatible entry")
                        continue
                    if not (
                        callable(spec.apply)
                        and isinstance(spec.priority, int)
                        and isinstance(spec.inject, tuple)
                        and all(isinstance(key, str) and key.strip() for key in spec.inject)
                    ):
                        self._fail(name, "invalid declaration")
                        continue
                    self._specs[name] = spec
                except Exception as exc:
                    self._fail(name, type(exc).__name__)
            await self._activate()

    def _fail(self, name: str, reason: str) -> None:
        self.failed[name] = reason
        _log.warning(f"plugin failed name={name} reason={reason}")

    async def _activate(self) -> None:
        # 只有成功发布的服务才能解锁后继插件。无进展时缺依赖与循环依赖都保持等待。
        self.waiting.clear()
        pending = sorted(self._specs.values(), key=lambda spec: -spec.priority)
        while pending:
            blocked = []
            for spec in pending:
                name = spec.name
                if name in self._disabled or name in self._active or name in self.failed:
                    continue
                if any(key not in self._services for key in spec.inject):
                    blocked.append(spec)
                    continue
                ctx = Context(spec, self._config, self._services, self.emit)
                try:
                    async with asyncio.timeout(ctx.timeout):
                        await spec.apply(ctx)
                    if ctx.provided.keys() & self._services.keys():
                        raise ValueError("duplicate service")
                except BaseException as exc:
                    await ctx.aclose()
                    if not isinstance(exc, Exception):
                        raise
                    self._fail(name, type(exc).__name__)
                    continue
                self._active[name] = ctx
                self._services.update(ctx.provided)
                _log.info(f"plugin started name={name} version={spec.version}")
            if len(blocked) == len(pending):
                for spec in blocked:
                    missing = tuple(key for key in spec.inject if key not in self._services)
                    self.waiting[spec.name] = missing
                    _log.warning(f"plugin waiting name={spec.name} missing={missing}")
                break
            pending = blocked
        self.dispatcher.routes = tuple(
            self._active[spec.name]
            for spec in sorted(self._specs.values(), key=lambda spec: -spec.priority)
            if spec.name in self._active
        )

        for ctx in self.dispatcher.routes:
            ctx.ready.set()

    async def emit(self, event: str, payload: Any = None) -> None:
        for ctx in self.dispatcher.routes:
            for listener in ctx.listeners.get(event, ()):
                if ctx.closed:
                    break
                try:
                    async with asyncio.timeout(ctx.timeout):
                        await ctx.spawn(ctx.notify(listener, payload))
                except asyncio.CancelledError:
                    if (task := asyncio.current_task()) and task.cancelling():
                        raise
                except Exception as exc:
                    _log.warning(f"event failed plugin={ctx.name} err={type(exc).__name__}")

    async def _stop(self, names: set[str]) -> None:
        # 激活序即拓扑序。先撤下整条链，避免释放等待期间又进来一条新指令。
        contexts: list[Context] = []
        removed: set[str] = set()
        for name, ctx in list(self._active.items()):
            if name in names or removed.intersection(ctx.spec.inject):
                contexts.append(self._active.pop(name))
                removed.update(ctx.provided)
                self.dispatcher.detach(ctx)
        for key in removed:
            del self._services[key]
        for ctx in reversed(contexts):
            await ctx.aclose()

    async def disable(self, name: str) -> None:
        async with self._lock:
            if name in self._specs and not self._closed:
                self._disabled.add(name)
                await self._stop({name})
                await self._activate()

    async def enable(self, name: str) -> None:
        async with self._lock:
            if name in self._specs and not self._closed:
                self._disabled.discard(name)
                self.failed.pop(name, None)
                await self._activate()

    async def aclose(self) -> None:
        async with self._lock:
            if not self._closed:
                self._closed = True
                await self._stop(set(self._active))
                self.waiting.clear()
