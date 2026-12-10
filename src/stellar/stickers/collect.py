"""后台消费 QQ 动画表情的附件图，约束下载与收新配额。

自动收集只认正文里的 ``faceType=6`` 标记：附件里的图片数与标记数一致时才入库，
普通图片和其他表情类型一律跳过。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import deque
from collections.abc import Awaitable, Callable

from stellar.config.models import StickerConfig
from stellar.core.contracts import RequestContext, StickerRenderer
from stellar.core.logging import get_logger

from .model import MAX_BYTES, MAX_STILL_BYTES, READY, Sticker, image_ext
from .store import StickerStore

FetchBytes = Callable[[str], Awaitable[tuple[bytes, str] | None]]
Enqueue = Callable[[str], None]

_IMAGE_FACE = 6

_LOG = get_logger(stage="sticker.collect")


def _prune(times: deque[float], cutoff: float) -> None:
    while times and times[0] <= cutoff:
        times.popleft()


class StickerCollector:
    def __init__(
        self, store: StickerStore, *, renderer: StickerRenderer | None, fetch: FetchBytes,
        get_config: Callable[[], StickerConfig], queue_available: Callable[[], bool], enqueue: Enqueue,
        cfg_of: Callable[[str], StickerConfig] | None = None,
    ) -> None:
        self.store = store
        self.get_config = get_config
        self._cfg_of = cfg_of
        self.renderer = renderer
        self.fetch = fetch
        self.queue_available = queue_available
        self.enqueue = enqueue
        self._tasks: set[asyncio.Task[None]] = set()
        self._tails: dict[str, asyncio.Task[None]] = {}
        self._slots = asyncio.Condition()
        self._active = 0
        self._new_day: deque[float] = deque()
        self._new_groups: dict[str, deque[float]] = {}
        self._affinity_groups: dict[str, deque[float]] = {}

    def _cfg_for(self, group_id: str) -> StickerConfig:
        if self._cfg_of is None or not group_id:
            return self.get_config()
        try:
            return self._cfg_of(group_id)
        except Exception:
            return self.get_config()

    def observe(self, ctx: RequestContext) -> None:
        group_id = ctx.channel_id
        cfg = self._cfg_for(group_id)
        if (not cfg.enabled or not cfg.collect_enabled or not cfg.collect_faces
                or ctx.channel != "group" or not group_id
                or group_id in cfg.collect_exclude_groups):
            return
        faces = [face for face in ctx.faces if face.face_type == _IMAGE_FACE]
        if not faces:
            return
        urls = [url for url in ctx.image_urls if url]
        get_logger(ctx.session_key, stage="sticker.collect").info(
            "sticker face message faces=%s images=%s", len(faces), len(urls),
        )
        if len(urls) != len(faces):
            get_logger(ctx.session_key, stage="sticker.collect").info(
                "sticker collect skip ambiguous faces=%s images=%s", len(faces), len(urls),
            )
            return
        if len(self._tasks) >= 1024:
            return
        epoch = self.store.epoch
        previous = self._tails.get(group_id)

        async def run() -> None:
            if previous is not None:
                await asyncio.shield(previous)
            for url, face in zip(urls, faces, strict=True):
                try:
                    await self._consume(url, face.name, group_id, ctx.session_key, epoch)
                except Exception as exc:
                    get_logger(ctx.session_key, stage="sticker.collect").warning(
                        "sticker collection failed name=%s error=%s", face.name, type(exc).__name__,
                    )

        task = asyncio.create_task(run(), name="stellar-sticker-collect")
        self._tasks.add(task)
        self._tails[group_id] = task

        def cleanup(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            if self._tails.get(group_id) is done:
                self._tails.pop(group_id, None)
            if not done.cancelled() and (exc := done.exception()) is not None:
                get_logger(ctx.session_key, stage="sticker.collect").warning(
                    "sticker collection failed error=%s", type(exc).__name__,
                )

        task.add_done_callback(cleanup)

    def _can_add(self, group_id: str, cfg: StickerConfig, now: float) -> bool:
        _prune(self._new_day, now - 86400)
        group = self._new_groups.get(group_id)
        if group is not None:
            _prune(group, now - 3600)
        return len(self._new_day) < cfg.collect_max_per_day and (len(group) if group else 0) < (
            cfg.collect_max_per_group_hour
        )

    def _can_affinity(self, group_id: str, cfg: StickerConfig, now: float) -> bool:
        group = self._affinity_groups.get(group_id)
        if group is not None:
            _prune(group, now - 3600)
        return cfg.collect_affinity and (len(group) if group else 0) < cfg.collect_affinity_max

    @staticmethod
    def _eligible(cfg: StickerConfig, group_id: str) -> bool:
        return (cfg.enabled and cfg.collect_enabled and cfg.collect_faces
                and group_id not in cfg.collect_exclude_groups)

    def _preflight(self, group_id: str, epoch: int) -> tuple[bool, bool]:
        with self.store.lock:
            cfg = self._cfg_for(group_id)
            if epoch != self.store.epoch or not self._eligible(cfg, group_id):
                return False, False
            now = time.monotonic()
            affinity = self._can_affinity(group_id, cfg, now)
            if not affinity and not self._can_add(group_id, cfg, now):
                return False, False
            if affinity:
                self._affinity_groups.setdefault(group_id, deque()).append(now)
            return True, affinity

    async def _consume(self, url: str, face_name: str, group_id: str, session_key: str, epoch: int) -> None:
        async with self._slots:
            await self._slots.wait_for(lambda: self._active < self.get_config().collect_concurrency)
            self._active += 1
        try:
            allowed, affinity = await asyncio.to_thread(self._preflight, group_id, epoch)
            if not allowed:
                return
            result = await self.fetch(url)
            if result is None:
                return
            work = asyncio.create_task(asyncio.to_thread(
                self.add, result[0], source="face", group_id=group_id, affinity=affinity,
                epoch=epoch, face_name=face_name,
            ))
            try:
                verdict, sid = await asyncio.shield(work)
            except asyncio.CancelledError:
                await asyncio.gather(work, return_exceptions=True)
                raise
            get_logger(session_key, stage="sticker.collect").info(
                "sticker collect name=%s id=%s dup=%s result=%s",
                face_name, sid, verdict == "duplicate", verdict,
            )
        finally:
            async with self._slots:
                self._active -= 1
                self._slots.notify_all()

    def _record_seen(self, group_id: str, sid: str, affinity: bool, cfg: StickerConfig) -> None:
        # 下载前已占用本次额度。若热更降低上限，再按最新上限检查。
        if not affinity or not cfg.collect_affinity:
            return
        group = self._affinity_groups.get(group_id)
        if group is not None:
            _prune(group, time.monotonic() - 3600)
            if 0 < len(group) <= cfg.collect_affinity_max:
                self.store.seen(group_id, sid, time.time())

    def _record_match(self, match: tuple[str, str], group_id: str, affinity: bool,
                      cfg: StickerConfig) -> tuple[str, str]:
        if match[0] == "duplicate":
            self._record_seen(group_id, match[1], affinity, cfg)
        return match

    def add(self, data: bytes, *, source: str, group_id: str, affinity: bool = False,
            epoch: int | None = None, face_name: str = "") -> tuple[str, str]:
        if len(data) > MAX_BYTES or not (ext := image_ext(data)):
            return "invalid", ""
        digest = hashlib.sha256(data).hexdigest()
        sid = "s_" + digest[:12]
        collecting = source == "face"
        with self.store.lock:
            start_epoch = self.store.epoch if epoch is None else epoch
            cfg = self._cfg_for(group_id)
            if self.store.epoch != start_epoch or (collecting and not self._eligible(cfg, group_id)):
                return "full", sid
            if exact := self.store.exact(sid, digest):
                return self._record_match(exact, group_id, affinity, cfg)
        fingerprint = self.renderer.fingerprint(data) if self.renderer else None
        with self.store.lock:
            cfg = self._cfg_for(group_id)
            if self.store.epoch != start_epoch or (collecting and not self._eligible(cfg, group_id)):
                return "full", sid
            if match := self.store.exact(sid, digest) or self.store.similar(fingerprint, cfg):
                return self._record_match(match, group_id, affinity, cfg)
        # PNG 编码在锁外执行，最终写入前重新读取配置和判重。
        still = self.renderer.still_png(data) if self.renderer else None
        if still is not None and (len(still) > MAX_STILL_BYTES or image_ext(still) != "png"):
            still = None
        with self.store.lock:
            cfg = self._cfg_for(group_id)
            if self.store.epoch != start_epoch or (collecting and not self._eligible(cfg, group_id)):
                return "full", sid
            if match := self.store.exact(sid, digest) or self.store.similar(fingerprint, cfg):
                return self._record_match(match, group_id, affinity, cfg)
            now = time.monotonic()
            if collecting and not self._can_add(group_id, cfg, now):
                return "full", sid
            if cfg.learn_enabled and not face_name and not self.queue_available():
                _LOG.info("sticker queue_full id=%s", sid)
                return "full", sid
            record = Sticker(sid, digest, ext, len(data), source=source, origin_group=group_id, created_at=time.time())
            if fingerprint:
                record.width, record.height, record.frames = fingerprint.width, fingerprint.height, fingerprint.frames
                record.phash = f"{fingerprint.phash:064x}"
                record.dhash = f"{fingerprint.dhash:064x}"
                record.color, record.aspect = fingerprint.color.hex(), fingerprint.aspect
            if face_name:
                # 名字已知，不必再花一次多模态调用。
                record.status = READY
                record.learned_at = time.time()
                record.meaning = face_name[:20]
            if not self.store.add(record, data, still, cfg, fingerprint):
                return "full", sid
            if collecting:
                self._new_day.append(now)
                self._new_groups.setdefault(group_id, deque()).append(now)
                self._record_seen(group_id, sid, affinity, cfg)
            if not face_name:
                self.enqueue(sid)
            return "added", sid

    async def close(self) -> None:
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
