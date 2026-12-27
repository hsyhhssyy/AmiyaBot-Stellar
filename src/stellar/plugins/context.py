"""一次插件激活拥有的注册、任务与清理动作。"""

from __future__ import annotations

import asyncio
import copy
import math
import re
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar

from stellar.config import PluginsSection
from stellar.core.contracts import PluginHandler, PluginMessage, PluginPattern, PluginSpec
from stellar.core.logging import get_logger

_log = get_logger(stage="plugin.effect")
_T = TypeVar("_T")


def validate_delay(seconds: float) -> None:
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("expected a positive finite delay")


def validate_pattern(pattern: PluginPattern) -> None:
    if isinstance(pattern, str) and pattern.strip():
        return
    if isinstance(pattern, re.Pattern) and isinstance(pattern.pattern, str):
        return
    raise ValueError("expected non-empty text or a compiled text pattern")


class Context:
    def __init__(
        self,
        spec: PluginSpec,
        config: PluginsSection,
        services: dict[str, object],
        emit: Callable[[str, Any], Awaitable[None]],
    ) -> None:
        self.spec = spec
        self.name = spec.name
        self.timeout = config.timeout_s
        self._config = config.items[self.name]
        self.options: Mapping[str, Any] = MappingProxyType(copy.deepcopy(self._config.options))
        self.data_dir = Path(config.dir) / self.name
        self._services = {name: services[name] for name in spec.inject}
        self._emit = emit
        self.provided: dict[str, object] = {}
        self.commands: list[tuple[PluginPattern, PluginHandler]] = []
        self.listeners: dict[str, list[Callable[[Any], Awaitable[None]]]] = {}
        self._effects: list[Callable[[], Awaitable[None] | None]] = []
        self._tasks: set[asyncio.Task] = set()
        self.ready = asyncio.Event()
        self.closed = False

    def accepts(self, message: PluginMessage) -> bool:
        groups, accounts = self._config.groups, self._config.accounts
        return (
            not self.closed
            and (accounts is None or message.account_id in accounts)
            and (groups is None or (message.channel == "group" and message.channel_id in groups))
        )

    def _registering(self) -> None:
        if self.closed or self.ready.is_set():
            raise RuntimeError("registration outside apply")

    def provide(self, name: str, service: object) -> None:
        self._registering()
        if not isinstance(name, str) or not name.strip() or name in self.provided or service is None:
            raise ValueError("invalid or duplicate service")
        self.provided[name] = service

    def require(self, name: str) -> Any:
        if self.closed:
            raise RuntimeError("plugin inactive")
        return self._services[name]

    def command(self, pattern: PluginPattern, handler: PluginHandler) -> None:
        self._registering()
        validate_pattern(pattern)
        self.commands.append((pattern, handler))

    def on(self, event: str, listener: Callable[[Any], Awaitable[None]]) -> None:
        self._registering()
        self.listeners.setdefault(event, []).append(listener)

    async def emit(self, event: str, payload: Any = None) -> None:
        if self.closed or not self.ready.is_set():
            raise RuntimeError("plugin inactive")
        await self._emit(event, payload)

    def effect(self, cleanup: Callable[[], Awaitable[None] | None]) -> None:
        if self.closed:
            raise RuntimeError("plugin inactive")
        self._effects.append(cleanup)

    def spawn(self, coro: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
        if self.closed:
            coro.close()
            raise RuntimeError("plugin inactive")
        task = asyncio.create_task(coro, name=f"plugin:{self.name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def notify(self, listener: Callable[[Any], Awaitable[None]], payload: Any) -> None:
        await listener(payload)

    def _timer(self, seconds: float, callback: Callable[[], Awaitable[None]], repeat: bool) -> Callable[[], None]:
        validate_delay(seconds)

        async def run() -> None:
            # apply 尚可能回滚，计时器不能提前使用未发布的服务。
            await self.ready.wait()
            while not self.closed:
                await asyncio.sleep(seconds)
                try:
                    async with asyncio.timeout(self.timeout):
                        await callback()
                except Exception as exc:
                    _log.warning(f"timer failed plugin={self.name} err={type(exc).__name__}")
                if not repeat:
                    return

        task = self.spawn(run())

        def cancel() -> None:
            task.cancel()

        return cancel

    def later(self, seconds: float, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        return self._timer(seconds, callback, False)

    def interval(self, seconds: float, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        return self._timer(seconds, callback, True)

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        while self._effects:
            try:
                async with asyncio.timeout(self.timeout):
                    result = self._effects.pop()()
                    if result is not None:
                        await result
            except Exception as exc:
                _log.warning(f"cleanup failed plugin={self.name} err={type(exc).__name__}")
