"""在已配置的 MCP 服务同源读取数据。请求合并与条件缓存由所有插件共享。"""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

import httpx2

from stellar.config import ServerConfig
from stellar.integrations.mcp.client import make_http_client

_MAX_BODY = 16 * 1024 * 1024
_MAX_CACHE = 32 * 1024 * 1024
_MAX_ENTRIES = 512
_Key = tuple[str, httpx2.URL]


def _resource_url(endpoint: str, path: str) -> httpx2.URL:
    base = httpx2.URL(endpoint)
    target = httpx2.URL(path)
    if base.scheme not in ("http", "https") or not base.host or base.userinfo:
        raise ValueError("invalid MCP endpoint")
    if target.userinfo or target.fragment or path.startswith("//") or "\\" in target.path:
        raise ValueError("invalid resource path")
    if any(part in (".", "..") for part in target.path.split("/")):
        raise ValueError("invalid resource path")
    # 路径部署时 /prefix/mcp 与 /prefix/api 同级，平台返回的素材地址可能已经带有前缀。
    prefix = base.raw_path.split(b"?")[0].rstrip(b"/").rpartition(b"/")[0]
    if target.scheme or target.host:
        same_origin = (target.scheme, target.netloc) == (base.scheme, base.netloc)
        if not same_origin or not target.raw_path.startswith(prefix + b"/"):
            raise ValueError("resource outside configured service")
        return target
    if not path.startswith("/"):
        raise ValueError("expected a root-relative resource path")
    raw = target.raw_path
    if not raw.startswith(prefix + b"/"):
        raw = prefix + raw
    return base.copy_with(raw_path=raw, fragment=None)


class MCPResourceClient:
    def __init__(self, servers: Sequence[ServerConfig], auth_token: str | None) -> None:
        self._servers = {srv.name: srv for srv in servers if srv.enabled}
        self._token = auth_token
        self._clients: dict[str, httpx2.AsyncClient] = {}
        self._pending: dict[_Key, asyncio.Task[bytes]] = {}
        self._cache: OrderedDict[_Key, tuple[dict[str, str], bytes]] = OrderedDict()
        self._size = 0
        self._closed = False

    async def get_json(self, server: str, path: str) -> Any:
        return json.loads(await self.get_bytes(server, path))

    async def get_asset(self, server: str, url: str) -> bytes:
        # 服务可能公布公网地址而宿主走集群内网。只复用编码后的路径和查询串，绝不向公布的域名发凭据。
        target = httpx2.URL(url)
        if target.is_absolute_url:
            if target.scheme not in ("http", "https") or target.userinfo or target.fragment:
                raise ValueError("invalid asset link")
            url = target.raw_path.decode("ascii")
        return await self.get_bytes(server, url)

    async def get_bytes(self, server: str, path: str) -> bytes:
        if self._closed:
            raise RuntimeError("resource client closed")
        config = self._servers[server]
        key = server, _resource_url(config.url, path)
        task = self._pending.get(key)
        if task is None:
            task = self._pending[key] = asyncio.create_task(self._fetch(key, config))

            def done(finished: asyncio.Task[bytes]) -> None:
                self._pending.pop(key, None)
                if not finished.cancelled():
                    finished.exception()

            task.add_done_callback(done)
        # 取消单个玩法的等待不能中断另一插件正在复用的请求。
        return await asyncio.shield(task)

    async def _fetch(self, key: _Key, server: ServerConfig) -> bytes:
        name, url = key
        if name not in self._clients:
            self._clients[name] = make_http_client(server, self._token)
        previous = self._cache.get(key)
        headers = previous[0] if previous else {}
        async with asyncio.timeout(server.timeout_ms / 1000):
            async with self._clients[name].stream("GET", url, headers=headers, follow_redirects=False) as response:
                no_store = "no-store" in response.headers.get("cache-control", "").lower()
                if response.status_code == 304 and previous:
                    if no_store:
                        self._forget(key)
                    elif key in self._cache:
                        self._cache.move_to_end(key)
                    return previous[1]
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_BODY:
                        raise ValueError("resource exceeds size limit")
                    body.extend(chunk)
                data = bytes(body)
                self._forget(key)
                validators = {}
                if etag := response.headers.get("etag"):
                    validators["If-None-Match"] = etag
                elif modified := response.headers.get("last-modified"):
                    validators["If-Modified-Since"] = modified
                if not no_store and validators:
                    self._cache[key] = validators, data
                    self._size += len(data)
                    while self._size > _MAX_CACHE or len(self._cache) > _MAX_ENTRIES:
                        self._forget(next(iter(self._cache)))
                return data

    def _forget(self, key: _Key) -> None:
        if previous := self._cache.pop(key, None):
            self._size -= len(previous[1])

    async def aclose(self) -> None:
        self._closed = True
        tasks = tuple(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()
        self._cache.clear()
        self._size = 0
