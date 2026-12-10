"""群表情的运行时与控制台入口。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from typing import Any

from stellar.config.models import StickerConfig
from stellar.core.contracts import LLMClient, RequestContext, StickerRenderer

from .collect import FetchBytes, StickerCollector
from .learn import StickerLearner
from .model import (
    BLOCKED,
    EMOTIONS,
    MAX_STILL_BYTES,
    PENDING,
    READY,
    SCENES,
    TONES,
    Sticker,
    has_tags,
    image_ext,
    normalize_tags,
)
from .picker import StickerPicker
from .store import StickerStore

_FLUSH_SECONDS = 60
# 这三种格式能按图片直传；其余（WebP 等）直传失败会被平台当文件发，宁可退回静态帧
_DIRECT_EXTS = ("gif", "png", "jpg")

# 更新标签的结果。分三态是为了让控制台说清原因：记录没了和清洗后空了
# 是两回事，混成一句「这条记录不在了」会让人以为自己的改动弄丢了记录。
UPDATE_OK = "ok"
UPDATE_MISSING = "missing"
UPDATE_EMPTY = "empty"


class StickerService:
    def __init__(self, cfg: StickerConfig, *, llm: LLMClient | None,
                 renderer: StickerRenderer | None, fetch: FetchBytes,
                 cfg_of: Callable[[str], StickerConfig] | None = None) -> None:
        self._cfg = cfg
        self._cfg_of = cfg_of
        self._renderer = renderer
        self._store = StickerStore(cfg.dir)
        self._picker = StickerPicker(self._store)
        self._learner = StickerLearner(self._store, lambda: self._cfg, llm)
        self._collector = StickerCollector(self._store, renderer=renderer, fetch=fetch, get_config=lambda: self._cfg,
                                           queue_available=self._learner.room, enqueue=self.enqueue,
                                           cfg_of=self._cfg_of)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._flush_task: asyncio.Task[None] | None = None

    def _cfg_for(self, group_id: str = "") -> StickerConfig:
        if self._cfg_of is None or not group_id:
            return self._cfg
        try:
            return self._cfg_of(group_id)
        except Exception:
            return self._cfg

    @classmethod
    def build(cls, cfg: StickerConfig, *, llm: LLMClient | None,
              renderer: StickerRenderer | None, fetch: FetchBytes,
              cfg_of: Callable[[str], StickerConfig] | None = None) -> StickerService:
        return cls(cfg, llm=llm, renderer=renderer, fetch=fetch, cfg_of=cfg_of)

    async def start(self) -> None:
        if self._loop is not None:
            return
        await asyncio.to_thread(self._store.load, self._cfg)
        self._loop = asyncio.get_running_loop()
        self._learner.start()
        self._flush_task = asyncio.create_task(self._flush_periodically(), name="stellar-sticker-flush")

    async def _flush_periodically(self) -> None:
        while True:
            await asyncio.sleep(_FLUSH_SECONDS)
            await asyncio.to_thread(self._store.flush)

    async def aclose(self) -> None:
        self._loop = None
        await self._collector.close()
        await self._learner.close()
        if self._flush_task is not None:
            self._flush_task.cancel()
            await asyncio.gather(self._flush_task, return_exceptions=True)
            self._flush_task = None
        await asyncio.to_thread(self._store.flush)

    def set_config(self, cfg: StickerConfig) -> None:
        with self._store.lock:
            before = self._cfg
            self._cfg = cfg
            self._store.resanitize(cfg)
            learning_changed = any(
                getattr(cfg, key) != getattr(before, key)
                for key in type(cfg).model_fields if key.startswith("learn_")
            )
            if learning_changed:
                self._learner.resume()
            else:
                self._learner.refresh()

    def set_llm(self, llm: LLMClient | None) -> None:
        self._learner.set_llm(llm)

    @property
    def cfg(self) -> StickerConfig:
        return self._cfg

    @property
    def pause_reason(self) -> str:
        return self._learner.pause_reason

    def enqueue(self, sticker_id: str) -> None:
        self._learner.enqueue(sticker_id)

    def observe(self, ctx: RequestContext) -> None:
        if self._loop is not None:
            self._collector.observe(ctx)

    def block(self, group_id: str) -> tuple[str, tuple[str, ...]] | None:
        return self._picker.block(group_id, self._cfg_for(group_id))

    def resolve(self, token: str, group_id: str) -> Sticker | None:
        return self._picker.resolve(token, group_id, self._cfg_for(group_id))

    def send_path(self, sticker: Sticker, *, group_id: str = "") -> str:
        cfg = self._cfg_for(group_id)
        with self._store.lock:
            current = self._store.get(sticker.id)
            if current is None or current.status != READY:
                return ""
            original = self._store.path(sticker.id)
            if not cfg.send_still and sticker.ext in _DIRECT_EXTS:
                return original
            if still := self._store.path(sticker.id, still=True):
                return still
            data = self._store.file(sticker.id) if self._renderer else None
        if self._renderer and data is not None:
            png = self._renderer.still_png(data[0])
            with self._store.lock:
                current = self._store.get(sticker.id)
                if current is None or current.status != READY:
                    return ""
                if png and len(png) <= MAX_STILL_BYTES and image_ext(png) == "png":
                    self._store.write_still(sticker.id, png)
                    return self._store.path(sticker.id, still=True) or original
        return original

    def allow(self, group_id: str) -> bool:
        return self._picker.allow(group_id, self._cfg_for(group_id))

    def mark_offered(self, group_id: str, ids: Sequence[str]) -> None:
        self._store.offered(tuple(ids))

    def mark_sent(self, group_id: str, sticker: Sticker) -> None:
        self._picker.mark_sent(group_id, sticker)

    def mark_text(self, group_id: str) -> None:
        self._store.replied(group_id)

    def snapshot(self) -> dict[str, Any]:
        with self._store.lock:
            counts = self._store.counts()
            vocabularies = {"emotions": list(EMOTIONS), "scenes": list(SCENES), "tones": list(TONES)}
            return dict(self._learner.snapshot(), total=sum(counts.values()), counts=counts, vocabularies=vocabularies)

    def page(self, *, status: str = "", q: str = "", offset: int = 0, limit: int = 60) -> dict[str, Any]:
        return self._store.page(status=status, q=q.strip(), offset=max(0, offset), limit=min(200, max(1, limit)))

    def get_file(self, sticker_id: str) -> tuple[bytes, str] | None:
        return self._store.file(sticker_id)

    def add(self, data: bytes, *, source: str, group_id: str = "") -> str:
        result, _ = self._collector.add(data, source=source, group_id=group_id)
        return result

    def update_tags(self, sticker_id: str, payload: dict[str, Any]) -> str:
        with self._store.lock:
            record = self._store.get(sticker_id)
            if record is None:
                return UPDATE_MISSING
            current = {key: getattr(record, key) for key in normalize_tags({})}
            for key in current.keys() & payload.keys():
                current[key] = payload[key]
            if "text" in payload and "text_in_image" not in payload:
                current["text_in_image"] = payload["text"]
            tags = normalize_tags(current, self._cfg.blocked_words)
            edits_labels = bool(current.keys() & payload.keys()) or "text" in payload
            if edits_labels and not has_tags(tags):
                return UPDATE_EMPTY
            updates = dict(tags) if edits_labels else {}
            if type(payload.get("pinned")) is bool:
                updates["pinned"] = payload["pinned"]
            if not updates:
                return UPDATE_EMPTY
            if edits_labels and record.status != BLOCKED:
                updates.update(error="", learned_at=time.time())
                changed = self._store.update(sticker_id, updates, status=READY)
            else:
                changed = self._store.update(sticker_id, updates)
            return UPDATE_OK if changed else UPDATE_MISSING

    def set_blocked(self, sticker_id: str, reason: str) -> bool:
        return self._store.block(sticker_id, reason)

    def unblock(self, sticker_id: str) -> bool:
        if not self._store.unblock(sticker_id):
            return False
        self.enqueue(sticker_id)
        return True

    def delete(self, sticker_id: str) -> bool:
        return self._store.delete(sticker_id)

    def relearn(self, sticker_id: str) -> bool:
        with self._store.lock:
            if (record := self._store.get(sticker_id)) is None or record.status == BLOCKED:
                return False
            self._store.update(sticker_id, {"error": ""}, status=PENDING)
            self._learner.resume()
            self._learner.release_budget()
            self.enqueue(sticker_id)
        return True

    def relearn_all(self) -> int:
        """把未拉黑的表情全部重新排队学习，返回入队数量。

        换模型后旧标签是旧模型写的，只有重学才有意义。队列上限 ``learn_queue_limit``
        只是并发窗口：分批消费，学完一张就补下一张。本批次免掉每小时/每天配额
        （见 ``StickerLearner.release_budget``），否则默认 30/小时要拖一整天。

        跳过 ``blocked``：那是人工或学习判定为违规的记录，重学会把它们再学回来。
        """
        with self._store.lock:
            targets = [
                sticker_id
                for sticker_id in self._store.ids()
                if (record := self._store.get(sticker_id)) is not None and record.status != BLOCKED
            ]
            for sticker_id in targets:
                self._store.update(sticker_id, {"error": ""}, status=PENDING)
            self._learner.resume()
            self._learner.release_budget()
        return len(targets)

    def export(self) -> bytes:
        return self._store.export()

    def clear(self) -> int:
        with self._store.lock:
            count = self._store.clear()
            self._learner.reset_queue()
            return count
